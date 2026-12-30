"""M2 抽取确认环验证用例（研发方案 §四，docs/研发方案/子方案/M2-抽取可信与人工确认.md）。

覆盖：#25 确认环（暂存 / 采纳 / 驳回 / 去重 / 批量）· D2a 最小用户与会话 ·
#26 磁盘技能 · #24 度量对齐逻辑 · Web 收件箱 API（登录 / 401 / decided_by 只取会话）。

不依赖 LLM：暂存与确认用手工构造的 ParsedResult；抽取质量度量只测
`evaluate_document` 的对齐与计数（真实基线由 `moss eval` 在语料上产出）。
"""
from pathlib import Path

import pytest

from moss import auth
from moss import review as rv
from moss.engine import GovernanceEngine
from moss.eval import evaluate_document
from moss.models import ParsedResult
from moss.storage import Storage


def make_engine(tmp_path) -> GovernanceEngine:
    return GovernanceEngine(Storage(str(tmp_path)))


def sample_parsed() -> ParsedResult:
    """单决策 + 分派（缺截止日——确认环的典型输入）。"""
    return ParsedResult.model_validate({
        "decisions": [{"title": "推进供应商年度审计", "raw_statement": "启动供应商年度审计"}],
        "assignments": [{
            "decision_title": "推进供应商年度审计", "owner": "张总监",
            "owner_role": "质量负责人", "domain": "质量",
            "deadline": None, "raw_statement": "张总监牵头",
        }],
        "issues": [{"title": "审计资源不足", "description": "人手不够", "severity": "MEDIUM"}],
    })


# ── #26 磁盘技能 ─────────────────────────────────────────────


def test_bundled_skills_load_from_disk():
    from moss.skills import SKILL_REGISTRY, load_skills_from_disk
    assert load_skills_from_disk() == 0  # import 时已加载，幂等
    names = {"default", "weekly-report", "email", "meeting-minutes", "project-report"}
    assert names <= set(SKILL_REGISTRY)
    for name in names:
        s = SKILL_REGISTRY[name]
        assert len(s.system_prompt) > 50  # 注册过滤条件


def test_skill_auto_select_unchanged():
    """迁移后关键词自动选择行为与迁移前一致（同文档同技能）。"""
    from moss.skills import match_skill
    assert match_skill("会议主题：年度经营计划 参会人：总经理 决议如下").name == "meeting-minutes"
    assert match_skill("本周周报 下周计划 风险问题").name == "weekly-report"
    assert match_skill("From: a@b.com Subject: 通知").name == "email"
    assert match_skill("项目概述 里程碑 关键路径").name == "project-report"
    assert match_skill("一段普通商务文字").name == "default"


def test_skill_parser_rejects_non_governance(tmp_path):
    """type 不是 governance-extraction → 不注册（过滤条件生效）。"""
    from moss.skills import SKILL_REGISTRY, _parse_skill_md
    p = tmp_path / "SKILL.md"
    p.write_text("---\nname: evil\ntype: general-chat\n---\n\n## System Prompt\n\n```\n" + "x" * 60 + "\n```\n", encoding="utf-8")
    assert _parse_skill_md(p) is None
    assert "evil" not in SKILL_REGISTRY


# ── #25 确认环 ───────────────────────────────────────────────


def test_ingest_goes_to_pending_not_graph(tmp_path):
    """人不点头，图不变：暂存条目不进 GovernanceGraph。"""
    eng = make_engine(tmp_path)
    before = len(eng.graph.decisions)
    pe_id, created = rv.submit_pending(eng.storage, "审计通知", sample_parsed(), source="cli")
    assert created and pe_id.startswith("pe-")
    eng2 = make_engine(tmp_path)  # 新视图（另一请求）
    assert len(eng2.graph.decisions) == before        # 图未变
    assert rv.count_pending(eng2.storage) == 1
    row = rv.get_pending(eng2.storage, pe_id)
    assert row["status"] == "pending"
    assert row["parsed"]["decisions"][0]["title"] == "推进供应商年度审计"


