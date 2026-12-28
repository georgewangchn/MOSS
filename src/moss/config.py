"""Configuration loading for MOSS.

Config resolution order (first match wins):
  1. MOSS_HOME env var (explicit override)
  2. ~/.moss/ (user home directory — default for pip-installed usage)
  3. ./.env in CWD (project-root mode for development)

This ensures the package works after `pip install` without relying on
__file__ paths inside site-packages.
"""

import os
from dataclasses import dataclass, field
from datetime import tzinfo
from pathlib import Path
from typing import Optional

from dotenv import load_dotenv

# ── Workspace resolution ──────────────────────────────────────


def _resolve_workspace() -> Path:
    """Resolve the MOSS workspace directory.

    Priority:
      1. MOSS_HOME env var
      2. ~/.moss/
      3. CWD (if .env exists here — dev mode)
    """
    # 1. Explicit override
    env_home = os.getenv("MOSS_HOME")
    if env_home:
        p = Path(env_home).expanduser().resolve()
        p.mkdir(parents=True, exist_ok=True)
        return p

    # 2. CWD has .env → dev mode (backward compatibility)
    cwd_env = Path.cwd() / ".env"
    if cwd_env.exists():
        return Path.cwd()

    # 3. Default: user home
    home = Path.home() / ".moss"
    home.mkdir(parents=True, exist_ok=True)
    return home


WORKSPACE: Path = _resolve_workspace()

# Load .env from workspace (if exists)
_ENV_PATH = WORKSPACE / ".env"
load_dotenv(_ENV_PATH)

# ── Timezone (MOSS_TZ) ────────────────────────────────────────

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover — Python < 3.9
    ZoneInfo = None

_TZ_CACHE: dict = {}


def get_tz(name: Optional[str] = None) -> tzinfo:
    """Resolve a timezone (cached). Default: Asia/Shanghai.

    Accepts 'UTC'/'GMT'/'Z' without zoneinfo; anything else goes through
    zoneinfo (Windows hosts may need `pip install tzdata`).
    """
    raw = (name or os.getenv("MOSS_TZ") or "Asia/Shanghai").strip()
    if raw.upper() in ("UTC", "GMT", "Z"):
        from datetime import timezone
        return timezone.utc
    if raw in _TZ_CACHE:
        return _TZ_CACHE[raw]
    if ZoneInfo is None:  # pragma: no cover
        raise RuntimeError("zoneinfo 不可用；请设置 MOSS_TZ=UTC")
    try:
        tz = ZoneInfo(raw)
    except Exception as e:
        raise RuntimeError(
            f"MOSS_TZ='{raw}' 无效：{e}。示例：Asia/Shanghai / UTC；"
            f"Windows 环境请 pip install tzdata"
        ) from e
    _TZ_CACHE[raw] = tz
    return tz



@dataclass
class LLMConfig:
    """LLM API configuration.

    profile（MOSS_LLM_PROFILE，缺省 ollama）决定默认 URL / 模型与出网策略；
    显式环境变量（LLM_API_URL / LLM_API_KEY / LLM_MODEL / MOSS_LLM_EGRESS）
    覆盖档默认值。deny 档下指向公网主机的 URL 在守卫处启动即拒（fail-closed，
    见 llm_client.assert_egress）。
    """
    api_url: str
    api_key: str
    model: str
    profile: str = "ollama"
    egress: str = "deny"
    allow_hosts: tuple = ()


# LLM 配置档（M5 #35）：档 → 默认 URL / 模型 / 出网
_LLM_PROFILES: dict = {
    # 本地 Ollama（缺省）：零外部依赖，受监管客户默认
    "ollama": {
        "api_url": "http://localhost:11434/v1/chat/completions",
        "api_key": "empty",
        "model": "qwen2.5:7b",
        "egress": "deny",
    },
    # 内网 vLLM：URL 必填（LLM_API_URL），模型客户指定
    "vllm": {
        "api_url": None,          # 必填：http://<内网主机>:8000/v1
        "api_key": "empty",
        "model": None,            # 必填：LLM_MODEL
        "egress": "deny",
    },
    # 云 API：URL / key / 模型客户填，允许出网
    "cloud": {
        "api_url": None,          # 必填
        "api_key": None,          # 必填
        "model": None,            # 必填
        "egress": "allow",
    },
}


