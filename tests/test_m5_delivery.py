"""M5 交付形态验证用例（研发方案 §四，docs/研发方案/子方案/M5-交付形态与运维.md）。

覆盖：#35 LLM 配置档与出网拦截（fail-closed）· D1 三态健康（/api/health +
healthcheck 模块）· schema 代数。

#34 的镜像 / 离线包（Dockerfile / bundle.sh / install.sh）在无 Docker 的
构建机上无法本测试——脚本经 bash -n 语法校验，镜像构建在研发机 Docker
环境执行（见 M5 开发实录）。不依赖 LLM 网络。
"""
import importlib
import json
import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import moss.config as cfgmod
import moss.llm_client as llmcli
from moss.storage import SCHEMA_VERSION, Storage


LLM_ENV = ("MOSS_LLM_PROFILE", "LLM_API_URL", "LLM_API_KEY", "LLM_MODEL",
           "MOSS_LLM_EGRESS", "MOSS_LLM_ALLOW_HOSTS")


@pytest.fixture()
def fresh_cfg(monkeypatch, tmp_path):
    """清空 LLM 相关环境 + 重置配置缓存，每个用例独立解析。"""
    for k in LLM_ENV:
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(cfgmod, "_config_cache", None)
    yield
    monkeypatch.setattr(cfgmod, "_config_cache", None)


def _cfg():
    return cfgmod.get_config()


# ── #35 配置档 ───────────────────────────────────────────────


def test_profile_ollama_default(fresh_cfg):
    c = _cfg()
    assert c.llm.profile == "ollama"
    assert c.llm.api_url == "http://localhost:11434/v1/chat/completions"
    assert c.llm.model == "qwen2.5:7b"
    assert c.llm.egress == "deny"          # 受监管缺省：deny


def test_profile_ollama_egress_allow_override(fresh_cfg, monkeypatch):
    monkeypatch.setenv("MOSS_LLM_EGRESS", "allow")
    assert _cfg().llm.egress == "allow"


def test_profile_vllm_requires_url(fresh_cfg, monkeypatch):
    monkeypatch.setenv("MOSS_LLM_PROFILE", "vllm")
    with pytest.raises(RuntimeError, match="LLM_API_URL"):
        _cfg()


def test_profile_vllm_custom_host(fresh_cfg, monkeypatch):
    monkeypatch.setenv("MOSS_LLM_PROFILE", "vllm")
    monkeypatch.setenv("LLM_API_URL", "http://llm.internal.example.com:8000/v1")
    monkeypatch.setenv("LLM_MODEL", "qwen2.5-32b")
    c = _cfg()
    assert c.llm.api_url.endswith("/v1/chat/completions")  # base 归一
    assert c.llm.model == "qwen2.5-32b"
    assert c.llm.egress == "deny"


def test_profile_cloud_allows_egress(fresh_cfg, monkeypatch):
    monkeypatch.setenv("MOSS_LLM_PROFILE", "cloud")
    monkeypatch.setenv("LLM_API_URL", "https://api.deepseek.com/v1")
    monkeypatch.setenv("LLM_API_KEY", "sk-x")
    monkeypatch.setenv("LLM_MODEL", "deepseek-v4-pro")
    c = _cfg()
    assert c.llm.egress == "allow"


def test_profile_cloud_missing_key(fresh_cfg, monkeypatch):
    monkeypatch.setenv("MOSS_LLM_PROFILE", "cloud")
    monkeypatch.setenv("LLM_API_URL", "https://api.deepseek.com/v1")
    with pytest.raises(RuntimeError, match="LLM_API_KEY"):
        _cfg()


def test_profile_invalid(fresh_cfg, monkeypatch):
    monkeypatch.setenv("MOSS_LLM_PROFILE", "satellite")
    with pytest.raises(RuntimeError, match="MOSS_LLM_PROFILE"):
        _cfg()


def test_egress_invalid_value(fresh_cfg, monkeypatch):
    monkeypatch.setenv("MOSS_LLM_EGRESS", "maybe")
    with pytest.raises(RuntimeError, match="MOSS_LLM_EGRESS"):
        _cfg()


def test_allow_hosts_parse(fresh_cfg, monkeypatch):
    monkeypatch.setenv("MOSS_LLM_ALLOW_HOSTS", "a.example.com, b.example.com,")
    assert _cfg().llm.allow_hosts == ("a.example.com", "b.example.com")


