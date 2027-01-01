"""M10 · 合并而非重复——确认环的人工合并（第 9 轮结构性根因的非冻结解法）。

改写带 [0.4, 0.7) 的近似重复进不了引擎去重（冻结阈值 0.7 不动），此前人在确认环只能整份
批准/驳回——看见了疑似重复也做不了什么。现在人可以说「这条抽取的就是既有决策 X」：不新建，
抽取带来的非空字段作为更新落到 X，记一条进展，只对实际应用的字段记来源。承诺字段变了，
M6 版本钩子自然推版本。全程引擎公共 API，零冻结层改动。
"""
from __future__ import annotations

from datetime import datetime

from click.testing import CliRunner
from fastapi.testclient import TestClient

from moss import review
from moss.engine import GovernanceEngine
from moss.models import ParsedResult
from moss.storage import Storage

GOLD = "精益生产试点线扩展方案"
REWRITE = "推进精益生产试点线扩展"      # 0.69：改写带，引擎去重看不见


def _engine(tmp_path) -> GovernanceEngine:
    return GovernanceEngine(Storage(str(tmp_path)))


def _pending_with_rewrite(eng, goal="新目标", owner="李四"):
    parsed = ParsedResult(decisions=[{"title": REWRITE, "goal": goal}],
                          assignments=[{"decision_title": REWRITE, "owner": owner,
                                        "deadline": "2026-12-31"}])
    pe_id, _ = review.submit_pending(eng.storage, "周报：推进精益生产试点线扩展", parsed, source="cli")
    return pe_id


def test_merge_applies_fields_to_existing_and_creates_nothing(tmp_path):
    eng = _engine(tmp_path)
    existing = eng.create_decision(title=GOLD, owner="张三")
    assert existing.version == 1
    pe_id = _pending_with_rewrite(eng)

    outcome = review.approve_pending(eng, eng.storage, pe_id, {}, actor="pm", merges={REWRITE: existing.id})

    assert outcome["created"] == [] and outcome["merged"][0].id == existing.id
    assert len(eng.graph.decisions) == 1
    x = eng.get_decision(existing.id)
    assert x.title == GOLD                       # 既有标题为准
    assert x.owner == "李四" and x.goal == "新目标"
    assert x.deadline == datetime.fromisoformat("2026-12-31T00:00:00+08:00")
    assert x.version == 2                        # 一次合并 = 一次承诺变更，恰好 +1
    (u,) = [u for u in eng.get_updates(x.id) if u.source == "review"]
    assert "合并" in u.content and pe_id in u.content


def test_merge_target_missing_fails_loud_before_any_write(tmp_path):
    eng = _engine(tmp_path)
    pe_id = _pending_with_rewrite(eng)

    try:
        review.approve_pending(eng, eng.storage, pe_id, {}, actor="pm", merges={REWRITE: "999999"})
    except ValueError as e:
        assert "999999" in str(e)
    else:
        raise AssertionError("should fail loud")
    assert review.get_pending(eng.storage, pe_id)["status"] == "pending"
    assert eng.graph.decisions == {}


def test_merge_title_not_in_extraction_fails_loud(tmp_path):
    eng = _engine(tmp_path)
    existing = eng.create_decision(title=GOLD)
    pe_id = _pending_with_rewrite(eng)
    try:
        review.approve_pending(eng, eng.storage, pe_id, {}, actor="pm", merges={"不在抽取里": existing.id})
    except ValueError as e:
        assert "不在抽取里" in str(e)
    assert review.get_pending(eng.storage, pe_id)["status"] == "pending"


