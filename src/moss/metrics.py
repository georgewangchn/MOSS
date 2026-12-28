"""进程内指标（研发方案 M5 #37，P1）。

零依赖：计数器 / 直方图在内存里，按 Prometheus 文本格式手写渲染——
不引入 prometheus_client（降级矩阵：可选依赖一律不新增必装项）。

语义边界：指标是 **serve 进程** 的（CLI 进程退出即丢）。因此
- 计数器 / 直方图只记录 serve 进程里发生的事（HTTP 耗时、抽取结果、推理耗时）；
- 图的规模（决策按状态、议题按严重度、待确认、审计行）在抓取时从库里的
  **当前状态** 算 gauge，不靠累计——重启不归零、与 `moss status` 一致。
"""

import threading
import time
from collections import defaultdict, deque
from contextlib import contextmanager
from typing import Iterable

_LOCK = threading.RLock()
_counters: dict = defaultdict(lambda: defaultdict(float))   # name -> {(k, v): value}
_histograms: dict = defaultdict(lambda: defaultdict(lambda: deque(maxlen=2048)))  # name -> {(k, v): [seconds]}

REASON_BUCKETS = (0.01, 0.05, 0.1, 0.5, 1.0, 2.0, 5.0)
HTTP_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5)
EXTRACTION_BUCKETS = (0.5, 1, 2, 5, 10, 30, 60)

_HISTOGRAM_BUCKETS = {
    "moss_reason_seconds": REASON_BUCKETS,
    "moss_http_request_duration_seconds": HTTP_BUCKETS,
    "moss_extraction_seconds": EXTRACTION_BUCKETS,
}


def reset() -> None:
    """清空（测试用）。"""
    with _LOCK:
        _counters.clear()
        _histograms.clear()


def _key(labels: dict | None) -> tuple:
    return tuple(sorted((k, str(v)) for k, v in (labels or {}).items()))


def inc(name: str, labels: dict | None = None, value: float = 1) -> None:
    with _LOCK:
        _counters[name][_key(labels)] += value


def observe(name: str, labels: dict | None, seconds: float) -> None:
    with _LOCK:
        _histograms[name][_key(labels)].append(float(seconds))


@contextmanager
def timed(name: str, labels: dict | None = None):
    """with timed("moss_reason_seconds", {"path": "python"}): ..."""
    t0 = time.perf_counter()
    try:
        yield
    finally:
        observe(name, labels, time.perf_counter() - t0)


def _esc(v) -> str:
    return str(v).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _render_labels(labels) -> str:
    """接受 ((k, v), ...) 或单个 (k, v)；空 → 无标签。"""
    items = list(labels or ())
    if items and isinstance(items[0], str):   # 单个 (k, v)
        items = [tuple(items)]
    if not items:
        return ""
    return "{" + ",".join(f'{k}="{_esc(v)}"' for k, v in items) + "}"


def _render_histogram(name: str, series: dict, buckets: tuple) -> list[str]:
    lines = [f"# TYPE {name} histogram"]
    for key, obs in sorted(series.items()):
        base = dict(key)
        for le in buckets:
            count = sum(1 for x in obs if x <= le)
            lbl = dict(base, le=str(le))
            lines.append(f"{name}_bucket{_render_labels(lbl.items())} {count}")
        lines.append(f"{name}_bucket{_render_labels(dict(base, le='+Inf').items())} {len(obs)}")
        lines.append(f"{name}_sum{_render_labels(base.items())} {sum(obs):.6f}")
        lines.append(f"{name}_count{_render_labels(base.items())} {len(obs)}")
    return lines


def render(extra_gauges: dict | None = None) -> str:
    """渲染 Prometheus 文本。extra_gauges: {name: {(k, v): value}} 追加的 gauge。"""
    return _render(extra_gauges or {})


def _render(extra_gauges: dict) -> str:
    out: list[str] = ["# MOSS metrics (process-local counters/histograms; graph gauges from DB)"]
    with _LOCK:
        counters = {n: dict(s) for n, s in _counters.items()}
        hists = {n: {k: list(v) for k, v in s.items()} for n, s in _histograms.items()}
    for name in sorted(counters):
        out.append(f"# TYPE {name} counter")
        for key, val in sorted(counters[name].items()):
            out.append(f"{name}{_render_labels(key)} {val:g}")
    for name in sorted(hists):
        if not hists[name]:
            continue
        out += _render_histogram(name, hists[name], _HISTOGRAM_BUCKETS.get(name, REASON_BUCKETS))
    for name in sorted(extra_gauges):
        out.append(f"# TYPE {name} gauge")
        for key, val in sorted(extra_gauges[name].items()):
            out.append(f"{name}{_render_labels(key)} {val:g}")
    return "\n".join(out) + "\n"


def collect_graph_gauges() -> dict:
    """从库的当前状态算图规模 gauge（与 moss status 口径一致）。DB 不可用 → 抓取错误标记。"""
    gauges: dict = defaultdict(dict)
    try:
        from moss.storage import Storage
        st = Storage()
        conn = st._connect()
        try:
            for status, n in conn.execute("SELECT status, COUNT(*) FROM decisions GROUP BY status"):
                gauges["moss_decisions_total"][("status", status or "OPEN")] = n
            for sev, n in conn.execute("SELECT severity, COUNT(*) FROM issues GROUP BY severity"):
                gauges["moss_issues_total"][("severity", sev or "MEDIUM")] = n
            for status, n in conn.execute("SELECT status, COUNT(*) FROM pending_extractions GROUP BY status"):
                gauges["moss_pending_extractions"][("status", status)] = n
            gauges["moss_updates_total"][()] = conn.execute("SELECT COUNT(*) FROM updates").fetchone()[0]
            gauges["moss_audit_rows_total"][()] = conn.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0]
            gauges["moss_users_total"][()] = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
            gauges["moss_schema_version"][()] = _schema_version(conn)
        finally:
            conn.close()
    except Exception:
        gauges["moss_scrape_error"][("component", "db")] = 1
    try:
        from moss.owl_ontology import reasoner_stats
        rs = reasoner_stats()
        gauges["moss_reasoner_successes_total"][("path", "hermit")] = rs.get("successes", 0)
        gauges["moss_reasoner_failures_total"][("path", "hermit")] = rs.get("failures", 0)
        gauges["moss_reasoner_java_available"][()] = 1 if rs.get("java_available") else 0
    except Exception:
        pass
    return gauges


def _schema_version(conn) -> int:
    try:
        row = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
        return int(row[0]) if row else 0
    except Exception:
        return 0
