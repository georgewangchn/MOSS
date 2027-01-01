"""M6 决策契约 · 引擎层承诺版本递增（T-04 / T-05 / T-06 / T-13 / T-14 / T-15 / T-16）。

承接 docs/研发方案/子方案/M6-决策契约与导出.md §四与 D2。锁：version 只随承诺字段变、
与 rev 独立、递增本身入审计、COMMITMENT_FIELDS ⊆ _AUDIT_FIELDS、三条缺陷回放
（assign_owner 绕过 update_decision / 嵌套写双重递增 / 新建决策出生即 v2）、approve_pending
全路径。T-13 / T-14 / T-15 是缺陷回放锁：把递增从 _run_audited 钩子挪走、或把基线退回
入口快照，即红。
"""
from __future__ import annotations

from datetime import datetime

from moss import review
from moss.engine import _AUDIT_FIELDS, GovernanceEngine
from moss.models import COMMITMENT_FIELDS, ParsedResult
from moss.storage import Storage

DEADLINE = datetime.fromisoformat("2026-12-31T00:00:00+08:00")


def _engine(tmp_path) -> GovernanceEngine:
    return GovernanceEngine(Storage(str(tmp_path)))


def _audit_rows(storage: Storage, decision_id: str) -> list:
    conn = storage._connect()
    try:
        return conn.execute(
            "SELECT field, old_value, new_value, correlation FROM audit_log "
            "WHERE entity_type='decision' AND entity_id=? ORDER BY id",
            (decision_id,),
        ).fetchall()
    finally:
        conn.close()


def test_t04_version_bumps_only_on_commitment_change(tmp_path):
    # Given
    eng = _engine(tmp_path)
    d = eng.create_decision(title="原始标题", goal="原始目标")
    assert d.version == 1

    # When / Then：承诺字段 → +1
    eng.update_decision(d.id, title="新标题")
    assert eng.get_decision(d.id).version == 2

    # 执行态字段 → 不变
    eng.transition_status(d.id, "RUNNING")
    eng.update_decision(d.id, progress=50.0)
    eng.update_decision(d.id, risk_level="HIGH")
    assert eng.get_decision(d.id).version == 2

    # 再改承诺字段 → 再 +1
    eng.update_decision(d.id, goal="新目标")
    assert eng.get_decision(d.id).version == 3


def test_t05_rev_and_version_are_independent(tmp_path):
    eng = _engine(tmp_path)
    d = eng.create_decision(title="T")
    eng.update_decision(d.id, title="T2")
    eng.transition_status(d.id, "RUNNING")
    got = eng.get_decision(d.id)
    assert got.rev == 2       # 每次落库都 +1
    assert got.version == 2   # 只有承诺变更才 +1


def test_t06_version_bump_and_field_change_are_audited(tmp_path):
    eng = _engine(tmp_path)
    d = eng.create_decision(title="T", goal="旧目标")
    eng.update_decision(d.id, goal="新目标")
    rows = {r["field"]: (r["old_value"], r["new_value"]) for r in _audit_rows(eng.storage, d.id)}
    assert rows["goal"] == ('"旧目标"', '"新目标"')
    assert rows["version"] == ("1", "2")


def test_t13_commitment_fields_are_audited_fields():
    assert set(COMMITMENT_FIELDS) <= set(_AUDIT_FIELDS["decision"])
    assert "version" in _AUDIT_FIELDS["decision"]


def test_t13_assign_owner_path_bumps_version_and_audits(tmp_path):
    # 缺陷回放锁：assign_owner 直接赋值 owner、绕过 update_decision——递增若从钩子挪走即红
    eng = _engine(tmp_path)
    d = eng.create_decision(title="T")
    eng.assign_owner(d.id, "张三")
    got = eng.get_decision(d.id)
    assert got.owner == "张三"
    assert got.version == 2
    fields = {r["field"] for r in _audit_rows(eng.storage, d.id)}
    assert {"owner", "version"} <= fields


def test_t14_nested_writes_bump_exactly_once_per_transaction(tmp_path):
    # 缺陷回放锁：基线若退回 _run_audited 入口快照，外层会对内层已递增的决策二次递增
    eng = _engine(tmp_path)
    e = eng.create_decision(title="E")
    with eng.transaction() as tx:
        eng.assign_owner(e.id, "张三", tx=tx)
        eng.update_decision(e.id, deadline=DEADLINE, tx=tx)
    got = eng.get_decision(e.id)
    assert got.version == 2
    rows = _audit_rows(eng.storage, e.id)
    assert len([r for r in rows if r["field"] == "version"]) == 1
    assert {"owner", "deadline"} <= {r["field"] for r in rows}


def test_t15_new_decision_populated_in_same_ingest_stays_v1(tmp_path):
    # 缺陷回放锁：decisions[] 建单后 assignments[] 再派活——出生即 v2 即红
    eng = _engine(tmp_path)
    existing = eng.create_decision(title="既有决策")
    result = ParsedResult(
        decisions=[{"title": "全新决策", "raw_statement": "原文"}],
        assignments=[
            {"decision_title": "全新决策", "owner": "张三", "deadline": "2026-12-31"},
            {"decision_title": "既有决策", "owner": "李四", "deadline": "2026-12-31"},
        ],
    )
    outcome = eng.ingest_parsed_result(result)
    new = next(x for x in outcome["created"] if x.title == "全新决策")
    assert new.version == 1
    assert new.owner == "张三" and new.deadline is not None
    assert eng.get_decision(existing.id).version == 2


def test_t16_approve_pending_bumps_existing_decision_with_pe_correlation(tmp_path):
    eng = _engine(tmp_path)
    existing = eng.create_decision(title="既有决策")
    parsed = ParsedResult(
        decisions=[],
        assignments=[{"decision_title": "既有决策", "owner": "李四", "deadline": "2026-12-31"}],
    )
    pe_id, _ = review.submit_pending(eng.storage, "纪要原文", parsed, source="cli")

    review.approve_pending(eng, eng.storage, pe_id, {}, actor="pm", source="cli")

    assert eng.get_decision(existing.id).version == 2
    vrows = [r for r in _audit_rows(eng.storage, existing.id) if r["field"] == "version"]
    assert len(vrows) == 1
    assert vrows[0]["correlation"] == pe_id
