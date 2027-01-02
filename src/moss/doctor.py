"""一次性体检（研发方案 M5 #37，P1）：`moss doctor`。

逐项输出 ✓ / ! / ✗：! = 降级（可用但形式化 / 抽取能力受损，预期态），
✗ = 故障（不可用或需要人处理）。任一 ✗ → 非零退出（供安装脚本 / 巡检判定）。
检查只读：不改库、不触发迁移（Storage 构造的 _init_db 除外——它本来就在每次
启动时跑）。
"""

import os
import shutil
from dataclasses import dataclass
from pathlib import Path

from moss import __version__
from moss.storage import SCHEMA_VERSION, Storage


@dataclass
class Check:
    name: str
    status: str          # "ok" | "warn" | "fail"
    detail: str


def _free_gb(path: Path) -> float:
    return shutil.disk_usage(str(path)).free / (1 << 30)


def run_checks() -> list[Check]:
    from moss.config import get_config
    from moss.models import now as _now
    checks: list[Check] = []
    cfg = get_config()
    data = cfg.data_path()

    # 版本 / 时区
    checks.append(Check("version", "ok", f"moss {__version__} · schema 常量 {SCHEMA_VERSION}"))
    checks.append(Check("timezone", "ok", f"{cfg.tz} · now {_now().isoformat(timespec='seconds')}"))

    # 工作区与数据目录可写
    try:
        data.mkdir(parents=True, exist_ok=True)
        probe = data / ".doctor-probe"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        checks.append(Check("data_dir", "ok", f"{data} 可写"))
    except Exception as e:
        checks.append(Check("data_dir", "fail", f"{data} 不可写：{e}"))
        return checks  # 后续检查都依赖它

    # 磁盘
    free = _free_gb(data)
    if free < 0.5:
        checks.append(Check("disk", "fail", f"剩余 {free:.1f} GB（< 0.5 GB）"))
    elif free < 2:
        checks.append(Check("disk", "warn", f"剩余 {free:.1f} GB（< 2 GB）"))
    else:
        checks.append(Check("disk", "ok", f"剩余 {free:.1f} GB"))

    # DB
    db = data / "governance.db"
    try:
        st = Storage(str(data))
        conn = st._connect()
        try:
            n_dec = conn.execute("SELECT COUNT(*) FROM decisions").fetchone()[0]
            row = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
            sv = int(row[0]) if row else None
        finally:
            conn.close()
        if sv is not None and sv < SCHEMA_VERSION:
            checks.append(Check("database", "warn", f"可读 · {n_dec} 决策 · schema {sv}（下次写事务自动升到 {SCHEMA_VERSION}）"))
        else:
            checks.append(Check("database", "ok", f"可读 · {n_dec} 决策 · schema {sv}"))
    except Exception as e:
        checks.append(Check("database", "fail", f"{db} 不可读：{e}"))
        return checks

    # 审计链
    try:
        ok, msg = Storage(str(data)).verify_audit()
        checks.append(Check("audit_chain", "ok" if ok else "fail", msg))
    except Exception as e:
        checks.append(Check("audit_chain", "fail", f"无法校验：{e}"))

    # Java / 推理路径
    java = shutil.which("java")
    try:
        from moss.owl_ontology import reasoner_stats
        rs = reasoner_stats()
        mode = rs.get("reasoner_mode")
    except Exception:
        mode = "HermiT" if java else "Python-Fallback"
    if java:
        checks.append(Check("reasoner", "ok", f"HermiT（java: {java[:40]}）· mode={mode}"))
    else:
        checks.append(Check("reasoner", "warn", "无 Java → Python-Fallback（分类语义一致，形式化保证降级）"))

    # LLM：先过出网守卫语义（deny 档公网 URL 在 serve 启动即拒），再探可达
    prof, eg = cfg.llm.profile, cfg.llm.egress
    host = ""
    try:
        from urllib.parse import urlparse
        host = urlparse(cfg.llm.api_url).hostname or ""
    except Exception:
        pass
    try:
        from moss.llm_client import LLMClient
        reachable = LLMClient(timeout=5.0).is_available()
        checks.append(Check("llm", "ok" if reachable else "warn",
                            f"{prof} 档 · {host} · egress={eg} · " + ("可达" if reachable else "不可达（抽取停止，治理库不受影响）")))
    except SystemExit as e:  # 守卫拒绝：这是配置错误，不是降级
        checks.append(Check("llm", "fail", f"{prof} 档 · {host} · egress={eg} · 出网守卫拒绝：{e}"))
    except Exception as e:
        checks.append(Check("llm", "warn", f"{prof} 档 · {host} · egress={eg} · 探测失败：{e}"))

    # 现场演示卫生（客户现场实测暴露的两类风险）
    proxies = [k for k in ("http_proxy", "https_proxy", "all_proxy",
                           "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY") if os.environ.get(k)]
    if proxies:
        checks.append(Check("demo_hygiene", "warn",
                            f"检测到代理环境变量 {proxies}——代理可能剥离 Authorization 头（实测 401）"
                            f"或要求 socksio；LLM 不可达时先 unset 再试"))
    if getattr(cfg.app, "host", "") in ("0.0.0.0", "::") and not os.environ.get("MOSS_API_TOKEN"):
        checks.append(Check("demo_hygiene", "warn",
                            "moss serve 绑定 0.0.0.0 且未设 MOSS_API_TOKEN——同一局域网任何人可读写；"
                            "客户现场务必设置令牌"))

    # 技能与待确认
    try:
        from moss.skills import SKILL_REGISTRY, active_skill_names
        checks.append(Check("skills", "ok", f"已加载 {len(SKILL_REGISTRY)} 个 · 激活 {len(active_skill_names())} 个"))
    except Exception as e:
        checks.append(Check("skills", "warn", f"无法读取技能注册表：{e}"))
    try:
        from moss import review as _review
        n = _review.count_pending(Storage(str(data)), "pending")
        checks.append(Check("inbox", "ok" if n == 0 else "warn", f"{n} 条抽取待确认（人不点头，图不变）"))
    except Exception as e:
        checks.append(Check("inbox", "warn", f"无法读取待确认队列：{e}"))
    return checks


def exit_code(checks: list[Check]) -> int:
    return 1 if any(c.status == "fail" for c in checks) else 0


def render(checks: list[Check]) -> str:
    icon = {"ok": "✓", "warn": "!", "fail": "✗"}
    width = max(len(c.name) for c in checks) if checks else 0
    lines = [f"  {icon[c.status]} {c.name.ljust(width)}  {c.detail}" for c in checks]
    fails = sum(c.status == "fail" for c in checks)
    warns = sum(c.status == "warn" for c in checks)
    lines.append("")
    lines.append(f"  结论：{'✗ ' + str(fails) + ' 项故障' if fails else '✓ 无故障'}"
                 + (f" · ! {warns} 项降级（预期态，见运维手册）" if warns else ""))
    return "\n".join(lines)
