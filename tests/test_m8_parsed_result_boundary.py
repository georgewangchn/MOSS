"""M8 · ParsedResult 边界归一（真实 LLM 暴露的静默丢决策缺陷）。

真实 deepseek-flash 跑出：LLM 把 governance_gaps 写成字符串列表（"未明确目标"），
ParsedResult 要求 List[dict] → 校验失败 → Extractor 捕获后静默返回空结果，
一条已决定的决策整条丢失、用户看不到任何错误。旧提示词 3/3 复现，预存缺陷。
修法：LLM 的 JSON 是不可信输入，ParsedResult 是边界——边界把字符串项归一成
{"description": s}、null 归一成 []，而不是让整次抽取因一个可选字段而失败。
"""
from __future__ import annotations

import json

from moss.engine import GovernanceEngine
from moss.extractor import Extractor
from moss.models import ParsedResult
from moss.storage import Storage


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


def test_t05_scalar_for_list_field_becomes_single_item():
    # 模型偶尔把 List[dict] 字段整个给成标量——边界归一须是全函数，校验失败才是真正例外
    r = ParsedResult(decisions="推进数字化转型", risks=3, candidate_matches=[7])
    assert r.decisions == [{"description": "推进数字化转型"}]
    assert r.risks == [{"description": "3"}]
    assert r.candidate_matches == [{"description": "7"}]


def test_t06_extractor_records_error_instead_of_pretending_empty():
    # 崩溃与「文档没决策」必须可分辨：此前两者都返回空 ParsedResult，用户看到的一样
    class _Boom:
        def chat(self, messages: list) -> str:
            raise RuntimeError("boom: 502")

    r = Extractor(llm_client=_Boom()).extract("会议决定推进X。")

    assert r.decisions == []
    assert "boom: 502" in r.extract_error


def test_t06_cli_ingest_exits_one_on_extraction_failure(tmp_path, monkeypatch):
    from click.testing import CliRunner

    from moss.cli import main as cli_main
    from moss.extractor import Extractor

    eng = GovernanceEngine(Storage(str(tmp_path)))
    monkeypatch.setattr(cli_main, "get_engine", lambda: eng)
    monkeypatch.setattr(Extractor, "__init__", lambda self, llm_client=None: None)  # 不建 LLM 客户端
    monkeypatch.setattr(Extractor, "extract",
                        lambda self, *a, **k: ParsedResult(extract_error="boom: 502"))

    result = CliRunner().invoke(cli_main.main, ["ingest", "会议决定推进X。"])

    assert result.exit_code == 1
    assert "boom: 502" in result.output


def test_t07_eval_reports_extract_error_per_doc(tmp_path, monkeypatch):
    # M8 那个 bug 本该在 eval 里以显式错误浮出来，而不是记成零命中
    from moss import eval as ev
    from moss.agent_extractor import AgentExtractor

    (tmp_path / "001.txt").write_text("会议决定推进X。", encoding="utf-8")
    (tmp_path / "001.expected.json").write_text(
        json.dumps({"decisions": [{"title": "推进X"}], "issues": [], "updates": []}), encoding="utf-8")
    monkeypatch.setattr(AgentExtractor, "__init__", lambda self, skill=None: None)  # 不建 LLM 客户端
    monkeypatch.setattr(AgentExtractor, "ingest",
                        lambda self, text, source="ingest": ParsedResult(extract_error="boom"))

    report = ev.run_eval(tmp_path, write_report=False)

    assert report["per_doc"][0]["_error"] == "boom"


def test_t09_decision_rejects_type_corrupting_assignment_at_the_boundary(tmp_path):
    """万步回环模拟暴露：update_decision(deadline="上线") 经 setattr 把 str 塞进 datetime 字段，
    pydantic 默认不校验赋值——腐坏在图里潜伏到持久化才崩（AttributeError: 'str' has no attribute
    'isoformat'），且事务回滚不恢复内存图。模型是类型边界，必须就地拒绝。"""
    eng = GovernanceEngine(Storage(str(tmp_path)))
    d = eng.create_decision(title="T")
    with eng.transaction() as tx:
        eng.update_decision(d.id, deadline="2026-12-31", tx=tx)   # str，不是 datetime
        tx.dirty = True
    x = eng.get_decision(d.id)
    assert not isinstance(x.deadline, str), "str 混进 datetime 字段，图已腐坏"