# ── #35 出网守卫（fail-closed）──────────────────────────────


@pytest.fixture()
def guard(fresh_cfg, monkeypatch):
    """每个守卫用例重置进程内缓存标记。"""
    monkeypatch.setattr(llmcli, "_egress_checked", False)
    yield


def test_egress_deny_public_host_system_exit(guard, monkeypatch):
    monkeypatch.setenv("LLM_API_URL", "https://api.deepseek.com/v1")
    with pytest.raises(SystemExit) as e:
        llmcli.assert_egress()
    msg = str(e.value)
    assert "api.deepseek.com" in msg
    assert "ollama" in msg                       # 当前档
    assert "MOSS_LLM_ALLOW_HOSTS" in msg         # 给出修正路径


def test_egress_deny_localhost_ok(guard):
    llmcli.assert_egress()                        # 缺省 ollama URL 本地
    assert llmcli._egress_checked


def test_egress_deny_private_ip_ok(guard, monkeypatch):
    monkeypatch.setenv("LLM_API_URL", "http://10.20.30.40:8000/v1")
    llmcli.assert_egress()


def test_egress_deny_dot_local_ok(guard, monkeypatch):
    monkeypatch.setenv("LLM_API_URL", "http://llm.lan.local:8000/v1")
    llmcli.assert_egress()


def test_egress_deny_custom_allow_host_ok(guard, monkeypatch):
    monkeypatch.setenv("LLM_API_URL", "https://llm.example.com/v1")
    monkeypatch.setenv("MOSS_LLM_ALLOW_HOSTS", "llm.example.com")
    llmcli.assert_egress()


def test_egress_allow_public_ok(guard, monkeypatch):
    monkeypatch.setenv("MOSS_LLM_EGRESS", "allow")
    monkeypatch.setenv("LLM_API_URL", "https://api.deepseek.com/v1")
    llmcli.assert_egress()


def test_egress_checked_once(guard):
    llmcli.assert_egress()
    llmcli.assert_egress()                        # 幂等：第二次直接返回


def test_llmclient_init_triggers_guard(guard, monkeypatch):
    monkeypatch.setenv("LLM_API_URL", "https://public.example.com/v1")
    with pytest.raises(SystemExit):
        llmcli.LLMClient()


# ── D1 三态健康 ─────────────────────────────────────────────


def test_schema_version_persisted(tmp_path):
    Storage(str(tmp_path))
    conn = Storage(str(tmp_path))._connect()
    try:
        v = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()["value"]
    finally:
        conn.close()
    assert int(v) == SCHEMA_VERSION          # 代数语义见 storage.SCHEMA_VERSION 注释


@pytest.fixture()
def health_web(monkeypatch):
    from moss.web import server
    monkeypatch.setattr(server, "_health_db", lambda: (True, SCHEMA_VERSION))
    monkeypatch.setattr(server, "_health_llm", lambda: "unreachable")
    from fastapi.testclient import TestClient
    return TestClient(server.app)


def test_health_degraded_without_llm(health_web):
    r = health_web.get("/api/health")
    assert r.status_code == 200
    j = r.json()
    assert j["db"] == "ok"
    assert j["llm"] == "unreachable"
    assert j["status"] in ("ok", "degraded")     # 取决于本机有无 Java
    assert j["reasoner_mode"] == ("HermiT" if j["java"] else "Python-Fallback")
    assert j["schema_version"] == SCHEMA_VERSION
    assert j["version"]                          # 包版本


def test_health_open_path_with_token(health_web, monkeypatch):
    """设了服务令牌，/api/health 仍开放（compose healthcheck 依赖）。"""
    from moss.web import server
    monkeypatch.setattr(server, "_API_TOKEN", "secret-token")
    assert health_web.get("/api/health").status_code == 200
    r = health_web.get("/api/decisions")
    assert r.status_code == 401


def test_health_db_probe(tmp_path):
    from moss.web.server import _health_db
    st = Storage(str(tmp_path))
    ok, ver = _health_db(st)
    assert ok and ver == SCHEMA_VERSION


