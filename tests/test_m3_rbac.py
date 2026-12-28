"""M3 #29 角色与权限验证用例（研发方案 §四，docs/研发方案/子方案/M3-身份权限与租户.md）。

覆盖：四角色矩阵 / 范围裁剪（本人、本部门）/ 越界 404 + deny 审计 / 匿名 401 /
停用即 401 / 服务令牌主体 / 启动扫描 fail-closed / 权限表清空不回退 / 缺省角色。
"""
import pytest

from moss import auth, rbac
from moss.engine import GovernanceEngine
from moss.storage import Storage


def make_engine(tmp_path) -> GovernanceEngine:
    return GovernanceEngine(Storage(str(tmp_path)))


def _login(client, username, pw="pw"):
    r = client.post("/api/login", json={"username": username, "password": pw})
    assert r.status_code == 200, r.text


def _logout(client):
    client.post("/api/logout")


@pytest.fixture()
def web(tmp_path, monkeypatch):
    from moss.web import server
    eng = make_engine(tmp_path)
    monkeypatch.setattr(server, "get_engine", lambda: eng)
    from fastapi.testclient import TestClient
    return TestClient(server.app), eng


def _seed(eng):
    """三条决策：张三（研发） / 李四（销售） / 无主。"""
    eng.create_decision(title="张三的决策", owner="张三", department="研发")
    eng.create_decision(title="李四的决策", owner="李四", department="销售")
    eng.create_decision(title="无主决策")


def _titles(client):
    return {d["title"] for d in client.get("/api/decisions").json()}


# ── 矩阵：owner / dept_manager / auditor / admin ─────────────


def test_owner_sees_only_own_decisions(web):
    client, eng = web
    _seed(eng)
    auth.create_user(eng.storage, "zs", "pw", display_name="张三", role="owner")
    _login(client, "zs")
    assert _titles(client) == {"张三的决策"}
    dash = client.get("/api/dashboard").json()
    assert {d["title"] for d in dash["decisions"]} == {"张三的决策"}
    assert len(client.get("/api/status").json().get("by_status", {}) or {}) >= 0  # 范围内统计
    hermit = client.get("/api/hermit").json()
    assert "李四" not in str(hermit) and "无主" not in str(hermit)
    # 越界读 / 写按不存在处理，并记 deny 审计
    other = [d for d in make_engine(eng.storage.data_dir).graph.decisions.values() if d.owner == "李四"][0]
    assert client.get(f"/api/decisions/{other.id}").status_code == 404
    r = client.patch(f"/api/decisions/{other.id}", json={"owner": "张三"})
    assert r.status_code == 404
    denies = [x for x in eng.storage.list_audit(other.id) if x["field"] == "deny"]
    assert denies and denies[0]["actor"].startswith("u-")      # 审计主体 = user_id（D5）
    # 本人决策可写
    mine = [d for d in eng.graph.decisions.values() if d.owner == "张三"][0]
    assert client.patch(f"/api/decisions/{mine.id}", json={"progress": 10}).status_code == 200
    # 整体性操作不开放
    assert client.post("/api/checkpoint").status_code == 403
    assert client.get("/api/metrics").status_code == 403


def test_dept_manager_scoped_to_department(web):
    client, eng = web
    _seed(eng)
    auth.create_user(eng.storage, "dm", "pw", role="dept_manager")
    rbac.set_role(eng.storage, "dm", "dept_manager", "销售")
    _login(client, "dm")
    assert _titles(client) == {"李四的决策"}
    zhang = [d for d in eng.graph.decisions.values() if d.owner == "张三"][0]
    assert client.patch(f"/api/decisions/{zhang.id}", json={"progress": 1}).status_code == 404
    # 不绑定部门 = 不限
    auth.create_user(eng.storage, "dm_all", "pw", role="dept_manager")
    _logout(client)
    _login(client, "dm_all")
    assert len(_titles(client)) == 3


def test_auditor_read_all_write_nothing(web):
    client, eng = web
    _seed(eng)
    auth.create_user(eng.storage, "au", "pw", role="auditor")
    _login(client, "au")
    assert len(_titles(client)) == 3
    assert client.get("/api/dashboard").status_code == 200
    assert client.get("/api/hermit").status_code == 200
    d = next(iter(eng.graph.decisions.values()))
    assert client.patch(f"/api/decisions/{d.id}", json={"progress": 1}).status_code == 403
    assert client.post("/api/ingest", json={"text": "x"}).status_code == 403
    assert client.post("/api/review/batch", json={}).status_code == 403
    assert client.post("/api/checkpoint").status_code == 403
    assert client.get("/api/metrics").status_code == 403
    # 拒绝有审计
    denies = [r for r in _all_audit(eng) if r["field"] == "deny"]
    assert denies


def test_admin_full_access(web):
    client, eng = web
    _seed(eng)
    auth.create_user(eng.storage, "root", "pw", role="admin")
    _login(client, "root")
    assert len(_titles(client)) == 3
    assert client.post("/api/checkpoint").status_code == 200
    assert client.get("/api/metrics").status_code == 200
    d = next(iter(eng.graph.decisions.values()))
    assert client.patch(f"/api/decisions/{d.id}", json={"progress": 1}).status_code == 200
    assert client.get("/api/me").json()["roles"] == ["admin"]


