from pathlib import Path
from typing import List, Optional

from dotenv import load_dotenv

load_dotenv()
import asyncio
import copy
import json
import os
import uuid
from dataclasses import asdict

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.routing import Match

from moss import metrics as _metrics
from moss import rbac as _rbac
from moss.agent_extractor import AgentExtractor
from moss.compiler import GovernanceCompiler
from moss.engine import GovernanceEngine
from moss.feedback_import import acceptance_summary, latest_verdict
from moss.intent_agent import IntentAgent
from moss.models import DecisionStatus, RiskLevel, parse_dt
from moss.owl_ontology import reason_graph as _reason_graph_impl
from moss.runtime import GovernanceRuntime
from moss.storage import RevConflict, Storage
from moss.web.event_bus import event_bus, load_events

app = FastAPI(title="MOSS")


def reason_graph(graph, force: bool = False):
    """推理入口：缓存（M4 #10）+ 计时（M5 #37）。

    指纹命中直接返回深拷贝（驾驶舱 5 s 轮询零开销）；force=True 强制重算
    （`/api/hermit?force=1`、`moss hermit` 走新进程本就无缓存）。
    owl_ontology（冻结层）零改动。
    """
    import shutil as _shutil

    from moss import reason_cache
    path = "hermit" if _shutil.which("java") else "python"
    if not force:
        hit = reason_cache.get(graph)
        if hit is not None:
            _metrics.inc("moss_reason_cache", {"result": "hit", "path": path})
            return hit
    _metrics.inc("moss_reason_cache", {"result": "miss", "path": path})
    with _metrics.timed("moss_reason_seconds", {"path": path}):
        results = _reason_graph_impl(graph)
    reason_cache.put(graph, results)
    return results


class MetricsMiddleware(BaseHTTPMiddleware):
    """HTTP 耗时 / 计数：moss_http_request_duration_seconds{route,method,status}。

    route 取路由模板（/api/decisions/{decision_id}）；未进入路由（401 / 404）
    时把路径里的数字段折叠成 {id}，避免标签基数爆炸。
    """
    async def dispatch(self, request: Request, call_next):
        import time as _time
        t0 = _time.perf_counter()
        try:
            response = await call_next(request)
        except Exception:
            _record_http(request, "500", _time.perf_counter() - t0)
            raise
        _record_http(request, str(response.status_code), _time.perf_counter() - t0)
        return response


def _coarse_path(path: str) -> str:
    segs = [s for s in path.split("/") if s]
    out = []
    for s in segs[:4]:
        out.append("{id}" if any(ch.isdigit() for ch in s) or s.startswith("pe-") else s)
    return "/" + "/".join(out)


def _record_http(request: Request, status: str, seconds: float) -> None:
    route = getattr(request.scope.get("route"), "path_format", None) or _coarse_path(request.url.path)
    labels = {"route": route, "method": request.method, "status": status}
    _metrics.observe("moss_http_request_duration_seconds", labels, seconds)
    _metrics.inc("moss_http_requests_total", labels)

_STATIC_DIR = Path(__file__).parent / "static"

def _get_data_file() -> Path:
    """Resolve data file path consistently with Storage class."""
    from moss.config import get_config
    return get_config().data_path() / "governance_graph.json"

# ── CORS (configurable) ───────────────────────────────────────
_cors_env = os.getenv("MOSS_CORS_ORIGINS", "http://localhost:3000,http://localhost:8000")
_cors_origins = [o.strip() for o in _cors_env.split(",") if o.strip()]
app.add_middleware(CORSMiddleware, allow_origins=_cors_origins, allow_methods=["*"], allow_headers=["*"])


# ── 认证与鉴权（M3 #29）────────────────────────────────────

_API_TOKEN = os.getenv("MOSS_API_TOKEN", "")

# 开放路径：界面壳 / 登录 / 登出 / 当前主体 / 健康；其余 /api/ 全部要求主体。
# /api/status 已移出（匿名 401，M3 §四 反例）。
_OPEN_PATHS = {"/", "/inbox", "/favicon.ico", "/api/login", "/api/logout", "/api/me", "/api/health"}


def protected(perm: str):
    """声明路由所需权限；启动时扫描——/api/ 下非开放路由未声明即启动失败（fail-closed）。"""
    def deco(fn):
        fn.__moss_perm__ = perm
        return fn
    return deco


