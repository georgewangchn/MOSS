"""M6 决策契约 · Web amend 端点（T-12）。

承接 docs/研发方案/子方案/M6-决策契约与导出.md §四 T-12 与 D6。锁：PATCH 可写 goal 与
三组列表；传 [] 即清空（显式），未传的不动；清空也是承诺变更 → version +1；
响应经 model_dump 自动带新字段。
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from moss.engine import GovernanceEngine
from moss.storage import Storage


@pytest.fixture()
def web(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from moss.web import server

    eng = GovernanceEngine(Storage(str(tmp_path)))
    monkeypatch.setattr(server, "get_engine", lambda: eng)
    return TestClient(server.app), eng


def test_t12_patch_sets_contract_fields_and_response_carries_them(web):
    # Given
    client, eng = web
    d = eng.create_decision(title="T", goal="旧目标", constraints=["旧约束"])

    # When
    r = client.patch(f"/api/decisions/{d.id}", json={
        "goal": "新目标",
        "acceptance_criteria": ["标准一", "标准二"],
        "evidence_requirements": ["证据一"],
        "constraints": ["约束A", "约束B"],
    })

    # Then
    assert r.status_code == 200
    body = r.json()
    assert body["goal"] == "新目标"
    assert body["acceptance_criteria"] == ["标准一", "标准二"]
    assert body["constraints"] == ["约束A", "约束B"]
    assert body["version"] == 2


def test_t12_patch_with_empty_list_clears_and_bumps_version(web):
    # Given
    client, eng = web
    d = eng.create_decision(title="T", constraints=["旧约束"], acceptance_criteria=["旧标准"])
    assert eng.get_decision(d.id).version == 1

    # When：只清空 constraints，acceptance_criteria 未传 → 不动
    r = client.patch(f"/api/decisions/{d.id}", json={"constraints": []})

    # Then
    assert r.status_code == 200
    got = eng.get_decision(d.id)
    assert got.constraints == []
    assert got.acceptance_criteria == ["旧标准"]
    assert got.version == 2


def _feedback_dir(tmp_path, decision_id: str, verdict: str = "DEVIATION") -> Path:
    fb = tmp_path / "fb"
    fb.mkdir(exist_ok=True)
    (fb / "FB-0001.json").write_text(json.dumps({
        "schema_version": "modou/feedback@1.1", "feedback_id": "FB-0001",
        "correlation_id": "ASM-1", "deliverable_accepted": verdict, "subject": "T-1",
        "decision": {"id": decision_id, "version": "MOSS-DEC-x@v1", "version_source": "authoritative"},
        "decision_findings": [],
    }), encoding="utf-8")
    return fb


def test_t13_dashboard_carries_acceptance_block(web, tmp_path):
    from moss.feedback_import import import_feedback

    client, eng = web
    running = eng.create_decision(title="R", goal="G")
    eng.transition_status(running.id, "RUNNING")
    done = eng.create_decision(title="D")
    eng.transition_status(done.id, "RUNNING")
    eng.transition_status(done.id, "DONE")

    before = client.get("/api/dashboard").json()["acceptance"]
    assert set(before) == {"assessed", "by_verdict", "unassessed", "done_without_assessment", "latest"}
    assert (before["assessed"], before["unassessed"], before["done_without_assessment"]) == (0, 2, 1)
    assert before["by_verdict"] == {} and before["latest"] == {}

    import_feedback(eng, _feedback_dir(tmp_path, running.id))

    after = client.get("/api/dashboard").json()["acceptance"]
    assert (after["assessed"], after["unassessed"], after["done_without_assessment"]) == (1, 1, 1)
    assert after["by_verdict"] == {"DEVIATION": 1}
    assert after["latest"] == {running.id: "DEVIATION"}


def test_t13_dashboard_acceptance_respects_rbac_scope(web, tmp_path):
    from moss import auth
    from moss.feedback_import import import_feedback

    client, eng = web
    eng.create_decision(title="我的", owner="张三", department="研发")
    other = eng.create_decision(title="别人的", owner="李四", department="销售")
    import_feedback(eng, _feedback_dir(tmp_path, other.id))
    auth.create_user(eng.storage, "zs", "pw", display_name="张三", role="owner")
    client.post("/api/login", json={"username": "zs", "password": "pw"})

    acc = client.get("/api/dashboard").json()["acceptance"]

    assert (acc["assessed"], acc["unassessed"]) == (0, 1)
    assert acc["latest"] == {}


def test_t13_decision_detail_carries_latest_verdict(web, tmp_path):
    from moss.feedback_import import import_feedback

    client, eng = web
    d = eng.create_decision(title="T")
    assert client.get(f"/api/decisions/{d.id}").json()["acceptance"] == {"latest_verdict": None}

    import_feedback(eng, _feedback_dir(tmp_path, d.id))

    assert client.get(f"/api/decisions/{d.id}").json()["acceptance"] == {"latest_verdict": "DEVIATION"}
