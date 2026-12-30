"""M4 #9 规则外置到 DSL（研发方案 docs/研发方案/子方案/M4-治理内核演进.md D2）。

覆盖：与外置前 Python 逻辑的**全分支等价**（决策状态 × 负责人 × 截止 × 风险 × 进展）、
无规则命中报错不静默、结构校验（重名 / 同条件重复 / 非法 then / 缺 priority 组）、
改规则顺序即改判定结果（证明规则真的在 DSL 里）、stale 规则、computed 桥接存在。
"""
from datetime import datetime, timedelta

import pytest

from moss.models import (
    Decision,
    GovernanceGraph,
    Update,
    aware,
    compute_is_due_soon,
    compute_is_stale_raw,
    compute_priority,
    decision_is_stale,
)
from moss.ontorepo import params as P
from moss.ontorepo import rules as R
from moss.ontorepo.loader import default_dsl_path, load_model

NOW = aware(datetime(2026, 12, 27, 9, 0, 0))


def _legacy_priority(d, graph, now):
    """外置前的 compute_priority（逐字保留，作等价基准）。"""
    deadline = aware(d.deadline)
    has_update = graph is not None and any(u.decision_id == d.id for u in graph.updates)
    has_owner, has_deadline = bool(d.owner), bool(d.deadline)
    governed = has_owner and has_deadline and has_update
    if d.status == "DONE":
        return "P4"
    if governed:
        if deadline and (deadline - now).days <= 7 and d.risk_level == "HIGH":
            return "P0"
        return "P1"
    if has_owner and has_deadline:
        return "P2"
    if has_owner:
        return "P3"
    return "P4"


def test_rules_equivalent_to_legacy_matrix():
    """全分支等价：外置到 DSL 的规则与原 Python 判定逐项一致。"""
    n = 0
    for status in ("OPEN", "BLOCKED", "RUNNING", "DONE"):
        for owner in (None, "张三"):
            for deadline in (None, NOW + timedelta(days=2), NOW + timedelta(days=10), NOW - timedelta(days=1)):
                for risk in ("HIGH", "LOW"):
                    for with_update in (False, True):
                        d = Decision(id=f"d{n}", title="t", status=status, owner=owner,
                                     deadline=deadline, risk_level=risk,
                                     last_update_at=NOW - timedelta(days=1))
                        g = GovernanceGraph(decisions={d.id: d})
                        if with_update:
                            g.updates.append(Update(id=f"u{n}", decision_id=d.id, content="x",
                                                    created_at=NOW - timedelta(hours=1)))
                        assert compute_priority(d, g, now=NOW) == _legacy_priority(d, g, NOW), (status, owner, deadline, risk, with_update)
                        assert compute_priority(d, None, now=NOW) == _legacy_priority(d, None, NOW)
                        n += 1
    assert n == 128   # 4 状态 × 2 负责人 × 4 截止 × 2 风险 × 2 有无进展


def test_no_matching_rule_raises_not_silent(monkeypatch):
    d = Decision(id="x", title="t", status="OPEN")
    _, derived = R._load()
    only_done = dict(derived, priority=[(R._parse_expr({"type": "value", "property": "hasStatus", "value": "DONE"}), "P4", "done")])
    monkeypatch.setattr(R, "_load", lambda path=None: ({}, only_done))
    with pytest.raises(R.RuleError, match="无规则命中"):
        compute_priority(d, None, now=NOW)


def test_validate_rules_structural_checks(tmp_path):
    src = default_dsl_path().read_text(encoding="utf-8")
    base = load_model()

    def model_with(rules):
        data = base.model_dump(by_alias=True, exclude_none=True)
        data["rules"] = rules
        from moss.ontorepo.model import OntologyModel
        return OntologyModel.model_validate(data)

    ok = model_with({"priority": [{"name": "a", "when": {"type": "class", "name": "Decision"}, "then": "P4"}]})
    assert R.validate_rules(ok) == []
    dup_name = model_with({"priority": [
        {"name": "a", "when": {"type": "class", "name": "Decision"}, "then": "P4"},
        {"name": "a", "when": {"type": "value", "property": "hasStatus", "value": "DONE"}, "then": "P4"}]})
    assert any("规则名重复" in p for p in R.validate_rules(dup_name))
    dup_cond = model_with({"priority": [
        {"name": "a", "when": {"type": "class", "name": "Decision"}, "then": "P4"},
        {"name": "b", "when": {"type": "class", "name": "Decision"}, "then": "P3"}]})
    assert any("条件完全相同" in p for p in R.validate_rules(dup_cond))
    bad_then = model_with({"priority": [{"name": "a", "when": {"type": "class", "name": "Decision"}, "then": "P9"}]})
    assert any("then=" in p for p in R.validate_rules(bad_then))
    missing = model_with({"stale": []})
    assert any("rules.priority 缺失" in p for p in R.validate_rules(missing))
    unknown_group = model_with({"priority": [{"name": "a", "when": {"type": "class", "name": "Decision"}, "then": "P4"}], "magic": []})
    assert any("未知规则组" in p for p in R.validate_rules(unknown_group))
    # loader 层：规则缺陷 → moss onto validate 失败（then 非法值由 validate_rules 拦）
    from moss.ontorepo.loader import OntologyValidationError
    from moss.ontorepo.loader import load_model as lm
    bad_file = tmp_path / "bad.onto.yaml"
    bad_file.write_text(src.replace("then: P3}", "then: P3X}"), encoding="utf-8")
    with pytest.raises(OntologyValidationError, match="规则表校验失败"):
        lm(bad_file)