_ROUTE_PERMS: dict = {}


def _build_route_perms() -> None:
    from fastapi.routing import APIRoute
    _ROUTE_PERMS.clear()
    undeclared = []
    for route in app.routes:
        if not isinstance(route, APIRoute):
            continue
        path = route.path_format
        if not path.startswith("/api/") or path in _OPEN_PATHS:
            continue
        perm = getattr(route.endpoint, "__moss_perm__", None)
        if perm is None:
            undeclared.append(f"{','.join(sorted(route.methods))} {path}")
            continue
        for m in route.methods:
            _ROUTE_PERMS[(m, path)] = perm
    if undeclared:
        raise RuntimeError(
            "以下 API 路由未声明权限（M3 #29：每个非开放路由一个鉴权执行位）：\n  "
            + "\n  ".join(undeclared))


def _resolve_principal(request: Request):
    """会话 Cookie → 用户主体；Bearer 服务令牌 → service；未配置令牌 → dev；否则 None。"""
    from moss import auth
    try:
        storage = get_engine().storage   # 与请求处理器同一工作区（测试可注入 get_engine）
    except Exception:
        return None
    uid = auth.get_session_user_id(storage, request.cookies.get("moss_session", ""))
    if uid:
        return _rbac.principal_for_user(storage, uid)
    if _API_TOKEN:
        auth_header = request.headers.get("Authorization", "")
        if auth_header == f"Bearer {_API_TOKEN}":
            return _rbac.service_principal()
        return None
    return _rbac.dev_principal()


def _audit_deny(principal, request: Request, perm: str, entity_id: str | None = None) -> None:
    try:
        storage = get_engine().storage          # 与请求同一工作区
        conn = storage._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                storage.write_audit(conn, [{
                    "entity_type": "route" if entity_id is None else "decision",
                    "entity_id": entity_id or request.url.path, "field": "deny",
                    "old_value": None,
                    "new_value": json.dumps({"perm": perm, "method": request.method,
                                             "principal": principal.label}, ensure_ascii=False),
                    "reason": "rbac_deny", "actor": principal.actor,
                    "source": "web", "correlation": uuid.uuid4().hex[:12],
                }])
                conn.commit()
            except BaseException:
                conn.rollback()
                raise
        finally:
            conn.close()
    except Exception:
        pass  # 审计失败不改变拒绝结论（已是 fail-closed）


class AuthMiddleware(BaseHTTPMiddleware):
    """主体解析 → 权限执行位。无主体 401；无权限 403 + 审计 deny 行。

    开发模式（未配置 MOSS_API_TOKEN 且无会话）= dev 主体（治理管理员权限），
    与历史行为一致；一旦配置令牌，所有 /api/ 非开放路由都要求主体。
    """

    async def dispatch(self, request: Request, call_next):
        path = request.url.path
        if path in _OPEN_PATHS or path.startswith("/static/") or not path.startswith("/api/"):
            return await call_next(request)
        principal = _resolve_principal(request)
        if principal is None:
            return JSONResponse(status_code=401, content={"detail": "需要登录或服务令牌"})
        perm = None
        for route in app.routes:
            try:
                m, _ = route.matches(request.scope)
            except Exception:
                continue
            if m == Match.FULL:
                perm = _ROUTE_PERMS.get((request.method, getattr(route, "path_format", request.url.path)))
                break
        if perm is None:  # 启动扫描保证已声明；此处 fail-closed
            return JSONResponse(status_code=403, content={"detail": "路由未声明权限，拒绝"})
        token = _rbac._current.set(principal)
        try:
            if not principal.has(perm):
                _audit_deny(principal, request, perm)
                return JSONResponse(status_code=403, content={"detail": f"需要权限 {perm}"})
            response = await call_next(request)
            response.headers["X-MOSS-Principal"] = principal.label
            return response
        finally:
            _rbac._current.reset(token)


app.add_middleware(AuthMiddleware)
app.add_middleware(MetricsMiddleware)  # 后加者在外层：401 也计数


class IngestRequest(BaseModel):
    text: str
    source: str = "web"
    direct: bool = False  # 直入图：M3 前为服务令牌（TokenAuthMiddleware 拦截）；默认进待确认队列


