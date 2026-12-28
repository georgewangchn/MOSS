from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional

import logging
import yaml

_active_skills: List[str] = ["default"]
_STATE_FILE: Optional[Path] = None
_logger = logging.getLogger("moss.skills")


def _get_state_file() -> Path:
    global _STATE_FILE
    if _STATE_FILE is None:
        from moss.config import get_config
        cfg = get_config()
        _STATE_FILE = cfg.data_path() / "active_skills.json"
    return _STATE_FILE


def _save_state():
    import json
    f = _get_state_file()
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps(_active_skills, ensure_ascii=False))


# 无 state 文件（新工作区）时的默认激活集：default + 4 个场景技能，
# 使 match_skill 的关键词自动选择开箱即用；用户可用 active_skills.json
# 或 remove_skill 收敛。有 state 文件则以文件为准（老用户不受影响）。
_DEFAULT_ACTIVE = ["default", "weekly-report", "email", "meeting-minutes", "project-report"]


def _load_state():
    global _active_skills
    f = _get_state_file()
    if not f.exists():
        _active_skills = list(_DEFAULT_ACTIVE)
        return
    if f.exists():
        try:
            import json
            loaded = json.loads(f.read_text())
            if isinstance(loaded, list) and len(loaded) > 0:
                _active_skills = loaded
                if "default" not in _active_skills:
                    _active_skills.insert(0, "default")
        except Exception as e:
            _logger.warning("Failed to load active skills state from %s: %s", f, e)


@dataclass
class Skill:
    name: str
    description: str
    system_prompt: str
    section_hint: str = ""
    extraction_rules: str = ""
    tags: list[str] = field(default_factory=list)


SKILL_REGISTRY: Dict[str, Skill] = {}


def register(skill: Skill) -> Skill:
    SKILL_REGISTRY[skill.name] = skill
    return skill


def get_skill(name: str) -> Optional[Skill]:
    return SKILL_REGISTRY.get(name)


def list_skills() -> list[Skill]:
    return list(SKILL_REGISTRY.values())


def load_skill(name: str) -> Skill:
    _load_state()
    skill = get_skill(name)
    if not skill:
        raise ValueError(f"Skill '{name}' not found. Available: {list(SKILL_REGISTRY.keys())}")
    if name not in _active_skills:
        _active_skills.append(name)
        _save_state()
    return skill


def remove_skill(name: str) -> bool:
    _load_state()
    if name == "default":
        return False
    if name in _active_skills:
        _active_skills.remove(name)
        _save_state()
        return True
    return False


def _parse_skill_md(filepath: Path) -> Optional[Skill]:
    """Parse a governance SKILL.md file into a Skill object.

    Reads YAML frontmatter + markdown sections. Expected sections:
      ## System Prompt → skill.system_prompt
      ## Extraction Rules → skill.extraction_rules
      ## Domain Knowledge → appended to extraction_rules
      ## Examples → used as section_hint for the LLM

    Frontmatter 必须带 `type: governance-extraction` 标记（治理抽取技能的
    注册过滤条件，防止把非治理技能误注册进抽取链）。
    """
    import re
    content = filepath.read_text(encoding="utf-8")
    parts = content.split("---", 2)
    if len(parts) < 3:
        return None

    frontmatter_text = parts[1].strip()
    body = parts[2].strip()

    try:
        fm = yaml.safe_load(frontmatter_text) or {}
    except yaml.YAMLError:
        return None
    if not isinstance(fm, dict):
        return None

    if str(fm.get("type", "")) != "governance-extraction":
        return None

    name = str(fm.get("name", ""))
    if not name:
        return None
    description = str(fm.get("description", ""))
    tags_raw = fm.get("tags", [])

    if isinstance(tags_raw, list):
        tags = [str(t) for t in tags_raw]
    elif isinstance(tags_raw, str) and tags_raw:
        tags = [t.strip() for t in tags_raw.split(",") if t.strip()]
    else:
        tags = []

    # (?:^|\n)：首个 "## 标题" 紧贴 body 开头（无前置换行）也能切分
    sections = re.split(r"(?:^|\n)## ", body)
    system_prompt = ""
    extraction_rules = ""
    domain_knowledge = ""
    section_hint = ""

    for section in sections:
        section = section.strip()
        if section.startswith("System Prompt"):
            m = re.search(r"```(.*?)```", section, re.DOTALL)
            if m:
                system_prompt = m.group(1).strip()
        elif section.startswith("Extraction Rules"):
            m = re.search(r"```(?:yaml)?(.*?)```", section, re.DOTALL)
            if m:
                extraction_rules = m.group(1).strip()
        elif section.startswith("Domain Knowledge"):
            domain_knowledge = section.split("\n", 1)[-1].strip() if "\n" in section else ""
        elif section.startswith("Examples"):
            section_hint = section.split("\n", 1)[-1].strip() if "\n" in section else ""

    full_rules = extraction_rules
    if domain_knowledge:
        full_rules = f"{extraction_rules}\n\n## Domain Knowledge\n{domain_knowledge}".strip()

    return Skill(
        name=name,
        description=description,
        system_prompt=system_prompt or "You are a governance extraction expert.",
        extraction_rules=full_rules,
        section_hint=section_hint[:500] if section_hint else "",
        tags=tags,
    )


