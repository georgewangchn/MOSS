"""Storage layer for MOSS.

Default backend: SQLite (cross-platform, concurrent-safe, zero external service).
Fallback: JSON file (for export/import and legacy compatibility).

SQLite schema mirrors the GovernanceGraph model exactly — each table
corresponds to a Pydantic model field collection.

M1 数据完整性（研发方案 docs/研发方案/子方案/M1-数据完整性与审计.md）：
- transaction()：写事务作用域（BEGIN IMMEDIATE，事务边界覆盖读-改-写），
  消除「锁外 load → 旧快照覆盖并发改动」的丢失更新根因。
- persist：行级 diff 持久化（变更行 upsert、消失行删除；decisions 仅对
  真正变化的行 rev+1），取代全表 DELETE+INSERT。
- assignments / edges 无稳定模型身份 → 以自然键 diff。
- 时间全部带时区（工作区 MOSS_TZ）；旧 naive 值读取时按工作区时区补齐。
"""

import hashlib
import json
import logging
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from moss.config import get_config
from moss.models import (
    Assignment,
    Decision,
    GovernanceGraph,
    Issue,
    Update,
)
from moss.models import now as _now

# schema 代数（meta 表 schema_version；只许向前迁移）：
#   1 = 初始 schema（decisions/issues/updates/assignments/edges/meta）
#   2 = M1：decisions.rev（乐观版本）+ decisions.field_sources（字段级来源）
#   3 = M2：users / sessions / pending_extractions
#   4 = M1 P1：audit_log（字段级审计 + 哈希链）
#   5 = M3 P1：roles / permissions / role_permissions / user_roles；users.display_name / disabled
#   6 = M6：decisions.goal / acceptance_criteria / evidence_requirements / constraints（决策契约）+ version（承诺版本）
SCHEMA_VERSION = 6

