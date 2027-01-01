from contextlib import contextmanager
from datetime import datetime
import json
import threading
import uuid
from typing import List, Optional, cast

from moss.models import (
    COMMITMENT_FIELDS,
    Assignment,
    Decision,
    DecisionStatus,
    GovernanceGraph,
    Issue,
    IssueSeverity,
    ParsedResult,
    RiskLevel,
    Update,
    as_str_list,
    aware,
    parse_dt,
)
from moss.models import now as _now
from moss.storage import RevConflict, Storage, TxScope


# Shared stop words for Chinese bigram matching
_STOP_WORDS = {
    "的", "了", "是", "在", "有", "和", "与", "对", "中", "为",
    "被", "不", "到", "也", "就", "要", "会", "能", "可以", "是否",
    "应该", "该", "此", "其", "需", "已", "将",
}


# ── 审计快照 / diff（M1 #18）──────────────────────────────────

# 进入审计的字段（last_update_at / rev / created_at 每写必变或派生，不记）
_AUDIT_FIELDS = {
    "decision": ("title", "owner", "owner_role", "domain", "department", "dependency",
                 "depends_on", "deadline", "status", "progress", "risk_level",
                 "issue_id", "field_sources", "goal", "acceptance_criteria",
                 "evidence_requirements", "constraints", "version"),
    "issue": ("title", "description", "severity"),
    "update": ("content", "progress", "risk", "source"),
}
_AUDIT_TLS = threading.local()


def _audit_json(v) -> str | None:
    """审计值统一 JSON 文本（None → SQL NULL）；datetime / 枚举可读化。"""
    if v is None:
        return None
    def _default(x):
        if isinstance(x, datetime):
            return x.isoformat()
        return getattr(x, "value", str(x))
    return json.dumps(v, ensure_ascii=False, default=_default, sort_keys=True)


def _audit_snapshot(graph: GovernanceGraph) -> dict:
    """{ (entity_type, entity_id): {field: json} } —— 全图可审计字段的平面快照。"""
    snap: dict = {}
    df, inf, uf = _AUDIT_FIELDS["decision"], _AUDIT_FIELDS["issue"], _AUDIT_FIELDS["update"]
    for did, d in graph.decisions.items():
        snap[("decision", did)] = {f: _audit_json(getattr(d, f)) for f in df}
    for iid, i in graph.issues.items():
        snap[("issue", iid)] = {f: _audit_json(getattr(i, f)) for f in inf}
    for u in graph.updates:
        snap[("update", u.id)] = {f: _audit_json(getattr(u, f)) for f in uf}
    return snap


def _audit_diff(before: dict, after: dict) -> list[dict]:
    """两张快照 → 审计行。创建 / 删除记 field='*'；修改按字段逐行 old/new。"""
    rows: list[dict] = []
    for key in sorted(set(before) | set(after), key=lambda k: (k[0], k[1])):
        etype, eid = key
        b, a = before.get(key), after.get(key)
        if b == a:
            continue
        if b is None:
            summary = json.dumps({f: json.loads(v) for f, v in a.items() if v is not None},
                                 ensure_ascii=False, sort_keys=True)
            rows.append({"entity_type": etype, "entity_id": eid, "field": "*",
                         "old_value": None, "new_value": summary})
        elif a is None:
            summary = json.dumps({f: json.loads(v) for f, v in b.items() if v is not None},
                                 ensure_ascii=False, sort_keys=True)
            rows.append({"entity_type": etype, "entity_id": eid, "field": "*",
                         "old_value": summary, "new_value": None})
        else:
            for f in _AUDIT_FIELDS[etype]:
                if b.get(f) != a.get(f):
                    rows.append({"entity_type": etype, "entity_id": eid, "field": f,
                                 "old_value": b.get(f), "new_value": a.get(f)})
    return rows


