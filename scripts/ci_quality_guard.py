#!/usr/bin/env python
"""CI 质量守卫（#39）：静态规则之外的「架构不变量」文本守卫。

业务写入不得走 legacy 全图 save()（无审计行）——见 AGENTS.md「Write path rule」。
扫描 src/moss 下全部 .py（含新文件，未登记 = 允许 0 次）；仅以下合法整图写路径可登记：

- moss reset：storage.save(GovernanceGraph())
- init / demo 种子导入
- storage.import_json（JSON 导入是整图写）、engine.save() 方法本体（legacy 入口本身）
- ontorepo/export.py 的 onto.save(...) 是 owlready2 本体文件，不是治理图（同名不同物）

新增调用点须在 SAVE_ALLOWANCE 登记并说明属于哪条合法路径。

只读、零依赖、退出码 0/1。本地：python scripts/ci_quality_guard.py
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src" / "moss"

# 相对 src/moss 的路径 → 允许的 .save( 调用次数（未列出 = 0）
SAVE_ALLOWANCE = {
    "cli/main.py": 1,            # moss reset：storage.save(GovernanceGraph())
    "commands/init_cmd.py": 1,   # init / demo 种子导入：storage.save(graph)
    "storage.py": 1,             # import_json：整图导入
    "engine.py": 1,              # GovernanceEngine.save() 方法本体（legacy 入口）
    "ontorepo/export.py": 2,     # owlready2 onto.save（本体文件，非治理图）
}

SAVE_RE = re.compile(r"\.save\(")


def check_save_paths() -> list[str]:
    problems = []
    for p in sorted(SRC.rglob("*.py")):
        rel = p.relative_to(SRC).as_posix()
        allowed = SAVE_ALLOWANCE.get(rel, 0)
        hits = [i for i, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1)
                if SAVE_RE.search(line) and not line.strip().startswith(("#", "def "))]
        if len(hits) > allowed:
            problems.append(
                f"{rel}: 发现 {len(hits)} 处 .save( 调用（允许 {allowed}）@ 行 {hits}；"
                f"业务写入须走 engine 写方法（transaction + 审计），合法整图写路径须登记到 SAVE_ALLOWANCE")
    return problems


def main() -> int:
    problems = check_save_paths()
    for s in problems:
        print("✗", s)
    if not problems:
        print("✓ 架构不变量守卫通过：无业务路径走 legacy save()")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
