"""抽取准确率度量（研发方案 M2 #24，P0）。

在标注语料集（`tests/corpus/<scene>/NNN.txt` + `NNN.expected.json`）上跑
真实抽取链路（AgentExtractor，无 langchain 时自动降级 Extractor），
按 `_title_match_score ≥ 0.7` 对齐预测与期望，输出字段级 P / R / F1：

- decisions：title / owner / deadline / owner_role / domain 五项
- issues / updates：标题级 F1（辅助指标）

对齐规则与引擎去重阈值一致；报告写入 `docs/eval/<日期>-<模型>.md`。
评测度量的是**抽取**（LLM → ParsedResult），与入图无关（确认环在下游）。
"""

import json
import re
from pathlib import Path

from moss.config import get_config
from moss.models import Decision, decision_domain
from moss.models import now as _now

DECISION_FIELDS = ("title", "owner", "deadline", "owner_role", "domain")
TITLE_MATCH_THRESHOLD = 0.7


def _title_score(a: str, b: str) -> float:
    from moss.engine import GovernanceEngine
    return GovernanceEngine._title_match_score(a or "", b or "")


def discover(corpus_dir: str | Path, scene: str | None = None) -> list[dict]:
    """发现语料：任意子目录下的 NNN.txt + NNN.expected.json；scene = 直接父目录名。"""
    base = Path(corpus_dir)
    if not base.exists():
        raise FileNotFoundError(f"语料目录不存在：{base}（moss eval <corpus_dir>）")
    out = []
    for txt in sorted(base.rglob("*.txt")):
        exp = txt.with_suffix("").with_suffix(".expected.json")  # NNN.txt → NNN.expected.json
        if not exp.exists():
            continue
        doc_scene = txt.parent.name
        if scene and doc_scene != scene:
            continue
        out.append({"scene": doc_scene, "text": txt, "expected": exp})
    return out


def _normalize_field(field: str, value) -> object:
    if value is None:
        return None
    if field == "deadline":
        m = re.match(r"(\d{4}-\d{2}-\d{2})", str(value))
        return m.group(1) if m else str(value).strip()
    if field == "domain":
        # 归一到词汇表标准域（别名解析后比较）
        return decision_domain(Decision(id="probe", title="probe", domain=str(value))) or str(value).strip()
    return str(value).strip()


def _match_pairs(expected: list[dict], predicted: list[dict], key: str):
    """按标题相似度贪心配对。返回 (matched[(ei, pi)], 未配对期望数, 未配对预测数)。"""
    candidates = []
    for ei, e in enumerate(expected):
        for pi, p in enumerate(predicted):
            score = _title_score(str(e.get(key, "")), str(p.get(key, "")))
            if score >= TITLE_MATCH_THRESHOLD:
                candidates.append((score, ei, pi))
    candidates.sort(reverse=True)
    used_e, used_p, matched = set(), set(), []
    for _, ei, pi in candidates:
        if ei in used_e or pi in used_p:
            continue
        used_e.add(ei)
        used_p.add(pi)
        matched.append((ei, pi))
    return matched, len(expected) - len(used_e), len(predicted) - len(used_p)


def _merge_items(parsed: dict) -> list[dict]:
    """把 decisions 与 assignments 合并为「图视角条目」——与引擎语义一致：

    - 决策条目 = decisions 项 + 与之标题匹配（≥0.4，同引擎）的 assignment 字段
    - 无决策可配的 assignment（引擎会为其新建决策）= 独立条目
    字段取值：owner / deadline / owner_role / domain / department / dependency。
    """
    decisions = [dict(d) for d in (parsed.get("decisions") or [])]
    assignments = [dict(a) for a in (parsed.get("assignments") or [])]
    items: list[dict] = []
    used: set[int] = set()
    for d in decisions:
        item = {
            "title": d.get("title") or "",
            "raw_statement": d.get("raw_statement") or "",
        }
        best, best_score = None, 0.0
        for i, a in enumerate(assignments):
            if i in used:
                continue
            score = _title_score(str(d.get("title", "")), str(a.get("decision_title", "")))
            if score > best_score:
                best, best_score = i, score
        if best is not None and best_score >= 0.4:
            used.add(best)
            item.update({k: assignments[best].get(k) for k in
                         ("owner", "deadline", "owner_role", "domain", "department", "dependency")})
        items.append(item)
    for i, a in enumerate(assignments):
        if i in used:
            continue
        items.append({
            "title": a.get("decision_title") or "",
            "raw_statement": a.get("raw_statement") or "",
            **{k: a.get(k) for k in
               ("owner", "deadline", "owner_role", "domain", "department", "dependency")},
        })
    return items


