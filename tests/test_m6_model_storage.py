"""M6 决策契约 · 模型与存储层（T-01 / T-02 / T-03）。

承接 docs/研发方案/子方案/M6-决策契约与导出.md §四。锁三件事：
schema 5→6 幂等迁移（旧行 version=1、列表=[]）、旧 JSON 经 pydantic 默认值补齐、
新五字段经 SQLite（列表存 JSON 文本）往返相等。
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from pathlib import Path

from moss.models import Decision, GovernanceGraph
from moss.storage import SCHEMA_VERSION, Storage

M6_COLUMNS = ("goal", "acceptance_criteria", "evidence_requirements", "constraints", "version")
EMPTY_EDGES = {"issue_to_decision": {}, "decision_to_updates": {}, "decision_to_assignment": {}}


def _decision_columns(db_path: Path) -> set[str]:
    """裸 sqlite3 读列：构造 Storage() 会触发 _migrate，不能用来断言「迁移前」形态。"""
    conn = sqlite3.connect(db_path)
    try:
        return {row[1] for row in conn.execute("PRAGMA table_info(decisions)")}
    finally:
        conn.close()


def _meta_schema_version(db_path: Path) -> str:
    conn = sqlite3.connect(db_path)
    try:
        row = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
    finally:
        conn.close()
    return str(row[0])


def test_t01_v5_db_migrates_forward_with_defaults(tmp_path):
    # Given：一个带旧行的 v5 库（无 M6 列）
    Storage(str(tmp_path)).save(
        GovernanceGraph(decisions={"260601": Decision(id="260601", title="旧决策")})
    )
    db = tmp_path / "governance.db"
    conn = sqlite3.connect(db)
    conn.execute("UPDATE meta SET value='5' WHERE key='schema_version'")
    for col in M6_COLUMNS:
        conn.execute(f"ALTER TABLE decisions DROP COLUMN {col}")
    conn.commit()
    conn.close()
    assert not (set(M6_COLUMNS) & _decision_columns(db))

    # When：重新打开（_init_db → _migrate）
    reopened = Storage(str(tmp_path))

    # Then：列回来了、代数前进、旧行取默认值
    assert set(M6_COLUMNS) <= _decision_columns(db)
    assert _meta_schema_version(db) == "6"
    assert SCHEMA_VERSION == 6
    legacy = reopened.load().decisions["260601"]
    assert legacy.version == 1
    assert legacy.goal is None
    assert legacy.acceptance_criteria == []
    assert legacy.evidence_requirements == []
    assert legacy.constraints == []


def test_t02_legacy_graph_json_validates_with_defaults(tmp_path):
    # Given：M6 之前的整图导出（无新字段）
    legacy = {
        "decisions": {
            "260601": {
                "id": "260601", "title": "旧决策", "source": "ingest",
                "issue_id": None, "owner": None, "department": None, "dependency": None,
                "depends_on": [], "domain": None, "owner_role": None,
                "created_at": "2026-06-01T00:00:00+08:00", "deadline": None,
                "status": "OPEN", "progress": 0.0, "risk_level": "LOW",
                "last_update_at": None, "raw_statement": "原文",
                "rev": 0, "field_sources": {},
            }
        },
        "issues": {}, "updates": [], "assignments": [], "edges": EMPTY_EDGES,
    }
    path = tmp_path / "legacy.json"
    path.write_text(json.dumps(legacy, ensure_ascii=False), encoding="utf-8")

    # When
    storage = Storage(str(tmp_path))
    storage.import_json(path)

    # Then
    decision = storage.load().decisions["260601"]
    assert decision.version == 1
    assert decision.goal is None
    assert decision.acceptance_criteria == []
    assert decision.evidence_requirements == []
    assert decision.constraints == []


def test_t03_contract_fields_roundtrip_through_sqlite(tmp_path):
    # Given：一条带全部契约字段的决策
    decision = Decision(
        id="260602",
        title="V2.0 周五交付",
        goal="完成 V2.0 版本交付",
        acceptance_criteria=["三类性能指标均附原始数据来源", "完整测试报告"],
        evidence_requirements=["性能指标附原始数据来源"],
        constraints=["预算不超过 5 万元"],
        deadline=datetime.fromisoformat("2026-11-27T00:00:00+08:00"),
    )
    assert decision.version == 1
    storage = Storage(str(tmp_path))

    # When：save → load（列表经 JSON 文本列）
    storage.save(GovernanceGraph(decisions={decision.id: decision}))

    # Then：五字段与 deadline 往返相等
    back = storage.load().decisions["260602"]
    assert back.goal == decision.goal
    assert back.acceptance_criteria == decision.acceptance_criteria
    assert back.evidence_requirements == decision.evidence_requirements
    assert back.constraints == decision.constraints
    assert back.version == 1
    assert back.deadline == decision.deadline