def test_healthcheck_module_states(monkeypatch):
    import moss.healthcheck as hc
    # Web 探测返回 down → 退出码 1
    monkeypatch.setattr(hc, "_http_health", lambda: {"status": "down"})
    assert hc.main() == 1
    # ok / degraded → 0
    monkeypatch.setattr(hc, "_http_health", lambda: {"status": "degraded"})
    assert hc.main() == 0
    # Web 未起：回退本地 DB
    monkeypatch.setattr(hc, "_http_health", lambda: None)
    monkeypatch.setattr(hc, "_local_db_ok", lambda: True)
    assert hc.main() == 0
    monkeypatch.setattr(hc, "_local_db_ok", lambda: False)
    assert hc.main() == 1


# ── #36 备份 / 恢复（P1）────────────────────────────────────


def _seeded_data_dir(tmp_path, n=3) -> Path:
    from moss.engine import GovernanceEngine
    d = tmp_path / "data"
    d.mkdir()
    eng = GovernanceEngine(Storage(str(d)))
    for i in range(n):
        eng.create_decision(title=f"决策{i}", owner="张三")
    (d / "events.jsonl").write_text('{"type":"t"}\n', encoding="utf-8")
    (d / "credentials").write_text('{"session":"secret"}', encoding="utf-8")
    (d / "ontology-build").mkdir()
    (d / "ontology-build" / "moss.ttl").write_text("# ttl", encoding="utf-8")
    return d


def test_backup_manifest_contents_and_excludes_secrets(tmp_path):
    from moss import backup as bk
    data = _seeded_data_dir(tmp_path)
    out = bk.create_backup(tmp_path / "bk", data_dir=data)
    m = bk.load_manifest(out)
    assert set(m["files"]) == {"governance.db", "events.jsonl", "ontology-build/moss.ttl"}
    assert "credentials" not in json.dumps(m["files"])       # 秘密不入包
    assert m["counts"]["decisions"] == 3 and m["schema_version"] == SCHEMA_VERSION
    problems, _ = bk.verify_backup(out)
    assert problems == []


def test_restore_roundtrip_loses_post_backup_writes(tmp_path):
    """备份后新增一条决策，再恢复 → 该决策不存在；计数与清单一致；reason_graph 可跑。"""
    from moss import backup as bk
    from moss.engine import GovernanceEngine
    data = _seeded_data_dir(tmp_path, n=2)
    out = bk.create_backup(tmp_path / "bk", data_dir=data)
    GovernanceEngine(Storage(str(data))).create_decision(title="备份之后新增")  # 3 条
    assert len(GovernanceEngine(Storage(str(data))).graph.decisions) == 3

    rep = bk.restore_backup(out, data_dir=data, force=True)
    assert rep["problems"] == [] and rep["reason_graph"] == "ok"
    assert rep["counts_match"] is True
    eng = GovernanceEngine(Storage(str(data)))
    assert len(eng.graph.decisions) == 2
    assert "备份之后新增" not in {d.title for d in eng.graph.decisions.values()}
    # 恢复本身记一行审计
    rows = eng.storage.list_audit("workspace", "system")
    assert rows and rows[-1]["reason"] == "restore" and "restored_from" in rows[-1]["new_value"]


def test_restore_tampered_byte_refused_and_db_untouched(tmp_path):
    from moss import backup as bk
    from moss.engine import GovernanceEngine
    data = _seeded_data_dir(tmp_path, n=1)
    out = bk.create_backup(tmp_path / "bk", data_dir=data)
    db = out / "governance.db"
    raw = bytearray(db.read_bytes())
    raw[-1] ^= 0xFF
    db.write_bytes(bytes(raw))
    GovernanceEngine(Storage(str(data))).create_decision(title="现有数据")  # 目标有 2 条

    problems, _ = bk.verify_backup(out)
    assert any("sha256" in p for p in problems)
    with pytest.raises(bk.BackupError, match="库未动"):
        bk.restore_backup(out, data_dir=data, force=True)
    assert len(GovernanceEngine(Storage(str(data))).graph.decisions) == 2  # 未动


def test_backup_without_manifest_is_invalid(tmp_path):
    """反例：备份中途失败（无 manifest）→ 识别为无效备份并拒绝。"""
    from moss import backup as bk
    data = _seeded_data_dir(tmp_path, n=1)
    out = bk.create_backup(tmp_path / "bk", data_dir=data)
    (out / bk.MANIFEST).unlink()
    with pytest.raises(bk.BackupError, match="无效备份"):
        bk.verify_backup(out)


