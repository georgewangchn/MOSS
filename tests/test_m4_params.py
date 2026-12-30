"""M4 #8 治理参数外置（研发方案 docs/研发方案/子方案/M4-治理内核演进.md D1）。

覆盖：DSL 缺省 / 环境覆盖仅 DEBUG 生效 / 两套推理路径读同一份阈值（compute_priority 与
owl_compiler STALE）/ 非法值报错 / 未知键忽略 / onto diff 把参数改动判 non-breaking。
"""
from datetime import datetime, timedelta

import pytest

from moss.models import Decision, GovernanceGraph, Update, aware, compute_priority, decision_is_stale
from moss.ontorepo import params as P

NOW = aware(datetime(2026, 12, 27, 9, 0, 0))


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for k in ("DEBUG", "MOSS_PARAM_P0_WINDOW_DAYS", "MOSS_PARAM_STALE_DAYS", "MOSS_PARAM_POLL_INTERVAL_S"):
        monkeypatch.delenv(k, raising=False)
    P.reset_cache()
    yield
    P.reset_cache()


def _governed(decision: Decision) -> GovernanceGraph:
    g = GovernanceGraph(decisions={decision.id: decision})
    g.updates.append(Update(id=f"u-{decision.id}", decision_id=decision.id, content="进展",
                            created_at=NOW - timedelta(days=1)))
    return g


def test_defaults_come_from_dsl():
    p = P.get_params()
    assert p == {"p0_window_days": 7, "stale_days": 7, "poll_interval_s": 5}
    from moss.ontorepo.loader import load_model
    assert load_model().params == p        # DSL 段是唯一事实源


def test_env_override_only_in_debug_mode(monkeypatch):
    monkeypatch.setenv("MOSS_PARAM_P0_WINDOW_DAYS", "14")
    assert P.get_params()["p0_window_days"] == 7            # 非 DEBUG：环境变量无效
    monkeypatch.setenv("DEBUG", "true")
    assert P.get_params()["p0_window_days"] == 14           # DEBUG：可临时覆盖


def test_p0_window_boundary_follows_param(monkeypatch):
    d = Decision(id="d1", title="t", owner="张三", deadline=NOW + timedelta(days=10), risk_level="HIGH")
    g = _governed(d)
    assert compute_priority(d, g, now=NOW) == "P1"          # 缺省 7 天：10 天不在窗口
    monkeypatch.setenv("DEBUG", "true")
    monkeypatch.setenv("MOSS_PARAM_P0_WINDOW_DAYS", "14")
    assert compute_priority(d, g, now=NOW) == "P0"          # 客户制度 14 天：进窗口
    assert compute_priority(d, g, now=NOW - timedelta(days=1)) == "P0"   # 跨天不漂


def test_stale_threshold_shared_by_models_and_compiler(monkeypatch):
    from moss.compiler import OwlCompiler
    # OwlCompiler.compile 用实钟判停滞（无 now 入参），测试数据须锚定真实 now，不能用固定 NOW
    real_now = datetime.now().astimezone()
    d = Decision(id="d2", title="t", owner="张三", last_update_at=real_now - timedelta(days=4))
    g = GovernanceGraph(decisions={d.id: d})
    g.updates.append(Update(id="u2", decision_id=d.id, content="进展", created_at=real_now - timedelta(days=4)))
    assert decision_is_stale(d, now=real_now) is False     # 缺省 7 天
    assert [i for i in OwlCompiler().compile(g) if i.issue_type == "STALE"] == []
    monkeypatch.setenv("DEBUG", "true")
    monkeypatch.setenv("MOSS_PARAM_STALE_DAYS", "3")
    assert decision_is_stale(d, now=real_now) is True      # 3 天制度
    issues = [i for i in OwlCompiler().compile(g) if i.issue_type == "STALE"]
    # compiler 与 models 同源（阈值同读 params）；消息里的天数按编译时刻实钟计算
    import re as _re
    assert issues and _re.fullmatch(r"已停滞 \d+ 天", issues[0].message)


def test_invalid_param_raises_clearly(tmp_path):
    from moss.ontorepo.loader import default_dsl_path
    text = default_dsl_path().read_text(encoding="utf-8")
    bad = tmp_path / "bad.onto.yaml"
    bad.write_text(text.replace("stale_days: 7", "stale_days: 0"), encoding="utf-8")
    with pytest.raises(ValueError, match="stale_days"):
        P.get_params(bad)
    bad.write_text(text.replace("stale_days: 7", 'stale_days: "soon"'), encoding="utf-8")
    with pytest.raises(ValueError, match="不是整数"):
        P.get_params(bad, refresh=True)