_SCHEMA = """
CREATE TABLE IF NOT EXISTS decisions (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    source TEXT DEFAULT 'ingest',
    issue_id TEXT,
    owner TEXT,
    owner_role TEXT,
    domain TEXT,
    department TEXT,
    dependency TEXT,
    depends_on TEXT DEFAULT '[]',
    created_at TEXT,
    deadline TEXT,
    status TEXT DEFAULT 'OPEN',
    progress REAL DEFAULT 0.0,
    risk_level TEXT DEFAULT 'LOW',
    last_update_at TEXT,
    raw_statement TEXT DEFAULT '',
    field_sources TEXT DEFAULT '{}',
    rev INTEGER NOT NULL DEFAULT 0,
    goal TEXT,
    acceptance_criteria TEXT DEFAULT '[]',
    evidence_requirements TEXT DEFAULT '[]',
    constraints TEXT DEFAULT '[]',
    version INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS issues (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    description TEXT DEFAULT '',
    severity TEXT DEFAULT 'MEDIUM',
    created_at TEXT
);

CREATE TABLE IF NOT EXISTS updates (
    id TEXT PRIMARY KEY,
    decision_id TEXT NOT NULL,
    content TEXT,
    progress REAL,
    risk TEXT,
    created_at TEXT,
    source TEXT DEFAULT 'cli'
);

CREATE TABLE IF NOT EXISTS assignments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    decision_id TEXT NOT NULL,
    owner TEXT NOT NULL,
    department TEXT,
    assigned_at TEXT
);

CREATE TABLE IF NOT EXISTS edges (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    edge_type TEXT NOT NULL,
    source_id TEXT NOT NULL,
    target_id TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT
);

CREATE TABLE IF NOT EXISTS users (
    id TEXT PRIMARY KEY,
    username TEXT UNIQUE NOT NULL,
    password_hash TEXT NOT NULL,
    created_at TEXT,
    display_name TEXT,                       -- 决策 owner 文本与用户对齐用（M3）
    disabled INTEGER DEFAULT 0               -- 停用：下一请求即 401
);

CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    expires_at TEXT NOT NULL
);

-- M2 #25 抽取确认环：LLM 抽取结果先暂存，人工采纳后才入治理图
CREATE TABLE IF NOT EXISTS pending_extractions (
    id TEXT PRIMARY KEY,            -- pe-000123
    status TEXT NOT NULL,           -- pending | approved | rejected | edited
    doc_hash TEXT NOT NULL,         -- sha256(归一化文本)；同哈希去重（含已驳回）
    doc_text TEXT,                  -- 原文（收件箱展示）
    source TEXT NOT NULL,           -- file | email | web | im:<platform>
    source_ref TEXT,
    skill TEXT,
    model TEXT,
    parsed TEXT NOT NULL,           -- ParsedResult JSON
    confidence REAL,
    created_at TEXT NOT NULL,
    decided_at TEXT,
    decided_by TEXT,                -- 认证主体（会话用户；CLI 登录用户）
    reject_reason TEXT
);
CREATE INDEX IF NOT EXISTS idx_pending_status ON pending_extractions(status, created_at);

-- M1 #18 字段级审计：追加式（代码层无 UPDATE / DELETE 路径），与业务写同事务提交。
-- 哈希链（prev_hash ← 上一行 hash）使外部篡改可被 moss audit verify 发现。
CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,              -- aware ISO
    actor TEXT NOT NULL,           -- 'system' | 'service:<name>' | '<username>'（M3 填用户主体）
    tenant_id TEXT,                -- M3 启用；现为 NULL
    entity_type TEXT NOT NULL,     -- decision | issue | update | pending_extraction | ontology_version
    entity_id TEXT NOT NULL,
    field TEXT NOT NULL,           -- '*' = 创建 / 删除 / 整体动作
    old_value TEXT,                -- JSON 标量或 null
    new_value TEXT,
    reason TEXT,                   -- 人工填 / 系统动作名（如 approved pe-000123）
    source TEXT NOT NULL,          -- web | cli | ingest | daemon | system
    correlation TEXT,              -- 同一事务的多行共享
    prev_hash TEXT NOT NULL,
    hash TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_audit_entity ON audit_log(entity_type, entity_id, id);

-- M3 #29 角色与权限（tenant-agnostic；tenant_id 由 #30 追加）
CREATE TABLE IF NOT EXISTS roles (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    builtin INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS permissions (
    id TEXT PRIMARY KEY
);
CREATE TABLE IF NOT EXISTS role_permissions (
    role_id TEXT NOT NULL,
    permission_id TEXT NOT NULL,
    PRIMARY KEY (role_id, permission_id)
);
CREATE TABLE IF NOT EXISTS user_roles (
    user_id TEXT NOT NULL,
    role_id TEXT NOT NULL,
    department TEXT,                         -- 部门管理者的范围；NULL = 不限
    PRIMARY KEY (user_id, role_id, department)
);
"""

_WRITE_LOCK = threading.RLock()
_TL = threading.local()
_logger = logging.getLogger("moss.storage")


class RevConflict(Exception):
    """乐观版本冲突（If-Match 的 rev 与事务内读到的 rev 不一致）。"""


class TxScope:
    """一次写事务的作用域：conn + graph + dirty 标记。

    graph 非 None 时即调用方的工作图（事务开始时已经 _sync_in 就地刷新，
    对象身份不变）；变更直接落在其上，事务退出时由 _persist 做行级 diff
    持久化。dirty 由任一变更方法置位。correlation 由 Engine 的审计钩子
    懒生成——同一事务的全部审计行共享（M1 #18）。
    """

    __slots__ = ("conn", "graph", "dirty", "correlation", "audit_snap", "audit_initial")

    def __init__(self, conn, graph):
        self.conn = conn
        self.graph = graph
        self.dirty = False
        self.correlation = None
        self.audit_snap = None  # Engine 审计钩子：本事务内已审计到的图快照（嵌套写去重）
        self.audit_initial = None  # M6：事务初始快照（第一次审计写时取，整个事务只取一次；承诺版本递增基线）


