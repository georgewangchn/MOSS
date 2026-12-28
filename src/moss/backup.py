"""备份 / 恢复（研发方案 M5 #36，P1）。

原则：
- **在线一致快照**：治理库用 sqlite3 Connection.backup()（不直接 cp WAL 库）；
  events.jsonl 与 ontology-build/ 随后复制（它们是追加型 / 可再生，容忍秒级偏差）。
- **manifest 最后写**：逐文件 sha256 + 版本 + 代数 + 计数。没有 manifest 的目录
  = 半成品（备份中途失败 / 磁盘满），restore 一律拒绝。
- **恢复先校验后落库**：任一文件哈希不符即拒、库不动；备份代数 > 当前程序代数
  = 降级，拒（只许向前迁移）；落库前探测运行中的 serve（库被占即拒）。
- **不备份秘密**：credentials（会话凭据）与 .env（API key）不入包——恢复到新机器
  时由客户带外恢复配置。

定时：不自建调度器——用客户平台已有的 cron / systemd timer 调 `moss backup`
（见运维手册）。
"""

import hashlib
import json
import os
import shutil
import sqlite3
from datetime import datetime
from pathlib import Path

from moss import __version__
from moss.models import now as _now
from moss.storage import SCHEMA_VERSION, Storage

MANIFEST = "manifest.json"
DB_FILE = "governance.db"
BACKUP_FILES = (DB_FILE, "events.jsonl")
BACKUP_DIRS = ("ontology-build",)
# 明确不入包（文档口径）
EXCLUDED = ("credentials", ".env", "governance_graph.json", "backups")

_COUNT_TABLES = ("decisions", "issues", "updates", "assignments", "edges",
                 "pending_extractions", "users", "audit_log")


class BackupError(Exception):
    """备份 / 恢复失败（消息面向运维，可直接打印）。"""


# ── 工具 ─────────────────────────────────────────────────────


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _record(path: Path) -> dict:
    return {"sha256": _sha256(path), "bytes": path.stat().st_size}


def _db_facts(db_path: Path) -> tuple[int | None, dict]:
    """(schema_version, counts)——只读打开备份库 / 现库。"""
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        row = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
        schema = int(row[0]) if row else None
        counts = {}
        for t in _COUNT_TABLES:
            try:
                counts[t] = conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
            except sqlite3.OperationalError:  # 老代数备份里没有的表
                counts[t] = None
        return schema, counts
    finally:
        conn.close()


def _default_backup_root(data_dir: Path) -> Path:
    """默认备份根：数据目录的同级 ``backups/``，而不是数据目录内。

    数据目录的口径是「可再生运行数据」（reset / 清理 / 重建都会动它），
    备份寄居其中会随之被抹。容器内 MOSS_HOME=/data → 数据目录 /data/data，
    备份落在 /data/backups：仍在持久卷里，但在数据目录外。要放别的盘用 --out。
    """
    return data_dir.parent / "backups"


# ── 备份 ─────────────────────────────────────────────────────


def create_backup(out_dir: Path | str | None = None, *, data_dir: Path | None = None) -> Path:
    """打一份备份，返回目录。manifest 最后写入——没有它就是无效备份。"""
    from moss.config import get_config
    data_dir = Path(data_dir) if data_dir else get_config().data_path()
    if out_dir:
        out = Path(out_dir)
    else:
        out = _default_backup_root(data_dir) / _now().strftime("%Y-%m-%d-%H%M%S")
    if out.exists() and any(out.iterdir()):
        raise BackupError(f"备份目录非空：{out}")
    out.mkdir(parents=True, exist_ok=True)

    src_db = data_dir / DB_FILE
    if not src_db.exists():
        raise BackupError(f"治理库不存在：{src_db}（先 moss init / migrate）")

    # 1. 在线一致快照（WAL 安全）。副本切到 DELETE 日志模式：单文件、无 -wal/-shm
    #    边车（否则边车会进清单，且恢复时可能带着半 checkpoint 状态）
    tmp_db = out / (DB_FILE + ".tmp")
    src = sqlite3.connect(str(src_db))
    try:
        dst = sqlite3.connect(str(tmp_db))
        try:
            src.backup(dst)
            dst.execute("PRAGMA journal_mode=DELETE")
        finally:
            dst.close()
    finally:
        src.close()
    for sidecar in out.glob(DB_FILE + ".tmp-*"):
        sidecar.unlink()
    os.replace(tmp_db, out / DB_FILE)

    # 2. 平面文件与目录
    for name in BACKUP_FILES[1:]:
        p = data_dir / name
        if p.exists():
            shutil.copy2(p, out / name)
    for name in BACKUP_DIRS:
        p = data_dir / name
        if p.is_dir():
            shutil.copytree(p, out / name)

    # 3. manifest（最后）
    schema, counts = _db_facts(out / DB_FILE)
    files = {}
    for p in sorted(out.rglob("*")):
        if p.is_file() and p.name != MANIFEST:
            files[str(p.relative_to(out)).replace(os.sep, "/")] = _record(p)
    manifest = {
        "moss_version": __version__,
        "schema_version": schema,
        "created_at": _now().isoformat(),
        "counts": counts,
        "files": files,
    }
    (out / MANIFEST).write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return out


# ── 校验 ─────────────────────────────────────────────────────


def load_manifest(backup_dir: Path | str) -> dict:
    m = Path(backup_dir) / MANIFEST
    if not m.is_file():
        raise BackupError(
            f"无效备份：缺 {MANIFEST}（{backup_dir}）——半成品或不是备份目录")
    try:
        return json.loads(m.read_text(encoding="utf-8"))
    except ValueError as e:
        raise BackupError(f"无效备份：{MANIFEST} 无法解析（{e}）") from e


