"""M6 决策契约 · moss-export@1 导出（T-07 / T-08 / T-09）。

承接 docs/研发方案/子方案/M6-决策契约与导出.md §四与 D4。锁：导出形状与 MoDou adapter
`_entry` 读取的键一一对应（deadline 严格 YYYY-MM-DD、version 匹配 MOSS-DEC-<id>@v<n>、
缺失字段诚实输出 null / []）、原子落盘无 .tmp 残留、CLI --id 含不存在 id 时 fail-loud。
"""
from __future__ import annotations

import json
from datetime import datetime

from click.testing import CliRunner

from moss.cli import main as cli_main
from moss.decision_export import (
    DECISION_REF_RE,
    EXPORT_SCHEMA,
    build_export,
    decision_ref,
    write_export,
)
from moss.engine import GovernanceEngine
from moss.models import Decision
from moss.storage import Storage

ENTRY_KEYS = {
    "id", "title", "goal", "owner", "deadline", "status", "raw_statement",
    "acceptance_criteria", "evidence_requirements", "constraints", "version",
}


def test_t07_export_shape_matches_moss_export_v1_contract():
    # Given：一条全字段决策 + 一条无契约字段决策
    full = Decision(
        id="260601", title="V2.0 周五交付", goal="完成 V2.0 版本交付", owner="pm",
        deadline=datetime.fromisoformat("2026-11-27T23:59:00+08:00"), status="RUNNING",
        raw_statement="周五完成 V2.0 版本交付。",
        acceptance_criteria=["三类性能指标均附原始数据来源"],
        evidence_requirements=["性能指标附原始数据来源"],
        constraints=["预算不超过 5 万元"],
        version=2,
    )
    bare = Decision(id="260602", title="无契约字段")

    # When
    export = build_export(
        [bare, full], generated_at=datetime.fromisoformat("2026-12-25T10:00:00+08:00")
    )

    # Then：顶层
    assert export["schema_version"] == EXPORT_SCHEMA == "moss-export@1"
    assert export["generated_at"] == "2026-12-25T10:00:00+08:00"
    assert export["generator"].startswith("moss ")
    assert [e["id"] for e in export["decisions"]] == ["260601", "260602"]

    # Then：每条键集 == 契约
    for entry in export["decisions"]:
        assert set(entry) == ENTRY_KEYS

    e = export["decisions"][0]
    assert e["deadline"] == "2026-11-27"
    assert e["version"] == "MOSS-DEC-260601@v2" == decision_ref(full)
    assert DECISION_REF_RE.fullmatch(e["version"])
    assert e["acceptance_criteria"] == ["三类性能指标均附原始数据来源"]

    b = export["decisions"][1]
    assert b["goal"] is None and b["deadline"] is None and b["owner"] is None
    assert b["acceptance_criteria"] == [] and b["evidence_requirements"] == [] and b["constraints"] == []
    assert b["version"] == "MOSS-DEC-260602@v1"


def test_t08_write_export_replaces_atomically_without_tmp_residue(tmp_path):
    # Given：目标文件已有旧内容
    target = tmp_path / "exports" / "moss-export.json"
    target.parent.mkdir()
    target.write_text('{"stale": true}', encoding="utf-8")
    export = build_export([Decision(id="260601", title="T")])

    # When
    written = write_export(target, export)

    # Then：内容完整替换、可解析、目录无 .tmp
    assert written == target
    assert json.loads(target.read_text(encoding="utf-8")) == export
    assert [p.name for p in target.parent.iterdir()] == ["moss-export.json"]


def test_t09_cli_rejects_unknown_id_loudly(tmp_path, monkeypatch):
    eng = GovernanceEngine(Storage(str(tmp_path)))
    created = eng.create_decision(title="T")
    monkeypatch.setattr(cli_main, "get_engine", lambda: eng)

    result = CliRunner().invoke(
        cli_main.main, ["export-decisions", "--id", created.id, "--id", "999999"]
    )

    assert result.exit_code == 1
    assert "999999" in result.output


def test_t09_cli_stdout_and_out_file(tmp_path, monkeypatch):
    eng = GovernanceEngine(Storage(str(tmp_path)))
    eng.create_decision(title="T", goal="G")
    monkeypatch.setattr(cli_main, "get_engine", lambda: eng)
    runner = CliRunner()

    stdout = runner.invoke(cli_main.main, ["export-decisions"])

    assert stdout.exit_code == 0
    data = json.loads(stdout.output)
    assert data["schema_version"] == "moss-export@1"
    assert len(data["decisions"]) == 1

    out = tmp_path / "x.json"

    written = runner.invoke(cli_main.main, ["export-decisions", "--out", str(out)])

    assert written.exit_code == 0
    assert json.loads(out.read_text(encoding="utf-8"))["decisions"][0]["goal"] == "G"