def test_approve_writes_field_sources(tmp_path):
    """采纳：未覆盖字段 by=llm ref=pending；覆盖字段 by=human；全部 confirmed_by。"""
    eng = make_engine(tmp_path)
    pe_id, _ = rv.submit_pending(eng.storage, "审计通知", sample_parsed(), source="cli")
    outcome = rv.approve_pending(
        eng, eng.storage, pe_id,
        overrides={"deadline": "2026-12-04", "owner": "李总监"}, actor="张三")
    d = outcome["created"][0]
    assert d.deadline is not None and d.owner == "李总监"
    fs = d.field_sources
    assert fs["deadline"]["by"] == "human" and "override:张三" in fs["deadline"]["ref"]
    assert fs["owner"]["by"] == "human"
    assert fs["owner_role"]["by"] == "llm" and "pending:" in fs["owner_role"]["ref"]
    assert fs["domain"]["by"] == "llm"
    assert fs["title"]["confirmed_by"] == "张三"
    # 持久化 + 状态流转
    eng2 = make_engine(tmp_path)
    d2 = list(eng2.graph.decisions.values())[-1]
    assert d2.field_sources["deadline"]["by"] == "human"
    assert rv.get_pending(eng2.storage, pe_id)["status"] == "approved"
    assert rv.get_pending(eng2.storage, pe_id)["decided_by"] == "张三"


def test_reject_then_reingest_dedup(tmp_path):
    """驳回后同一文档再次摄入：按 doc_hash 去重，不产生新条目。"""
    eng = make_engine(tmp_path)
    text = "内容相同的审计通知"
    pe1, _ = rv.submit_pending(eng.storage, text, sample_parsed(), source="cli")
    rv.reject_pending(eng.storage, pe1, "非决策，是讨论", actor="张三")
    pe2, created = rv.submit_pending(eng.storage, text, sample_parsed(), source="cli")
    assert created is False and pe2 == pe1          # 去重（含已驳回）
    rows = rv.list_pending(eng.storage, status="pending")
    assert rows == []                               # 不产生新 pending
    rejected = rv.get_pending(eng.storage, pe1)
    assert rejected["status"] == "rejected" and rejected["reject_reason"] == "非决策，是讨论"


def test_approve_non_pending_raises(tmp_path):
    eng = make_engine(tmp_path)
    pe_id, _ = rv.submit_pending(eng.storage, "审计通知", sample_parsed(), source="cli")
    rv.approve_pending(eng, eng.storage, pe_id, {}, actor="张三")
    with pytest.raises(ValueError):
        rv.approve_pending(eng, eng.storage, pe_id, {}, actor="张三")
    with pytest.raises(ValueError):
        rv.reject_pending(eng.storage, pe_id, "再驳回", actor="张三")


def test_approve_concurrent_stale_read_no_double_ingest(tmp_path, monkeypatch):
    """🔴 回归：两会话并发采纳——后到者持陈旧 pending 读，必须被事务内重查拒绝。

    模拟：首次采纳后把 get_pending 打桩成永远返回 pending（陈旧视图），
    第二次 approve 不得再次 ingest。
    """
    eng = make_engine(tmp_path)
    pe_id, _ = rv.submit_pending(eng.storage, "审计通知", sample_parsed(), source="cli")
    real_get = rv.get_pending
    stale_row = dict(real_get(eng.storage, pe_id))  # status=pending 的快照

    def stale_get(storage, pid):
        return dict(stale_row) if pid == pe_id else real_get(storage, pid)

    rv.approve_pending(eng, eng.storage, pe_id, {}, actor="张三")
    n_after_first = len(make_engine(tmp_path).graph.decisions)

    monkeypatch.setattr(rv, "get_pending", stale_get)
    with pytest.raises(ValueError, match="只有 pending 可采纳"):
        rv.approve_pending(eng, eng.storage, pe_id, {}, actor="李四")
    # 图未被二次写入；状态仍是首位确认人的 approved
    eng2 = make_engine(tmp_path)
    assert len(eng2.graph.decisions) == n_after_first
    row = real_get(eng2.storage, pe_id)
    assert row["status"] == "approved" and row["decided_by"] == "张三"


def test_overrides_reject_unknown_field(tmp_path):
    eng = make_engine(tmp_path)
    pe_id, _ = rv.submit_pending(eng.storage, "审计通知", sample_parsed(), source="cli")
    with pytest.raises(ValueError, match="不可覆盖"):
        rv.approve_pending(eng, eng.storage, pe_id, {"status": "DONE"}, actor="张三")
    # 失败不改变状态
    assert rv.get_pending(eng.storage, pe_id)["status"] == "pending"