def test_changing_rule_order_in_dsl_changes_result(tmp_path, monkeypatch):
    """证明规则真的在 DSL 里：把 owned 挪到 owned_dated 之前 → 有主有截止的决策从 P2 变 P3。"""
    d = Decision(id="x", title="t", owner="张三", deadline=NOW + timedelta(days=30))
    assert compute_priority(d, None, now=NOW) == "P2"
    src = default_dsl_path().read_text(encoding="utf-8")
    owned_dated = "    - {name: owned_dated, when: {type: and, operands: [\n          {type: some, property: hasOwner,    filler: {datatype: string}},\n          {type: some, property: hasDeadline, filler: {datatype: string}}]}, then: P2}\n"
    owned = "    - {name: owned,       when: {type: some, property: hasOwner, filler: {datatype: string}}, then: P3}\n"
    assert src.count(owned_dated) == 1 and src.count(owned) == 1
    swapped = src.replace(owned_dated + owned, owned + owned_dated)
    p = tmp_path / "swapped.onto.yaml"
    p.write_text(swapped, encoding="utf-8")
    monkeypatch.setattr(R, "_load", lambda path=None: _load_at(p))
    assert compute_priority(d, None, now=NOW) == "P3"                  # 同一决策、同一代码，只因 DSL 顺序变了


def _load_at(path):
    # 直接走真实加载（绕开 monkeypatch 后的自身引用）
    R.reset_cache()
    from moss.ontorepo import loader as L
    model = L.load_model(path)
    rules = model.rules
    defined = {dc.name: dc for dc in model.defined_classes}
    derived = {"priority": [(R._parse_expr(r["when"]), r["then"], r["name"]) for r in rules["priority"]],
               "stale": [(R._parse_expr(r["when"]), r["then"], r["name"]) for r in rules["stale"]],
               "binding": model.abox_binding, "defined": defined}
    return (model, derived)


def test_stale_rule_respects_done_and_params(monkeypatch):
    old = NOW - timedelta(days=4)
    assert decision_is_stale(Decision(id="a", title="t", owner="x", status="OPEN", last_update_at=old), None, NOW) is False
    assert decision_is_stale(Decision(id="a", title="t", owner="x", status="DONE", last_update_at=old), None, NOW) is False
    monkeypatch.setenv("DEBUG", "true")
    monkeypatch.setenv("MOSS_PARAM_STALE_DAYS", "3")
    assert decision_is_stale(Decision(id="a", title="t", owner="x", status="OPEN", last_update_at=old), None, NOW) is True
    assert decision_is_stale(Decision(id="a", title="t", owner="x", status="DONE", last_update_at=old), None, NOW) is False


def test_computed_bridges_declared_end_to_end():
    from moss.models import COMPUTED_BINDINGS
    model = load_model()
    for prop, fn in (("isDueSoon", "compute_is_due_soon"), ("isStaleRaw", "compute_is_stale_raw")):
        assert any(p.name == prop for p in model.properties.data)       # DSL properties.data
        assert model.abox_binding[prop].computed == fn                   # abox_binding(computed)
        assert fn in COMPUTED_BINDINGS                                    # models 映射
        assert callable(globals()[fn])
    d = Decision(id="a", title="t", deadline=NOW + timedelta(days=10))
    assert compute_is_due_soon(d, None, NOW) is False                    # 缺省 7 天
    assert compute_is_stale_raw(Decision(id="a", title="t", last_update_at=NOW - timedelta(days=7)), None, NOW) is True
    P.reset_cache()