def verify_backup(backup_dir: Path | str) -> tuple[list[str], dict]:
    """逐文件校验 + 代数检查。返回 (问题列表, manifest)；空列表 = 可恢复。"""
    backup_dir = Path(backup_dir)
    problems: list[str] = []
    manifest = load_manifest(backup_dir)
    for rel, rec in manifest.get("files", {}).items():
        p = backup_dir / rel
        if not p.is_file():
            problems.append(f"缺失：{rel}")
            continue
        if p.stat().st_size != rec["bytes"]:
            problems.append(f"大小不符：{rel}（清单 {rec['bytes']}，实际 {p.stat().st_size}）")
            continue
        if _sha256(p) != rec["sha256"]:
            problems.append(f"sha256 不符：{rel}（被改动或损坏）")
    if DB_FILE not in manifest.get("files", {}):
        problems.append(f"清单不含 {DB_FILE}")
    sv = manifest.get("schema_version")
    if sv is not None and sv > SCHEMA_VERSION:
        problems.append(
            f"备份 schema 代数 {sv} 高于当前程序 {SCHEMA_VERSION}：不支持降级"
            f"（请用 ≥ 备份版本的 MOSS 恢复）")
    return problems, manifest


# ── 恢复 ─────────────────────────────────────────────────────


def _assert_db_not_in_use(db_path: Path) -> None:
    """探测运行中的 serve / 其它写者：拿不到排他锁即视为占用。"""
    if not db_path.exists():
        return
    conn = sqlite3.connect(str(db_path), timeout=1.0)
    try:
        conn.execute("BEGIN EXCLUSIVE")
        conn.rollback()
    except sqlite3.OperationalError as e:
        raise BackupError(
            f"治理库正在被使用（{e}）：请先停止 moss serve / daemon 再恢复，或 --force 覆盖锁定检测") from e
    finally:
        conn.close()


def restore_backup(backup_dir: Path | str, *, data_dir: Path | None = None,
                   force: bool = False, dry_run: bool = False,
                   actor: str = "system") -> dict:
    """校验 → 落库 → 向前迁移 → sanity。dry_run 只校验与报告，不碰目标。

    force：目标已有库时不询问直接覆盖；且跳过「库被占用」探测（调用方自担）。
    返回报告：problems=[]、迁移前后代数、清单计数 vs 恢复后计数。
    """
    from moss.config import get_config
    backup_dir = Path(backup_dir)
    data_dir = Path(data_dir) if data_dir else get_config().data_path()
    problems, manifest = verify_backup(backup_dir)
    report: dict = {"backup": str(backup_dir), "problems": problems,
                    "manifest_created_at": manifest.get("created_at"),
                    "schema_backup": manifest.get("schema_version")}
    if problems:
        raise BackupError("备份校验失败，库未动：\n  " + "\n  ".join(problems))

    src_db = backup_dir / DB_FILE
    schema_before, _ = _db_facts(src_db)
    report["migrate"] = f"{schema_before} → {SCHEMA_VERSION}" if (
        schema_before is not None and schema_before != SCHEMA_VERSION) else "无需迁移"

    if dry_run:
        report["dry_run"] = True
        return report

    target_db = data_dir / DB_FILE
    if target_db.exists() and not force:
        raise BackupError(f"目标已有治理库 {target_db}——加 --force 覆盖")
    if not force:
        _assert_db_not_in_use(target_db)
    data_dir.mkdir(parents=True, exist_ok=True)

    # 落库：库先写临时名再原子替换；文件覆盖；目录整体换入
    tmp = data_dir / (DB_FILE + ".restore-tmp")
    shutil.copy2(src_db, tmp)
    for stale in (data_dir / (DB_FILE + "-wal"), data_dir / (DB_FILE + "-shm")):
        if stale.exists():
            stale.unlink()  # 旧 WAL 残留会污染恢复后的库
    os.replace(tmp, target_db)
    for name in BACKUP_FILES[1:]:
        p = backup_dir / name
        if p.exists():
            shutil.copy2(p, data_dir / name)
    for name in BACKUP_DIRS:
        src = backup_dir / name
        if src.is_dir():
            dst = data_dir / name
            if dst.exists():
                shutil.rmtree(dst)
            shutil.copytree(src, dst)

    # 向前迁移 + sanity（Storage 构造即 _migrate；load + reason_graph 可跑）
    storage = Storage(str(data_dir))
    graph = storage.load()
    try:
        from moss.owl_ontology import reason_graph
        reason_graph(graph)
        report["reason_graph"] = "ok"
    except Exception as e:  # noqa: BLE001 — sanity 失败要如实报，不吞
        report["reason_graph"] = f"failed: {e}"

    schema_after, counts_now = _db_facts(target_db)
    report["schema_after"] = schema_after
    report["counts_manifest"] = manifest.get("counts", {})
    report["counts_now"] = counts_now
    report["counts_match"] = all(
        manifest["counts"].get(t) == counts_now.get(t)
        for t in manifest.get("counts", {}) if manifest["counts"].get(t) is not None)

    # 恢复本身是一次整体变更：记一行审计（actor=执行恢复的 CLI 主体）
    conn = storage._connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            storage.write_audit(conn, [{
                "entity_type": "system", "entity_id": "workspace", "field": "*",
                "old_value": None,
                "new_value": json.dumps({"restored_from": str(backup_dir),
                                         "manifest_created_at": manifest.get("created_at"),
                                         "schema": f"{schema_before}→{schema_after}"},
                                        ensure_ascii=False),
                "reason": "restore", "actor": actor, "source": "cli",
                "correlation": f"restore-{_now().strftime('%Y%m%d%H%M%S')}",
            }])
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
    finally:
        conn.close()
    return report
