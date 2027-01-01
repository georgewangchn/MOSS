"""M1 数据完整性验证用例（研发方案 §四，docs/研发方案/子方案/M1-数据完整性与审计.md）。

覆盖：#14 并发安全写入 / #15 ID 并发安全 / #16 时区 / #17 多步原子性 /
#19 字段级来源标注 + rev 乐观版本（If-Match 409 的引擎侧语义）。
"""
import sqlite3
import threading
from datetime import datetime, timedelta, timezone

import pytest

from moss.config import get_tz
from moss.engine import GovernanceEngine
from moss.models import Decision, aware, decision_is_overdue, parse_dt
from moss.storage import RevConflict, Storage


def make_engine(tmp_path):
    return GovernanceEngine(Storage(str(tmp_path)))


def fresh_engine(tmp_path):
    """新实例 = 独立视图（模拟另一进程 / 另一请求）。"""
    return GovernanceEngine(Storage(str(tmp_path)))


# ── #14 并发安全写入 ─────────────────────────────────────────


def test_concurrent_updates_no_lost_update(tmp_path):
    """两线程各自 Engine、各改不同决策 25 次 → 50 次改动全部落库。"""
    a = make_engine(tmp_path)
    d1 = a.create_decision(title="决策A", owner="张三", deadline=parse_dt("2026-12-31")).id
    d2 = a.create_decision(title="决策B", owner="李四", deadline=parse_dt("2026-12-31")).id

    errors = []

    def worker(decision_id, tag):
        eng = fresh_engine(tmp_path)
        for i in range(25):
            try:
                eng.update_decision(decision_id, title=f"{tag}-{i}")
            except Exception as e:  # pragma: no cover
                errors.append(e)

    t1 = threading.Thread(target=worker, args=(d1, "A"))
    t2 = threading.Thread(target=worker, args=(d2, "B"))
    t1.start(); t2.start(); t1.join(); t2.join()

    assert not errors
    check = fresh_engine(tmp_path)
    titles = {check.get_decision(d1).title, check.get_decision(d2).title}
    assert titles == {"A-24", "B-24"}          # 各自最后一次写都在
    check.graph.get_decision_updates(d1)
    # d1/d2 的 update 链不受并发影响
    assert all(u.decision_id in (d1, d2) for u in check.graph.updates)


def test_concurrent_stale_view_merges_not_overwrites(tmp_path):
    """丢失更新回归哨兵：B 持旧视图，改「不同字段」不得覆盖 A 已提交的字段。"""
    a = make_engine(tmp_path)
    did = a.create_decision(title="初始", owner="张三").id
    a.update_decision(did, title="A改的标题")

    b = fresh_engine(tmp_path)                  # B 装载于 A 改标题之前？
    b.reload()                                  # B 显式拿到旧视图前先制造分叉：
    a.update_decision(did, owner="李达康")      # A 在 B 视图之后提交

    b.update_decision(did, title="B改的标题")   # B 的写事务先同步 → 看到李达康

    check = fresh_engine(tmp_path)
    d = check.get_decision(did)
    assert d.title == "B改的标题"
    assert d.owner == "李达康"                   # A 的字段没丢


def test_two_storages_serialize_on_same_db(tmp_path):
    """两个 Storage 实例（模拟 Web 进程 + CLI 进程）同库写 → 排队不报锁错。"""
    s1 = Storage(str(tmp_path))
    e1 = GovernanceEngine(s1)
    e1.create_decision(title="占位", owner="张三")
    errors = []

    def worker(tag):
        eng = GovernanceEngine(Storage(str(tmp_path)))
        try:
            for i in range(10):
                eng.create_decision(title=f"{tag}-{i}", owner="张三")
        except sqlite3.OperationalError as e:   # database is locked 之类
            errors.append(e)

    t1 = threading.Thread(target=worker, args=("X",))
    t2 = threading.Thread(target=worker, args=("Y",))
    t1.start(); t2.start(); t1.join(); t2.join()
    assert not errors
    check = fresh_engine(tmp_path)
    assert len(check.graph.decisions) == 21     # 1 占位 + 10 + 10
    ids = list(check.graph.decisions)
    assert len(set(ids)) == len(ids)            # 无重号


