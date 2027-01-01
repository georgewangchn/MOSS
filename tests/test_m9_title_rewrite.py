"""M9 · 标题改写带（真实 LLM 评估基线暴露）。

15 对漏抽↔多抽里 12 对是同一决策换说法（_title_match_score ∈ [0.40, 0.70)），0 对 ≥0.70；
语料内真正不同的决策两两 0 对 ≥0.50。同一分数在三处用：eval 对齐 ≥0.7 / 引擎去重 ≥0.7 /
分派匹配 ≥0.4。合并阈值在冻结引擎里不动——只让改写带在「人裁决的地方」可见：
① eval 把漏抽↔多抽里的改写带对标出来；② 待确认详情对 decisions[] 也标疑似重复（此前只对
assignments[]）；③ batch_candidates 排除改写带（≥0.5），近似重复不得被批量自动采纳。
"""
from __future__ import annotations

from fastapi.testclient import TestClient

from moss import review
from moss.engine import GovernanceEngine
from moss.eval import evaluate_document, rewrite_band_pairs
from moss.storage import Storage

GOLD = "精益生产试点线扩展方案"
REWRITE = "推进精益生产试点线扩展"      # 0.69：改写带上限附近


def _engine(tmp_path) -> GovernanceEngine:
    return GovernanceEngine(Storage(str(tmp_path)))


def test_t20_rewrite_band_pairs_are_separated_from_true_misses():
    expected = {"decisions": [{"title": GOLD}], "assignments": [], "issues": [], "updates": []}
    predicted = {"decisions": [{"title": REWRITE}], "assignments": [], "issues": [], "updates": []}

    m = evaluate_document(expected, predicted)

    assert m["decisions"]["_counts"]["matched"] == 0                 # 对齐阈值 0.7：仍记漏抽 + 多抽
    (pair,) = m["_errors"]["rewrite_band"]
    assert (pair["expected"], pair["predicted"]) == (GOLD, REWRITE)
    assert 0.4 <= pair["score"] < 0.7
    assert rewrite_band_pairs([GOLD], ["室外管网主干管铺设"]) == []   # 真不同：不进改写带


def test_t21_batch_candidates_exclude_rewrite_band_near_duplicate(tmp_path):
    eng = _engine(tmp_path)
    hi = review.ParsedResult.model_validate({
        "decisions": [{"title": "推进供应商年度审计"}],
        "assignments": [{"decision_title": "推进供应商年度审计", "owner": "张总监",
                         "owner_role": "首席财务官"}],
    })
    pe_hi, _ = review.submit_pending(eng.storage, "高置信文档", hi, source="cli", confidence=0.9)
    near = review.ParsedResult.model_validate({
        "decisions": [{"title": REWRITE}],
        "assignments": [{"decision_title": REWRITE, "owner": "李总监",
                         "owner_role": "首席财务官"}],
    })
    pe_near, _ = review.submit_pending(eng.storage, "近似重复文档", near, source="cli", confidence=0.95)
    eng.create_decision(title=GOLD, owner="某人")  # 与 near 只差一个说法（0.69 < 0.7）

    ids = [r["id"] for r in review.batch_candidates(eng, eng.storage)]

    assert pe_hi in ids            # 清晰不重复的高置信候选照旧
    assert pe_near not in ids     # 改写带的近似重复不得被批量自动采纳


def test_t22_pending_detail_flags_near_duplicates_for_decision_items(tmp_path, monkeypatch):
    from moss.web import server

    eng = _engine(tmp_path)
    existing = eng.create_decision(title=GOLD, owner="某人")
    parsed = review.ParsedResult(decisions=[{"title": REWRITE}, {"title": "室外管网主干管铺设"}])
    pe_id, _ = review.submit_pending(eng.storage, "无 owner 文档", parsed, source="cli")
    monkeypatch.setattr(server, "get_engine", lambda: eng)

    row = TestClient(server.app).get(f"/api/review/{pe_id}").json()

    titles = {d["title"]: d["possible_duplicates"] for d in row["parsed"]["decisions"]}
    assert titles[REWRITE] == [existing.id]
    assert titles["室外管网主干管铺设"] == []