def test_backup_newer_schema_refused_as_downgrade(tmp_path):
    from moss import backup as bk
    data = _seeded_data_dir(tmp_path, n=1)
    out = bk.create_backup(tmp_path / "bk", data_dir=data)
    m = bk.load_manifest(out)
    m["schema_version"] = SCHEMA_VERSION + 1
    (out / bk.MANIFEST).write_text(json.dumps(m), encoding="utf-8")
    problems, _ = bk.verify_backup(out)
    assert any("不支持降级" in p for p in problems)
    with pytest.raises(bk.BackupError):
        bk.restore_backup(out, data_dir=data, force=True)


def test_restore_dry_run_and_overwrite_guard(tmp_path):
    from moss import backup as bk
    data = _seeded_data_dir(tmp_path, n=1)
    out = bk.create_backup(tmp_path / "bk", data_dir=data)
    rep = bk.restore_backup(out, data_dir=data, dry_run=True)
    assert rep["dry_run"] is True
    with pytest.raises(bk.BackupError, match="--force"):
        bk.restore_backup(out, data_dir=data)               # 目标已有库且未 force


def test_restore_refuses_when_db_in_use(tmp_path):
    """serve 占用库（排他锁拿不到）→ 拒绝并提示停服。"""
    import sqlite3
    from moss import backup as bk
    data = _seeded_data_dir(tmp_path, n=1)
    out = bk.create_backup(tmp_path / "bk", data_dir=data)
    holder = sqlite3.connect(str(data / "governance.db"), isolation_level=None)
    holder.execute("BEGIN EXCLUSIVE")
    try:
        with pytest.raises(bk.BackupError, match="正在被使用"):
            bk._assert_db_not_in_use(data / "governance.db")
    finally:
        holder.rollback()
        holder.close()


def test_restore_migrates_older_backup_forward(tmp_path):
    """老代数备份（schema 3：无 audit_log）恢复到当前程序 → 向前迁移，业务计数一致。"""
    from moss import backup as bk
    from moss.engine import GovernanceEngine
    data = _seeded_data_dir(tmp_path, n=2)
    conn = sqlite3_connect(data / "governance.db")
    conn.execute("DROP TABLE audit_log")
    conn.execute("UPDATE meta SET value='3' WHERE key='schema_version'")
    conn.commit()
    conn.close()
    out = bk.create_backup(tmp_path / "bk", data_dir=data)
    assert bk.load_manifest(out)["schema_version"] == 3

    target = tmp_path / "fresh"
    rep = bk.restore_backup(out, data_dir=target, force=True)
    assert rep["migrate"] == f"3 → {SCHEMA_VERSION}"
    assert rep["schema_after"] == SCHEMA_VERSION
    assert rep["counts_match"] is True
    eng = GovernanceEngine(Storage(str(target)))
    assert len(eng.graph.decisions) == 2
    assert eng.storage.verify_audit()[0] is True       # 迁移后审计链（含 restore 行）完整


def sqlite3_connect(path):
    return sqlite3.connect(str(path))


# ── #37 可观测性（P1）───────────────────────────────────────


def test_metrics_render_prometheus_text():
    from moss import metrics as mt
    mt.reset()
    mt.inc("moss_extraction_total", {"result": "ok"}, 2)
    mt.inc("moss_extraction_total", {"result": "failed"})
    mt.observe("moss_reason_seconds", {"path": "python"}, 0.03)
    mt.observe("moss_reason_seconds", {"path": "python"}, 0.7)
    text = mt.render({"moss_decisions_total": {("status", "OPEN"): 7}})
    assert 'moss_extraction_total{result="ok"} 2' in text
    assert 'moss_extraction_total{result="failed"} 1' in text
    assert 'moss_reason_seconds_bucket{path="python",le="0.05"} 1' in text
    assert 'moss_reason_seconds_bucket{path="python",le="+Inf"} 2' in text
    assert 'moss_reason_seconds_count{path="python"} 2' in text
    assert 'moss_decisions_total{status="OPEN"} 7' in text
    assert "# TYPE moss_reason_seconds histogram" in text
    # 标签转义：引号 / 反斜杠不破坏格式
    mt.inc("moss_weird", {"k": 'a"b\\c'})
    assert 'moss_weird{k="a\\"b\\\\c"} 1' in mt.render()
    mt.reset()


