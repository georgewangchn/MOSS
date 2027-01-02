"""抽取确认环（研发方案 M2 #25，P0）。

铁律：**人不点头，图不变**。LLM 抽取结果先进 pending_extractions 暂存区
（不在治理图内 → 不参与 reason_graph / compile / checkpoint，不产生告警），
人工在收件箱（Web / `moss review`）采纳后才入图；采纳动作写入字段级来源
标注（M1 #19）——未被改动的字段 `by=llm`，人工改过的 `by=human`，全部
带 `confirmed_by / confirmed_at`（认证主体，见 moss.auth D2a）。

同一文档按内容哈希去重（含已驳回）——驳回后再次摄入不产生新条目。
"""

import hashlib
import json
import re

from moss.models import (
    Decision,
    ParsedResult,
    as_str_list,
    decision_domain,
    decision_role_unregistered,
    parse_dt,
)
from moss.models import now as _now

_LIST_FIELDS = ("acceptance_criteria", "evidence_requirements", "constraints")
_CONTRACT_FIELDS = ("goal", *_LIST_FIELDS)
# 批量采纳的近似重复门槛。真实基线（30 份语料）：15 对漏抽↔多抽里 12 对是同一决策换了说法，
# 分数落在 [0.40, 0.70)；真正不同的决策两两 0 对 ≥0.50。引擎去重阈值 0.7 在冻结层不动——
# 批量自动采纳是无人把关的路径，改写带的近似重复必须从这里排除，交给逐条人工确认。
NEAR_DUPLICATE_SCORE = 0.5

# 可人工覆盖的字段（其余字段丢弃并提示）
OVERRIDABLE_FIELDS = (
    "owner", "deadline", "owner_role", "domain", "department", "dependency", "title",
    *_CONTRACT_FIELDS,
)

# 字段级来源标注覆盖的字段（进入 Decision 的）
_TRACKED_FIELDS = (
    "owner", "deadline", "owner_role", "domain", "department", "dependency", "title",
    *_CONTRACT_FIELDS,
)


def _doc_hash(text: str) -> str:
    normalized = re.sub(r"\s+", " ", text or "").strip()
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


# ── 暂存区 CRUD ──────────────────────────────────────────────


