"""过程式规则评估（研发方案 M4 #9，P1）：优先级 / 停滞判定从代码外置到 DSL ``rules``。

- 规则条件是本体表达式（``class / and / or / not / some / value``），由 ``cwa.evaluate``
  求值——与定义类同一个闭世界求值器；``{type: class, name: GovernedDecision}`` 直接引用
  定义类。时间语义经 computed 布尔属性桥接（``isDueSoon`` / ``isStaleRaw``，阈值来自
  ``params``）。
- 组内「首条命中即返回」。``priority`` 组无规则命中 → 抛错（不静默给 P4）：
  规则表漏了一种状态是本体缺陷，必须暴露。
- 两套推理路径（HermiT 的 computed 绑定 / Python fallback）都经 ``evaluate_priority``
  ——单源不漂移（`test_hermit_matches_fallback` 守护）。
- 结构校验（``validate_rules``）：组内规则名重复、条件完全相同的重复、``then`` 非法值。
  不做蕴含判定（OWL 表达式包含判定代价高）。
"""

from datetime import datetime
from typing import Any

from .model import OntologyModel

PRIORITIES = ("P0", "P1", "P2", "P3", "P4")
GROUPS = ("priority", "stale")

_model_cache: tuple | None = None     # (mtime_ns, size, path, model, derived)


class RuleError(ValueError):
    """规则表缺陷（结构校验失败或无规则命中）。"""


# ── 结构校验 ─────────────────────────────────────────────────


def validate_rules(model: OntologyModel) -> list[str]:
    """返回问题列表（空 = 通过）。由 loader 在加载时调用——`moss onto validate` 即覆盖。"""
    problems: list[str] = []
    rules = model.rules
    if isinstance(rules, list):
        if rules:
            problems.append("rules 应为映射（组名 → 规则列表），而非列表")
        return problems
    for group in rules:
        if group not in GROUPS:
            problems.append(f"未知规则组 {group!r}；可用：{list(GROUPS)}")
    for group in GROUPS:
        items = (rules.get(group) if isinstance(rules, dict) else None) or []
        names: set[str] = set()
        conds: dict[str, object] = {}
        for i, rule in enumerate(items):
            if not isinstance(rule, dict) or "when" not in rule or "then" not in rule or "name" not in rule:
                problems.append(f"rules.{group}[{i}] 需含 name / when / then")
                continue
            name = str(rule["name"])
            if name in names:
                problems.append(f"rules.{group}: 规则名重复 {name!r}")
            names.add(name)
            key = repr(rule["when"])
            if key in conds:
                problems.append(f"rules.{group}: 条件完全相同的重复规则 {conds[key]!r} / {name!r}（后者永不命中）")
            conds[key] = name
            if group == "priority" and rule["then"] not in PRIORITIES:
                problems.append(f"rules.{group}.{name}: then={rule['then']!r} 非法；可用 {PRIORITIES}")
            if group == "stale" and not isinstance(rule["then"], bool):
                problems.append(f"rules.{group}.{name}: then 应为布尔")
    if isinstance(rules, dict) and not rules.get("priority"):
        problems.append("rules.priority 缺失：优先级判定无规则可用")
    return problems


# ── 加载（按 DSL 文件指纹缓存）──────────────────────────────


def _load(path=None):
    global _model_cache
    from .loader import default_dsl_path, load_model
    p = path or default_dsl_path()
    try:
        st = p.stat()
        sig = (st.st_mtime_ns, st.st_size, str(p))
    except OSError:
        sig = (None, None, str(p))
    if _model_cache and _model_cache[0] == sig:
        return _model_cache[1]
    model = load_model(p)
    problems = validate_rules(model)
    if problems:
        raise RuleError("规则表结构校验失败：\n  " + "\n  ".join(problems))
    rules = model.rules if isinstance(model.rules, dict) else {}
    defined = {dc.name: dc for dc in model.defined_classes}
    derived = {
        "priority": [(_parse_expr(r["when"]), r["then"], r["name"]) for r in rules.get("priority", [])],
        "stale": [(_parse_expr(r["when"]), r["then"], r["name"]) for r in rules.get("stale", [])],
        "binding": model.abox_binding,
        "defined": defined,
    }
    _model_cache = (sig, (model, derived))
    return _model_cache[1]


def _parse_expr(raw: Any):
    from .model import Expr
    return raw if isinstance(raw, Expr) else Expr.model_validate(raw)


def reset_cache() -> None:
    global _model_cache
    _model_cache = None


# ── 评估 ─────────────────────────────────────────────────────


def _graph_or_empty(graph):
    if graph is not None:
        return graph
    from moss.models import GovernanceGraph
    return GovernanceGraph()


def evaluate_group(group: str, subject, graph, now: datetime | None, default=None):
    """首条命中返回其 then；全不命中返回 default（None 时抛 RuleError）。"""
    from .cwa import evaluate
    _, d = _load()
    g = _graph_or_empty(graph)
    for when, then, _name in d[group]:
        if evaluate(when, subject, g, d["binding"], defined=d["defined"], now=now):
            return then
    if default is not None:
        return default
    raise RuleError(
        f"rules.{group} 无规则命中：{type(subject).__name__} {getattr(subject, 'id', '?')} "
        f"（status={getattr(subject, 'status', '?')} owner={getattr(subject, 'owner', '?')!r} "
        f"deadline={getattr(subject, 'deadline', '?')}）——规则表漏了这种状态，是本体缺陷")


def evaluate_priority(decision, graph, now: datetime | None) -> str:
    return evaluate_group("priority", decision, graph, now)


def evaluate_stale(decision, graph, now: datetime | None) -> bool:
    return bool(evaluate_group("stale", decision, graph, now, default=False))