class AmendRequest(BaseModel):
    owner: Optional[str] = None
    deadline: Optional[str] = None
    status: Optional[DecisionStatus] = None
    department: Optional[str] = None
    title: Optional[str] = None
    progress: Optional[float] = None
    risk_level: Optional[RiskLevel] = None
    goal: Optional[str] = None
    acceptance_criteria: Optional[List[str]] = None
    evidence_requirements: Optional[List[str]] = None
    constraints: Optional[List[str]] = None


def get_engine():
    return GovernanceEngine()


def _engine_view(engine):
    """按当前主体范围裁剪的只读引擎视图（admin / auditor / service / dev 原样）。"""
    p = _rbac.current_principal()
    if p is None:
        return engine
    g = _rbac.scoped_graph(p, engine.graph)
    if g is engine.graph:
        return engine
    view = copy.copy(engine)
    view.graph = g
    return view


def _require_unlimited(what: str) -> None:
    """整体性操作（checkpoint / 直入图）不对范围主体开放。"""
    p = _rbac.current_principal()
    if p is not None and not p._unlimited():
        raise HTTPException(status_code=403, detail=f"{what} 需要不限范围的角色（治理管理员）")


# ── Agent ────────────────────────────────────────────────

class ParseRequest(BaseModel):
    text: str


@app.post("/api/agent/parse")
@protected("decision:read")
async def agent_parse(req: ParseRequest):
    agent = IntentAgent()
    result = agent.parse(req.text)
    # If AMEND and has decision_title but no decision_id, look it up
    if result.get("intent") == "AMEND" and result.get("decision_title") and not result.get("decision_id"):
        engine = get_engine()
        for d in engine.list_decisions():
            if result["decision_title"][:6] in d.title:
                result["decision_id"] = d.id
                result["decision_title"] = d.title
                break
    return result


# ── Ingest ────────────────────────────────────────────────

@app.post("/api/ingest")
@protected("decision:write")
async def ingest(req: IngestRequest):
    engine = get_engine()
    agent = AgentExtractor()
    result = agent.ingest(req.text, source=req.source)
    if not result or not result.decisions:
        _metrics.inc("moss_extraction_total", {"result": "empty"})
        return {"decisions": [], "issues": [], "message": "No governance objects extracted"}
    _metrics.inc("moss_extraction_total", {"result": "ok"})

    if req.direct:
        _require_unlimited("直入图（--direct）")
        if not _rbac.current_principal().has("decision:ingest_direct"):
            raise HTTPException(status_code=403, detail="直入图需要 decision:ingest_direct 权限")
    if not req.direct:
        # M2 #25 确认环：默认进待确认暂存区——人不点头，图不变
        from moss import review as _review
        from moss.config import get_config as _gc
        pe_id, _new = _review.submit_pending(
            engine.storage, req.text, result, source=req.source or "web",
            skill=(agent.skill.name if getattr(agent, "skill", None) else ""),
            model=_gc().llm.model,
        )
        await event_bus.emit("pending_created", {
            "id": pe_id, "source": req.source,
            "decisions": len(result.decisions), "issues": len(result.issues),
        })
        return {"pending": pe_id, "decisions": [], "issues": result.issues,
                "message": "已进入待确认队列（未入图）；在收件箱确认：/inbox"}

    outcome = engine.ingest_parsed_result(result)
    decisions = outcome["created"] + outcome["updated"]
    for d in decisions:
        await event_bus.emit("decision_created" if d in outcome["created"] else "decision_updated", {
            "id": d.id, "title": d.title, "owner": d.owner,
            "status": d.status, "source": "ingest-direct",
        })
    return {"decisions": [d.model_dump(mode="json") for d in outcome["created"]], "issues": result.issues}


# ── Auth（M2 D2a 最小用户与会话）─────────────────────────

class LoginRequest(BaseModel):
    username: str
    password: str


def _session_user(request: Request, engine) -> Optional[str]:
    """会话 Cookie → 用户名；无会话 / 过期返回 None。"""
    from moss import auth
    sid = request.cookies.get("moss_session", "")
    return auth.get_session_user(engine.storage, sid)


@app.post("/api/login")
async def login(req: LoginRequest):
    from moss import auth
    engine = get_engine()
    uid = auth.verify_user(engine.storage, req.username, req.password)
    if uid is None:
        raise HTTPException(status_code=401, detail="用户名或口令错误")
    sid = auth.create_session(engine.storage, uid)
    resp = JSONResponse({"username": req.username})
    resp.set_cookie("moss_session", sid, httponly=True, samesite="strict")
    return resp