def evaluate_document(expected: dict, predicted: dict) -> dict:
    """单文档度量。expected / predicted 均为 ParsedResult 的 model_dump。

    decisions 与 assignments 先合并为图视角条目（同引擎语义），再按标题对齐。
    """
    r: dict = {"decisions": {}, "issues": {}, "updates": {}}

    exp_dec = _merge_items(expected)
    pred_dec = _merge_items(predicted)
    matched, fn_items, fp_items = _match_pairs(exp_dec, pred_dec, "title")
    for field in DECISION_FIELDS:
        tp = fn = fp = 0
        if field == "title":
            # title 的 tp = 对齐命中数（对齐本身即标题匹配）；fn/fp = 漏抽/多抽
            tp = len(matched)
        for ei, pi in matched:
            if field == "title":
                continue
            ev = _normalize_field(field, exp_dec[ei].get(field))
            pv = _normalize_field(field, pred_dec[pi].get(field))
            if ev is None and pv is None:
                continue  # 双方都未给值：不计入该字段
            if ev == pv and ev is not None:
                tp += 1
            else:
                fn += 1
                fp += 1
        fn += fn_items
        fp += fp_items
        r["decisions"][field] = _prf(tp, fn, fp)
    r["decisions"]["_counts"] = {"expected": len(exp_dec), "predicted": len(pred_dec), "matched": len(matched)}

    for section in ("issues", "updates"):
        key = "title" if section == "issues" else "content"
        exp = expected.get(section) or []
        pred = predicted.get(section) or []
        m, fn_n, fp_n = _match_pairs(exp, pred, key)
        tp = len(m)
        r[section] = _prf(tp, fn_n + (0 if section == "issues" else 0), fp_n)
        r[section]["_counts"] = {"expected": len(exp), "predicted": len(pred), "matched": tp}

    # 错误样本（归因用）：漏抽的期望标题 + 多抽的预测标题 + 改写带对
    missed = [str(e.get("title", "?")) for i, e in enumerate(exp_dec) if i not in {ei for ei, _ in matched}]
    extras = [str(p.get("title", "?")) for i, p in enumerate(pred_dec) if i not in {pi for _, pi in matched}]
    r["_errors"] = {
        "missed_decisions": missed,
        "extra_decisions": extras,
        "rewrite_band": rewrite_band_pairs(missed, extras),
    }
    return r


def rewrite_band_pairs(missed: list[str], extras: list[str]) -> list[dict]:
    """漏抽↔多抽里「同一决策换了说法」的对：_title_match_score ∈ [0.40, 0.70)。

    低于 0.7 的对齐阈值所以记成漏抽 + 多抽；同一个分数也是引擎的去重阈值——周报换个说法
    重提同一决策，_ingest_in 会新建一条重复决策。真实基线（deepseek-flash 30 份）：15 对里
    12 对在改写带、0 对 ≥0.70。单独列出，让「真漏抽」与「换了说法」可区分。
    """
    from moss.engine import GovernanceEngine
    pairs = []
    used: set[int] = set()
    for g in missed:
        best, best_j = 0.0, -1
        for j, p in enumerate(extras):
            if j in used:
                continue
            sc = GovernanceEngine._title_match_score(g, p)
            if sc > best:
                best, best_j = sc, j
        if best_j >= 0 and 0.4 <= best < TITLE_MATCH_THRESHOLD:
            used.add(best_j)
            pairs.append({"expected": g, "predicted": extras[best_j], "score": round(best, 2)})
    return pairs


def _prf(tp: int, fn: int, fp: int) -> dict:
    p = tp / (tp + fp) if (tp + fp) else None
    r_ = tp / (tp + fn) if (tp + fn) else None
    f = (2 * p * r_ / (p + r_)) if (p and r_) else (0.0 if (p is not None or r_ is not None) else None)
    return {"tp": tp, "fn": fn, "fp": fp, "precision": p, "recall": r_, "f1": f}


def _fmt(x) -> str:
    return "—" if x is None else f"{x:.2f}"


