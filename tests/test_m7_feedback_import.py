"""M7 学习回环 · MoDou 反馈消费（modou/feedback@1.1 → 决策 Update）。

承接 MoDou docs/三Runtime统一体系_第一性原理评估.md U1：三 Runtime 回环的最后一环。
锁：反馈落为 source=modou 的 Update、不改 status / progress / risk / version（RUNNING 决策不动；
OPEN 决策转 RUNNING 是 add_update 既有语义，接受）、feedback_id 幂等、
未匹配 decision id 进报告、未绑定跳过、坏文件与错 schema 记进报告不吞。
"""
from __future__ import annotations

import json
from pathlib import Path

from moss.engine import GovernanceEngine
from moss.feedback_import import SOURCE, import_feedback
from moss.storage import Storage


def _envelope(
    decision_id: str | None,
    feedback_id: str = "FB-20261127-000001",
    schema: str = "modou/feedback@1.1",
) -> dict:
    env = {
        "schema_version": schema,
        "feedback_id": feedback_id,
        "correlation_id": "ASM-0001",
        "deliverable_accepted": "DEVIATION",
        "decision_outcome": "TARGET_MISS",
        "execution_completed": "yes",
        "subject": "T-042",
        "decision_findings": [{"code": "BASELINE_DEFICIENT"}, {"code": "SPEC_INCOMPLETE"}],
        "producer": {"runtime": "modou", "version": "3.7.0", "schema": schema},
    }
    if decision_id is not None:
        env["decision"] = {"id": decision_id, "version": "MOSS-DEC-x@v1", "version_source": "authoritative"}
    return env


def _write(directory: Path, name: str, payload: object) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    text = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
    (directory / name).write_text(text, encoding="utf-8")


def _running_engine(tmp_path) -> tuple[GovernanceEngine, str]:
    eng = GovernanceEngine(Storage(str(tmp_path)))
    d = eng.create_decision(title="T", goal="G")
    eng.transition_status(d.id, "RUNNING")
    return eng, d.id


def test_t01_feedback_lands_as_update_without_touching_decision_state(tmp_path):
    # Given：一条 RUNNING 决策 + 一封 DEVIATION 反馈
    eng, did = _running_engine(tmp_path)
    before = eng.get_decision(did)
    _write(tmp_path / "fb", "FB-20261127-000001.json", _envelope(did))

    # When
    report = import_feedback(eng, tmp_path / "fb")

    # Then：一条 source=modou 的 Update；status / progress / risk / version 不动
    assert (report.imported, report.unmatched, report.invalid) == (1, (), ())
    (u,) = eng.get_updates(did)
    assert u.source == SOURCE == "modou"
    assert "deliverable=DEVIATION" in u.content
    assert "outcome=TARGET_MISS" in u.content
    assert "findings=BASELINE_DEFICIENT,SPEC_INCOMPLETE" in u.content
    assert "fb=FB-20261127-000001" in u.content
    after = eng.get_decision(did)
    assert (after.status, after.progress, after.risk_level, after.version) == (
        before.status, before.progress, before.risk_level, before.version
    )


def test_t02_reimport_is_idempotent(tmp_path):
    eng, did = _running_engine(tmp_path)
    _write(tmp_path / "fb", "FB-20261127-000001.json", _envelope(did))
    assert import_feedback(eng, tmp_path / "fb").imported == 1

    report = import_feedback(eng, tmp_path / "fb")

    assert (report.imported, report.duplicates) == (0, 1)
    assert len(eng.get_updates(did)) == 1


def test_t03_unmatched_decision_id_is_reported_not_imported(tmp_path):
    eng, did = _running_engine(tmp_path)
    _write(tmp_path / "fb", "FB-20261127-000001.json", _envelope("999999"))

    report = import_feedback(eng, tmp_path / "fb")

    assert report.unmatched == ("999999",)
    assert report.imported == 0
    assert eng.get_updates(did) == []


def test_t04_unbound_skipped_and_bad_files_reported(tmp_path):
    eng, did = _running_engine(tmp_path)
    fb = tmp_path / "fb"
    _write(fb, "FB-20261127-000001.json", _envelope(None))                                # 未绑定
    _write(fb, "FB-20261127-000002.json", "{not json")                                     # 坏 JSON
    _write(fb, "FB-20261127-000003.json", _envelope(did, schema="something/else@9"))      # 错 schema
    _write(fb, "FB-20261127-000004.json", _envelope(did, feedback_id="FB-20261127-000004"))  # 正常
    (fb / "notes.txt").write_text("ignored", encoding="utf-8")                            # 非 FB-*.json 不读

    report = import_feedback(eng, fb)

    assert (report.imported, report.unbound) == (1, 1)
    assert [item.split(":")[0] for item in report.invalid] == [
        "FB-20261127-000002.json", "FB-20261127-000003.json"
    ]
    (u,) = eng.get_updates(did)
    assert "fb=FB-20261127-000004" in u.content


def test_t05_open_decision_becomes_running_on_feedback(tmp_path):
    # add_update 既有语义：首条进展更新 OPEN→RUNNING。反馈也是活动——MOSS 还显示 OPEN 说明它落后于现实
    eng = GovernanceEngine(Storage(str(tmp_path)))
    d = eng.create_decision(title="T")
    _write(tmp_path / "fb", "FB-20261127-000001.json", _envelope(d.id))

    import_feedback(eng, tmp_path / "fb")

    assert eng.get_decision(d.id).status == "RUNNING"