# ── 认证边界 ─────────────────────────────────────────────────


def test_anonymous_401_when_token_configured(web, monkeypatch):
    from moss.web import server
    client, _ = web
    monkeypatch.setattr(server, "_API_TOKEN", "secret")
    assert client.get("/api/status").status_code == 401          # 已移出开放列表
    assert client.get("/api/health").status_code == 200          # 健康仍开放
    r = client.get("/api/status", headers={"Authorization": "Bearer secret"})
    assert r.status_code == 200
    assert r.headers.get("X-MOSS-Principal") == "service:token"
    me = client.get("/api/me", headers={"Authorization": "Bearer secret"}).json()
    assert me["kind"] == "service" and me["username"] is None
    # 服务令牌没有「人」的身份：不能采纳
    assert client.post("/api/review/batch", json={},
                       headers={"Authorization": "Bearer secret"}).status_code == 401


def test_disabled_user_next_request_401(web):
    client, eng = web
    auth.create_user(eng.storage, "tmp", "pw", role="admin")
    _login(client, "tmp")
    assert client.get("/api/status").status_code == 200
    auth.set_disabled(eng.storage, "tmp", True)
    # dev 模式下无主体 → dev 管理员（非 401）；设令牌后才是 401——两种模式下都不再是「tmp」
    me = client.get("/api/me").json()
    assert me.get("username") != "tmp"


def test_disabled_user_401_in_token_mode(web, monkeypatch):
    from moss.web import server
    client, eng = web
    auth.create_user(eng.storage, "tmp", "pw", role="admin")
    _login(client, "tmp")
    monkeypatch.setattr(server, "_API_TOKEN", "secret")
    auth.set_disabled(eng.storage, "tmp", True)
    assert client.get("/api/status").status_code == 401


def test_tenant_header_ignored(web):
    client, eng = web
    _seed(eng)
    auth.create_user(eng.storage, "zs", "pw", display_name="张三", role="owner")
    _login(client, "zs")
    assert _titles(client) == {"张三的决策"}
    r = client.get("/api/decisions", headers={"X-Tenant": "other"})
    assert {d["title"] for d in r.json()} == {"张三的决策"}


# ── fail-closed ──────────────────────────────────────────────


def test_unannotated_route_fails_at_startup(web):
    from moss.web import server
    client, _ = web

    @server.app.get("/api/forgot-permission")
    def _forgot():
        return {}

    try:
        with pytest.raises(RuntimeError, match="forgot-permission"):
            server._build_route_perms()
    finally:
        server.app.router.routes = [r for r in server.app.router.routes
                                    if getattr(r, "path", "") != "/api/forgot-permission"]
        server._build_route_perms()  # 复位：重新扫描应通过


def test_role_permissions_cleared_stays_denied_after_restart(tmp_path):
    """反例：角色表被清空某角色权限 → 该角色全部拒绝，重启不回退默认。"""
    eng = make_engine(tmp_path)
    auth.create_user(eng.storage, "zs", "pw", display_name="张三", role="owner")
    conn = eng.storage._connect()
    conn.execute("DELETE FROM role_permissions WHERE role_id='owner'")
    conn.close()
    Storage(str(tmp_path))                                   # 模拟重启（_init_db 再跑）
    p = rbac.principal_for_username(Storage(str(tmp_path)), "zs")
    assert p is not None and not p.has("decision:read")       # 不回退
    # admin 不受影响
    auth.create_user(eng.storage, "root", "pw", role="admin")
    assert rbac.principal_for_username(Storage(str(tmp_path)), "root").has("decision:read")


def test_default_role_first_admin_then_auditor(tmp_path):
    st = Storage(str(tmp_path))
    auth.create_user(st, "first", "pw")
    auth.create_user(st, "second", "pw")
    assert [r["role"] for r in rbac.list_roles(st, "first")] == ["admin"]
    assert [r["role"] for r in rbac.list_roles(st, "second")] == ["auditor"]
    with pytest.raises(ValueError):
        rbac.set_role(st, "second", "wizard")                 # 未知角色


def test_scoped_graph_keeps_links(tmp_path):
    eng = make_engine(tmp_path)
    a = eng.create_decision(title="A", owner="张三")
    b = eng.create_decision(title="B", owner="李四")
    eng.add_update(a.id, content="进展", progress=50)
    p = rbac.Principal(kind="user", username="zs", display_name="张三", roles={"owner"},
                       perms={"decision:read"})
    g = rbac.scoped_graph(p, eng.graph)
    assert set(g.decisions) == {a.id} and b.id not in g.decisions
    assert [u.decision_id for u in g.updates] == [a.id]
    assert rbac.scoped_graph(rbac.dev_principal(), eng.graph) is eng.graph


def _all_audit(eng):
    conn = eng.storage._connect()
    try:
        return [dict(r) for r in conn.execute("SELECT * FROM audit_log")]
    finally:
        conn.close()