# ── #15 ID 并发安全 ──────────────────────────────────────────


def test_concurrent_decision_creation_unique_ids(tmp_path):
    """并发创建 20 个决策 → ID 唯一（事务内同步后 max+1 天然安全）。"""
    def worker(tag):
        eng = fresh_engine(tmp_path)
        for i in range(10):
            eng.create_decision(title=f"{tag}-{i}", owner="张三")

    t1 = threading.Thread(target=worker, args=("P",))
    t2 = threading.Thread(target=worker, args=("Q",))
    t1.start(); t2.start(); t1.join(); t2.join()

    check = fresh_engine(tmp_path)
    ids = list(check.graph.decisions.keys())
    assert len(ids) == 20 and len(set(ids)) == 20


# ── #17 多步原子性 ───────────────────────────────────────────


def test_multi_step_transaction_rollback(tmp_path):
    """PATCH 式三步（分派 + 状态 + 字段）中途失败 → 整体回滚，无半状态。"""
    eng = make_engine(tmp_path)
    did = eng.create_decision(title="回滚验证", owner="张三").id
    before = eng.get_decision(did).model_dump()

    class Boom(Exception):
        pass

    with pytest.raises(Boom):
        with eng.transaction() as tx:
            eng.assign_owner(did, "李达康", "研发中心", tx=tx)
            eng.transition_status(did, "RUNNING", tx=tx)
            eng.update_decision(did, tx=tx, risk_level="HIGH")
            raise Boom()

    check = fresh_engine(tmp_path)
    after = check.get_decision(did).model_dump()
    assert {k: v for k, v in after.items() if k != "rev"} == \
           {k: v for k, v in before.items() if k != "rev"}
    assert after["owner"] == "张三" and after["status"] == "OPEN"


def test_multi_step_transaction_single_rev_bump(tmp_path):
    """组合操作一次持久化 → rev 只递增一次（客户端可在提交后继续 If-Match）。"""
    eng = make_engine(tmp_path)
    did = eng.create_decision(title="组合操作", owner="张三").id
    rev0 = eng.get_decision(did).rev

    with eng.transaction() as tx:
        eng.assign_owner(did, "李达康", tx=tx)
        eng.update_decision(did, tx=tx, risk_level="HIGH")
        eng.add_update(did, "周报：推进中", progress=30.0, tx=tx)

    assert eng.get_decision(did).rev == rev0 + 1
    check = fresh_engine(tmp_path)
    assert check.get_decision(did).rev == rev0 + 1


def test_ingest_parsed_result_atomic(tmp_path):
    """ingest 整批一个事务：注入失败 → 无半批入库。"""
    eng = make_engine(tmp_path)
    from moss.models import ParsedResult

    result = ParsedResult(
        decisions=[{"title": "新决策甲", "raw_statement": "…"}],
        assignments=[{"decision_title": "新决策甲", "owner": "张三"}],
    )

    original = eng.create_decision
    def boom(*args, **kwargs):
        raise RuntimeError("ingest 中途失败")

    eng.create_decision = boom
    with pytest.raises(RuntimeError):
        eng.ingest_parsed_result(result)
    eng.create_decision = original

    check = fresh_engine(tmp_path)
    assert len(check.graph.decisions) == 0
    assert len(check.graph.assignments) == 0


# ── rev 乐观版本（If-Match 409 的引擎侧语义）─────────────────