def test_t06_cli_imports_and_exits_zero(tmp_path, monkeypatch):
    from click.testing import CliRunner

    from moss.cli import main as cli_main

    eng, did = _running_engine(tmp_path)
    _write(tmp_path / "fb", "FB-20261127-000001.json", _envelope(did))
    monkeypatch.setattr(cli_main, "get_engine", lambda: eng)

    result = CliRunner().invoke(cli_main.main, ["feedback-import", str(tmp_path / "fb")])

    assert result.exit_code == 0
    assert "导入 1" in result.output
    assert len(eng.get_updates(did)) == 1


def test_t06_cli_exits_one_on_unmatched(tmp_path, monkeypatch):
    from click.testing import CliRunner

    from moss.cli import main as cli_main

    eng, _ = _running_engine(tmp_path)
    _write(tmp_path / "fb", "FB-20261127-000001.json", _envelope("999999"))
    monkeypatch.setattr(cli_main, "get_engine", lambda: eng)

    result = CliRunner().invoke(cli_main.main, ["feedback-import", str(tmp_path / "fb")])

    assert result.exit_code == 1
    assert "999999" in result.output


def test_t07_summary_counts_assessed_unassessed_and_done_without(tmp_path):
    from moss.feedback_import import acceptance_summary

    eng, running = _running_engine(tmp_path)
    done = eng.create_decision(title="D")
    eng.transition_status(done.id, "RUNNING")
    eng.transition_status(done.id, "DONE")
    eng.create_decision(title="U")  # 第三条：OPEN，无反馈

    # 无反馈时：三条未评估，其中一条 DONE 却未经独立评估
    s0 = acceptance_summary(eng)
    assert (s0.assessed, s0.by_verdict, s0.unassessed, s0.done_without_assessment) == (0, {}, 3, 1)

    _write(tmp_path / "fb", "FB-20261127-000001.json", _envelope(running))
    import_feedback(eng, tmp_path / "fb")

    s1 = acceptance_summary(eng)
    assert (s1.assessed, s1.by_verdict, s1.unassessed, s1.done_without_assessment) == (
        1, {"DEVIATION": 1}, 2, 1,
    )


def test_t08_latest_verdict_wins(tmp_path):
    from moss.feedback_import import latest_verdict

    eng, did = _running_engine(tmp_path)
    _write(tmp_path / "fb", "FB-20261127-000001.json", _envelope(did, feedback_id="FB-20261127-000001"))
    _write(tmp_path / "fb", "FB-20261127-000002.json", _envelope(did, feedback_id="FB-20261127-000002"))
    (tmp_path / "fb" / "FB-20261127-000002.json").write_text(
        json.dumps(_envelope(did, feedback_id="FB-20261127-000002") | {"deliverable_accepted": "PASS"}),
        encoding="utf-8",
    )
    import_feedback(eng, tmp_path / "fb")

    assert len(eng.get_updates(did)) == 2
    assert latest_verdict(eng, did) == "PASS"


def test_t09_cli_feedback_status_prints_distribution(tmp_path, monkeypatch):
    from click.testing import CliRunner

    from moss.cli import main as cli_main

    eng, did = _running_engine(tmp_path)
    _write(tmp_path / "fb", "FB-20261127-000001.json", _envelope(did))
    import_feedback(eng, tmp_path / "fb")
    monkeypatch.setattr(cli_main, "get_engine", lambda: eng)

    result = CliRunner().invoke(cli_main.main, ["feedback-status"])

    assert result.exit_code == 0
    assert "已评估 1" in result.output
    assert "DEVIATION: 1" in result.output


def _envelope_kind(decision_id: str, feedback_id: str, kind: str, verdict: str) -> dict:
    env = _envelope(decision_id, feedback_id=feedback_id)
    env.update(kind=kind, deliverable_accepted=verdict)
    return env


def test_t10_design_level_verdict_speaks_for_the_decision(tmp_path):
    """真实板 dry-run 暴露：一个决策绑 design + N 条 item，信封全落在同一决策上，
    「最新一封」取决于导入顺序。design 级评估是聚合，应代表决策。"""
    from moss.feedback_import import latest_verdict

    eng, did = _running_engine(tmp_path)
    fb = tmp_path / "fb"
    _write(fb, "FB-20270101-000001.json", _envelope_kind(did, "FB-20270101-000001", "design", "DEVIATION"))
    _write(fb, "FB-20270101-000002.json", _envelope_kind(did, "FB-20270101-000002", "item", "INCONCLUSIVE"))
    _write(fb, "FB-20270101-000003.json", _envelope_kind(did, "FB-20270101-000003", "item", "INCONCLUSIVE"))
    import_feedback(eng, fb)

    assert len(eng.get_updates(did)) == 3
    assert latest_verdict(eng, did) == "DEVIATION"
    assert "kind=design" in eng.get_updates(did)[0].content or any("kind=design" in u.content for u in eng.get_updates(did))


def test_t11_latest_design_reassessment_supersedes_and_falls_back(tmp_path):
    from moss.feedback_import import latest_verdict

    eng, did = _running_engine(tmp_path)
    fb = tmp_path / "fb"
    _write(fb, "FB-20270101-000001.json", _envelope_kind(did, "FB-20270101-000001", "design", "DEVIATION"))
    _write(fb, "FB-20270101-000002.json", _envelope_kind(did, "FB-20270101-000002", "design", "PASS"))
    _write(fb, "FB-20270101-000003.json", _envelope_kind(did, "FB-20270101-000003", "item", "INCONCLUSIVE"))
    import_feedback(eng, fb)
    assert latest_verdict(eng, did) == "PASS"           # 最新 design 级复验胜出

    eng2, did2 = _running_engine(tmp_path / "second")
    fb2 = tmp_path / "fb2"
    _write(fb2, "FB-20270101-000009.json", _envelope_kind(did2, "FB-20270101-000009", "item", "DEVIATION"))
    import_feedback(eng2, fb2)
    assert latest_verdict(eng2, did2) == "DEVIATION"     # 无 design 级时退回任意最新