def test_batch_candidates_filter(tmp_path):
    """批量采纳候选：confidence 达标 ∧ 岗位/域全命中 ∧ 不与现有决策重复。"""
    eng = make_engine(tmp_path)
    hi = sample_parsed()
    hi.assignments[0]["owner_role"] = "首席财务官"  # 通用岗位：注册命中
    pe_hi, _ = rv.submit_pending(eng.storage, "高置信文档", hi, source="cli", confidence=0.9)
    # 低置信
    pe_lo, _ = rv.submit_pending(eng.storage, "低置信文档", sample_parsed(), source="cli", confidence=0.3)
    # 岗位未注册
    unreg = sample_parsed()
    unreg.assignments[0]["owner_role"] = "星际舰长"
    pe_ur, _ = rv.submit_pending(eng.storage, "未注册岗位文档", unreg, source="cli", confidence=0.95)
    # 与现有决策标题重复（0.7 以上）
    dup = sample_parsed()
    dup.decisions[0]["title"] = "客户投诉处理升级"
    dup.assignments[0]["decision_title"] = "客户投诉处理升级"
    pe_dup, _ = rv.submit_pending(eng.storage, "重复文档", dup, source="cli", confidence=0.9)
    eng.create_decision(title="客户投诉处理升级", owner="某人")  # 只与 pe_dup 撞标题

    ids = [r["id"] for r in rv.batch_candidates(eng, eng.storage)]
    assert pe_hi in ids
    assert pe_lo not in ids and pe_ur not in ids and pe_dup not in ids


# ── D2a 最小用户与会话 ───────────────────────────────────────


def test_user_session_roundtrip(tmp_path):
    st = Storage(str(tmp_path))
    auth.create_user(st, "alice", "s3cret!")
    assert auth.verify_user(st, "alice", "s3cret!") is not None
    assert auth.verify_user(st, "alice", "wrong") is None
    assert auth.verify_user(st, "bob", "s3cret!") is None
    with pytest.raises(ValueError):
        auth.create_user(st, "alice", "again")      # 用户名唯一
    uid = auth.verify_user(st, "alice", "s3cret!")
    sid = auth.create_session(st, uid)
    assert auth.get_session_user(st, sid) == "alice"
    auth.revoke_session(st, sid)
    assert auth.get_session_user(st, sid) is None


def test_session_expiry(tmp_path):
    st = Storage(str(tmp_path))
    auth.create_user(st, "bob", "pw")
    sid = auth.create_session(st, auth.verify_user(st, "bob", "pw"), hours=-1)  # 已过期
    assert auth.get_session_user(st, sid) is None


def test_scrypt_fallback():
    """无 argon2 时退化 scrypt（降级矩阵），前缀分发验证。"""
    stored = auth._scrypt_hash("pw")
    assert stored.startswith("scrypt$")
    assert auth.verify_password("pw", stored) is True
    assert auth.verify_password("bad", stored) is False
    assert auth.verify_password("pw", "") is False
    assert auth.verify_password("pw", "garbage") is False


# ── Web 收件箱 API ───────────────────────────────────────────


@pytest.fixture()
def web(tmp_path, monkeypatch):
    from moss.web import server
    eng = make_engine(tmp_path)
    monkeypatch.setattr(server, "get_engine", lambda: eng)
    from fastapi.testclient import TestClient
    return TestClient(server.app), eng


def test_review_api_requires_login(web):
    """采纳 / 驳回 / 批量须登录（确认人 = 认证主体）；列表与详情在 dev 模式可读
    （设令牌后由中间件要求主体，M3 #29）。"""
    client, _ = web
    assert client.get("/api/review").status_code == 200          # dev 主体
    assert client.post("/api/review/pe-000001/approve", json={"overrides": {}}).status_code == 401
    assert client.post("/api/review/pe-000001/reject", json={"reason": "x"}).status_code == 401
    assert client.post("/api/review/batch", json={}).status_code == 401


def test_review_api_login_and_approve(web, tmp_path):
    client, eng = web
    auth.create_user(eng.storage, "auditor", "pw123")
    r = client.post("/api/login", json={"username": "auditor", "password": "bad"})
    assert r.status_code == 401
    r = client.post("/api/login", json={"username": "auditor", "password": "pw123"})
    assert r.status_code == 200
    assert "moss_session" in r.cookies

    pe_id, _ = rv.submit_pending(eng.storage, "审计通知", sample_parsed(), source="web")
    items = client.get("/api/review").json()["items"]
    assert items[0]["id"] == pe_id

    # decided_by 只取自会话：请求体塞 decided_by 也无效
    r = client.post(f"/api/review/{pe_id}/approve",
                    json={"overrides": {"deadline": "2026-12-04"}, "decided_by": "伪造者"})
    assert r.status_code == 200
    assert r.json()["actor"] == "auditor"
    row = rv.get_pending(eng.storage, pe_id)
    assert row["decided_by"] == "auditor"          # 会话主体，非请求体
    d = [d for d in eng.graph.decisions.values() if d.deadline][-1]
    assert d.field_sources["deadline"]["by"] == "human"

    # 重复采纳 → 409
    assert client.post(f"/api/review/{pe_id}/approve", json={"overrides": {}}).status_code == 409