def test_metrics_endpoint_requires_token_when_set(monkeypatch):
    from moss.web import server
    client = TestClient(server.app)
    monkeypatch.setattr(server, "_API_TOKEN", "secret")
    assert client.get("/api/metrics").status_code == 401          # 不在开放路径
    r = client.get("/api/metrics", headers={"Authorization": "Bearer secret"})
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/plain")
    body = r.text
    assert body.startswith("# MOSS metrics") or "moss_" in body
    assert ("moss_decisions_total" in body) or ("moss_scrape_error" in body)
    assert client.get("/api/health").status_code == 200            # health 仍开放


def test_http_metrics_recorded_with_route_template():
    from moss import metrics as mt
    from moss.web import server
    mt.reset()
    client = TestClient(server.app)
    assert client.get("/api/health").status_code == 200
    body = mt.render()
    assert 'moss_http_requests_total{method="GET",route="/api/health",status="200"} 1' in body
    assert "moss_http_request_duration_seconds_count" in body
    # 未进入路由的请求：数字段折叠成 {id}（标签基数受控）
    client.get("/api/decisions/265101")  # 404 / 200 均可；关键是 route 标签不等于原始路径
    routes = [ln for ln in mt.render().splitlines() if "moss_http_requests_total{" in ln]
    assert all("/api/decisions/265101" not in ln for ln in routes)
    mt.reset()


def test_reason_graph_timing_wrapper_records_path():
    from moss import metrics as mt
    from moss.web import server
    from moss.models import GovernanceGraph
    mt.reset()
    server.reason_graph(GovernanceGraph())  # 空图：推理可跑，耗时入直方图
    assert "moss_reason_seconds_count{path=" in mt.render()
    mt.reset()


def test_json_logging_fields_and_correlation(tmp_path):
    import io
    import logging
    from moss.logging_setup import setup_logging
    from moss.engine import GovernanceEngine
    buf = io.StringIO()
    setup_logging(json_mode=True, stream=buf)
    try:
        eng = GovernanceEngine(Storage(str(tmp_path)))
        with eng.audit_context(actor="zhang", correlation="corr-1"):
            logging.getLogger("moss.test").info("hello %s", "world")
        line = json.loads(buf.getvalue().strip().splitlines()[-1])
    finally:
        setup_logging(json_mode=False, stream=io.StringIO())  # 复位，不影响其它用例
    assert line["level"] == "info" and line["module"] == "moss.test"
    assert line["msg"] == "hello world"
    assert line["tenant"] == "default" and line["correlation"] == "corr-1"
    assert "+08:00" in line["ts"] or line["ts"].endswith("Z") or "T" in line["ts"]  # aware ISO


def test_doctor_checks_on_isolated_workspace(tmp_path, monkeypatch):
    from moss import doctor
    base = cfgmod.get_config()
    isolated = cfgmod.Config(llm=base.llm, app=base.app, data_dir=str(tmp_path / "ws-data"))
    monkeypatch.setattr(cfgmod, "_config_cache", isolated)
    checks = doctor.run_checks()
    by = {c.name: c for c in checks}
    assert {"version", "timezone", "data_dir", "disk", "database", "audit_chain",
            "reasoner", "llm", "skills", "inbox"} <= set(by)
    assert by["data_dir"].status == "ok" and by["database"].status == "ok"
    assert by["llm"].status in ("ok", "warn")          # 不可达是降级，不是故障
    assert doctor.exit_code(checks) == 0
    text = doctor.render(checks)
    assert "结论" in text
    # 故障 → 非零
    assert doctor.exit_code([doctor.Check("x", "fail", "boom")]) == 1


def test_doctor_detects_unwritable_data_dir(tmp_path, monkeypatch):
    from moss import doctor
    base = cfgmod.get_config()
    locked = tmp_path / "locked"
    locked.mkdir()
    locked.chmod(0o500)  # 只读目录内不可建文件（root 环境下会跳过）
    isolated = cfgmod.Config(llm=base.llm, app=base.app, data_dir=str(locked / "data"))
    monkeypatch.setattr(cfgmod, "_config_cache", isolated)
    checks = doctor.run_checks()
    by = {c.name: c for c in checks}
    if by["data_dir"].status == "fail":                 # 非 root
        assert doctor.exit_code(checks) == 1
    locked.chmod(0o700)
