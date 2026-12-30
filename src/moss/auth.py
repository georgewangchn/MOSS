"""最小用户与会话（研发方案 M2 D2a，P0）。

目的：让确认环的 `decided_by` 是**认证主体**而非自填字符串——共享令牌
只证明「有钥匙」，不构成「是谁」。

范围刻意收窄（角色 / 部门范围 / 租户是 M3 的 #29 #30）：
- users(id, username UNIQUE, password_hash) + sessions(id, user_id, expires_at)
- 口令哈希：argon2-cffi 可用则用之；缺失退化标准库 scrypt（降级矩阵：零必装依赖）
- 会话：随机 id，CLI 存工作区 credentials（0600），Web 用 HttpOnly Cookie
- 无角色、无范围、无租户——P0 只保证「确认人可追溯」
"""

import hashlib
import json
import os
import secrets
import sqlite3
from datetime import timedelta

from moss.models import now as _now

try:  # 可选依赖：argon2-cffi
    from argon2 import PasswordHasher  # type: ignore
except ImportError:  # pragma: no cover
    PasswordHasher = None

SESSION_HOURS_DEFAULT = 12


# ── 口令哈希 ─────────────────────────────────────────────────


def hash_password(password: str) -> str:
    """argon2 优先，缺依赖退化 scrypt（stdlib）。格式带前缀，verify 按前缀分发。"""
    if PasswordHasher is not None:
        return "argon2$" + PasswordHasher().hash(password)
    return _scrypt_hash(password)


def _scrypt_hash(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(
        password.encode("utf-8"), salt=salt, n=2 ** 14, r=8, p=1, dklen=32
    )
    return "scrypt$16384$8$1$%s$%s" % (salt.hex(), digest.hex())


def verify_password(password: str, stored: str) -> bool:
    if not stored:
        return False
    if stored.startswith("argon2$"):
        if PasswordHasher is None:  # 哈希时用 argon2、验证时缺库 → 显式失败
            return False
        try:
            return PasswordHasher().verify(stored[len("argon2$"):], password)
        except Exception:
            return False
    if stored.startswith("scrypt$"):
        try:
            _, n, r, p, salt_hex, digest_hex = stored.split("$")
            digest = hashlib.scrypt(
                password.encode("utf-8"), salt=bytes.fromhex(salt_hex),
                n=int(n), r=int(r), p=int(p), dklen=32,
            )
            return secrets.compare_digest(digest.hex(), digest_hex)
        except (ValueError, TypeError):
            return False
    return False


# ── 用户与会话（SQLite）──────────────────────────────────────


def create_user(storage, username: str, password: str, display_name: str | None = None,
                role: str | None = None) -> str:
    """创建用户，返回 user_id；用户名重复抛 ValueError。

    缺省角色（M3 #29）：首个用户 = admin（引导），其后 = auditor（最小权限，
    由 `moss user role set` 提权）；显式 role 覆盖缺省。
    """
    if not username or not password:
        raise ValueError("用户名与口令不能为空")
    uid = "u-" + secrets.token_hex(6)
    from moss import rbac
    role = role or rbac.default_role_for_new_user(storage)
    conn = storage._connect()
    try:
        conn.execute(
            "INSERT INTO users (id, username, password_hash, created_at, display_name) VALUES (?,?,?,?,?)",
            (uid, username, hash_password(password), _now().isoformat(), display_name),
        )
        conn.execute("INSERT OR IGNORE INTO user_roles (user_id, role_id, department) VALUES (?,?,NULL)",
                     (uid, role))
        return uid
    except sqlite3.IntegrityError as e:
        raise ValueError(f"用户名已存在：{username}") from e
    finally:
        conn.close()


def set_disabled(storage, username: str, disabled: bool = True) -> None:
    """停用 / 启用用户：停用后既有会话下一请求即 401（不踢会话行，按 disabled 判）。"""
    conn = storage._connect()
    try:
        cur = conn.execute("UPDATE users SET disabled=? WHERE username=?", (1 if disabled else 0, username))
        if cur.rowcount == 0:
            raise ValueError(f"用户不存在：{username}")
    finally:
        conn.close()


def change_password(storage, username: str, new_password: str) -> None:
    conn = storage._connect()
    try:
        row = conn.execute("SELECT id FROM users WHERE username=?", (username,)).fetchone()
        if row is None:
            raise ValueError(f"用户不存在：{username}")
        conn.execute(
            "UPDATE users SET password_hash=? WHERE id=?",
            (hash_password(new_password), row["id"]),
        )
    finally:
        conn.close()


def verify_user(storage, username: str, password: str) -> str | None:
    """验证口令，成功返回 user_id，失败返回 None。"""
    conn = storage._connect()
    try:
        row = conn.execute(
            "SELECT id, password_hash, disabled FROM users WHERE username=?", (username,)
        ).fetchone()
        if row is None or int(row["disabled"] or 0):
            return None
        return row["id"] if verify_password(password, row["password_hash"]) else None
    finally:
        conn.close()


def count_users(storage) -> int:
    conn = storage._connect()
    try:
        return conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
    finally:
        conn.close()


def create_session(storage, user_id: str, hours: int = SESSION_HOURS_DEFAULT) -> str:
    sid = secrets.token_urlsafe(32)
    expires = (_now() + timedelta(hours=hours)).isoformat()
    conn = storage._connect()
    try:
        conn.execute(
            "INSERT INTO sessions (id, user_id, expires_at) VALUES (?,?,?)",
            (sid, user_id, expires),
        )
        return sid
    finally:
        conn.close()


def get_session_user_id(storage, session_id: str) -> str | None:
    """会话有效返回 user_id；过期 / 不存在 / 用户已停用返回 None（顺带清理过期会话）。"""
    if not session_id:
        return None
    conn = storage._connect()
    try:
        conn.execute("DELETE FROM sessions WHERE expires_at < ?", (_now().isoformat(),))
        row = conn.execute(
            """SELECT u.id FROM sessions s JOIN users u ON u.id = s.user_id
               WHERE s.id=? AND COALESCE(u.disabled, 0)=0""",
            (session_id,),
        ).fetchone()
        return row["id"] if row else None
    finally:
        conn.close()


def get_session_user(storage, session_id: str) -> str | None:
    """会话有效返回用户名；过期 / 不存在 / 已停用返回 None。"""
    uid = get_session_user_id(storage, session_id)
    if uid is None:
        return None
    conn = storage._connect()
    try:
        row = conn.execute("SELECT username FROM users WHERE id=?", (uid,)).fetchone()
        return row["username"] if row else None
    finally:
        conn.close()


def revoke_session(storage, session_id: str) -> None:
    if not session_id:
        return
    conn = storage._connect()
    try:
        conn.execute("DELETE FROM sessions WHERE id=?", (session_id,))
    finally:
        conn.close()


# ── CLI 凭据（工作区 data/credentials，0600）─────────────────


def credentials_path():
    from moss.config import get_config
    return get_config().data_path() / "credentials"


def save_login(session_id: str, username: str) -> None:
    p = credentials_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"session": session_id, "username": username}, ensure_ascii=False))
    os.chmod(p, 0o600)


def load_login(storage) -> str | None:
    """有有效会话返回用户名，否则 None（凭据文件缺失 / 会话过期）。"""
    p = credentials_path()
    if not p.exists():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return get_session_user(storage, data.get("session", ""))
    except (ValueError, OSError):
        return None


def clear_login() -> bool:
    p = credentials_path()
    if p.exists():
        p.unlink()
        return True
    return False