@app.post("/api/logout")
async def logout(request: Request):
    from moss import auth
    engine = get_engine()
    sid = request.cookies.get("moss_session", "")
    auth.revoke_session(engine.storage, sid)
    resp = JSONResponse({"ok": True})
    resp.delete_cookie("moss_session")
    return resp


@app.get("/api/me")
async def me(request: Request):
    """开放路径（中间件不跑）：自行解析主体——会话用户 / 服务令牌 / dev。"""
    from moss import auth
    engine = get_engine()
    uid = auth.get_session_user_id(engine.storage, request.cookies.get("moss_session", ""))
    p = _rbac.principal_for_user(engine.storage, uid) if uid else _resolve_principal(request)
    out = {"username": p.username if p is not None and p.kind == "user" else None}
    if p is not None:
        out.update(p.describe())
    return out


# ── Health（M5 D5 三态；open path）─────────────────────────

@app.get("/api/health")
def health():
    """三态：ok / degraded / down（down = DB 不可用，唯一判失败态）。

    无 Java 或无 LLM → degraded（降级是预期运行态，不是故障）。
    注意 llm 探测最多 5s；compose healthcheck 30s 周期下可接受。
    """
    import shutil as _shutil

    from moss import __version__ as _ver
    from moss.config import get_config as _gc

    db_ok, schema_version = _health_db()
    java = bool(_shutil.which("java"))
    llm_state = _health_llm()
    status = "ok" if (db_ok and java and llm_state == "reachable") else (
        "down" if not db_ok else "degraded")
    return {
        "status": status,
        "db": "ok" if db_ok else "unreachable",
        "reasoner_mode": "HermiT" if java else "Python-Fallback",
        "java": java,
        "llm": llm_state,
        "llm_profile": _gc().llm.profile,
        "tz": str(_gc().tz),
        "version": _ver,
        "schema_version": schema_version,
    }


def _health_db(storage: Storage | None = None) -> tuple[bool, int | None]:
    """DB 可用性 + schema 代数（轻量探测，不加载整图；可传入指定 Storage 供测试）。"""
    try:
        from moss.storage import Storage as _Storage
        st = storage or _Storage()
        conn = st._connect()
        try:
            conn.execute("SELECT COUNT(*) FROM decisions").fetchone()
            row = conn.execute(
                "SELECT value FROM meta WHERE key='schema_version'").fetchone()
        finally:
            conn.close()
        return True, (int(row["value"]) if row else None)
    except Exception:
        return False, None


def _health_llm() -> str:
    """reachable / unreachable（LLM 出网守卫在 client 构造时执行）。"""
    try:
        from moss.llm_client import LLMClient
        return "reachable" if LLMClient(timeout=5.0).is_available() else "unreachable"
    except SystemExit:
        raise  # egress fail-closed：启动期就该死，不让 health 吞掉
    except Exception:
        return "unreachable"


# ── Review（M2 #25 确认环收件箱）──────────────────────────

class ApproveRequest(BaseModel):
    overrides: dict = {}
    merges: dict = {}   # {抽取标题: 既有决策 id}——人认定「这条抽取的就是既有决策」


class RejectRequest(BaseModel):
    reason: str


class BatchRequest(BaseModel):
    min_confidence: float = 0.8


def _require_session_user(request: Request, engine) -> str:
    user = _session_user(request, engine)
    if not user:
        raise HTTPException(status_code=401, detail="需要登录（POST /api/login）")
    return user


@app.get("/api/review")
@protected("decision:read")
def review_list(request: Request, status: str = "pending", limit: int = 100):
    from moss import review as _review
    engine = get_engine()
    return {"items": _review.list_pending(engine.storage, status=status, limit=limit),
            "count": _review.count_pending(engine.storage, status="pending")}


@app.get("/api/review/{pe_id}")
@protected("decision:read")
def review_detail(pe_id: str, request: Request):
    """详情 + 岗位命中 / 疑似重复预判（入图前可改，M2 D6）。"""
    from moss import review as _review
    from moss.models import Decision, decision_role_unregistered
    engine = get_engine()
    row = _review.get_pending(engine.storage, pe_id)
    if row is None:
        raise HTTPException(status_code=404, detail=f"pending {pe_id} 不存在")
    parsed = row.get("parsed") or {}
    for item in (parsed.get("assignments") or []):
        role = item.get("owner_role")
        item["role_registered"] = (not decision_role_unregistered(
            Decision(id="probe", title="probe", owner_role=role))) if role else None
        item["possible_duplicates"] = _near_duplicates(engine, item.get("decision_title"), parsed)
    for item in (parsed.get("decisions") or []):
        item["possible_duplicates"] = _near_duplicates(engine, item.get("title"), parsed)
    return row


