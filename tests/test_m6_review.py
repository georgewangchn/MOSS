"""M6 决策契约 · 确认环覆盖（T-11）。

承接 docs/研发方案/子方案/M6-决策契约与导出.md §四 T-11 与 D5。锁：list 字段的 --set
接受 JSON 数组串或单值（单值包成单元素）；契约字段覆盖到不了 assignments[] 时仍能落到决策
（无 owner 的文档没有 assignment）；空列表不记字段来源。
"""
from __future__ import annotations

from moss import review
from moss.engine import GovernanceEngine
from moss.models import ParsedResult
from moss.storage import Storage


def _engine(tmp_path) -> GovernanceEngine:
    return GovernanceEngine(Storage(str(tmp_path)))


def _approve(eng: GovernanceEngine, parsed: ParsedResult, overrides: dict) -> list:
    pe_id, _ = review.submit_pending(eng.storage, "纪要原文", parsed, source="cli")
    outcome = review.approve_pending(eng, eng.storage, pe_id, overrides, actor="pm", source="cli")
    return outcome["created"] + outcome["updated"]


def test_t11_list_overrides_accept_json_array_and_record_human_source(tmp_path):
    # Given：带 assignment 的抽取结果
    eng = _engine(tmp_path)
    parsed = ParsedResult(
        decisions=[{"title": "V2.0 交付", "raw_statement": "周五完成 V2.0"}],
        assignments=[{"decision_title": "V2.0 交付", "owner": "张三"}],
    )

    # When：goal 单值、constraints JSON 数组串
    (d,) = _approve(eng, parsed, {
        "goal": "V2.0 周五上线",
        "constraints": '["预算不超过 5 万元", "不改动接口"]',
    })

    # Then
    assert d.goal == "V2.0 周五上线"
    assert d.constraints == ["预算不超过 5 万元", "不改动接口"]
    assert d.field_sources["goal"]["by"] == "human"
    assert d.field_sources["constraints"]["ref"] == "override:pm"


def test_t11_list_override_accepts_bare_scalar(tmp_path):
    eng = _engine(tmp_path)
    parsed = ParsedResult(
        decisions=[{"title": "V2.0 交付"}],
        assignments=[{"decision_title": "V2.0 交付", "owner": "张三"}],
    )
    (d,) = _approve(eng, parsed, {"constraints": "预算不超过 5 万元"})
    assert d.constraints == ["预算不超过 5 万元"]


def test_t11_contract_override_reaches_decision_without_assignment(tmp_path):
    # 无 owner 的文档没有 assignment——契约字段是决策自身属性，必须直接落到 decisions[]
    eng = _engine(tmp_path)
    parsed = ParsedResult(decisions=[{"title": "无主决策"}], assignments=[])
    (d,) = _approve(eng, parsed, {"goal": "目标", "acceptance_criteria": '["标准一"]'})
    assert d.goal == "目标"
    assert d.acceptance_criteria == ["标准一"]


def test_t11_empty_list_records_no_source(tmp_path):
    eng = _engine(tmp_path)
    parsed = ParsedResult(
        decisions=[{"title": "D", "acceptance_criteria": []}],
        assignments=[],
    )
    (d,) = _approve(eng, parsed, {})
    assert d.acceptance_criteria == []
    assert "acceptance_criteria" not in d.field_sources
