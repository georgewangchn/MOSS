"""角色与权限（研发方案 M3 #29，P1；tenant-agnostic——租户列由 #30 追加）。

主体解析顺序（fail-closed）：
  1. 会话 Cookie（moss_session）→ 用户主体：角色来自 user_roles，范围按角色
  2. Bearer 服务令牌（MOSS_API_TOKEN）→ service 主体（治理管理员权限）
  3. 未配置服务令牌（dev 模式）→ dev 主体（治理管理员权限）——开发 / 单机试用不设令牌
  4. 其它 → None → 401

四个内建角色与权限（D3 矩阵）：
  admin         治理管理员   全部
  owner         决策负责人   读 / 写 / 确认——限「本人负责」的决策
  dept_manager  部门管理者   读 / 写 / 确认——限 user_roles.department 指定的部门（空 = 不限）
  auditor       只读审计     读全部 + audit:read；不能写

权限表为空的角色一律拒绝（不回退默认）。范围外的对象按「不存在」处理（404，不泄露存在性），
并记一行审计 deny。
"""

import contextvars
import json
from dataclasses import dataclass, field
from typing import Iterable, Optional

PERMISSIONS = (
    "decision:read", "decision:write", "decision:review", "decision:ingest_direct",
    "ontology:build", "ontology:rollback", "audit:read", "metrics:read", "admin:*",
)

BUILTIN_ROLES = {
    "admin": {"label": "治理管理员", "perms": set(PERMISSIONS)},
    "owner": {"label": "决策负责人",
              "perms": {"decision:read", "decision:write", "decision:review"}},
    "dept_manager": {"label": "部门管理者",
                     "perms": {"decision:read", "decision:write", "decision:review"}},
    "auditor": {"label": "只读审计", "perms": {"decision:read", "audit:read"}},
}

_current: contextvars.ContextVar = contextvars.ContextVar("moss_principal", default=None)


def current_principal() -> Optional["Principal"]:
    return _current.get()


@dataclass
class Principal:
    kind: str                       # user | service | dev
    user_id: Optional[str] = None
    username: Optional[str] = None
    display_name: Optional[str] = None
    roles: set = field(default_factory=set)
    departments: set = field(default_factory=set)   # dept_manager 的范围；空 = 不限
    perms: set = field(default_factory=set)

    @property
    def actor(self) -> str:
        """审计主体（M3 D5）：用户 → user_id；服务令牌 → service:token；dev → system。"""
        if self.kind == "user":
            return self.user_id or self.username or "user"
        if self.kind == "service":
            return "service:token"
        return "system"

    @property
    def label(self) -> str:
        if self.kind == "user":
            return self.username or self.user_id or "user"
        return "service:token" if self.kind == "service" else "dev"

    def has(self, perm: str) -> bool:
        if "admin:*" in self.perms:
            return True
        if perm.startswith("admin:"):
            return "admin:*" in self.perms
        return perm in self.perms

    # ── 范围 ──
    def _unlimited(self) -> bool:
        return self.kind != "user" or "admin" in self.roles or "auditor" in self.roles

    def can_read(self, decision) -> bool:
        if self._unlimited():
            return True
        return self._in_scope(decision)

    def can_write(self, decision) -> bool:
        if not self.has("decision:write"):
            return False
        if self._unlimited():
            return True
        return self._in_scope(decision)

    def _in_scope(self, decision) -> bool:
        names = {n for n in (self.username, self.display_name) if n}
        if decision.owner and decision.owner in names:
            return True
        if "dept_manager" in self.roles:
            if not self.departments:            # 绑定未指定部门 = 不限部门
                return True
            return (decision.department or "") in self.departments
        return False

    def describe(self) -> dict:
        return {"kind": self.kind, "username": self.username, "user_id": self.user_id,
                "roles": sorted(self.roles), "departments": sorted(self.departments)}


# ── 加载 ─────────────────────────────────────────────────────