def _near_duplicates(engine, title, parsed) -> list[str]:
    """疑似重复 = 标题改写带 [0.4, 0.7) ∪ 抽取时 LLM 的 candidate_matches 对齐（后者能覆盖
    标题分接近 0 的重提）。只标记给人看，由人决定合并还是新建。"""
    from moss import review as _review
    title = str(title or "")
    ids = {d.id for d in engine.graph.decisions.values()
           if title and 0.4 <= engine._title_match_score(title, d.title) < 0.7}
    for i in _review.aligned_existing_ids(parsed, title):
        if engine.get_decision(i) is not None:
            ids.add(i)
    return sorted(ids)


@app.post("/api/review/{pe_id}/approve")
@protected("decision:review")
async def review_approve(pe_id: str, req: ApproveRequest, request: Request):
    from moss import review as _review
    engine = get_engine()
    actor = _require_session_user(request, engine)  # decided_by 只取自会话
    try:
        outcome = _review.approve_pending(engine, engine.storage, pe_id, req.overrides, actor,
                                           source="web", actor_id=_rbac.current_principal().actor,
                                           merges=req.merges)
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    for d in outcome["created"]:
        await event_bus.emit("decision_created", {
            "id": d.id, "title": d.title, "owner": d.owner,
            "status": d.status, "confirmed_by": actor,
        })
    for d in outcome["updated"] + outcome["merged"]:
        await event_bus.emit("decision_updated", {
            "id": d.id, "title": d.title, "owner": d.owner,
            "status": d.status, "confirmed_by": actor,
        })
    return {"approved": pe_id, "actor": actor,
            "created": [d.id for d in outcome["created"]],
            "updated": [d.id for d in outcome["updated"]],
            "merged": [d.id for d in outcome["merged"]],
            "overrides": outcome.get("overrides", [])}


@app.post("/api/review/{pe_id}/reject")
@protected("decision:review")
async def review_reject(pe_id: str, req: RejectRequest, request: Request):
    from moss import review as _review
    engine = get_engine()
    actor = _require_session_user(request, engine)
    try:
        _review.reject_pending(engine.storage, pe_id, req.reason, actor, source="web")
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    await event_bus.emit("pending_rejected", {"id": pe_id, "by": actor})
    return {"rejected": pe_id, "actor": actor}


@app.post("/api/review/batch")
@protected("decision:review")
async def review_batch(req: BatchRequest, request: Request):
    """批量采纳高置信条目（全部经 approve_pending 同一事务语义）。"""
    from moss import review as _review
    engine = get_engine()
    actor = _require_session_user(request, engine)
    rows = _review.batch_candidates(engine, engine.storage,
                                     min_confidence=req.min_confidence)
    approved = []
    for r in rows:
        try:
            outcome = _review.approve_pending(engine, engine.storage, r["id"], {}, actor,
                                               source="web", actor_id=_rbac.current_principal().actor)
            approved.append(r["id"])
            for d in outcome["created"]:
                await event_bus.emit("decision_created", {
                    "id": d.id, "title": d.title, "owner": d.owner,
                    "status": d.status, "confirmed_by": actor})
        except ValueError:
            continue
    return {"approved": approved, "actor": actor}


# ── Decisions ─────────────────────────────────────────────

@app.get("/api/decisions")
@protected("decision:read")
def list_decisions(request: Request, status: Optional[str] = None, department: Optional[str] = None):
    engine = get_engine()
    decisions = engine.list_decisions(status=status, department=department)
    p = _rbac.current_principal()
    if p is not None:
        decisions = _rbac.filter_decisions(p, decisions)
    return [d.model_dump(mode="json") for d in decisions]


