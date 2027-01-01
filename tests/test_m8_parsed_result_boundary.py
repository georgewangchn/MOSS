"""M8 · ParsedResult 边界归一（真实 LLM 暴露的静默丢决策缺陷）。

真实 deepseek-flash 跑出：LLM 把 governance_gaps 写成字符串列表（"未明确目标"），
ParsedResult 要求 List[dict] → 校验失败 → Extractor 捕获后静默返回空结果，
一条已决定的决策整条丢失、用户看不到任何错误。旧提示词 3/3 复现，预存缺陷。
修法：LLM 的 JSON 是不可信输入，ParsedResult 是边界——边界把字符串项归一成
{"description": s}、null 归一成 []，而不是让整次抽取因一个可选字段而失败。
"""
from __future__ import annotations

import json

from moss.extractor import Extractor
from moss.models import ParsedResult


class _StubLLM:
    def __init__(self, payload: dict):
        self._payload = payload

    def chat(self, messages: list) -> str:
        return json.dumps(self._payload, ensure_ascii=False)


def test_t01_string_items_in_list_of_dict_fields_are_wrapped():
    r = ParsedResult(governance_gaps=["未明确目标", "未明确责任人"])
    assert r.governance_gaps == [{"description": "未明确目标"}, {"description": "未明确责任人"}]


def test_t02_null_list_field_becomes_empty():
    r = ParsedResult(governance_gaps=None, risks=None)
    assert r.governance_gaps == [] and r.risks == []


def test_t03_dict_items_pass_through_untouched():
    gap = {"type": "MISSING_OWNER", "description": "未明确责任人"}
    r = ParsedResult(governance_gaps=[gap, "未明确时限"])
    assert r.governance_gaps == [gap, {"description": "未明确时限"}]


def test_t04_extractor_keeps_decisions_when_governance_gaps_are_strings():
    stub = _StubLLM({
        "issues": [],
        "decisions": [{"title": "开展数字化转型", "raw_statement": "会议决定开展数字化转型。", "goal": None,
                       "acceptance_criteria": [], "evidence_requirements": [], "constraints": []}],
        "assignments": [],
        "updates": [], "risks": [], "candidate_matches": [],
        "governance_gaps": ["决策「开展数字化转型」未明确具体目标", "决策「开展数字化转型」未明确责任人"],
    })

    result = Extractor(llm_client=stub).extract("会议决定开展数字化转型。会议并未明确具体目标或验收标准。")

    assert [d["title"] for d in result.decisions] == ["开展数字化转型"]
    assert result.governance_gaps[0] == {"description": "决策「开展数字化转型」未明确具体目标"}