def run_eval(corpus_dir: str | Path, scene: str | None = None, limit: int | None = None,
             write_report: bool = True) -> dict:
    """跑语料评测：控制台表格 + docs/eval/<日期>-<模型>.md 报告。"""
    from moss.agent_extractor import AgentExtractor

    docs = discover(corpus_dir, scene)
    if limit:
        docs = docs[:limit]
    if not docs:
        raise SystemExit("语料为空（需要 NNN.txt + NNN.expected.json 成对文件）")

    # 每份文档新建 extractor：AgentExtractor.ingest 的技能自动选择是「粘性」的
    #（首次匹配后 self.skill 不再是 default，后续文档不会重新匹配）——复用
    # 实例会让整个语料都套用第一份文档的场景提示，基线失真。
    model = get_config().llm.model
    per_doc: list[dict] = []

    for i, doc in enumerate(docs, 1):
        text = doc["text"].read_text(encoding="utf-8")
        expected = json.loads(doc["expected"].read_text(encoding="utf-8"))
        try:
            predicted = AgentExtractor().ingest(text).model_dump()
            if predicted.get("extract_error"):
                # 抽取器不抛异常而是带 extract_error 返回空结果——须记为错误，否则记成零命中
                predicted["_error"] = predicted["extract_error"]
        except Exception as e:  # LLM 不可达 / 解析失败：计零分并记录
            predicted = {"decisions": [], "issues": [], "updates": [], "_error": str(e)}
        metrics = evaluate_document(expected, predicted)
        metrics["doc"] = str(doc["text"].relative_to(Path(corpus_dir)))
        metrics["scene"] = doc["scene"]
        metrics["_error"] = predicted.get("_error")
        per_doc.append(metrics)
        counts = metrics["decisions"]["_counts"]
        print(f"[{i}/{len(docs)}] {metrics['doc']}  决策 {counts['matched']}/{counts['expected']} "
              f"匹配{('  ERROR: ' + str(metrics['_error'])[:60]) if metrics['_error'] else ''}")

    # 汇总（按字段累加 tp/fn/fp）
    overall: dict = {"decisions": {}, "issues": {}, "updates": {}}
    for field in DECISION_FIELDS:
        tp = sum(m["decisions"][field]["tp"] for m in per_doc)
        fn = sum(m["decisions"][field]["fn"] for m in per_doc)
        fp = sum(m["decisions"][field]["fp"] for m in per_doc)
        overall["decisions"][field] = _prf(tp, fn, fp)
    for section in ("issues", "updates"):
        tp = sum(m[section]["tp"] for m in per_doc)
        fn = sum(m[section]["fn"] for m in per_doc)
        fp = sum(m[section]["fp"] for m in per_doc)
        overall[section] = _prf(tp, fn, fp)

    # 控制台
    print("\n=== 决策字段级（全语料） ===")
    for field in DECISION_FIELDS:
        m = overall["decisions"][field]
        print(f"  {field:12s}  P {_fmt(m['precision'])}  R {_fmt(m['recall'])}  F1 {_fmt(m['f1'])}")
    for section in ("issues", "updates"):
        m = overall[section]
        print(f"  {section:12s}  P {_fmt(m['precision'])}  R {_fmt(m['recall'])}  F1 {_fmt(m['f1'])}（标题级，辅助）")

    if write_report:
        _write_report(per_doc, overall, model, corpus_dir)
    return {"per_doc": per_doc, "overall": overall, "model": model, "n_docs": len(per_doc)}


def _write_report(per_doc, overall, model, corpus_dir) -> Path:
    out_dir = Path("docs/eval")
    out_dir.mkdir(parents=True, exist_ok=True)
    date = _now().strftime("%Y-%m-%d")
    safe_model = re.sub(r"[^A-Za-z0-9._-]+", "-", model)
    path = out_dir / f"{date}-{safe_model}.md"

    lines = [
        f"# 抽取度量基线 · {date} · {model}",
        "",
        f"- 语料：`{corpus_dir}`（{len(per_doc)} 份）",
        "- 链路：AgentExtractor（真实 LLM；无 langchain 时降级 Extractor）",
        f"- 对齐：`_title_match_score ≥ {TITLE_MATCH_THRESHOLD}`（与引擎去重阈值一致）",
        "",
        "## 总览",
        "",
        "| 指标 | P | R | F1 |",
        "|---|---|---|---|",
    ]
    for field in DECISION_FIELDS:
        m = overall["decisions"][field]
        lines.append(f"| decisions.{field} | {_fmt(m['precision'])} | {_fmt(m['recall'])} | {_fmt(m['f1'])} |")
    for section in ("issues", "updates"):
        m = overall[section]
        lines.append(f"| {section}（标题级） | {_fmt(m['precision'])} | {_fmt(m['recall'])} | {_fmt(m['f1'])} |")

    lines += ["", "## 分场景", "", "| 场景 | 文档 | 决策匹配 | title F1 | owner P | deadline P | 域 P |", "|---|---|---|---|---|---|---|"]
    for m in per_doc:
        c = m["decisions"]["_counts"]
        t = m["decisions"]["title"]
        owner = m["decisions"]["owner"]
        dl = m["decisions"]["deadline"]
        dom = m["decisions"]["domain"]
        lines.append(f"| {m['scene']} | {m['doc']} | {c['matched']}/{c['expected']} | {_fmt(t['f1'])} | "
                     f"{_fmt(owner['precision'])} | {_fmt(dl['precision'])} | {_fmt(dom['precision'])} |")

    lines += ["", "## 错误样本（归因：提示 / 词汇表 / 分块）", ""]
    for m in per_doc:
        errs = m["_errors"]
        if m["_error"] or errs["missed_decisions"] or errs["extra_decisions"]:
            parts = [f"### {m['doc']}"]
            if m["_error"]:
                parts.append(f"- 抽取失败：{m['_error']}")
            if errs["missed_decisions"]:
                parts.append("- 漏抽：" + "；".join(errs["missed_decisions"][:5]))
            if errs["extra_decisions"]:
                parts.append("- 多抽：" + "；".join(errs["extra_decisions"][:5]))
            if errs.get("rewrite_band"):
                parts.append("- 改写带（同一决策换了说法，低于 0.7 对齐阈值；引擎会记成重复决策）：" + "；".join(
                    f"「{p['expected']}」↔「{p['predicted']}」({p['score']:.2f})" for p in errs["rewrite_band"][:5]))
            lines += parts + [""]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"\n报告已写入 {path}")
    return path