@app.get("/api/decisions/{decision_id}")
@protected("decision:read")
def get_decision(decision_id: str, request: Request):
    engine = get_engine()
    d = engine.get_decision(decision_id)
    p = _rbac.current_principal()
    if d and p is not None and not p.can_read(d):
        _audit_deny(p, request, "decision:read", decision_id)
        raise HTTPException(404, f"Decision {decision_id} not found")  # 越界 = 不存在，不泄露
    if not d:
        raise HTTPException(404, f"Decision {decision_id} not found")
    updates = engine.get_updates(decision_id)
    return {
        "decision": d.model_dump(mode="json"),
        "updates": [u.model_dump(mode="json") for u in updates],
        "acceptance": {"latest_verdict": latest_verdict(engine, decision_id)},
    }


@app.patch("/api/decisions/{decision_id}")
@protected("decision:write")
async def amend_decision(decision_id: str, req: AmendRequest, request: Request,
                         if_match: Optional[str] = Header(None, alias="If-Match")):
    """多步修订在单事务内完成（M1 #17）；If-Match 携带期望 rev，不符返回 409（M1 #14）。

    审计主体（M1 #18）：会话用户 > 服务令牌模式 service:token > anonymous。
    """
    engine = get_engine()
    principal = _rbac.current_principal()
    actor = principal.actor if principal is not None else "system"
    if not engine.get_decision(decision_id):
        raise HTTPException(404)
    if principal is not None and not principal.can_write(engine.get_decision(decision_id)):
        _audit_deny(principal, request, "decision:write", decision_id)
        raise HTTPException(404)  # 越界写 = 不存在

    expected_rev: Optional[int] = None
    if if_match:
        try:
            expected_rev = int(if_match.strip().strip('"'))
        except ValueError:
            raise HTTPException(400, "If-Match 应为决策的 rev 整数（如 \"3\"）") from None

    try:
        with engine.audit_context(actor=actor, source="web"), engine.transaction() as tx:
            d = tx.graph.decisions.get(decision_id)
            if d is None:
                raise HTTPException(404)
            if expected_rev is not None:
                engine.assert_rev(decision_id, expected_rev, tx=tx)
            if req.owner:
                engine.assign_owner(decision_id, req.owner, req.department or d.department, tx=tx)
            if req.status:
                engine.transition_status(decision_id, req.status, tx=tx)
            kwargs = {}
            if req.deadline:
                kwargs["deadline"] = parse_dt(req.deadline)
            for k in ("title", "progress", "risk_level", "department",
                      "goal", "acceptance_criteria", "evidence_requirements", "constraints"):
                v = getattr(req, k, None)
                if v is not None:
                    kwargs[k] = v
            if kwargs:
                engine.update_decision(decision_id, tx=tx, **kwargs)
    except RevConflict as e:
        current = engine.get_decision(decision_id)
        raise HTTPException(
            409,
            detail={
                "message": str(e),
                "current": current.model_dump(mode="json") if current else None,
            },
        ) from e

    decision = engine.get_decision(decision_id)
    await event_bus.emit("decision_updated", {
        "id": decision_id, "title": decision.title,
        "owner": decision.owner, "status": decision.status,
    })
    return decision.model_dump(mode="json")  # type: ignore[union-attr]


# ── Dashboard (aggregated: single HermiT call) ────────────

@app.get("/api/dashboard")
@protected("decision:read")
def dashboard():
    engine = _engine_view(get_engine())
    graph = engine.graph

    classified = reason_graph(graph)

    decisions = [d.model_dump(mode="json") for d in engine.list_decisions()]

    compiler = GovernanceCompiler()
    compile_results = [r.model_dump(mode="json") for r in compiler.compile(graph)]

    runtime = GovernanceRuntime(graph)
    alerts_list = [a.model_dump(mode="json") for a in runtime.checkpoint()]

    stats = engine.get_stats()

    return {
        "decisions": decisions,
        "compile": compile_results,
        "hermit": classified,
        "alerts": alerts_list,
        "stats": stats,
        "acceptance": asdict(acceptance_summary(engine)),
    }


# ── Governance ────────────────────────────────────────────

@app.get("/api/compile")
@protected("decision:read")
def compile():
    engine = _engine_view(get_engine())
    compiler = GovernanceCompiler()
    results = compiler.compile(engine.graph)
    return [r.model_dump(mode="json") for r in results]