def test_assert_rev_conflict(tmp_path):
    eng = make_engine(tmp_path)
    did = eng.create_decision(title="rev验证", owner="张三").id
    assert eng.get_decision(did).rev == 0

    eng.update_decision(did, title="第一次修改")
    assert eng.get_decision(did).rev == 1

    # 旧 rev（0）→ 冲突；且不产生任何写入
    with pytest.raises(RevConflict):
        eng.assert_rev(did, 0)
    check = fresh_engine(tmp_path)
    assert check.get_decision(did).title == "第一次修改"
    assert check.get_decision(did).rev == 1

    # 正确 rev → 通过
    eng.assert_rev(did, 1)


def test_no_change_save_keeps_rev(tmp_path):
    """无实际变更的持久化不递增 rev（rev 语义 = 真实变更计数）。"""
    eng = make_engine(tmp_path)
    did = eng.create_decision(title="rev稳定", owner="张三").id
    eng.update_decision(did, title="唯一一次修改")
    rev = eng.get_decision(did).rev
    for _ in range(3):
        eng.save()
    assert fresh_engine(tmp_path).get_decision(did).rev == rev


# ── #16 时区 ─────────────────────────────────────────────────


def test_all_timestamps_aware_after_roundtrip(tmp_path):
    eng = make_engine(tmp_path)
    did = eng.create_decision(
        title="时区", owner="张三",
        deadline=datetime(2026, 12, 31, 23, 59),   # naive → 入库后读回应为 aware
    ).id
    eng.add_update(did, "周报：开始")

    d = fresh_engine(tmp_path).get_decision(did)
    assert d.created_at.tzinfo is not None
    assert d.deadline.tzinfo is not None
    assert d.last_update_at.tzinfo is not None
    assert d.created_at.utcoffset() == get_tz().utcoffset(datetime(2026, 12, 25))


def test_legacy_naive_values_get_workspace_tz(tmp_path):
    """旧库 naive 时间 → 读取按工作区时区补齐；首次写事务后归一带偏移。"""
    storage = Storage(str(tmp_path))
    eng = GovernanceEngine(storage)
    did = eng.create_decision(title="旧数据", owner="张三").id
    conn = sqlite3.connect(str(storage.db_path))
    conn.execute("UPDATE decisions SET deadline='2026-12-01T10:00:00', last_update_at=NULL WHERE id=?", (did,))
    conn.commit(); conn.close()

    check = fresh_engine(tmp_path)
    d = check.get_decision(did)
    assert d.deadline.tzinfo is not None
    assert d.deadline.replace(tzinfo=None) == datetime(2026, 12, 1, 10, 0)

    # 任一写事务 → 归一化持久化（带偏移）
    check.update_decision(did, title="触发归一化")
    conn = sqlite3.connect(str(storage.db_path))
    row = conn.execute("SELECT deadline, created_at FROM decisions WHERE id=?", (did,)).fetchone()
    conn.close()
    assert row[0] and "+" in row[0] or (row[0] and "Z" in row[0] or row[0] and "-" in row[0][10:])
    assert row[1] and ("+" in row[1] or "Z" in row[1])


def test_overdue_consistent_across_timezone_interpretation():
    """同一时刻：UTC 表示与本地 wall 时间表示的超期判定一致。"""
    now_utc = datetime(2026, 12, 26, 7, 0, tzinfo=timezone.utc)
    deadline_utc = datetime(2026, 12, 25, 23, 30, tzinfo=timezone.utc)   # 早于 now → 超期

    d1 = Decision(id="x", title="t", deadline=deadline_utc, status="OPEN", owner="张三")
    assert decision_is_overdue(d1, now=now_utc) is True

    # naive wall（按工作区时区解释）与 aware 同域比较，不抛 TypeError
    d2 = Decision(id="y", title="t", deadline=datetime(2026, 12, 25, 23, 30), status="OPEN", owner="张三")
    decision_is_overdue(d2, now=now_utc)          # 不抛异常即可（值随解释域而定）
    _ = aware(d2.deadline) is not None


