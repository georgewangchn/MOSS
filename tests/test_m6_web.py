"""M6 决策契约 · Web amend 端点（T-12）。

承接 docs/研发方案/子方案/M6-决策契约与导出.md §四 T-12 与 D6。锁：PATCH 可写 goal 与
三组列表；传 [] 即清空（显式），未传的不动；清空也是承诺变更 → version +1；
响应经 model_dump 自动带新字段。
"""
from __future__ import annotations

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