@app.post("/api/checkpoint")
@protected("decision:write")
async def checkpoint():
    _require_unlimited("checkpoint")  # 整体快照 + 自动升级：范围主体不开放
    engine = get_engine()
    runtime = GovernanceRuntime(engine.graph)
    alerts = runtime.checkpoint()
    escalations = runtime.auto_escalate(alerts)

    for a in alerts:
        await event_bus.emit("alert_triggered", {
            "decision_id": a.decision_id,
            "decision_title": a.decision_title,
            "alert_type": a.alert_type,
            "severity": a.severity,
            "message": a.message,
        }, severity=a.severity.lower())

    return {
        "alerts": [a.model_dump(mode="json") for a in alerts],
        "escalations": [e.model_dump(mode="json") for e in escalations],
    }


@app.get("/api/alerts")
@protected("decision:read")
def alerts():
    engine = _engine_view(get_engine())
    runtime = GovernanceRuntime(engine.graph)
    alerts = runtime.checkpoint()
    return [a.model_dump(mode="json") for a in alerts]


@app.get("/api/status")
@protected("decision:read")
def status():
    from moss.ontorepo.params import get_params
    out = _engine_view(get_engine()).get_stats()
    out["params"] = {"poll_interval_s": get_params()["poll_interval_s"]}  # 驾驶舱轮询（M4 #8）
    return out


@app.get("/api/brief")
@protected("decision:read")
def brief():
    engine = _engine_view(get_engine())
    runtime = GovernanceRuntime(engine.graph)
    return {"brief": runtime.generate_meeting_brief()}


@app.get("/api/graph")
@protected("decision:read")
def graph():
    engine = _engine_view(get_engine())
    g = engine.graph
    return {
        "decisions": {k: v.model_dump(mode="json") for k, v in g.decisions.items()},
        "edges": g.edges,
    }


@app.get("/api/hermit")
@protected("decision:read")
def hermit(force: int = 0):
    engine = _engine_view(get_engine())
    return reason_graph(engine.graph, force=bool(force))


# ── Metrics（M5 #37；不进 _OPEN_PATHS → 设令牌后需 Bearer）────

@app.get("/api/metrics")
@protected("metrics:read")
def metrics_endpoint():
    from moss import metrics
    body = metrics.render(metrics.collect_graph_gauges())
    return PlainTextResponse(body, media_type="text/plain; version=0.0.4; charset=utf-8")


# ── Events ──────────────────────────────────────────────

@app.get("/api/events")
@protected("decision:read")
def get_events(limit: int = 100):
    return load_events(limit)


# ── Events (SSE) ─────────────────────────────────────────

@app.get("/api/events/stream")
@protected("decision:read")
async def event_stream():
    async def generate():
        async for event in event_bus.subscribe():
            yield event.to_sse()
    return StreamingResponse(generate(), media_type="text/event-stream")


# ── Static ────────────────────────────────────────────────

@app.get("/")
async def index():
    return FileResponse(_STATIC_DIR / "index.html", headers={"Cache-Control": "no-cache, no-store, must-revalidate"})


@app.get("/inbox")
async def inbox_page():
    return FileResponse(_STATIC_DIR / "inbox.html", headers={"Cache-Control": "no-cache, no-store, must-revalidate"})

app.mount("/static", StaticFiles(directory=str(_STATIC_DIR)), name="static")


# 启动即扫：/api/ 非开放路由未声明权限 → 直接失败（fail-closed，M3 §四 反例）
_build_route_perms()


# ── File Watcher (CLI ↔ Web sync) ────────────────────────

_watch_task = None
_last_mtime: float = 0
_last_emit: float = 0


async def _watch_data_file():
    global _last_mtime, _last_emit
    import time as _time
    data_file = _get_data_file()
    while True:
        await asyncio.sleep(3)
        try:
            if data_file.exists():
                mtime = data_file.stat().st_mtime
                now = _time.time()
                if mtime != _last_mtime and (now - _last_emit) > 5:
                    _last_mtime = mtime
                    _last_emit = now
                    await event_bus.emit("data_changed", {"source": "file_watcher"})
        except Exception:
            pass


@app.on_event("startup")
async def startup():
    global _watch_task
    _watch_task = asyncio.create_task(_watch_data_file())


@app.on_event("shutdown")
async def shutdown():
    global _watch_task
    if _watch_task:
        _watch_task.cancel()


# ── Startup ──────────────────────────────────────────────

if __name__ == "__main__":
    import os

    import uvicorn
    host = os.getenv("APP_HOST", "0.0.0.0")
    port = int(os.getenv("APP_PORT", "8000"))
    uvicorn.run(app, host=host, port=port)