def principal_for_user(storage, user_id: str) -> Optional[Principal]:
    """按用户 id 装主体：角色 / 部门范围 / 权限（权限表为空 → 拒绝）。"""
    conn = storage._connect()
    try:
        u = conn.execute("SELECT id, username, display_name, disabled FROM users WHERE id=?",
                         (user_id,)).fetchone()
        if u is None or int(u["disabled"] or 0):
            return None
        roles, depts = set(), set()
        for r in conn.execute(
                "SELECT role_id, department FROM user_roles WHERE user_id=?", (user_id,)):
            roles.add(r["role_id"])
            if r["department"]:
                depts.add(r["department"])
        perms: set = set()
        for role in roles:
            for p in conn.execute("SELECT permission_id FROM role_permissions WHERE role_id=?", (role,)):
                perms.add(p["permission_id"])
        return Principal(kind="user", user_id=user_id, username=u["username"],
                         display_name=u["display_name"], roles=roles,
                         departments=depts, perms=perms)
    finally:
        conn.close()


def principal_for_username(storage, username: str) -> Optional[Principal]:
    conn = storage._connect()
    try:
        row = conn.execute("SELECT id FROM users WHERE username=?", (username,)).fetchone()
    finally:
        conn.close()
    return principal_for_user(storage, row["id"]) if row else None


def service_principal() -> Principal:
    return Principal(kind="service", perms=set(PERMISSIONS), roles={"admin"})


def dev_principal() -> Principal:
    return Principal(kind="dev", perms=set(PERMISSIONS), roles={"admin"})


# ── 角色管理 ─────────────────────────────────────────────────


def set_role(storage, username: str, role: str, department: str | None = None) -> None:
    if role not in BUILTIN_ROLES:
        raise ValueError(f"未知角色 {role}；可选：{sorted(BUILTIN_ROLES)}")
    conn = storage._connect()
    try:
        u = conn.execute("SELECT id FROM users WHERE username=?", (username,)).fetchone()
        if u is None:
            raise ValueError(f"用户不存在：{username}")
        conn.execute("INSERT OR IGNORE INTO user_roles (user_id, role_id, department) VALUES (?,?,?)",
                     (u["id"], role, department or None))
    finally:
        conn.close()


def remove_role(storage, username: str, role: str, department: str | None = None) -> int:
    conn = storage._connect()
    try:
        u = conn.execute("SELECT id FROM users WHERE username=?", (username,)).fetchone()
        if u is None:
            raise ValueError(f"用户不存在：{username}")
        cur = conn.execute("DELETE FROM user_roles WHERE user_id=? AND role_id=? AND department IS ?",
                           (u["id"], role, department or None))
        return cur.rowcount
    finally:
        conn.close()


def list_roles(storage, username: str) -> list[dict]:
    conn = storage._connect()
    try:
        u = conn.execute("SELECT id FROM users WHERE username=?", (username,)).fetchone()
        if u is None:
            raise ValueError(f"用户不存在：{username}")
        return [{"role": r["role_id"], "department": r["department"],
                 "label": BUILTIN_ROLES.get(r["role_id"], {}).get("label", r["role_id"])}
                for r in conn.execute(
                    "SELECT role_id, department FROM user_roles WHERE user_id=? ORDER BY role_id",
                    (u["id"],))]
    finally:
        conn.close()


def default_role_for_new_user(storage) -> str:
    """首个用户 = 治理管理员（引导）；其后缺省只读审计（最小权限，由管理员提权）。"""
    conn = storage._connect()
    try:
        n = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
    finally:
        conn.close()
    return "admin" if n == 0 else "auditor"   # 建用户前计数：0 = 这是首个


# ── 范围过滤 ─────────────────────────────────────────────────


def filter_decisions(principal: Principal, decisions: Iterable) -> list:
    return [d for d in decisions if principal.can_read(d)]


def scoped_graph(principal: Principal, graph):
    """按主体范围裁剪整图（只读视图，不落库）。admin / auditor / service / dev 原样返回。"""
    if principal._unlimited():
        return graph
    from moss.models import GovernanceGraph
    keep = {did for did, d in graph.decisions.items() if principal.can_read(d)}
    issue_ids = {d.issue_id for d in graph.decisions.values() if d.id in keep and d.issue_id}
    issues = {iid: i for iid, i in graph.issues.items() if iid in issue_ids}
    g = GovernanceGraph(
        decisions={did: d for did, d in graph.decisions.items() if did in keep},
        issues=issues,
        updates=[u for u in graph.updates if u.decision_id in keep],
        assignments=[a for a in graph.assignments if a.decision_id in keep],
    )
    for etype, src_map in graph.edges.items():
        for src, targets in src_map.items():
            if src in keep or src in issue_ids:
                g.edges.setdefault(etype, {})[src] = [t for t in targets if t in keep or t in issue_ids]
    return g