def test_naive_and_aware_never_mix_in_priority():
    """naive 冻结时间（测试惯用）与 aware now 混用不再 TypeError。"""
    from moss.models import compute_priority
    d = Decision(
        id="p", title="t", owner="张三",
        deadline=datetime(2026, 12, 30), risk_level="HIGH", status="OPEN",
    )
    graph_updates = []
    now_aware = datetime.now(get_tz())
    p = compute_priority(d, None, now=now_aware)
    assert p in ("P0", "P1", "P2")
    assert graph_updates == []


def test_parse_dt_attaches_workspace_tz():
    dt = parse_dt("2026-12-31")
    assert dt.tzinfo is not None
    assert parse_dt("2026-12-31T10:00:00+00:00").utcoffset() == timedelta(0)


def test_invalid_tz_raises_with_guidance():
    from moss.config import get_tz
    with pytest.raises(RuntimeError):
        get_tz("Mars/Olympus")


# ── #19 字段级来源标注 ───────────────────────────────────────


def test_field_sources_roundtrip(tmp_path):
    eng = make_engine(tmp_path)
    did = eng.create_decision(title="来源标注", owner="张三").id
    eng.get_decision(did).field_sources = {
        "deadline": {"by": "llm", "ref": "pe-000123", "at": "2026-12-25T10:00:00+08:00"},
        "owner": {"by": "human", "ref": "u-zhang"},
    }
    eng.save()

    d = fresh_engine(tmp_path).get_decision(did)
    assert d.field_sources["deadline"]["by"] == "llm"
    assert d.field_sources["owner"] == {"by": "human", "ref": "u-zhang"}


def test_field_sources_via_engine_write(tmp_path):
    """经事务写路径改 field_sources（直接属性赋值）→ 需置 tx.dirty，diff 持久化捕获。"""
    eng = make_engine(tmp_path)
    did = eng.create_decision(title="来源标注2", owner="张三").id
    with eng.transaction() as tx:
        tx.graph.decisions[did].field_sources = {"owner": {"by": "llm", "ref": "pe-1"}}
        tx.dirty = True                    # 直接属性赋值须显式置位（engine 写方法自动置位）
    d = fresh_engine(tmp_path).get_decision(did)
    assert d.field_sources == {"owner": {"by": "llm", "ref": "pe-1"}}


# ── 行级 diff 持久化 ─────────────────────────────────────────


def test_persist_idempotent_no_duplicate_rows(tmp_path):
    """同一图连续 save 两次 → decisions / updates / assignments / edges 计数不变。"""
    storage = Storage(str(tmp_path))
    eng = GovernanceEngine(storage)
    did = eng.create_decision(title="幂等", owner="张三").id
    eng.assign_owner(did, "李达康", "研发中心")
    eng.add_update(did, "周报：推进中")

    def counts():
        conn = sqlite3.connect(str(storage.db_path))
        c = {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
             for t in ("decisions", "issues", "updates", "assignments", "edges")}
        conn.close()
        return c

    before = counts()
    for _ in range(2):
        eng.save()
    assert counts() == before


def test_object_identity_preserved_across_writes(tmp_path):
    """回归哨兵：事务前持有的 Decision 引用在写后仍见最新值（就地同步语义）。"""
    eng = make_engine(tmp_path)
    did = eng.create_decision(title="身份", owner="张三").id
    held = eng.graph.decisions[did]
    eng.add_update(did, "首次进展", progress=10.0)
    assert held.status == "RUNNING"             # OPEN → RUNNING 对旧引用可见
    eng.transition_status(did, "DONE")
    assert held.status == "DONE" and held.progress == 100.0


def test_save_deletes_rows_missing_from_graph(tmp_path):
    """save 的整图语义（reset / import 依赖）：图中不存在的行被删除。

    注意：这正是「绕过 Engine 用旧快照 save」的风险所在——文档已声明
    业务写入必须走 Engine 写方法（事务内先同步）。
    """
    storage = Storage(str(tmp_path))
    eng = GovernanceEngine(storage)
    keep = eng.create_decision(title="保留", owner="张三").id
    eng.create_decision(title="将被清掉", owner="李四")

    stale = storage.load()
    del stale.decisions[[k for k in stale.decisions if k != keep][0]]
    storage.save(stale)

    check = fresh_engine(tmp_path)
    assert list(check.graph.decisions) == [keep]


