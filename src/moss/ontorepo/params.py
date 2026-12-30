"""治理参数（研发方案 M4 #8，P1）：阈值从代码硬编码迁到本体 DSL 的 ``params`` 段。

合并顺序（前者被后者覆盖）：
  1. 代码缺省 ``DEFAULTS``（DSL 缺段 / 缺键时的兜底）
  2. DSL ``params:``（受 ``moss onto`` 版本化治理；改动经 ``moss onto diff`` 判 non-breaking）
  3. 环境变量 ``MOSS_PARAM_<NAME>``——**仅 ``DEBUG=true`` 生效**：生产以 DSL 为准，
     不允许绕过版本化治理改阈值；本地调试可临时覆盖。

两套推理路径（HermiT computed 绑定与 Python fallback）都经 ``get_params()`` 读同一份，
双路径不漂移。缓存按 DSL 文件 (mtime, size) 与环境键失效。
"""

import os
from pathlib import Path
from typing import Any

DEFAULTS: dict[str, int] = {
    "p0_window_days": 7,
    "stale_days": 7,
    "poll_interval_s": 5,
}

_cache_key: tuple | None = None   # (path, mtime_ns, size, debug, env_overrides)
_cache: dict[str, Any] = {}


def _dsl_params(path: Path | None) -> dict:
    try:
        from moss.ontorepo.loader import load_model
        return dict(load_model(path).params or {})
    except Exception:
        return {}  # DSL 不可用：退代码缺省（治理判定不因配置缺失停摆）


def _debug() -> bool:
    return os.getenv("DEBUG", "").strip().lower() in ("1", "true", "yes", "on")


def _env_overrides() -> dict[str, str]:
    out: dict[str, str] = {}
    if not _debug():
        return out
    for k in DEFAULTS:
        v = os.getenv("MOSS_PARAM_" + k.upper())
        if v not in (None, ""):
            out[k] = v
    return out


def _coerce(name: str, raw: Any) -> int:
    try:
        v = int(raw)
    except (TypeError, ValueError):
        raise ValueError(f"治理参数 {name}={raw!r} 不是整数") from None
    if v <= 0:
        raise ValueError(f"治理参数 {name}={v} 必须为正整数")
    return v


def get_params(path: Path | None = None, refresh: bool = False) -> dict[str, int]:
    """返回合并后的治理参数（正整数）。未知键（非 DEFAULTS）忽略并告警。"""
    global _cache_key, _cache
    key: tuple[Any, ...]
    from moss.ontorepo.loader import default_dsl_path
    p = Path(path) if path else default_dsl_path()
    try:
        stat = p.stat()
        key = (str(p), stat.st_mtime_ns, stat.st_size, _debug(), tuple(sorted(_env_overrides().items())))
    except OSError:
        key = (str(p), None, None, _debug(), tuple(sorted(_env_overrides().items())))
    if not refresh and key == _cache_key:
        return dict(_cache)

    merged: dict[str, Any] = dict(DEFAULTS)
    merged.update(_dsl_params(p))
    merged.update(_env_overrides())
    unknown = sorted(set(merged) - set(DEFAULTS))
    if unknown:
        import logging
        logging.getLogger("moss.params").warning("DSL params 含未知键（忽略）：%s；可用：%s", unknown, sorted(DEFAULTS))
    _cache = {k: _coerce(k, v) for k, v in merged.items() if k in DEFAULTS}
    _cache_key = key
    return dict(_cache)


def reset_cache() -> None:
    global _cache_key
    _cache_key = None
