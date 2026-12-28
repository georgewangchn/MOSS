"""日志配置（研发方案 M5 #37，P1）：`MOSS_LOG_JSON=true` 切结构化 JSON 行。

字段：ts（aware ISO）、level、module、tenant（M3 前恒 default）、correlation
（取自 Engine 审计上下文——同一事务的多条日志可按 correlation 聚合）、msg、
exc（有异常时）。文本模式（缺省）保持原样——CLI 可读性优先。

覆盖范围：走 logging 模块的输出（storage / skills / llm_client / server）。
agent_extractor 的进度打印是 CLI 交互输出而非日志，有意不纳入。
"""

import json
import logging
import os
import sys
from datetime import datetime


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        ts = datetime.fromtimestamp(record.created, tz=_tz()).isoformat(timespec="milliseconds")
        d = {
            "ts": ts,
            "level": record.levelname.lower(),
            "module": record.name,
            "tenant": "default",
            "correlation": _correlation(),
            "msg": record.getMessage(),
        }
        if record.exc_info:
            d["exc"] = self.formatException(record.exc_info)
        return json.dumps(d, ensure_ascii=False)


def _tz():
    try:
        from moss.config import get_tz
        return get_tz()
    except Exception:
        from datetime import timezone
        return timezone.utc


def _correlation():
    try:
        from moss.engine import _AUDIT_TLS
        ctx = getattr(_AUDIT_TLS, "ctx", None)
        return ctx.get("correlation") if ctx else None
    except Exception:
        return None


def json_enabled() -> bool:
    return os.getenv("MOSS_LOG_JSON", "").strip().lower() in ("1", "true", "yes", "on")


def setup_logging(json_mode: bool | None = None, level: str | None = None,
                  stream=None) -> logging.Handler:
    """配置 ``moss`` logger 的 handler（不碰 root——uvicorn / 第三方日志各行其是）。

    json_mode 缺省读 MOSS_LOG_JSON；返回已装 handler（测试可注入 stream）。
    """
    if json_mode is None:
        json_mode = json_enabled()
    stream = stream or sys.stderr
    moss_log = logging.getLogger("moss")
    moss_log.handlers.clear()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(JsonFormatter() if json_mode else logging.Formatter(
        "%(asctime)s %(levelname)s %(name)s: %(message)s"))
    moss_log.addHandler(handler)
    moss_log.setLevel((level or os.getenv("MOSS_LOG_LEVEL") or "INFO").upper())
    moss_log.propagate = False
    return handler