def submit_pending(
    storage,
    text: str,
    parsed: ParsedResult,
    source: str,
    source_ref: str = "",
    skill: str = "",
    model: str = "",
    confidence: float | None = None,
) -> tuple[str, bool]:
    """抽取结果入暂存区。返回 (pe_id, 是否新建)。

    同 doc_hash（任意状态，含已驳回）→ 不新建，返回既有条目 id。
    编号分配在 BEGIN IMMEDIATE 内（与治理图同一并发纪律）。
    """
    h = _doc_hash(text)
    conn = storage._connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute(
                "SELECT id FROM pending_extractions WHERE doc_hash=? ORDER BY created_at DESC LIMIT 1",
                (h,),
            ).fetchone()
            if row:
                conn.commit()
                return row["id"], False
            n = conn.execute(
                "SELECT COALESCE(MAX(CAST(SUBSTR(id, 4) AS INTEGER)), 0) FROM pending_extractions"
            ).fetchone()[0]
            pe_id = f"pe-{n + 1:06d}"
            conn.execute(
                """INSERT INTO pending_extractions
                (id, status, doc_hash, doc_text, source, source_ref, skill, model,
                 parsed, confidence, created_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    pe_id, "pending", h, text, source, source_ref, skill, model,
                    json.dumps(parsed.model_dump(mode="json"), ensure_ascii=False),
                    float(confidence) if confidence is not None else None,
                    _now().isoformat(),
                ),
            )
            conn.commit()
            return pe_id, True
        except BaseException:
            conn.rollback()
            raise
    finally:
        conn.close()


def _row_to_dict(row) -> dict:
    d = dict(row)
    d["parsed"] = json.loads(d.get("parsed") or "{}")
    return d


def list_pending(storage, status: str = "pending", limit: int = 100) -> list[dict]:
    conn = storage._connect()
    try:
        rows = conn.execute(
            "SELECT * FROM pending_extractions WHERE status=? ORDER BY created_at DESC LIMIT ?",
            (status, int(limit)),
        ).fetchall()
        return [_row_to_dict(r) for r in rows]
    finally:
        conn.close()


def get_pending(storage, pe_id: str) -> dict | None:
    conn = storage._connect()
    try:
        row = conn.execute(
            "SELECT * FROM pending_extractions WHERE id=?", (pe_id,)
        ).fetchone()
        return _row_to_dict(row) if row else None
    finally:
        conn.close()


def count_pending(storage, status: str = "pending") -> int:
    conn = storage._connect()
    try:
        return conn.execute(
            "SELECT COUNT(*) FROM pending_extractions WHERE status=?", (status,)
        ).fetchone()[0]
    finally:
        conn.close()


def reject_pending(storage, pe_id: str, reason: str, actor: str,
                   source: str = "cli") -> None:
    """驳回 + 审计行（pending_extraction 整体动作，field='*'）。"""
    conn = storage._connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            stamp = _now().isoformat()
            cur = conn.execute(
                """UPDATE pending_extractions
                   SET status='rejected', decided_at=?, decided_by=?, reject_reason=?
                   WHERE id=? AND status='pending'""",
                (stamp, actor, reason, pe_id),
            )
            if cur.rowcount == 0:
                raise ValueError(f"pending {pe_id} 不存在或不在待确认状态")
            storage.write_audit(conn, [{
                "entity_type": "pending_extraction", "entity_id": pe_id, "field": "*",
                "old_value": json.dumps({"status": "pending"}, ensure_ascii=False),
                "new_value": json.dumps({"status": "rejected", "reason": reason}, ensure_ascii=False),
                "reason": "rejected", "actor": actor, "source": source,
                "correlation": pe_id,
            }])
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
    finally:
        conn.close()


# ── 采纳（入图 + 来源标注）──────────────────────────────────


def _coerce(field: str, raw: str | list[str]) -> str | list[str]:
    """list 字段：JSON 数组串 → 数组；其它单值 → 单元素数组（与 MoDou adapter 的容忍对称）。"""
    if field not in _LIST_FIELDS:
        return raw
    candidate: str | list[str] = raw
    if isinstance(raw, str) and raw.lstrip().startswith("["):
        try:
            candidate = json.loads(raw)
        except json.JSONDecodeError:
            candidate = raw
    return as_str_list(candidate)


def _apply_overrides(parsed: ParsedResult, overrides: dict) -> list[str]:
    """把人工覆盖应用到 ParsedResult 项上。

    owner / deadline / owner_role / domain / department / dependency →
    assignments 各项（引擎经 assignments 把这些字段落到决策上）；
    title → decisions 各项标题与 assignments 的 decision_title；
    契约字段（goal / 三组列表）→ decisions 与 assignments 两处：它们是决策自身属性，
    无 owner 的文档没有 assignment，只写 assignments 会到不了决策。
    P0 语义：覆盖作用于该文档全部抽取项（单决策文档是主场景；多决策
    文档请逐条确认）。
    """
    unknown = [k for k in overrides if k not in OVERRIDABLE_FIELDS]
    applied = [k for k in overrides if k in OVERRIDABLE_FIELDS]
    for a in parsed.assignments:
        for k in applied:
            if k != "title":
                a[k] = _coerce(k, overrides[k])
        if "title" in overrides:
            a["decision_title"] = overrides["title"]
    for d in parsed.decisions:
        if "title" in overrides:
            d["title"] = overrides["title"]
        for k in applied:
            if k in _CONTRACT_FIELDS:
                d[k] = _coerce(k, overrides[k])
    if unknown:
        raise ValueError(f"不可覆盖的字段：{unknown}（可覆盖：{list(OVERRIDABLE_FIELDS)}）")
    return applied


def aligned_existing_ids(parsed: "ParsedResult | dict", title: str,
                         relations: tuple[str, ...] = ("update", "related")) -> list[str]:
    """抽取时 LLM 自己给出的对齐：该抽取项就是哪些既有决策的重提 / 相关项。

    万场景模拟的决定性发现：换说法的重提按标题分去重只命中 8/26，LLM 的 candidate_matches
    对齐 26/26（含标题分 0.00 的对）。引擎只把它用于 issue→decision 链接、决策去重仍看标题分
    （冻结层不动）；确认环把它变成合并建议，「update」重提不进批量采纳。"""
    title = (title or "").strip()
    if not title:
        return []
    matches = parsed.candidate_matches if isinstance(parsed, ParsedResult) else (parsed or {}).get("candidate_matches")
    return [str(cm["existing_id"]) for cm in (matches or [])
            if isinstance(cm, dict) and cm.get("extracted_title") == title
            and cm.get("relation") in relations and cm.get("existing_id")]


def _merge_fields(dec_item: dict, assignment: dict | None) -> dict:
    """合并落到既有决策的字段：只取非空；title 不覆盖——人已认定是同一决策，既有标题为准。"""
    src = {**(assignment or {}), **dec_item}
    fields: dict = {}
    for k in ("owner", "department", "dependency", "owner_role", "domain", "goal"):
        if src.get(k):
            fields[k] = src[k]
    for k in _LIST_FIELDS:
        values = as_str_list(src.get(k))
        if values:
            fields[k] = values
    if src.get("deadline"):
        try:
            fields["deadline"] = parse_dt(str(src["deadline"]))
        except (ValueError, TypeError):
            pass
    return fields


def approve_pending(engine, storage, pe_id: str, overrides: dict | None = None, actor: str = "",
                    source: str = "cli", actor_id: str | None = None,
                    merges: dict[str, str] | None = None) -> dict:
    """采纳并入图（单事务）。

    - 应用 overrides 到 ParsedResult → engine.ingest_parsed_result（事务内）
    - 每个新建 / 更新决策写 field_sources：
      覆盖字段 by=human ref=override:<actor>；LLM 字段 by=llm ref=pending:<pe_id>；
      全部带 confirmed_by / confirmed_at
    - merges：{抽取标题: 既有决策 id}——人认定「这条抽取的就是既有决策」。不新建，抽取带来的
      非空字段作为更新落到既有决策（承诺字段变了经 M6 钩子推版本），记一条进展，只对实际
      应用的字段记来源（ref=merge:<pe_id>）。改写带 [0.4,0.7) 的近似重复进不了引擎去重
      （冻结阈值不动），这是人在确认环的解法。
    - 暂存条目置 approved（同事务，经 tx.conn）
    返回 outcome（created / updated / merged / edr_needs / overrides / pending）。
    """
    row = get_pending(storage, pe_id)
    if row is None:
        raise ValueError(f"pending {pe_id} 不存在")
    if row["status"] != "pending":
        raise ValueError(f"pending {pe_id} 状态为 {row['status']}，只有 pending 可采纳")

    parsed = ParsedResult.model_validate(row["parsed"])
    applied = _apply_overrides(parsed, dict(overrides or {}))
    merges = dict(merges or {})
    merged_items = [d for d in parsed.decisions if d.get("title") in merges]
    merged_assignments = [a for a in parsed.assignments if a.get("decision_title") in merges]
    # 两道 fail-loud 都在事务外：目标必须存在，标题必须真在本条抽取里
    missing_targets = sorted({t for t in merges.values() if engine.get_decision(t) is None})
    if missing_targets:
        raise ValueError(f"合并目标不存在：{missing_targets}")
    unknown_titles = sorted(set(merges) - {d.get("title") for d in merged_items})
    if unknown_titles:
        raise ValueError(f"合并标题不在本条抽取里：{unknown_titles}")
    parsed.decisions = [d for d in parsed.decisions if d not in merged_items]
    parsed.assignments = [a for a in parsed.assignments if a not in merged_assignments]

    # actor = 用户名（decided_by / confirmed_by 可读）；actor_id = 审计主体（M3 D5：user_id）
    with engine.audit_context(actor=actor_id or actor or "system", source=source,
                              reason=f"approved {pe_id}", correlation=pe_id), \
            engine.transaction() as tx:
        # 权威状态检查在事务内（外层检查只为快速失败）：两会话并发采纳同一条时，
        # 后到者在这里看到 approved → 拒绝，杜绝双重 ingest。
        cur = tx.conn.execute(
            "SELECT status FROM pending_extractions WHERE id=?", (pe_id,)
        ).fetchone()
        if cur is None:
            raise ValueError(f"pending {pe_id} 不存在")
        if cur["status"] != "pending":
            raise ValueError(f"pending {pe_id} 状态为 {cur['status']}，只有 pending 可采纳")

        outcome = engine.ingest_parsed_result(parsed, tx=tx)
        stamp = _now().isoformat()
        for d in outcome["created"] + outcome["updated"]:
            fs = dict(d.field_sources or {})
            for f in _TRACKED_FIELDS:
                if not getattr(d, f, None):
                    continue
                entry = {
                    "by": "human" if f in applied else "llm",
                    "ref": (f"override:{actor}" if f in applied else f"pending:{pe_id}"),
                    "at": stamp,
                }
                if actor:
                    entry["confirmed_by"] = actor
                    entry["confirmed_at"] = stamp
                fs[f] = entry
            d.field_sources = fs
        outcome["merged"] = []
        for d in merged_items:
            target = merges[d["title"]]
            assignment = next((a for a in merged_assignments
                               if a.get("decision_title") == d["title"]), None)
            fields = _merge_fields(d, assignment)
            if fields:
                engine.update_decision(target, tx=tx, **fields)
            engine.add_update(target, f"合并：待确认 {pe_id}「{d['title']}」→ 既有决策",
                              tx=tx, source="review")
            t = engine.get_decision(target)
            fs = dict(t.field_sources or {})
            for f in fields:
                entry = {
                    "by": "human" if f in applied else "llm",
                    "ref": (f"override:{actor}" if f in applied else f"merge:{pe_id}"),
                    "at": stamp,
                }
                if actor:
                    entry["confirmed_by"] = actor
                    entry["confirmed_at"] = stamp
                fs[f] = entry
            t.field_sources = fs
            outcome["merged"].append(t)
        upd = tx.conn.execute(
            """UPDATE pending_extractions
               SET status='approved', decided_at=?, decided_by=?
               WHERE id=? AND status='pending'""",
            (stamp, actor or None, pe_id),
        )
        if upd.rowcount == 0:  # 防御：状态在事务内被并发变更（理论不可达，保守拒绝）
            raise ValueError(f"pending {pe_id} 已被并发处理")
        # 审计：每个入图决策一行整体动作（field='*'，reason='approved pe-…'）——
        # 与 ingest 产生的字段级行互补：字段行答「改了什么」，此行答「因哪次确认入图」
        storage.write_audit(tx.conn, [{
            "entity_type": "decision", "entity_id": d.id, "field": "*",
            "old_value": None,
            "new_value": json.dumps({"approved": pe_id, "confirmed_by": actor or None},
                                    ensure_ascii=False),
            "reason": f"approved {pe_id}", "actor": actor or "system",
            "source": source, "correlation": pe_id,
        } for d in outcome["created"] + outcome["updated"]] + [{
            "entity_type": "decision", "entity_id": t.id, "field": "*",
            "old_value": None,
            "new_value": json.dumps({"approved": pe_id, "merged": True,
                                      "confirmed_by": actor or None}, ensure_ascii=False),
            "reason": f"merged {pe_id}", "actor": actor or "system",
            "source": source, "correlation": pe_id,
        } for t in outcome["merged"]])
        tx.dirty = True

    outcome["overrides"] = applied
    outcome["pending"] = pe_id
    return outcome


# ── 批量采纳候选 ─────────────────────────────────────────────


def batch_candidates(engine, storage, min_confidence: float = 0.8) -> list[dict]:
    """批量采纳候选（方案 D6）：confidence ≥ 阈值 ∧ 岗位/业务域全命中词汇表 ∧ 标题不与现有决策重复。

    只做筛选，不做采纳——采纳仍经 approve_pending（显式 --batch 触发）。
    """
    from moss.engine import GovernanceEngine  # noqa: F401 — 类型提示用

    out = []
    for row in list_pending(storage, "pending"):
        conf = row.get("confidence")
        if conf is None or float(conf) < min_confidence:
            continue
        parsed = ParsedResult.model_validate(row["parsed"])
        ok = True
        for item in parsed.decisions + parsed.assignments:
            role = item.get("owner_role")
            domain = item.get("domain")
            if role and decision_role_unregistered(Decision(id="probe", title="probe", owner_role=role)):
                ok = False
                break
            if domain and decision_domain(Decision(id="probe", title="probe", domain=domain)) is None:
                ok = False
                break
        if not ok:
            continue
        for item in parsed.decisions:
            title = item.get("title") or ""
            if any(
                engine._title_match_score(title, d.title) >= NEAR_DUPLICATE_SCORE
                for d in engine.graph.decisions.values()
            ):
                ok = False
                break
            # LLM 自己说是某既有决策的重提：不得批量当新建采纳
            if any(engine.get_decision(i) is not None
                   for i in aligned_existing_ids(parsed, title, relations=("update",))):
                ok = False
                break
        if not ok:
            continue
        out.append(row)
    return out