class GovernanceEngine:
    VALID_STATUSES = {"OPEN", "BLOCKED", "RUNNING", "DONE"}
    VALID_TRANSITIONS = {
        "OPEN": {"BLOCKED", "RUNNING", "DONE"},
        "BLOCKED": {"RUNNING", "DONE"},
        "RUNNING": {"BLOCKED", "DONE"},
        "DONE": set(),
    }

    def __init__(self, storage: Storage | None = None):
        self.storage = storage or Storage()
        self.graph = self.storage.load()

    # ── 事务与持久化（M1 #14/#17）────────────────────────────

    @contextmanager
    def transaction(self):
        """多步原子写作用域：with engine.transaction() as tx: engine.update_decision(..., tx=tx)。

        事务开始时把 self.graph 与库就地同步（对象身份不变），随后所有变更
        （含直接属性赋值）在事务退出时一次性 diff 持久化；任一步抛错整体回滚。
        注意：直接对 tx.graph 做属性赋值（不经 engine 写方法）时须自行置
        tx.dirty = True，否则事务空提交。
        """
        with self.storage.transaction(self.graph) as scope:
            yield scope

    def _mutating(self, fn, tx=None):
        """统一写路径：fn(scope) 在事务作用域内对 self.graph 变更。

        tx=None（默认）：自开自提交一个事务——CLI / Web 单步调用。
        tx 非空：并入外层事务（engine.transaction() 或 ingest 的整批原子性）。

        审计（M1 #18）：每个写方法在作用域内取「改前快照 → 执行 → 改后快照」
        diff，变更字段的 old/new 与业务写同事务写入 audit_log。嵌套写（如
        ingest 内部再调 create_decision）共享 scope 上的已审计快照——外层只
        diff 内层之后的新增改动，不重复记行。主体 / 来源 / 原因取自
        audit_context()（线程本地）；缺省 actor=system。
        """
        if tx is not None:
            result = self._run_audited(tx, fn)
            tx.dirty = True
            return result
        with self.transaction() as scope:
            result = self._run_audited(scope, fn)
            scope.dirty = True
            return result

    def _run_audited(self, scope, fn):
        # 基线取事务内「已审计到的快照」：同一事务里的兄弟写 / 嵌套写（ingest 内部
        # 再调 create_decision）各自推进它，外层只 diff 内层之后的新增改动——不重复记行
        base = scope.audit_snap
        pre = None if base is not None else _audit_snapshot(scope.graph)
        if scope.audit_initial is None:
            scope.audit_initial = pre  # M6：事务初始快照，整个事务只取一次（承诺版本递增基线）
        result = fn(scope)
        self._bump_commitment_versions(scope)  # M6：在 after 快照前递增，使 field=version 行入审计
        after = _audit_snapshot(scope.graph)
        origin = scope.audit_snap if scope.audit_snap is not None else pre
        rows = _audit_diff(origin, after)
        if rows:
            ctx = getattr(_AUDIT_TLS, "ctx", None) or {}
            if scope.correlation is None:
                scope.correlation = ctx.get("correlation") or uuid.uuid4().hex[:12]
            base = {
                "actor": ctx.get("actor") or "system",
                "source": ctx.get("source") or "system",
                "reason": ctx.get("reason"),
                "tenant_id": ctx.get("tenant_id"),
                "correlation": scope.correlation,
            }
            self.storage.write_audit(scope.conn, [{**base, **r} for r in rows])
            scope.dirty = True
        scope.audit_snap = after
        return result

    def _bump_commitment_versions(self, scope: TxScope) -> None:
        """M6 D2：承诺字段相对「事务初始快照」有变化的既有决策 → version += 1。

        基线必须是初始快照而非 _run_audited 的入口快照：嵌套写时内层已递增并推进
        audit_snap，外层拿入口快照会对同一处变化二次递增。每决策每事务至多一次；
        初始快照里没有的决策是本事务新建的，出生即 v1（同事务内的填充不算变更）。
        """
        initial = scope.audit_initial
        if initial is None:
            return
        for did, d in scope.graph.decisions.items():
            prev = initial.get(("decision", did))
            if prev is None:
                continue
            if d.version != json.loads(prev["version"]):
                continue
            if any(prev.get(f) != _audit_json(getattr(d, f)) for f in COMMITMENT_FIELDS):
                d.version += 1

    @contextmanager
    def audit_context(self, *, actor: str | None = None, source: str | None = None,
                      reason: str | None = None, correlation: str | None = None,
                      tenant_id: str | None = None):
        """声明本次写入的主体 / 来源 / 原因（线程本地，作用于其内的 Engine 写方法）。

        actor：确认环传认证用户名；Web 传会话用户或 service:<令牌模式>；
        CLI 传登录用户；缺省 system。嵌套时未给出的项继承外层。
        """
        prev = getattr(_AUDIT_TLS, "ctx", None) or {}
        _AUDIT_TLS.ctx = {
            "actor": actor or prev.get("actor"),
            "source": source or prev.get("source"),
            "reason": reason if reason is not None else prev.get("reason"),
            "correlation": correlation or prev.get("correlation"),
            "tenant_id": tenant_id or prev.get("tenant_id"),
        }
        try:
            yield
        finally:
            _AUDIT_TLS.ctx = prev

    def assert_rev(self, decision_id: str, expected_rev: int, *, tx=None) -> Decision:
        """乐观版本检查（Web If-Match → 409）：不匹配抛 RevConflict。"""
        def _mutate(scope):
            decision = scope.graph.decisions.get(decision_id)
            if decision is None:
                raise ValueError(f"Decision {decision_id} not found")
            if decision.rev != expected_rev:
                raise RevConflict(
                    f"Decision {decision_id} 已被他人修改（期望 rev={expected_rev}，当前 rev={decision.rev}）"
                )
            return decision
        return self._mutating(_mutate, tx)

    def save(self) -> None:
        """Legacy：把当前内存图持久化（行级 diff，不同步——直改的未持久化变更原样落库）。

        仅供直改 engine.graph 的调用方（测试回填时间戳等）使用；业务写入请走
        本类写方法或 transaction()——它们在事务内先同步，避免旧快照覆盖并发改动。
        """
        self.storage.save(self.graph)

    def reload(self) -> None:
        self.graph = self.storage.load()

    # ── 写方法（全部经事务作用域，方法体保持就地变异语义）────

    def create_decision(
        self,
        title: str,
        source: str = "ingest",
        raw_statement: str = "",
        owner: str | None = None,
        department: str | None = None,
        dependency: str | None = None,
        depends_on: List[str] | None = None,
        owner_role: str | None = None,
        domain: str | None = None,
        deadline: datetime | None = None,
        goal: str | None = None,
        acceptance_criteria: List[str] | None = None,
        evidence_requirements: List[str] | None = None,
        constraints: List[str] | None = None,
        tx=None,
    ) -> Decision:
        def _mutate(scope):
            graph = scope.graph
            did = graph.get_next_decision_id()
            decision = Decision(
                id=did,
                title=title,
                source=source,
                raw_statement=raw_statement,
                owner=owner,
                department=department,
                dependency=dependency,
                depends_on=depends_on or [],
                owner_role=owner_role,
                domain=domain,
                deadline=deadline,
                goal=goal,
                acceptance_criteria=acceptance_criteria or [],
                evidence_requirements=evidence_requirements or [],
                constraints=constraints or [],
            )
            graph.decisions[did] = decision
            return decision
        return self._mutating(_mutate, tx)

    def get_decision(self, decision_id: str) -> Optional[Decision]:
        return self.graph.decisions.get(decision_id)

    def list_decisions(
        self,
        status: str | None = None,
        department: str | None = None,
        risk_level: str | None = None,
    ) -> List[Decision]:
        results = list(self.graph.decisions.values())
        if status:
            results = [d for d in results if d.status == status]
        if department:
            results = [d for d in results if d.department == department]
        if risk_level:
            results = [d for d in results if d.risk_level == risk_level]
        results.sort(key=lambda d: d.created_at, reverse=True)
        return results

    def update_decision(self, decision_id: str, *, tx=None, **kwargs) -> Decision:
        def _mutate(scope):
            decision = scope.graph.decisions.get(decision_id)
            if decision is None:
                raise ValueError(f"Decision {decision_id} not found")
            allowed_fields = {
                "title", "owner", "department", "dependency", "depends_on", "deadline",
                "status", "progress", "risk_level", "issue_id", "owner_role", "domain",
                "goal", "acceptance_criteria", "evidence_requirements", "constraints",
            }
            for key, value in kwargs.items():
                if key in allowed_fields:
                    if key == "progress" and value is None:
                        continue  # progress 非可空类型：None 视为不更新
                    # 终态保护：DONE 后 progress 只能维持 100（转 DONE 即验收，状态机无返工路径）
                    if key == "progress" and decision.status == "DONE":
                        value = max(value, decision.progress)
                    setattr(decision, key, value)
            decision.last_update_at = _now()
            return decision
        return self._mutating(_mutate, tx)

    def amend_decision(self, decision_id: str, *, tx=None, **kwargs) -> Decision:
        return self.update_decision(decision_id, tx=tx, **kwargs)

    def create_issue(
        self, title: str, description: str = "", severity: IssueSeverity = "MEDIUM", tx=None
    ) -> Issue:
        def _mutate(scope):
            graph = scope.graph
            iid = graph.get_next_issue_id()
            issue = Issue(id=iid, title=title, description=description, severity=severity)
            graph.issues[iid] = issue
            return issue
        return self._mutating(_mutate, tx)

    def get_issue(self, issue_id: str) -> Optional[Issue]:
        return self.graph.issues.get(issue_id)

    def link_issue_to_decision(self, issue_id: str, decision_id: str, *, tx=None) -> None:
        def _mutate(scope):
            graph = scope.graph
            if issue_id not in graph.issues:
                raise ValueError(f"Issue {issue_id} not found")
            if decision_id not in graph.decisions:
                raise ValueError(f"Decision {decision_id} not found")
            graph.decisions[decision_id].issue_id = issue_id
            edge_map = graph.edges.setdefault("issue_to_decision", {})
            edge_list = edge_map.setdefault(issue_id, [])
            if decision_id not in edge_list:
                edge_list.append(decision_id)
            return None
        return self._mutating(_mutate, tx)

    def add_update(
        self,
        decision_id: str,
        content: str,
        progress: float | None = None,
        risk: RiskLevel | None = None,
        source: str = "cli",
        tx=None,
    ) -> Update:
        def _mutate(scope):
            graph = scope.graph
            if decision_id not in graph.decisions:
                raise ValueError(f"Decision {decision_id} not found")
            uid = graph.get_next_update_id()
            update = Update(
                id=uid,
                decision_id=decision_id,
                content=content,
                progress=progress,
                risk=risk,
                source=source,
            )
            graph.updates.append(update)

            decision = graph.decisions[decision_id]
            if progress is not None:
                # 终态保护：DONE 即验收（progress=100），后续补充更新不得回退进度
                effective = progress
                if decision.status == "DONE":
                    effective = max(progress, decision.progress)
                decision.progress = effective
            if risk:
                decision.risk_level = risk
            decision.last_update_at = _now()

            # Auto-transition: OPEN → RUNNING on first update
            if decision.status == "OPEN":
                decision.status = "RUNNING"

            edge_map = graph.edges.setdefault("decision_to_updates", {})
            edge_list = edge_map.setdefault(decision_id, [])
            edge_list.append(uid)
            return update
        return self._mutating(_mutate, tx)

    def get_updates(self, decision_id: str) -> List[Update]:
        updates = [u for u in self.graph.updates if u.decision_id == decision_id]
        updates.sort(key=lambda u: u.created_at, reverse=True)
        return updates

    def assign_owner(
        self, decision_id: str, owner: str, department: str | None = None, tx=None
    ) -> Assignment:
        def _mutate(scope):
            graph = scope.graph
            if decision_id not in graph.decisions:
                raise ValueError(f"Decision {decision_id} not found")
            dept = department if department is not None else self._infer_department(owner)
            assignment = Assignment(
                decision_id=decision_id, owner=owner, department=dept
            )
            graph.assignments.append(assignment)

            decision = graph.decisions[decision_id]
            decision.owner = owner
            if dept:
                decision.department = dept
            decision.last_update_at = _now()

            edge_map = graph.edges.setdefault("decision_to_assignment", {})
            edge_list = edge_map.setdefault(decision_id, [])
            edge_list.append(assignment.assigned_at.isoformat())
            return assignment
        return self._mutating(_mutate, tx)

    def get_assignment(self, decision_id: str) -> Optional[Assignment]:
        matches = [a for a in self.graph.assignments if a.decision_id == decision_id]
        if not matches:
            return None
        matches.sort(key=lambda a: a.assigned_at, reverse=True)
        return matches[0]

    @staticmethod
    def _title_match_score(needle: str, haystack: str) -> float:
        """Fuzzy title matching for assignment-to-decision linking.
        Returns 0.0–1.0 where >0.4 means confident match."""
        a, b = needle.lower().strip(), haystack.lower().strip()
        if not a or not b:
            return 0.0
        # Exact match
        if a == b:
            return 1.0
        # One contains the other
        if a in b or b in a:
            return 0.85
        # Character overlap (Jaccard on character sets)
        set_a, set_b = set(a), set(b)
        intersection = len(set_a & set_b)
        union = len(set_a | set_b)
        if union == 0:
            return 0.0
        return intersection / union

    @staticmethod
    def _infer_department(owner: str) -> str | None:
        dept_keywords = {
            "采购": "采购中心",
            "销售": "销售中心",
            "研发": "研发中心",
            "客服": "客服中心",
            "财务": "财务中心",
            "人力": "人力资源中心",
            "行政": "行政中心",
            "市场": "市场中心",
            "运营": "运营中心",
            "技术": "技术中心",
            "产品": "产品中心",
        }
        for keyword, dept in dept_keywords.items():
            if keyword in owner:
                return dept
        return None

    def transition_status(self, decision_id: str, new_status: str, *, tx=None) -> Decision:
        def _mutate(scope):
            if new_status not in self.VALID_STATUSES:
                raise ValueError(f"Invalid status: {new_status}")
            decision = scope.graph.decisions.get(decision_id)
            if decision is None:
                raise ValueError(f"Decision {decision_id} not found")
            if decision.status == new_status:
                return decision
            valid_transitions = self.VALID_TRANSITIONS.get(decision.status, set())
            if new_status not in valid_transitions:
                raise ValueError(
                    f"Cannot transition from {decision.status} to {new_status}. "
                    f"Valid transitions: {valid_transitions or 'none'}"
                )
            decision.status = cast(DecisionStatus, new_status)
            decision.last_update_at = _now()
            if new_status == "DONE":
                decision.progress = 100.0
            return decision
        return self._mutating(_mutate, tx)

    def should_trigger_edr(self, issue: Issue, graph: GovernanceGraph | None = None) -> dict:
        """Evaluate whether an Issue needs EDR (Enterprise Decision Runtime) deep research.

        EDR triggers when an Issue lacks sufficient evidence to form/resolve a Decision.
        Returns dict with:
          - trigger: bool
          - reason: str (why triggered or empty)
          - matched_decision_id: Optional[str] (weak match found)
        """
        graph = graph or self.graph
        reasons = []
        matched_decision_id = None

        # HIGH/CRITICAL severity → always EDR
        if issue.severity in ("HIGH", "CRITICAL"):
            reasons.append(f"severity={issue.severity}")

        # Check if any existing Decision covers this issue (strong match)
        best_score = 0.0
        for did, d in graph.decisions.items():
            score = self._title_match_score(issue.title, d.title)
            if score > best_score:
                best_score = score
                matched_decision_id = did

        if best_score >= 0.5:
            return {"trigger": False, "reason": "", "matched_decision_id": matched_decision_id}

        # No strong match → EDR needed
        if not reasons:
            reasons.append("no_matching_decision")

        return {
            "trigger": True,
            "reason": ", ".join(reasons),
            "matched_decision_id": matched_decision_id,
        }

    def find_decision_for_issue(self, issue_title: str, exclude_ids: Optional[set] = None) -> Optional[str]:
        """Find existing Decision related to an Issue by keyword overlap.

        Uses bigram matching: extract 2-char keywords from the issue title
        and check which Decision title contains the most keywords.
        Requires at least 2 keyword matches to consider it related.

        Args:
            issue_title: The Issue title to match against Decisions.
            exclude_ids: Optional set of Decision IDs to skip (e.g., newly
                         created in the same ingest call).
        """
        keywords = set()
        for i in range(len(issue_title) - 1):
            bigram = issue_title[i : i + 2]
            if bigram not in _STOP_WORDS:
                keywords.add(bigram)

        best_id: Optional[str] = None
        best_count = 0
        for did, d in self.graph.decisions.items():
            if exclude_ids and did in exclude_ids:
                continue
            count = sum(1 for kw in keywords if kw in d.title)
            if count > best_count:
                best_count = count
                best_id = did

        return best_id if best_count >= 2 else None

    def _dedup_issue_decision_overlap(self, issues: list[dict], decisions: list[dict]) -> list[dict]:
        """Remove Decisions that overlap with Issues from the same extract batch.

        When the agent (LLM) extracts both an Issue and a Decision for the same
        topic, the Decision is likely an error — per ontology rules, unresolved
        proposals should be Issues, not Decisions. The correct flow is:
        Issue → EDR research → (link to existing Decision OR create new Decision).

        Uses bigram overlap to detect similarity between Issue and Decision titles.
        """
        if not issues or not decisions:
            return decisions

        def bigrams(text: str) -> set[str]:
            return {
                text[i:i+2] for i in range(len(text) - 1)
                if text[i:i+2] not in _STOP_WORDS
            }

        issue_bigram_sets = [(ig, bigrams(ig.get("title", ""))) for ig in issues]

        filtered = []
        for dec in decisions:
            dec_title = dec.get("title", "")
            dec_bg = bigrams(dec_title)
            suppressed = False
            for ig, ibg in issue_bigram_sets:
                overlap = len(dec_bg & ibg)
                # ≥3 overlapping bigrams → same topic as Issue → suppress Decision
                if overlap >= 3:
                    suppressed = True
                    break
            if not suppressed:
                filtered.append(dec)

        return filtered

    def ingest_parsed_result(self, result: ParsedResult, *, tx=None) -> dict:
        """Ingest a parsed extraction result（M1 #17：整批一个事务，失败整体回滚）。

        Returns {"created": [...], "updated": [...], "edr_needs": [...]}
        """
        def _mutate(scope):
            return self._ingest_in(scope.graph, result, tx=scope)
        return self._mutating(_mutate, tx)

    def _ingest_in(self, graph: GovernanceGraph, result: ParsedResult, tx=None) -> dict:
        created_decisions = []
        updated_decisions = []
        edr_needs: list[dict] = []  # Issues that need EDR

        # ── Ontology-Agent guard: suppress Decisions that overlap with Issues ──
        # If LLM extracts both an Issue and a Decision for the same topic,
        # the Decision is suppressed — per ontology, unresolved proposals are
        # Issues, and Decisions should only be created after EDR provides evidence.
        result.decisions = self._dedup_issue_decision_overlap(result.issues, result.decisions)

        issue_id_map: dict[str, str] = {}
        # ── Pre-process LLM candidate_matches for Issue→Decision linking ──
        # Agent (LLM) tells us which extracted items relate to which existing entities.
        # This is the ontology-agent collaboration: Agent determines alignment,
        # Engine applies the link with guard checks.
        issue_match_map: dict[str, str] = {}  # issue_title → existing_decision_id
        for cm in result.candidate_matches:
            extracted_title = cm.get("extracted_title", "")
            existing_id = cm.get("existing_id", "")
            relation = cm.get("relation", "")
            if existing_id and relation in ("related", "update"):
                # Verify the target decision actually exists
                if existing_id in graph.decisions:
                    issue_match_map[extracted_title] = existing_id

        for issue_data in result.issues:
            issue = self.create_issue(
                title=issue_data.get("title") or "Untitled Issue",
                description=issue_data.get("description") or "",
                severity=issue_data.get("severity") or "MEDIUM",
                tx=tx,
            )
            issue_id_map[issue.title] = issue.id
            # Evaluate EDR trigger for each newly created Issue
            edr_eval = self.should_trigger_edr(issue, graph)
            # Prefer LLM candidate_match over engine's post-hoc matching
            llm_matched = issue_match_map.get(issue.title)
            if edr_eval["trigger"]:
                edr_needs.append({
                    "issue_id": issue.id,
                    "issue_title": issue.title,
                    "issue_severity": issue.severity,
                    "reason": edr_eval["reason"],
                    "weak_match_id": llm_matched or edr_eval.get("matched_decision_id"),
                })
            elif llm_matched:
                # LLM says it relates to existing decision, link now
                self.link_issue_to_decision(issue.id, llm_matched, tx=tx)

        for dec_data in result.decisions:
            title = dec_data.get("title") or "Untitled Decision"
            # Skip if a decision with similar title already exists
            existing = False
            for d in graph.decisions.values():
                if self._title_match_score(title, d.title) >= 0.7:
                    existing = True
                    break
            if existing:
                continue
            d = self.create_decision(
                title=title,
                source="ingest",
                raw_statement=dec_data.get("raw_statement") or "",
                goal=dec_data.get("goal") or None,
                acceptance_criteria=as_str_list(dec_data.get("acceptance_criteria")),
                evidence_requirements=as_str_list(dec_data.get("evidence_requirements")),
                constraints=as_str_list(dec_data.get("constraints")),
                tx=tx,
            )
            created_decisions.append(d)

        for issue_title, issue_id in issue_id_map.items():
            for d in created_decisions:
                if issue_title.lower() in d.title.lower() or d.title.lower() in issue_title.lower():
                    d.issue_id = issue_id
                    edge_map = graph.edges.setdefault("issue_to_decision", {})
                    edge_list = edge_map.setdefault(issue_id, [])
                    if d.id not in edge_list:
                        edge_list.append(d.id)

        for a in result.assignments:
            decision_title = a.get("decision_title") or ""
            owner = a.get("owner")
            deadline_str = a.get("deadline")
            if not owner:
                continue

            # Match to newly created decisions OR existing decisions by title
            # Use fuzzy matching: exact match → substring → character overlap
            matched = False
            all_decisions = {**graph.decisions, **{d.id: d for d in created_decisions}}

            # Sort by match quality: prefer exact, then fuzzy
            candidates: list[tuple[float, Decision]] = []
            for d in all_decisions.values():
                score = self._title_match_score(decision_title, d.title)
                if score > 0:
                    candidates.append((score, d))
            candidates.sort(key=lambda x: x[0], reverse=True)

            if candidates and candidates[0][0] >= 0.4:
                d = candidates[0][1]
                was_new = d.id in {nd.id for nd in created_decisions}
                self.assign_owner(d.id, owner, a.get("department"), tx=tx)
                if a.get("dependency"):
                    d.dependency = a["dependency"]
                if a.get("owner_role"):
                    d.owner_role = a["owner_role"]
                if a.get("domain"):
                    d.domain = a["domain"]
                if a.get("goal"):
                    d.goal = a["goal"]
                for key in ("acceptance_criteria", "evidence_requirements", "constraints"):
                    if a.get(key):
                        setattr(d, key, as_str_list(a[key]))
                if deadline_str:
                    try:
                        parsed = parse_dt(deadline_str)
                    except (ValueError, TypeError):
                        parsed = None
                    if parsed:
                        d.deadline = parsed
                matched = True
                if not was_new:
                    updated_decisions.append(d)

            if not matched and decision_title:
                # Create a new tracked decision from the assignment
                d = self.create_decision(
                    title=decision_title,
                    source="ingest",
                    raw_statement=a.get("raw_statement") or "",
                    owner=owner,
                    department=a.get("department") or None,
                    dependency=a.get("dependency") or None,
                    owner_role=a.get("owner_role") or None,
                    domain=a.get("domain") or None,
                    goal=a.get("goal") or None,
                    acceptance_criteria=as_str_list(a.get("acceptance_criteria")),
                    evidence_requirements=as_str_list(a.get("evidence_requirements")),
                    constraints=as_str_list(a.get("constraints")),
                    tx=tx,
                )
                if deadline_str:
                    try:
                        d.deadline = parse_dt(deadline_str)
                    except (ValueError, TypeError):
                        pass
                created_decisions.append(d)

        return {"created": created_decisions, "updated": updated_decisions, "edr_needs": edr_needs}

    def get_stats(self) -> dict:
        now = _now()
        total = len(self.graph.decisions)
        active = sum(1 for d in self.graph.decisions.values() if d.status != "DONE")
        high_risk = sum(
            1 for d in self.graph.decisions.values() if d.risk_level == "HIGH"
        )
        overdue = sum(
            1
            for d in self.graph.decisions.values()
            if d.deadline and aware(d.deadline) < now and d.status != "DONE"
        )
        stale = sum(
            1
            for d in self.graph.decisions.values()
            if d.status != "DONE"
            and d.last_update_at
            and (now - aware(d.last_update_at)).days >= 7
        )

        by_status: dict[str, int] = {}
        for d in self.graph.decisions.values():
            by_status[d.status] = by_status.get(d.status, 0) + 1

        by_department: dict[str, int] = {}
        for d in self.graph.decisions.values():
            dept = d.department or "Unassigned"
            by_department[dept] = by_department.get(dept, 0) + 1

        by_priority: dict[str, int] = {}
        from moss.models import compute_priority
        for d in self.graph.decisions.values():
            p = compute_priority(d, self.graph, now)
            by_priority[p] = by_priority.get(p, 0) + 1

        return {
            "total_decisions": total,
            "active_decisions": active,
            "high_risk_count": high_risk,
            "overdue_count": overdue,
            "stale_count": stale,
            "by_status": by_status,
            "by_department": by_department,
            "by_priority": by_priority,
        }
