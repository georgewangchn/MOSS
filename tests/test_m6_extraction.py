"""M6 P2 · 契约字段抽取的机器接缝（T-17 / T-18 / T-19）。

提示词文本本身不做断言（prose 不可测）。锁三处机器接缝：
- T-17：_ingest_in 读 LLM 形态 dict——decisions[] / assignments[] 带 goal 与三组列表直落决策，
  裸字符串列表经 as_str_list 归一；同事务填充不推版本（T-15 锁的延续）
- T-18：两条抽取路径的模板能 .format() 渲染——示例里的 {{ }} 配对错了会在运行时炸
- T-19：eval 对预测里的契约键零敏感（M6 R3）——30 份语料无新字段，度量不得因此漂移
"""
from __future__ import annotations

import json

from moss.agent_extractor import SECTION_PROMPT
from moss.engine import GovernanceEngine
from moss.eval import evaluate_document
from moss.models import ParsedResult
from moss.prompts import INGEST_PROMPT_TEMPLATE
from moss.storage import Storage


def test_t17_llm_shaped_contract_keys_land_on_decision(tmp_path):
    # Given：LLM 形态的抽取结果，无人工覆盖；evidence_requirements 故意给裸字符串
    eng = GovernanceEngine(Storage(str(tmp_path)))
    result = ParsedResult(
        decisions=[{
            "title": "推进供应链改革", "raw_statement": "原文",
            "goal": "年内建立双供应商体系", "acceptance_criteria": ["提供两家新供应商的合格认证"],
            "evidence_requirements": "两家供应商的审核报告", "constraints": ["预算不超过50万元"],
        }],
        assignments=[{
            "decision_title": "推进供应链改革", "owner": "采购部", "deadline": "2026-12-31",
            "goal": "年内建立双供应商体系", "acceptance_criteria": ["提供两家新供应商的合格认证"],
            "constraints": ["预算不超过50万元"],
        }],
    )

    # When
    outcome = eng.ingest_parsed_result(result)

    # Then
    (d,) = outcome["created"]
    assert d.goal == "年内建立双供应商体系"
    assert d.acceptance_criteria == ["提供两家新供应商的合格认证"]
    assert d.constraints == ["预算不超过50万元"]
    assert d.evidence_requirements == ["两家供应商的审核报告"]
    assert d.owner == "采购部"
    assert d.version == 1


def test_t18_prompt_templates_render():
    assert INGEST_PROMPT_TEMPLATE.format(org_vocabulary="", existing_context="[]", text="会议决定推进X。")
    assert SECTION_PROMPT.format(governance_schema="", text="会议决定推进X。")


def test_t19_eval_metrics_ignore_contract_keys():
    expected = {
        "decisions": [{"title": "推进供应链改革"}],
        "assignments": [{"decision_title": "推进供应链改革", "owner": "采购部", "deadline": "2026-12-31"}],
        "issues": [], "updates": [],
    }
    plain = {
        "decisions": [{"title": "推进供应链改革", "raw_statement": "x"}],
        "assignments": [{"decision_title": "推进供应链改革", "owner": "采购部", "deadline": "2026-12-31"}],
        "issues": [], "updates": [],
    }
    contract = json.loads(json.dumps(plain))
    contract["decisions"][0].update(goal="双供应商", acceptance_criteria=["认证"], constraints=["50万"])
    contract["assignments"][0].update(goal="双供应商", acceptance_criteria=["认证"], constraints=["50万"])

    assert evaluate_document(expected, contract) == evaluate_document(expected, plain)
