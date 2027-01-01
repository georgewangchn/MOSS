"""moss-export@1：决策契约文件导出（M6 D4）。

MoDou（Assurance Runtime）的消费契约——一个文件，每条决策带 MOSS-DEC-<id>@v<n>。
只读。原子落盘（tmp + os.replace），消费端永远读不到半个文件。
键集与 MoDou asr/adapters/moss `_entry` 一一对应；缺失字段诚实输出 null / []。
"""
from __future__ import annotations

import json
import os
import re
from collections.abc import Iterable
from datetime import datetime
from pathlib import Path
from typing import Final, TypedDict

from moss import __version__
from moss.models import Decision, now

EXPORT_SCHEMA: Final = "moss-export@1"
DECISION_REF_RE: Final = re.compile(r"^MOSS-DEC-[0-9A-Za-z_-]+@v[1-9][0-9]*$")


class ExportEntry(TypedDict):
    id: str
    title: str
    goal: str | None
    owner: str | None
    deadline: str | None
    status: str
    raw_statement: str
    acceptance_criteria: list[str]
    evidence_requirements: list[str]
    constraints: list[str]
    version: str


class MossExport(TypedDict):
    schema_version: str
    generated_at: str
    generator: str
    decisions: list[ExportEntry]


def decision_ref(d: Decision) -> str:
    return f"MOSS-DEC-{d.id}@v{d.version}"


def decision_to_entry(d: Decision) -> ExportEntry:
    return ExportEntry(
        id=d.id,
        title=d.title,
        goal=d.goal,
        owner=d.owner,
        deadline=d.deadline.strftime("%Y-%m-%d") if d.deadline else None,
        status=d.status,
        raw_statement=d.raw_statement,
        acceptance_criteria=list(d.acceptance_criteria),
        evidence_requirements=list(d.evidence_requirements),
        constraints=list(d.constraints),
        version=decision_ref(d),
    )


def build_export(
    decisions: Iterable[Decision], *, generated_at: datetime | None = None
) -> MossExport:
    return MossExport(
        schema_version=EXPORT_SCHEMA,
        generated_at=(generated_at or now()).isoformat(),
        generator=f"moss {__version__}",
        decisions=[decision_to_entry(d) for d in sorted(decisions, key=lambda d: d.id)],
    )


def write_export(path: str | Path, export: MossExport) -> Path:
    """tmp + os.replace 原子落盘。"""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + ".tmp")
    tmp.write_text(json.dumps(export, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, target)
    return target