def test_unknown_param_key_ignored_with_warning(tmp_path, caplog):
    from moss.ontorepo.loader import default_dsl_path
    text = default_dsl_path().read_text(encoding="utf-8")
    p = tmp_path / "x.onto.yaml"
    p.write_text(text.replace("poll_interval_s: 5", "poll_interval_s: 5\n  mystery_knob: 3"), encoding="utf-8")
    import logging
    with caplog.at_level(logging.WARNING, logger="moss.params"):
        out = P.get_params(p)
    assert "mystery_knob" not in out and out["poll_interval_s"] == 5
    assert any("mystery_knob" in r.getMessage() for r in caplog.records)


def test_onto_diff_marks_param_change_non_breaking():
    from moss.ontorepo.diff import diff_models
    from moss.ontorepo.loader import load_model
    from moss.ontorepo.model import OntologyModel
    a = load_model()
    data = a.model_dump(by_alias=True, exclude_none=True)
    data["params"]["stale_days"] = 14
    b = OntologyModel.model_validate(data)
    d = diff_models(a, b, "a", "b")
    param_changes = [c for c in d.changes if c.kind == "param"]
    assert len(param_changes) == 1
    assert param_changes[0].name == "stale_days" and param_changes[0].change == "modified"
    assert param_changes[0].detail == {"from": 7, "to": 14}
    assert d.breaking is False                            # 只改阈值，不改分类结构


# ── #10 推理缓存（D3）────────────────────────────────────────


def test_reason_cache_hit_miss_force_and_isolation(monkeypatch):
    from moss import reason_cache as rc
    from moss.models import GovernanceGraph
    from moss.web import server
    rc.clear()
    calls = {"n": 0}

    def fake(graph):
        calls["n"] += 1
        return {"has_owner": [d for d in graph.decisions if graph.decisions[d].owner]}

    monkeypatch.setattr(server, "_reason_graph_impl", fake)
    g = GovernanceGraph()
    a = server.reason_graph(g)
    assert calls["n"] == 1
    b = server.reason_graph(g)
    assert calls["n"] == 1 and a == b            # 命中：不重算
    b["has_owner"].append("polluted")
    assert server.reason_graph(g) == {"has_owner": []}   # 深拷贝隔离：调用方污染不进缓存
    server.reason_graph(g, force=True)
    assert calls["n"] == 2                       # force 绕过
    # 图变化 → 指纹变化 → 重算
    import tempfile

    from moss.engine import GovernanceEngine
    from moss.storage import Storage
    tmp = tempfile.mkdtemp()
    eng = GovernanceEngine(Storage(tmp))
    eng.create_decision(title="x", owner="张三")
    n = calls["n"]
    server.reason_graph(eng.graph)
    assert calls["n"] == n + 1
    server.reason_graph(eng.graph)
    assert calls["n"] == n + 1                   # 同图再命中
    eng.update_decision("265101" if "265101" in eng.graph.decisions else next(iter(eng.graph.decisions)), owner="李四")
    server.reason_graph(eng.graph)
    assert calls["n"] == n + 2                   # 字段变化即失效
    # /api/hermit?force=1 走强制路径（不抛、200）
    from fastapi.testclient import TestClient
    monkeypatch.setattr(server, "get_engine", lambda: eng)
    assert TestClient(server.app).get("/api/hermit?force=1").status_code == 200
    rc.clear()


def test_reason_cache_minute_bucket_and_scoping():
    from datetime import datetime, timedelta

    from moss import reason_cache as rc
    from moss.models import Decision, GovernanceGraph
    rc.clear()
    g = GovernanceGraph(decisions={"d": Decision(id="d", title="t", owner="a")})
    t0 = datetime(2026, 12, 27, 9, 0, 30)
    rc.put(g, {"ok": 1}, now=t0)
    assert rc.get(g, now=t0 + timedelta(seconds=20)) == {"ok": 1}       # 同分钟
    assert rc.get(g, now=t0 + timedelta(minutes=1)) is None             # 分钟桶翻 → 失效
    # 不同范围（决策集合不同）互不串
    g2 = GovernanceGraph(decisions={"e": Decision(id="e", title="t", owner="b")})
    rc.put(g2, {"ok": 2}, now=t0)
    assert rc.get(g, now=t0) == {"ok": 1} and rc.get(g2, now=t0) == {"ok": 2}
    rc.clear()
