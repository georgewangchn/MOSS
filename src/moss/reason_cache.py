"""推理结果缓存（研发方案 M4 #10，P1）。

驾驶舱每 5 s 轮询 `/api/dashboard`，每次都重跑 `reason_graph`（HermiT 还要拉 JVM）。
治理图的语义只随「决策字段 / 进展更新 / 当前时间（分钟级）」变化——其余字段
（progress 微调之外的展示字段）变动不影响分类。指纹命中即返回上次结果（深拷贝，
防调用方污染）；写操作不需显式清缓存——指纹自然变化。

指纹项：id / owner / deadline / status / risk_level / last_update_at / owner_role /
domain / department / depends_on + 每条更新的 (decision_id, created_at) + now 的分钟桶
（时间语义类 overdue / due_soon 随 now 漂移，分钟粒度足够）。
"""

import copy
import hashlib
from datetime import datetime

from moss.models import aware

_cache: dict = {}          # scope_key → (fingerprint, results)
_MAX_ENTRIES = 16          # 按范围键（租户 / 原型 / 范围指纹）各一项，防无界增长


def graph_fingerprint(graph, now: datetime | None = None) -> str:
    h = hashlib.blake2b(digest_size=16)
    n = aware(now) if now is not None else None
    now = n if n is not None else datetime.now().astimezone()
    for d in sorted(graph.decisions.values(), key=lambda d: d.id):
        h.update(f"{d.id}|{d.owner}|{d.deadline}|{d.status}|{d.risk_level}|{d.last_update_at}"
                 f"|{d.owner_role}|{d.domain}|{d.department}|{d.depends_on}|{d.issue_id}\n".encode())
    for u in sorted(graph.updates, key=lambda u: (u.decision_id, u.id)):
        h.update(f"u{u.decision_id}|{u.created_at}\n".encode())
    for iid, i in sorted(graph.issues.items()):
        h.update(f"i{iid}|{i.severity}\n".encode())
    h.update(now.strftime("%Y%m%d%H%M").encode())      # 分钟桶
    return h.hexdigest()


def scope_key(graph) -> str:
    """同一进程里不同范围（租户 / RBAC 裁剪）的图各有缓存项：用决策 id 集合做键。"""
    return hashlib.blake2b(",".join(sorted(graph.decisions)).encode(), digest_size=8).hexdigest()


def get(graph, now: datetime | None = None):
    hit = _cache.get(scope_key(graph))
    if hit and hit[0] == graph_fingerprint(graph, now):
        return copy.deepcopy(hit[1])
    return None


def put(graph, results, now: datetime | None = None) -> None:
    if len(_cache) >= _MAX_ENTRIES and scope_key(graph) not in _cache:
        _cache.pop(next(iter(_cache)))                  # 简单 FIFO 淘汰
    _cache[scope_key(graph)] = (graph_fingerprint(graph, now), copy.deepcopy(results))


def clear() -> None:
    _cache.clear()


def stats() -> dict:
    return {"entries": len(_cache)}