def load_skills_from_disk() -> int:
    """Scan MOSS skill directories for scene-based SKILL.md files.

    Searches only MOSS-specific paths:
      1. {project}/moss/skills/<skill-name>/SKILL.md
      2. {data_dir}/skills/<skill-name>/SKILL.md

    These are MOSS agent skills — distinct from WorkBuddy skills.
    Each skill defines how to extract governance objects from a specific
    document scene type (meeting minutes, weekly reports, emails, etc.).

    Returns the number of newly loaded skills.
    """
    from moss.config import get_config
    cfg = get_config()
    search_dirs = [
        Path(__file__).parent / "skills",      # bundled skills (pip-installed)
        cfg.data_path() / "skills",             # user-custom skills
    ]

    loaded = 0
    for base in search_dirs:
        if not base.exists():
            continue
        for skill_dir in base.iterdir():
            if not skill_dir.is_dir():
                continue
            md_file = skill_dir / "SKILL.md"
            if not md_file.exists():
                continue
            # Skip if already registered in built-in registry
            name_from_dir = skill_dir.name
            if name_from_dir in SKILL_REGISTRY:
                continue
            skill = _parse_skill_md(md_file)
            # Only register if it has the governance-extraction type marker
            # AND a non-empty system_prompt (filters out non-governance skills)
            if skill and skill.system_prompt and len(skill.system_prompt) > 50:
                register(skill)
                loaded += 1

    return loaded


def get_active_skills() -> List[Skill]:
    _load_state()
    if "default" not in _active_skills:
        _active_skills.insert(0, "default")
        _save_state()
    return [get_skill(n) for n in _active_skills if get_skill(n)]  # type: ignore[misc]


def active_skill_names() -> List[str]:
    _load_state()
    return list(_active_skills)


def match_skill(document: str) -> Skill:
    active = get_active_skills()
    if len(active) == 1:
        return active[0]

    for skill in active:
        if skill.name == "default":
            continue
        if _match_weekly(skill, document):
            return skill
        if _match_email(skill, document):
            return skill
        if _match_meeting(skill, document):
            return skill
        if _match_project(skill, document):
            return skill

    return active[0]


def _match_weekly(skill: Skill, doc: str) -> bool:
    return "weekly" in skill.tags and (
        "周报" in doc
        or ("本周" in doc and "下周" in doc)
        or any(h in doc for h in ["## 销售", "## 采购", "## 研发", "## 部门"])
    )


def _match_email(skill: Skill, doc: str) -> bool:
    return "email" in skill.tags and (
        "From:" in doc or "Subject:" in doc or "发件人" in doc or "收件人" in doc
    )


def _match_meeting(skill: Skill, doc: str) -> bool:
    return "meeting" in skill.tags and (
        "会议纪要" in doc or "会议主题" in doc or "会议结论" in doc
        or "参会人" in doc or "议题" in doc or "决议" in doc
    )


def _match_project(skill: Skill, doc: str) -> bool:
    return "project" in skill.tags and (
        "里程碑" in doc or "关键路径" in doc or "项目概述" in doc or "交付物" in doc
    )


# ═══════════════════════════════════════════════════════════════
# Bundled skills（磁盘 SKILL.md，M2 #26）
# ═══════════════════════════════════════════════════════════════
# 历史上 5 个内置技能以 Python register() 硬编码；现迁移为随包分发的
# src/moss/skills/<name>/SKILL.md（提示词同文），加载来源唯一（磁盘同名
# 会跳过内置注册的旧规则已无意义——内置注册已删除）。用户自定义技能放
# <workspace>/data/skills/<name>/SKILL.md，同一解析器、同一过滤条件。
# import 时即加载：web 路径不显式调 load_skills_from_disk()，CLI 的显式
# 调用幂等（第二次返回 0）。

load_skills_from_disk()