def _load_llm_config() -> LLMConfig:
    """按档位 + 显式覆盖解析 LLM 配置（M5 #35）。"""
    profile = (os.getenv("MOSS_LLM_PROFILE") or "ollama").strip().lower()
    if profile not in _LLM_PROFILES:
        raise RuntimeError(
            f"MOSS_LLM_PROFILE='{profile}' 无效；可选：{sorted(_LLM_PROFILES)}"
        )
    d = _LLM_PROFILES[profile]

    api_url = os.getenv("LLM_API_URL") or d["api_url"]
    api_key = os.getenv("LLM_API_KEY") or d["api_key"]
    model = os.getenv("LLM_MODEL") or d["model"]
    missing = [
        n for n, v in (("LLM_API_URL", api_url), ("LLM_API_KEY", api_key), ("LLM_MODEL", model))
        if not v
    ]
    if missing:
        raise RuntimeError(
            f"MOSS_LLM_PROFILE={profile} 需要显式配置：{missing}（写入工作区 .env；"
            f"示例见 .env.example）"
        )
    # 归一：base 路径（以 /v1 结尾）补全 chat/completions
    if api_url.endswith("/v1"):
        api_url += "/chat/completions"

    egress = (os.getenv("MOSS_LLM_EGRESS") or d["egress"]).strip().lower()
    if egress not in ("allow", "deny"):
        raise RuntimeError("MOSS_LLM_EGRESS 只允许 allow / deny")

    allow_hosts = tuple(
        h.strip() for h in (os.getenv("MOSS_LLM_ALLOW_HOSTS") or "").split(",") if h.strip()
    )
    return LLMConfig(api_url=api_url, api_key=api_key, model=model,
                     profile=profile, egress=egress, allow_hosts=allow_hosts)


@dataclass
class AppConfig:
    """Application server configuration."""
    host: str
    port: int
    debug: bool


@dataclass
class Config:
    """Top-level configuration aggregating all settings."""
    llm: LLMConfig
    app: AppConfig
    workspace: Path = WORKSPACE
    data_dir: str = "data"
    # 典型公司原型（org 词汇表的行业上下文）：如 pharma / hospital / battery / internet-med。
    # 声明后行业特化定义类生效；None = 通用治理模式（行业类静默，岗位对齐仍可用通用层）。
    archetype: Optional[str] = None
    # 工作区时区（MOSS_TZ；缺省 Asia/Shanghai）。所有运行时时间戳按它取 aware 值。
    tz: tzinfo = field(default_factory=lambda: get_tz())

    def data_path(self) -> Path:
        """Resolve data directory under workspace."""
        p = Path(self.data_dir)
        if p.is_absolute():
            return p
        return self.workspace / p


_config_cache: Optional[Config] = None


def load_config() -> Config:
    """Load configuration from environment variables.

    Reads from .env in the resolved workspace, with sensible defaults
    that work out-of-the-box after pip install.
    """
    # LLM 配置：档位（MOSS_LLM_PROFILE）+ 显式覆盖（M5 #35）
    llm = _load_llm_config()

    app = AppConfig(
        host=os.getenv("APP_HOST", "0.0.0.0"),
        port=int(os.getenv("APP_PORT", "8000")),
        debug=os.getenv("DEBUG", "false").lower() in ("true", "1", "yes"),
    )

    cfg = Config(
        llm=llm,
        app=app,
        archetype=(os.getenv("MOSS_ARCHETYPE") or None),
        tz=get_tz(),
    )
    # Ensure data directory exists
    cfg.data_path().mkdir(parents=True, exist_ok=True)
    return cfg


def get_config() -> Config:
    """Get cached configuration (singleton pattern)."""
    global _config_cache
    if _config_cache is None:
        _config_cache = load_config()
    return _config_cache


def get_workspace() -> Path:
    """Return the resolved workspace directory."""
    return WORKSPACE