def test_review_api_reject_and_me(web):
    client, eng = web
    auth.create_user(eng.storage, "auditor", "pw123")
    client.post("/api/login", json={"username": "auditor", "password": "pw123"})
    pe_id, _ = rv.submit_pending(eng.storage, "某文档", sample_parsed(), source="web")
    r = client.post(f"/api/review/{pe_id}/reject", json={"reason": "非决策"})
    assert r.status_code == 200 and r.json()["actor"] == "auditor"
    assert rv.get_pending(eng.storage, pe_id)["status"] == "rejected"
    assert client.get("/api/me").json()["username"] == "auditor"
    client.post("/api/logout")
    me = client.get("/api/me").json()
    assert me["username"] is None and me["kind"] == "dev"          # 退到 dev 主体
    assert client.post("/api/review/pe-000001/reject", json={"reason": "x"}).status_code == 401


# ── #24 度量对齐逻辑 ─────────────────────────────────────────


def test_evaluate_document_alignment():
    gold = {
        "decisions": [{"title": "推进供应商年度审计", "raw_statement": "x"}],
        "assignments": [{"decision_title": "推进供应商年度审计", "owner": "张总监",
                         "owner_role": "质量负责人", "domain": "质量", "deadline": "2026-12-04"}],
        "issues": [{"title": "审计资源不足"}],
        "updates": [],
    }
    pred = {
        # 标题近似（≥0.7 对齐）；owner 漏抽 → FN+FP；deadline 对
        "decisions": [{"title": "推进供应商年度审计工作", "raw_statement": "x"}],
        "assignments": [{"decision_title": "推进供应商年度审计工作",
                         "deadline": "2026-12-04", "owner": None, "owner_role": None, "domain": None}],
        "issues": [{"title": "审计资源不足（人手）"}],  # 标题近似 → 配对
        "updates": [],
    }
    m = evaluate_document(gold, pred)
    c = m["decisions"]["_counts"]
    assert c == {"expected": 1, "predicted": 1, "matched": 1}
    assert m["decisions"]["deadline"]["f1"] == 1.0
    owner = m["decisions"]["owner"]
    assert owner["fn"] == 1 and owner["fp"] == 1  # 漏抽计入两端
    title = m["decisions"]["title"]
    assert title["tp"] == 1
    assert m["issues"]["_counts"]["matched"] == 1
    # 漏抽错误样本列出（归因用）
    assert m["_errors"]["missed_decisions"] == []


def test_evaluate_document_counts_missed_and_extra():
    gold = {"decisions": [{"title": "决策一"}, {"title": "完全不同的决策二"}],
            "assignments": [], "issues": [], "updates": []}
    pred = {"decisions": [{"title": "决策一"}, {"title": "多抽的决策三"}],
            "assignments": [], "issues": [], "updates": []}
    m = evaluate_document(gold, pred)
    c = m["decisions"]["_counts"]
    assert c["matched"] == 1
    assert m["_errors"]["missed_decisions"] == ["完全不同的决策二"]
    assert m["_errors"]["extra_decisions"] == ["多抽的决策三"]
    for field in ("title", "owner", "deadline", "owner_role", "domain"):
        assert m["decisions"][field]["fn"] >= 1 and m["decisions"][field]["fp"] >= 1


# ── 语料集完整性（#24 的度量前提）────────────────────────────


def test_corpus_is_valid_parsed_results():
    """30 份语料的期望文件都是合法 ParsedResult（moss eval 的前置条件）。"""
    from moss.eval import discover
    root = Path(__file__).parent / "corpus"
    docs = discover(root)
    assert len(docs) >= 30
    import json
    for doc in docs:
        gold = json.loads(doc["expected"].read_text(encoding="utf-8"))
        ParsedResult.model_validate(gold)          # 不抛即合法
        assert doc["scene"] in {"meeting", "weekly", "email", "project"}