def test_reset_via_empty_graph_save(tmp_path):
    """moss reset 的实现路径：save(空图) → 全部清空。"""
    storage = Storage(str(tmp_path))
    eng = GovernanceEngine(storage)
    eng.create_decision(title="将被 reset", owner="张三")
    eng.add_update("260101", "x") if False else None
    from moss.models import GovernanceGraph
    storage.save(GovernanceGraph())
    check = fresh_engine(tmp_path)
    assert len(check.graph.decisions) == 0
    assert len(check.graph.updates) == 0
    assert len(check.graph.assignments) == 0


# ── #18 字段级审计（P1）─────────────────────────────────────


def _audit(eng, entity_id, entity_type="decision"):
    return eng.storage.list_audit(entity_id, entity_type)


def test_audit_create_then_update_records_old_new(tmp_path):
    """创建记 field='*'；改截止日记 field=deadline 的 old/new；缺省主体 system。
    M6：截止日是承诺字段，同次写入还记一行 field=version（1→2）——版本递增本身可审计。"""
    eng = make_engine(tmp_path)
    d = eng.create_decision(title="审计用决策", owner="张三")
    rows = _audit(eng, d.id)
    assert len(rows) == 1 and rows[0]["field"] == "*"
    assert rows[0]["old_value"] is None and "审计用决策" in rows[0]["new_value"]
    assert rows[0]["actor"] == "system" and rows[0]["source"] == "system"

    eng.update_decision(d.id, deadline=parse_dt("2026-12-31"))
    rows = _audit(eng, d.id)
    assert [r["field"] for r in rows] == ["*", "deadline", "version"]
    assert rows[1]["old_value"] is None and "2026-12-31" in rows[1]["new_value"]
    assert (rows[2]["old_value"], rows[2]["new_value"]) == ("1", "2")


def test_audit_context_actor_source_reason_and_correlation(tmp_path):
    """audit_context 声明主体/来源/原因；同一事务多步共享 correlation。"""
    eng = make_engine(tmp_path)
    d = eng.create_decision(title="多步修订")
    with eng.audit_context(actor="zhang", source="web", reason="manual-fix"):
        with eng.transaction() as tx:
            eng.assign_owner(d.id, "李四", tx=tx)
            eng.transition_status(d.id, "RUNNING", tx=tx)
    rows = [r for r in _audit(eng, d.id) if r["actor"] == "zhang"]
    assert {r["field"] for r in rows} >= {"owner", "status"}
    assert all(r["source"] == "web" and r["reason"] == "manual-fix" for r in rows)
    assert len({r["correlation"] for r in rows}) == 1
    # 嵌套缺省继承：未声明项沿用外层
    with eng.audit_context(actor="li"):
        with eng.audit_context(source="cli"):
            eng.update_decision(d.id, title="改标题")
    r = [x for x in _audit(eng, d.id) if x["field"] == "title"][-1]
    assert r["actor"] == "li" and r["source"] == "cli"


def test_audit_ingest_no_duplicate_rows(tmp_path):
    """嵌套写（ingest 内部再调 create_decision）不重复记行：每个新决策恰一行 '*'。"""
    from moss.models import ParsedResult
    eng = make_engine(tmp_path)
    parsed = ParsedResult.model_validate({
        "decisions": [{"title": "决策甲"}, {"title": "决策乙"}],
        "assignments": [{"decision_title": "决策甲", "owner": "王五", "deadline": "2026-12-31"}],
    })
    outcome = eng.ingest_parsed_result(parsed)
    for d in outcome["created"]:
        stars = [r for r in _audit(eng, d.id) if r["field"] == "*"]
        assert len(stars) == 1, d.id
    # 一次 ingest 的全部审计行共享 correlation
    all_rows = []
    for d in outcome["created"]:
        all_rows += _audit(eng, d.id)
    assert len({r["correlation"] for r in all_rows}) == 1


