"""Unified LLM client for MOSS.

Single entry point for all LLM calls (extractor, intent_agent, agent_extractor).
Supports Ollama (default, local) and any OpenAI-compatible endpoint.

This replaces the scattered httpx.Client / ChatOpenAI initialization
across extractor.py, intent_agent.py, and agent_extractor.py.

出网拦截（M5 #35）：``assert_egress()`` 在进程首次使用 LLM 前执行一次
（CLI serve/daemon/ingest/eval 启动时 + LLMClient 构造 + AgentExtractor 构造
都会触发）。MOSS_LLM_EGRESS=deny 时 LLM_API_URL 主机不在允许列表 →
SystemExit（fail-closed）。结果进程内缓存——运行中改环境不生效，需重启。
"""

import ipaddress
import json
import logging
import re
import time
from typing import Optional
from urllib.parse import urlparse

import httpx

from moss.config import get_config

_logger = logging.getLogger("moss.llm_client")


def _metrics():
    from moss import metrics
    return metrics


# ── 出网守卫（M5 #35）───────────────────────────────────────

# 无需配置即允许的本地主机
_LOCAL_HOSTS = {"localhost", "127.0.0.1", "0.0.0.0", "::1", "host.docker.internal"}

_egress_checked = False


def _is_private_ip(host: str) -> bool:
    try:
        return ipaddress.ip_address(host).is_private
    except ValueError:
        return False


def assert_egress() -> None:
    """LLM 出网守卫：deny 档下 URL 指向非本地/非允许主机 → SystemExit。

    幂等（进程内只真正检查一次）；检查不通过直接退出进程，消息给出
    当前档位、违规主机与允许列表——不静默降级到别的端点。
    """
    global _egress_checked
    if _egress_checked:
        return
    cfg = get_config()
    if cfg.llm.egress != "deny":
        _egress_checked = True
        return
    host = (urlparse(cfg.llm.api_url).hostname or "").lower()
    allow = _LOCAL_HOSTS | {h.lower() for h in cfg.llm.allow_hosts}
    if host in allow or host.endswith(".local") or _is_private_ip(host):
        _egress_checked = True
        return
    raise SystemExit(
        f"[EGRESS] MOSS_LLM_EGRESS=deny 但 LLM_API_URL 指向 {host}；"
        f"当前档 MOSS_LLM_PROFILE={cfg.llm.profile}。"
        f"允许：{sorted(allow)}（含 .local / 私网 IP）。"
        f"修正：改用本地模型（ollama/vllm 档），或把主机加入 MOSS_LLM_ALLOW_HOSTS，"
        f"或显式 MOSS_LLM_EGRESS=allow（需安全评审批准）。重启后生效。"
    )


class LLMClient:
    """Unified LLM client — works with Ollama, GLM, DeepSeek, OpenAI, etc.

    All endpoints that expose /v1/chat/completions are supported.
    Default config points to local Ollama (zero external dependency).
    """

    def __init__(self, api_url: Optional[str] = None, api_key: Optional[str] = None,
                 model: Optional[str] = None, timeout: float = 60.0):
        assert_egress()  # M5 #35：首次构造 LLM 客户端即执行出网守卫
        cfg = get_config()
        self.api_url = api_url or cfg.llm.api_url
        self.api_key = api_key or cfg.llm.api_key
        self.model = model or cfg.llm.model
        self.timeout = timeout
        try:
            self._client = httpx.Client(timeout=timeout)
        except (ImportError, ValueError) as e:    # socksio 缺失 / 不支持的代理 scheme
            # 客户内网常见 all_proxy=socks:// 且未装 socksio——裸 ImportError 会让 moss ingest
            # 当场 traceback（演示实测）。转成可读错误，交给调用方走 extract_error。
            raise RuntimeError(
                f"LLM HTTP 客户端初始化失败：{e}。"
                f"设了 SOCKS 代理（all_proxy/https_proxy=socks://）时需 pip install 'httpx[socks]'，"
                f"或在运行前 unset 代理环境变量。") from None
        self.last_finish_reason: str | None = None

    def chat(self, messages: list[dict], temperature: float = 0.1,
             max_tokens: int = 4096) -> str:
        """Send chat messages and return the assistant's text response."""
        payload = {
            "model": self.model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
        }
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }

        t0 = time.time()
        _logger.info("llm.call url=%s model=%s", self.api_url, self.model)
        response = self._client.post(self.api_url, json=payload, headers=headers)
        t1 = time.time()
        _logger.info("llm.response status=%s seconds=%.1f", response.status_code, t1 - t0)
        _metrics().observe("moss_extraction_seconds", {"result": "ok" if response.status_code < 400 else "failed"}, t1 - t0)
        _metrics().inc("moss_extraction_total", {"result": "ok" if response.status_code < 400 else "failed"})

        response.raise_for_status()
        data = response.json()
        choice = data["choices"][0]
        self.last_finish_reason = choice.get("finish_reason")
        self._last_content = choice["message"]["content"]
        return self._last_content

    def chat_json(self, messages: list[dict], temperature: float = 0.1,
                  max_tokens: int = 4096) -> dict:
        """Send chat messages and parse JSON from response.

        Strips markdown code fences and trailing commas before parsing.

        Raises RuntimeError when the model stopped on max_tokens (finish_reason=
        "length"): the JSON is necessarily truncated, and parsing it would
        silently yield nothing (演示实测：60 条决策的纪要 → 0 条).
        """
        self.chat(messages, temperature, max_tokens)
        if self.last_finish_reason == "length":
            raise RuntimeError(
                f"LLM 输出被截断（finish_reason=length，max_tokens={max_tokens}）：文档过长，"
                f"请分段摄入（moss ingest 已自动分块；仍失败请缩短文档）")
        return self._parse_json(self._last_content)

    @staticmethod
    def _parse_json(raw: str) -> dict:
        """Parse JSON from LLM response, handling common formatting issues."""
        cleaned = raw.strip().removeprefix("\ufeff")

        # Strip code fences
        lines = cleaned.split("\n")
        if lines and lines[0].strip().startswith(("```", "~~~")):
            lines = lines[1:]
        if lines and lines[-1].strip() in ("```", "~~~"):
            lines = lines[:-1]
        elif len(lines) >= 2 and lines[-1].strip().startswith(("```", "~~~")):
            lines = lines[:-1]
        cleaned = "\n".join(lines)

        # Fix trailing commas
        cleaned = re.sub(r",\s*([}\]])", r"\1", cleaned)

        try:
            return json.loads(cleaned)
        except json.JSONDecodeError:
            return {}

    def is_available(self) -> bool:
        """Quick check if the LLM endpoint is reachable."""
        try:
            # Simple health check — send a minimal request
            self._client.get(
                self.api_url.rsplit("/", 2)[0],  # base URL
                timeout=5.0,
            )
            return True
        except Exception:
            return False

    def close(self):
        self._client.close()

    def __del__(self):
        try:
            self._client.close()
        except Exception:
            pass