class Storage:
    """SQLite-backed storage with JSON export capability."""

    def __init__(self, data_dir: str | None = None):
        if data_dir is None:
            cfg = get_config()
            data_dir = str(cfg.data_path())
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.data_dir / "governance.db"
        self._init_db()

    def _init_db(self):
        # 建库全程持写锁：首次切换 journal_mode=WAL 需短暂独占，
        # 并发构造 Storage 时避免 PRAGMA 争锁（database is locked）
        with _WRITE_LOCK:
            conn = self._connect()
            try:
                conn.executescript(_SCHEMA)
                self._migrate(conn)
                conn.commit()
            finally:
                conn.close()

    @staticmethod
    def _migrate(conn: sqlite3.Connection) -> None:
        """Bring pre-existing databases up to the current schema.

        CREATE TABLE IF NOT EXISTS won't add columns to an old table,
        so additive columns are backfilled here (idempotent).

        schema_version（meta 表）记录当前代数，供备份 / 恢复与升级判断
        （M5 #36 / 健康报告）：只许向前，代数语义见 SCHEMA_VERSION 注释。
        """
        cols = {row[1] for row in conn.execute("PRAGMA table_info(decisions)")}
        if "depends_on" not in cols:
            conn.execute("ALTER TABLE decisions ADD COLUMN depends_on TEXT DEFAULT '[]'")
        if "owner_role" not in cols:
            conn.execute("ALTER TABLE decisions ADD COLUMN owner_role TEXT")
        if "domain" not in cols:
            conn.execute("ALTER TABLE decisions ADD COLUMN domain TEXT")
        if "field_sources" not in cols:
            conn.execute("ALTER TABLE decisions ADD COLUMN field_sources TEXT DEFAULT '{}'")
        if "rev" not in cols:
            conn.execute("ALTER TABLE decisions ADD COLUMN rev INTEGER NOT NULL DEFAULT 0")
        if "goal" not in cols:
            conn.execute("ALTER TABLE decisions ADD COLUMN goal TEXT")
        if "acceptance_criteria" not in cols:
            conn.execute("ALTER TABLE decisions ADD COLUMN acceptance_criteria TEXT DEFAULT '[]'")
        if "evidence_requirements" not in cols:
            conn.execute("ALTER TABLE decisions ADD COLUMN evidence_requirements TEXT DEFAULT '[]'")
        if "constraints" not in cols:
            conn.execute("ALTER TABLE decisions ADD COLUMN constraints TEXT DEFAULT '[]'")
        if "version" not in cols:
            conn.execute("ALTER TABLE decisions ADD COLUMN version INTEGER NOT NULL DEFAULT 1")
        ucols = {row[1] for row in conn.execute("PRAGMA table_info(users)")}
        if "display_name" not in ucols:
            conn.execute("ALTER TABLE users ADD COLUMN display_name TEXT")
        if "disabled" not in ucols:
            conn.execute("ALTER TABLE users ADD COLUMN disabled INTEGER DEFAULT 0")
        conn.execute(
            "INSERT OR REPLACE INTO meta (key, value) VALUES ('schema_version', ?)",
            (str(SCHEMA_VERSION),),
        )
        conn.execute("INSERT OR IGNORE INTO permissions (id) VALUES ('decision:read')")
        for pid in ("decision:write", "decision:review", "decision:ingest_direct",
                    "ontology:build", "ontology:rollback", "audit:read", "metrics:read", "admin:*"):
            conn.execute("INSERT OR IGNORE INTO permissions (id) VALUES (?)", (pid,))
        # 内建角色只播种一次（meta 标记）：之后管理员清空某角色的权限必须保持为空——
        # fail-closed，重启不回退默认（M3 §四 反例）
        seeded = conn.execute("SELECT value FROM meta WHERE key='rbac_seeded'").fetchone()
        if not seeded:
            from moss.rbac import BUILTIN_ROLES
            for rid, spec in BUILTIN_ROLES.items():
                conn.execute("INSERT OR IGNORE INTO roles (id, name, builtin) VALUES (?, ?, 1)",
                             (rid, spec["label"]))
                for perm in spec["perms"]:
                    conn.execute("INSERT OR IGNORE INTO role_permissions (role_id, permission_id) VALUES (?,?)",
                                 (rid, perm))
            conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('rbac_seeded', '1')")

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        # WAL 是库级持久属性：已是 wal 则跳过（避免每次连接都触发模式切换
        # 争锁；老库在 _init_db 的写锁保护下完成一次性切换）
        mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        if str(mode).lower() != "wal":
            conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        # isolation_level=None：事务由代码显式 BEGIN IMMEDIATE / COMMIT 控制
        conn.isolation_level = None
        return conn

    # ── 事务（M1 #14/#17）────────────────────────────────────

    @contextmanager
    def transaction(self, graph: GovernanceGraph | None = None):
        """写事务作用域：BEGIN IMMEDIATE →（可选）就地同步 graph → yield scope → diff 持久化 → commit。

        graph 非 None（Engine 写路径）：事务开始时把 graph 与库同步（对象身份
        不变——调用方持有的 Decision 引用在写后仍可见最新值），变更后行级 diff 持久化。
        graph 为 None（save/import/reset）：不同步，退出时按 scope.graph 持久化。
        事务边界覆盖「读-改-写」整段，跨进程写者由 SQLite 写锁串行化——丢失更新
        的根因（锁外 load）由此消除。同线程嵌套调用自动并入外层事务（不二次 BEGIN）。
        """
        stack = getattr(_TL, "stack", None)
        if stack:
            yield stack[-1]
            return
        with _WRITE_LOCK:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                if graph is not None:
                    self._sync_in(conn, graph)
                scope = TxScope(conn, graph)
                _TL.stack = [scope]
                try:
                    yield scope
                finally:
                    _TL.stack = None
                if scope.dirty and scope.graph is not None:
                    self._persist(conn, scope.graph)
                conn.commit()
            except BaseException:
                try:
                    conn.rollback()
                except Exception:
                    pass
                raise
            finally:
                conn.close()

    def save(self, graph: GovernanceGraph) -> None:
        """持久化整图（行级 diff：变更行 upsert，图中不存在的行删除）。

        保留给 reset / import_json / 测试直改内存图的场景（不做同步——调用方
        的未持久化变更原样落库）。业务写入请走 Engine 写方法（事务内先同步）。
        注意：对「图中不存在的行」执行删除，调用方须保证 graph 最新装载或独占写。
        """
        with self.transaction(None) as scope:
            scope.graph = graph
            scope.dirty = True

    # ── 审计（M1 #18）────────────────────────────────────────

    _AUDIT_COLS = ("ts", "actor", "tenant_id", "entity_type", "entity_id", "field",
                   "old_value", "new_value", "reason", "source", "correlation",
                   "prev_hash", "hash")
    # 入哈希的列（排除 hash 自身——否则写入时 null、校验时已存值，永不相等）
    _AUDIT_HASH_COLS = _AUDIT_COLS[:-1]

    @classmethod
    def audit_hash(cls, row: dict) -> str:
        """行哈希：id + 全部审计列（含 prev_hash，不含 hash 自身）的规范 JSON 的 sha256。"""
        material = json.dumps(
            [row.get("id")] + [row.get(c) for c in cls._AUDIT_HASH_COLS],
            ensure_ascii=False, separators=(",", ":"),
        )
        return hashlib.sha256(material.encode("utf-8")).hexdigest()

    def write_audit(self, conn: sqlite3.Connection, rows: list[dict]) -> None:
        """追加审计行——与业务写同一连接 / 事务（业务成了审计必成，反之亦然）。

        行按顺序链哈希：prev_hash = 上一行 hash。调用方须在 BEGIN IMMEDIATE
        内（Engine 写路径）或独占连接上调用：id 由 MAX+1 预估，写锁保证唯一。
        """
        if not rows:
            return
        last = conn.execute("SELECT id, hash FROM audit_log ORDER BY id DESC LIMIT 1").fetchone()
        next_id = int(last["id"]) + 1 if last else 1
        prev = last["hash"] if last else ""
        ts = _now().isoformat()
        cols = ("id",) + self._AUDIT_COLS
        sql = f"INSERT INTO audit_log ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})"
        for r in rows:
            full = {
                "ts": ts,
                "actor": r.get("actor") or "system",
                "tenant_id": r.get("tenant_id"),
                "source": r.get("source") or "system",
                **r,
                "id": next_id,
                "prev_hash": prev,
            }
            full["hash"] = self.audit_hash(full)
            conn.execute(sql, tuple(full[c] for c in cols))
            prev = full["hash"]
            next_id += 1

    def list_audit(self, entity_id: str, entity_type: str | None = None,
                   limit: int = 200) -> list[dict]:
        """按实体列审计行（时间正序，最多 limit 条最近的）。"""
        conn = self._connect()
        try:
            q, args = "SELECT * FROM audit_log WHERE entity_id=?", [entity_id]
            if entity_type:
                q += " AND entity_type=?"
                args.append(entity_type)
            q += " ORDER BY id DESC LIMIT ?"
            args.append(int(limit))
            return [dict(r) for r in conn.execute(q, args)][::-1]
        finally:
            conn.close()

    def verify_audit(self) -> tuple[bool, str]:
        """校验哈希链：逐行重算 hash + 检查 prev_hash 连续性。"""
        conn = self._connect()
        try:
            prev, n = "", 0
            for r in conn.execute("SELECT * FROM audit_log ORDER BY id"):
                d = dict(r)
                if d["prev_hash"] != prev:
                    return False, f"audit_log#{d['id']} prev_hash 断链（期望 {prev[:12]}…，实际 {d['prev_hash'][:12]}…）"
                if self.audit_hash(d) != d["hash"]:
                    return False, f"audit_log#{d['id']} hash 不符——行内容被篡改"
                prev, n = d["hash"], n + 1
            return True, f"OK（{n} 行，链完整）"
        finally:
            conn.close()

    # ── 行级 diff 持久化 ─────────────────────────────────────

    _DECISION_COLS = (
        "title", "source", "issue_id", "owner", "owner_role", "domain",
        "department", "dependency", "depends_on", "created_at", "deadline",
        "status", "progress", "risk_level", "last_update_at", "raw_statement",
        "field_sources", "goal", "acceptance_criteria", "evidence_requirements",
        "constraints", "version",
    )
    _ISSUE_COLS = ("title", "description", "severity", "created_at")
    _UPDATE_COLS = ("decision_id", "content", "progress", "risk", "created_at", "source")

    @classmethod
    def _decision_values(cls, d: Decision) -> tuple:
        return (
            d.title, d.source, d.issue_id, d.owner, d.owner_role, d.domain,
            d.department, d.dependency, json.dumps(d.depends_on),
            _iso(d.created_at), _iso(d.deadline), d.status, d.progress,
            d.risk_level, _iso(d.last_update_at), d.raw_statement,
            json.dumps(d.field_sources, ensure_ascii=False),
            d.goal,
            json.dumps(d.acceptance_criteria, ensure_ascii=False),
            json.dumps(d.evidence_requirements, ensure_ascii=False),
            json.dumps(d.constraints, ensure_ascii=False),
            d.version,
        )

    @classmethod
    def _issue_values(cls, i: Issue) -> tuple:
        return (i.title, i.description, i.severity, _iso(i.created_at))

    @classmethod
    def _update_values(cls, u: Update) -> tuple:
        return (u.decision_id, u.content, u.progress, u.risk, _iso(u.created_at), u.source)

    @staticmethod
    def _assignment_key(a: Assignment) -> tuple:
        return (a.decision_id, a.owner, a.department or "", _iso(a.assigned_at) or "")

    def _persist(self, conn: sqlite3.Connection, graph: GovernanceGraph) -> None:
        """graph 与库内行做 diff：变更行 upsert（decisions 的 rev +1）、消失行删除。

        列按名字取值（老库经 _migrate 逐代追加列，SELECT * 物理列序不保证）。
        """
        # decisions（id 主键；rev 只对真正变化的行递增）
        rows = {r["id"]: r for r in conn.execute("SELECT * FROM decisions")}
        for did, d in graph.decisions.items():
            vals = self._decision_values(d)
            r = rows.get(did)
            if r is None:
                cols = ", ".join(self._DECISION_COLS) + ", id"
                marks = ", ".join("?" * len(self._DECISION_COLS)) + ", ?"
                conn.execute(
                    f"INSERT INTO decisions ({cols}) VALUES ({marks})",
                    vals + (did,),
                )
                d.rev = 0
            elif _row_changed(r, vals, self._DECISION_COLS):
                new_rev = int(r["rev"] or 0) + 1
                sets = ", ".join(f"{c}=?" for c in self._DECISION_COLS) + ", rev=?"
                conn.execute(
                    f"UPDATE decisions SET {sets} WHERE id=?",
                    vals + (new_rev, did),
                )
                d.rev = new_rev
        for did in set(rows) - set(graph.decisions):
            conn.execute("DELETE FROM decisions WHERE id=?", (did,))

        # issues（id 主键）
        rows = {r["id"]: r for r in conn.execute("SELECT * FROM issues")}
        for iid, i in graph.issues.items():
            vals = self._issue_values(i)
            r = rows.get(iid)
            if r is None:
                cols = ", ".join(self._ISSUE_COLS) + ", id"
                marks = ", ".join("?" * len(self._ISSUE_COLS)) + ", ?"
                conn.execute(f"INSERT INTO issues ({cols}) VALUES ({marks})", vals + (iid,))
            elif _row_changed(r, vals, self._ISSUE_COLS):
                sets = ", ".join(f"{c}=?" for c in self._ISSUE_COLS)
                conn.execute(f"UPDATE issues SET {sets} WHERE id=?", vals + (iid,))
        for iid in set(rows) - set(graph.issues):
            conn.execute("DELETE FROM issues WHERE id=?", (iid,))

        # updates（id 主键）
        rows = {r["id"]: r for r in conn.execute("SELECT * FROM updates")}
        for u in graph.updates:
            vals = self._update_values(u)
            r = rows.get(u.id)
            if r is None:
                cols = ", ".join(self._UPDATE_COLS) + ", id"
                marks = ", ".join("?" * len(self._UPDATE_COLS)) + ", ?"
                conn.execute(f"INSERT INTO updates ({cols}) VALUES ({marks})", vals + (u.id,))
            elif _row_changed(r, vals, self._UPDATE_COLS):
                sets = ", ".join(f"{c}=?" for c in self._UPDATE_COLS)
                conn.execute(f"UPDATE updates SET {sets} WHERE id=?", vals + (u.id,))
        gone = set(rows) - {u.id for u in graph.updates}
        for uid in gone:
            conn.execute("DELETE FROM updates WHERE id=?", (uid,))

        # assignments（自增 id 不稳定 → 自然键 (decision_id, owner, department, assigned_at)）
        rows = {
            (r["decision_id"], r["owner"], r["department"] or "", r["assigned_at"] or ""): r["id"]
            for r in conn.execute("SELECT * FROM assignments")
        }
        wanted = {}
        for a in graph.assignments:
            wanted[self._assignment_key(a)] = a
        for key in set(wanted) - set(rows):
            a = wanted[key]
            conn.execute(
                "INSERT INTO assignments (decision_id, owner, department, assigned_at) VALUES (?,?,?,?)",
                (a.decision_id, a.owner, a.department, _iso(a.assigned_at)),
            )
        for key in set(rows) - set(wanted):
            conn.execute("DELETE FROM assignments WHERE id=?", (rows[key],))

        # edges（自然键 (edge_type, source_id, target_id)）
        rows = {
            (r["edge_type"], r["source_id"], r["target_id"]): r["id"]
            for r in conn.execute("SELECT * FROM edges")
        }
        wanted = set()
        for edge_type, src_map in graph.edges.items():
            for src_id, targets in src_map.items():
                for tgt_id in targets:
                    wanted.add((edge_type, src_id, tgt_id))
        for key in wanted - set(rows):
            conn.execute("INSERT INTO edges (edge_type, source_id, target_id) VALUES (?,?,?)", key)
        for key in set(rows) - wanted:
            conn.execute("DELETE FROM edges WHERE id=?", (rows[key],))

    # ── 读取 / 就地同步 ──────────────────────────────────────

    def load(self) -> GovernanceGraph:
        """Load governance graph from SQLite."""
        if not self.db_path.exists():
            return GovernanceGraph()

        try:
            conn = self._connect()
            try:
                return self.load_in(conn)
            finally:
                conn.close()
        except Exception as e:
            _logger.error("Failed to load governance graph from %s: %s", self.db_path, e, exc_info=True)
            return GovernanceGraph()

    def load_in(self, conn: sqlite3.Connection) -> GovernanceGraph:
        """在给定连接上装载新图。"""
        graph = GovernanceGraph()
        self._sync_in(conn, graph)
        return graph

    def _sync_in(self, conn: sqlite3.Connection, graph: GovernanceGraph) -> None:
        """把库内状态同步到 graph —— 就地刷新，保持既有对象的身份。

        Engine 写路径在事务开始时调用：调用方（含测试）持有的 Decision /
        Issue / Update 引用在写后仍指向最新值——与「直接在 self.graph 上
        变异」的历史语义一致。
        """
        # decisions：按 id 就地 setattr / 增 / 删
        rows = {r["id"]: r for r in conn.execute("SELECT * FROM decisions")}
        for did in [k for k in graph.decisions if k not in rows]:
            del graph.decisions[did]
        for did, r in rows.items():
            d = graph.decisions.get(did)
            if d is None:
                graph.decisions[did] = self._decision_from_row(r)
            else:
                self._sync_decision_obj(d, r)

        # issues：同法
        rows = {r["id"]: r for r in conn.execute("SELECT * FROM issues")}
        for iid in [k for k in graph.issues if k not in rows]:
            del graph.issues[iid]
        for iid, r in rows.items():
            i = graph.issues.get(iid)
            if i is None:
                graph.issues[iid] = self._issue_from_row(r)
            else:
                self._sync_issue_obj(i, r)

        # updates：按 id 就地合并，保持列表顺序 = created_at 序
        existing = {u.id: u for u in graph.updates}
        merged = []
        for r in conn.execute("SELECT * FROM updates ORDER BY created_at"):
            u = existing.get(r["id"])
            if u is None:
                u = self._update_from_row(r)
            else:
                self._sync_update_obj(u, r)
            merged.append(u)
        graph.updates[:] = merged

        # assignments：模型无身份 → 重建
        graph.assignments[:] = [
            self._assignment_from_row(r)
            for r in conn.execute("SELECT * FROM assignments ORDER BY assigned_at")
        ]

        # edges：重建
        edges: dict[str, dict[str, list[str]]] = {
            "issue_to_decision": {},
            "decision_to_updates": {},
            "decision_to_assignment": {},
        }
        for r in conn.execute("SELECT * FROM edges"):
            edges.setdefault(r["edge_type"], {}).setdefault(r["source_id"], []).append(r["target_id"])
        graph.edges.clear()
        graph.edges.update(edges)

    # ── 行 → 对象 ────────────────────────────────────────────

    @staticmethod
    def _decision_from_row(row: sqlite3.Row) -> Decision:
        return Decision(
            id=row["id"],
            title=row["title"],
            source=row["source"] or "ingest",
            issue_id=row["issue_id"],
            owner=row["owner"],
            owner_role=row["owner_role"],
            domain=row["domain"],
            department=row["department"],
            dependency=row["dependency"],
            depends_on=_parse_json_list(row["depends_on"]),
            created_at=_parse_dt(row["created_at"]),
            deadline=_parse_dt(row["deadline"]),
            status=row["status"] or "OPEN",
            progress=row["progress"] or 0.0,
            risk_level=row["risk_level"] or "LOW",
            last_update_at=_parse_dt(row["last_update_at"]),
            raw_statement=row["raw_statement"] or "",
            field_sources=_parse_json_dict(row["field_sources"]),
            rev=int(row["rev"] or 0),
            goal=row["goal"],
            acceptance_criteria=_parse_json_list(row["acceptance_criteria"]),
            evidence_requirements=_parse_json_list(row["evidence_requirements"]),
            constraints=_parse_json_list(row["constraints"]),
            version=int(row["version"] or 1),
        )

    @staticmethod
    def _issue_from_row(row: sqlite3.Row) -> Issue:
        return Issue(
            id=row["id"],
            title=row["title"],
            description=row["description"] or "",
            severity=row["severity"] or "MEDIUM",
            created_at=_parse_dt(row["created_at"]),
        )

    @staticmethod
    def _update_from_row(row: sqlite3.Row) -> Update:
        return Update(
            id=row["id"],
            decision_id=row["decision_id"],
            content=row["content"] or "",
            progress=row["progress"],
            risk=row["risk"],
            created_at=_parse_dt(row["created_at"]),
            source=row["source"] or "cli",
        )

    @staticmethod
    def _assignment_from_row(row: sqlite3.Row) -> Assignment:
        return Assignment(
            decision_id=row["decision_id"],
            owner=row["owner"],
            department=row["department"],
            assigned_at=_parse_dt(row["assigned_at"]),
        )

    @staticmethod
    def _sync_decision_obj(d: Decision, row: sqlite3.Row) -> None:
        d.title = row["title"]
        d.source = row["source"] or "ingest"
        d.issue_id = row["issue_id"]
        d.owner = row["owner"]
        d.owner_role = row["owner_role"]
        d.domain = row["domain"]
        d.department = row["department"]
        d.dependency = row["dependency"]
        d.depends_on = _parse_json_list(row["depends_on"])
        d.created_at = _parse_dt(row["created_at"])
        d.deadline = _parse_dt(row["deadline"])
        d.status = row["status"] or "OPEN"
        d.progress = row["progress"] or 0.0
        d.risk_level = row["risk_level"] or "LOW"
        d.last_update_at = _parse_dt(row["last_update_at"])
        d.raw_statement = row["raw_statement"] or ""
        d.field_sources = _parse_json_dict(row["field_sources"])
        d.rev = int(row["rev"] or 0)
        d.goal = row["goal"]
        d.acceptance_criteria = _parse_json_list(row["acceptance_criteria"])
        d.evidence_requirements = _parse_json_list(row["evidence_requirements"])
        d.constraints = _parse_json_list(row["constraints"])
        d.version = int(row["version"] or 1)

    @staticmethod
    def _sync_issue_obj(i: Issue, row: sqlite3.Row) -> None:
        i.title = row["title"]
        i.description = row["description"] or ""
        i.severity = row["severity"] or "MEDIUM"
        i.created_at = _parse_dt(row["created_at"])

    @staticmethod
    def _sync_update_obj(u: Update, row: sqlite3.Row) -> None:
        u.decision_id = row["decision_id"]
        u.content = row["content"] or ""
        u.progress = row["progress"]
        u.risk = row["risk"]
        u.created_at = _parse_dt(row["created_at"])
        u.source = row["source"] or "cli"

    # ── 导入导出 ─────────────────────────────────────────────

    def exists(self) -> bool:
        return self.db_path.exists()

    def export_json(self, path: str | Path | None = None) -> Path:
        """Export current graph as JSON file (legacy compatibility)."""
        graph = self.load()
        if path is None:
            path = self.data_dir / "governance_graph.json"
        path = Path(path)
        data = graph.model_dump(mode="json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False, default=str)
        return path

    def import_json(self, path: str | Path) -> None:
        """Import graph from JSON file (migration / legacy data)."""
        path = Path(path)
        if not path.exists():
            raise FileNotFoundError(f"JSON file not found: {path}")
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        graph = GovernanceGraph.model_validate(data)
        self.save(graph)


def _iso(dt: datetime | None) -> str | None:
    return dt.isoformat() if dt else None


def _row_changed(row: sqlite3.Row, vals: tuple, cols: tuple) -> bool:
    """按列名比较（老库经 _migrate 追加列后物理列序不定，不依赖 SELECT * 位置）。"""
    for name, v in zip(cols, vals, strict=False):
        if row[name] != v:
            return True
    return False


def _parse_dt(val: str | None) -> datetime | None:
    """Parse ISO datetime string, return None if empty.

    无偏移的旧值按工作区时区补齐（aware）——禁止 naive/aware 混算。
    """
    if not val:
        return None
    try:
        dt = datetime.fromisoformat(val)
    except (ValueError, TypeError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=get_config().tz)
    return dt


def _parse_json_list(val: str | None) -> list:
    """Parse JSON-encoded string list (e.g. depends_on), return [] if empty/invalid."""
    if not val:
        return []
    try:
        parsed = json.loads(val)
        return parsed if isinstance(parsed, list) else []
    except (ValueError, TypeError):
        return []


def _parse_json_dict(val: str | None) -> dict:
    """Parse JSON-encoded string dict (field_sources), return {} if empty/invalid."""
    if not val:
        return {}
    try:
        parsed = json.loads(val)
        return parsed if isinstance(parsed, dict) else {}
    except (ValueError, TypeError):
        return {}