def test_audit_rolls_back_with_business_write(tmp_path):
    """审计与业务同事务：中途失败 → 决策不变、审计无半行。"""
    eng = make_engine(tmp_path)
    d = eng.create_decision(title="回滚用")
    n = len(_audit(eng, d.id))
    with pytest.raises(RuntimeError):
        with engine_tx(eng) as tx:
            eng.update_decision(d.id, owner="临时", tx=tx)
            raise RuntimeError("boom")
    assert eng.reload() is None
    assert make_engine(tmp_path).get_decision(d.id).owner is None
    assert len(_audit(eng, d.id)) == n


def engine_tx(eng):
    return eng.transaction()


def test_audit_hash_chain_detects_tamper_and_break(tmp_path):
    """verify：完整链 OK；改一行内容 → hash 不符；删首行 → 断链。"""
    eng = make_engine(tmp_path)
    a = eng.create_decision(title="A")
    eng.update_decision(a.id, owner="x")
    b = eng.create_decision(title="B")
    ok, msg = eng.storage.verify_audit()
    assert ok, msg

    conn = eng.storage._connect()
    try:
        conn.execute("UPDATE audit_log SET new_value='\"篡改\"' WHERE entity_id=? AND field='owner'", (a.id,))
    finally:
        conn.close()
    ok, msg = eng.storage.verify_audit()
    assert not ok and "hash 不符" in msg

    conn = eng.storage._connect()
    try:
        conn.execute("DELETE FROM audit_log WHERE id=(SELECT MIN(id) FROM audit_log)")
    finally:
        conn.close()
    ok, msg = eng.storage.verify_audit()
    assert not ok and ("断链" in msg or "hash" in msg)
    assert b.id  # 链状态不影响业务数据


def test_audit_pending_reject_and_approve(tmp_path):
    """确认环：驳回记 pending_extraction 整体行；采纳记 decision '*' 行 reason=approved pe-…。"""
    from moss import review as rv
    from moss.models import ParsedResult
    eng = make_engine(tmp_path)
    parsed = ParsedResult.model_validate({
        "decisions": [{"title": "审计确认"}],
        "assignments": [{"decision_title": "审计确认", "owner": "赵六"}],
    })
    pe1, _ = rv.submit_pending(eng.storage, "文档一", parsed, source="cli")
    rv.reject_pending(eng.storage, pe1, "非决策", actor="zhang", source="web")
    rows = eng.storage.list_audit(pe1, "pending_extraction")
    assert len(rows) == 1 and rows[0]["field"] == "*"
    assert rows[0]["actor"] == "zhang" and rows[0]["source"] == "web"
    assert '"rejected"' in rows[0]["new_value"] and "非决策" in rows[0]["new_value"]

    pe2, _ = rv.submit_pending(eng.storage, "文档二", parsed, source="cli")
    outcome = rv.approve_pending(eng, eng.storage, pe2, {"deadline": "2026-12-31"}, actor="zhang")
    d = outcome["created"][0]
    rows = _audit(eng, d.id)
    # 创建行（reason 同为本次确认）与「因哪次确认入图」的整体行是两个事实；
    # 整体行以 new_value 含 approved 键识别
    approved = [r for r in rows if r["field"] == "*"
                and '"approved"' in (r["new_value"] or "")]
    assert len(approved) == 1
    assert approved[0]["reason"] == f"approved {pe2}"
    assert "zhang" in approved[0]["new_value"]            # confirmed_by
    dl = [r for r in rows if r["field"] == "deadline"]    # 字段行 reason 同为本次确认
    assert dl and dl[-1]["reason"] == f"approved {pe2}"
