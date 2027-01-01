"""modou/feedback@1.1 消费端：把 MoDou 的验收反馈落回决策（M7 · 学习回环）。

三 Runtime 回环的最后一环：MOSS 导出决策 → OuSheng 执行 → MoDou 验收 → 信封落盘 →
本模块读回。没有这一环，MoDou 的输出是只写的，组织无法从结果学习。

姿态：反馈是信息不是裁决。每封信封落为决策上的一条 Update（source=modou），
不改 status / progress / risk——决策 owner 声明 DONE，MoDou 独立评估，两个来源分开，
分歧即信号；合并成一个字段会重建「自证」问题。幂等锚是 feedback_id，嵌在 content
末尾的 ``fb=<id>``（Update 无外部 id 字段，不动冻结层）。
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from moss.engine import GovernanceEngine

FEEDBACK_SCHEMA_PREFIX: Final = "modou/feedback@"
SOURCE: Final = "modou"
_FEEDBACK_ID_RE: Final = re.compile(r"\bfb=(\S+)")
_VERDICT_RE: Final = re.compile(r"\bdeliverable=(\S+)")
_KIND_RE: Final = re.compile(r"\bkind=(\S+)")


@dataclass(frozen=True, slots=True)
class ImportReport:
    imported: int
    duplicates: int
    unbound: int
    unmatched: tuple[str, ...]
    invalid: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class AcceptanceSummary:
    assessed: int
    by_verdict: dict[str, int]
    unassessed: int
    done_without_assessment: int
    latest: dict[str, str]


def render_content(envelope: dict) -> str:
    findings = ",".join(
        str(f.get("code")) for f in (envelope.get("decision_findings") or []) if isinstance(f, dict)
    ) or "—"
    return (
        f"[MoDou 验收] kind={envelope.get('kind') or '?'} "
        f"deliverable={envelope.get('deliverable_accepted') or '?'} "
        f"outcome={envelope.get('decision_outcome') or '?'} "
        f"exec_completed={envelope.get('execution_completed') or '?'} "
        f"· findings={findings} · assessment={envelope.get('correlation_id') or '?'} "
        f"· subject={envelope.get('subject') or '?'} · fb={envelope.get('feedback_id') or ''}"
    )


def decision_id_of(envelope: dict) -> str | None:
    decision = envelope.get("decision")
    if not isinstance(decision, dict):
        return None
    return str(decision.get("id") or "").strip() or None


def _already_imported(engine: GovernanceEngine, decision_id: str, feedback_id: str) -> bool:
    for u in engine.get_updates(decision_id):
        if u.source == SOURCE and (m := _FEEDBACK_ID_RE.search(u.content)) and m.group(1) == feedback_id:
            return True
    return False


def _parse(path: Path) -> dict | str:
    try:
        envelope = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as e:
        return f"{path.name}: {e}"
    if not isinstance(envelope, dict):
        return f"{path.name}: not a mapping"
    declared = str(envelope.get("schema_version") or "")
    if declared and not declared.startswith(FEEDBACK_SCHEMA_PREFIX):
        return f"{path.name}: unsupported schema_version={declared!r}"
    return envelope


def import_feedback(engine: GovernanceEngine, directory: Path | str) -> ImportReport:
    """按文件名时间序扫 FB-*.json（E2 游标 = 目录扫描），逐封落为 Update。"""
    imported = duplicates = unbound = 0
    unmatched: list[str] = []
    invalid: list[str] = []
    for path in sorted(Path(directory).glob("FB-*.json")):
        parsed = _parse(path)
        if isinstance(parsed, str):
            invalid.append(parsed)
            continue
        decision_id = decision_id_of(parsed)
        if decision_id is None:
            unbound += 1
            continue
        if engine.get_decision(decision_id) is None:
            unmatched.append(decision_id)
            continue
        feedback_id = str(parsed.get("feedback_id") or path.stem)
        if _already_imported(engine, decision_id, feedback_id):
            duplicates += 1
            continue
        engine.add_update(decision_id, render_content(parsed), source=SOURCE)
        imported += 1
    return ImportReport(imported, duplicates, unbound, tuple(unmatched), tuple(invalid))


def latest_verdict(engine: GovernanceEngine, decision_id: str) -> str | None:
    """决策的最新验收结论。design 级评估是聚合，代表决策；无 design 级时退回任意最新。
    一个决策绑 design + N 条 item 时信封全落在同一决策上，若只取「最新一封」，结论取决于
    导入顺序（真实板 dry-run 暴露）。"""
    fallback = None
    for u in engine.get_updates(decision_id):  # created_at 降序
        if u.source != SOURCE:
            continue
        m = _VERDICT_RE.search(u.content)
        if not m:
            continue
        k = _KIND_RE.search(u.content)
        if k and k.group(1) == "design":
            return m.group(1)
        fallback = fallback or m.group(1)
    return fallback


def acceptance_summary(engine: GovernanceEngine) -> AcceptanceSummary:
    """决策层的「可衡量」：多少决策被独立验过、结论分布、多少 DONE 未经独立评估。"""
    by_verdict: dict[str, int] = {}
    latest: dict[str, str] = {}
    unassessed = done_without_assessment = 0
    for d in engine.list_decisions():
        verdict = latest_verdict(engine, d.id)
        if verdict is None:
            unassessed += 1
            if d.status == "DONE":
                done_without_assessment += 1
        else:
            by_verdict[verdict] = by_verdict.get(verdict, 0) + 1
            latest[d.id] = verdict
    return AcceptanceSummary(
        assessed=sum(by_verdict.values()),
        by_verdict=by_verdict,
        unassessed=unassessed,
        done_without_assessment=done_without_assessment,
        latest=latest,
    )
