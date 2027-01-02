"""M12 · LLM 对齐即合并建议（万场景模拟的决定性发现）。

叙事重提实验：同一批换说法的文本，标题分去重命中 8/26（31%），而抽取时 LLM 的
candidate_matches 对齐 26/26（100%）——包括标题分为 0.00 的对。稳定的键存在于系统的设计里，
只是引擎只把它用于 issue→decision 链接，决策去重仍看标题分（冻结层不动）。非冻结解法：
确认环把 LLM 自己的对齐结果变成合并建议；「update」关系的重提不进批量自动采纳。
"""
from __future__ import annotations

from fastapi.testclient import TestClient

from moss import review
from moss.engine import GovernanceEngine
from moss.models import ParsedResult
from moss.storage import Storage


def _engine(tmp_path) -> GovernanceEngine:
    return GovernanceEngine(Storage(str(tmp_path)))


def test_pending_detail_suggests_merge_from_llm_alignment_even_at_zero_title_score(tmp_path, monkeypatch):
    from moss.web import server

    eng = _engine(tmp_path)
    existing = eng.create_decision(title="上月偏差纠正预防措施", owner="张三")
    parsed = ParsedResult(decisions=[{"title": "CAPA"}], assignments=[], candidate_matches=[
        {"extracted_title": "CAPA", "existing_id": existing.id, "relation": "update"}])
    pe_id, _ = review.submit_pending(eng.storage, "会议决定实施 CAPA", parsed, source="cli")
    assert GovernanceEngine._title_match_score("CAPA", existing.title) < 0.4   # 标题带看不见
    monkeypatch.setattr(server, "get_engine", lambda: eng)

    row = TestClient(server.app).get(f"/api/review/{pe_id}").json()

    assert row["parsed"]["decisions"][0]["possible_duplicates"] == [existing.id]


def test_alignment_to_unknown_id_is_ignored(tmp_path, monkeypatch):
    from moss.web import server

    eng = _engine(tmp_path)
    parsed = ParsedResult(decisions=[{"title": "X"}], candidate_matches=[
        {"extracted_title": "X", "existing_id": "999999", "relation": "update"}])
    pe_id, _ = review.submit_pending(eng.storage, "t", parsed, source="cli")
    monkeypatch.setattr(server, "get_engine", lambda: eng)

    row = TestClient(server.app).get(f"/api/review/{pe_id}").json()

    assert row["parsed"]["decisions"][0]["possible_duplicates"] == []


def test_batch_excludes_llm_aligned_remention_but_not_related(tmp_path):
    eng = _engine(tmp_path)
    existing = eng.create_decision(title="上月偏差纠正预防措施")
    hi = review.ParsedResult(decisions=[{"title": "推进供应商年度审计"}], assignments=[
        {"decision_title": "推进供应商年度审计", "owner": "张总监", "owner_role": "首席财务官"}])
    pe_hi, _ = review.submit_pending(eng.storage, "hi", hi, source="cli", confidence=0.9)
    upd = review.ParsedResult(decisions=[{"title": "CAPA"}], assignments=[
        {"decision_title": "CAPA", "owner": "李总监", "owner_role": "首席财务官"}],
        candidate_matches=[{"extracted_title": "CAPA", "existing_id": existing.id, "relation": "update"}])
    pe_upd, _ = review.submit_pending(eng.storage, "upd", upd, source="cli", confidence=0.95)
    rel = review.ParsedResult(decisions=[{"title": "偏差月报"}], assignments=[
        {"decision_title": "偏差月报", "owner": "王总监", "owner_role": "首席财务官"}],
        candidate_matches=[{"extracted_title": "偏差月报", "existing_id": existing.id, "relation": "related"}])
    pe_rel, _ = review.submit_pending(eng.storage, "rel", rel, source="cli", confidence=0.95)

    ids = [r["id"] for r in review.batch_candidates(eng, eng.storage)]

    assert pe_hi in ids and pe_rel in ids       # 无关 / 仅「相关」：照旧
    assert pe_upd not in ids                    # LLM 自己说是重提：不得批量当新建采纳