def test_merge_leaves_empty_fields_untouched(tmp_path):
    eng = _engine(tmp_path)
    existing = eng.create_decision(title=GOLD, goal="原目标")
    parsed = ParsedResult(decisions=[{"title": REWRITE}], assignments=[])   # 抽取没带任何字段
    pe_id, _ = review.submit_pending(eng.storage, "只提了一句", parsed, source="cli")

    review.approve_pending(eng, eng.storage, pe_id, {}, actor="pm", merges={REWRITE: existing.id})

    x = eng.get_decision(existing.id)
    assert x.goal == "原目标" and x.version == 1       # 没应用任何字段 → 不推版本
    assert any(u.source == "review" for u in eng.get_updates(x.id))   # 合并本身仍是活动，记进展


def test_merge_records_provenance_only_for_applied_fields(tmp_path):
    eng = _engine(tmp_path)
    existing = eng.create_decision(title=GOLD, owner="张三", goal="原目标")
    with eng.transaction() as tx:   # 事务开头的 _sync_in 会从库刷图，须持久化
        eng.get_decision(existing.id).field_sources = {"goal": {"by": "llm", "ref": "pending:pe-old", "at": "t0"}}
        tx.dirty = True
    pe_id = _pending_with_rewrite(eng, goal=None)     # 不带 goal → 原 goal 来源不动

    review.approve_pending(eng, eng.storage, pe_id, {}, actor="pm", merges={REWRITE: existing.id})

    fs = eng.get_decision(existing.id).field_sources
    assert fs["owner"]["ref"] == f"merge:{pe_id}" and fs["owner"]["confirmed_by"] == "pm"
    assert fs["goal"] == {"by": "llm", "ref": "pending:pe-old", "at": "t0"}


def test_merge_consumes_only_its_assignment_other_items_proceed(tmp_path):
    eng = _engine(tmp_path)
    existing = eng.create_decision(title=GOLD)
    parsed = ParsedResult(
        decisions=[{"title": REWRITE}, {"title": "另一决策"}],
        assignments=[{"decision_title": REWRITE, "owner": "李四"},
                     {"decision_title": "另一决策", "owner": "王五"}])
    pe_id, _ = review.submit_pending(eng.storage, "周报", parsed, source="cli")

    outcome = review.approve_pending(eng, eng.storage, pe_id, {}, actor="pm", merges={REWRITE: existing.id})

    assert [d.title for d in outcome["created"]] == ["另一决策"]
    assert sorted(eng.graph.decisions) == sorted([existing.id, outcome["created"][0].id])
    assert eng.get_decision(existing.id).owner == "李四"


def test_cli_merge_flag(tmp_path, monkeypatch):
    from moss.cli import main as cli_main

    eng = _engine(tmp_path)
    existing = eng.create_decision(title=GOLD, owner="张三")
    pe_id = _pending_with_rewrite(eng)
    monkeypatch.setattr(cli_main, "get_engine", lambda: eng)
    from moss import auth
    auth.create_user(eng.storage, "pm", "pw123")
    monkeypatch.setattr(auth, "load_login", lambda storage: "pm")   # 不碰真实 credentials 文件

    result = CliRunner().invoke(cli_main.main, ["review", "approve", pe_id, "--merge", f"{REWRITE}={existing.id}"])

    assert result.exit_code == 0, result.output
    assert "合并 1" in result.output
    assert len(eng.graph.decisions) == 1 and eng.get_decision(existing.id).owner == "李四"


def test_web_approve_with_merges(tmp_path, monkeypatch):
    from moss.web import server

    eng = _engine(tmp_path)
    existing = eng.create_decision(title=GOLD, owner="张三")
    pe_id = _pending_with_rewrite(eng)
    monkeypatch.setattr(server, "get_engine", lambda: eng)
    from moss import auth
    auth.create_user(eng.storage, "pm", "pw123")
    client = TestClient(server.app)
    assert client.post("/api/login", json={"username": "pm", "password": "pw123"}).status_code == 200

    r = client.post(f"/api/review/{pe_id}/approve", json={"merges": {REWRITE: existing.id}})

    assert r.status_code == 200, r.text
    assert r.json()["merged"] == [existing.id]
    assert len(eng.graph.decisions) == 1 and eng.get_decision(existing.id).owner == "李四"
