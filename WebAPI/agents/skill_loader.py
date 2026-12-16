# -*- coding: utf-8 -*-
"""
声明式 SKILL 加载器（Progressive Disclosure）。

目录约定：``WebAPI/agents/skills/<skill-name>/SKILL.md``
每个 ``SKILL.md`` 使用 YAML frontmatter（支持 ``name`` / ``description`` / ``tools`` / ``triggers``）
加 Markdown 正文定义推理框架、所需数据工具与纪律要求。
- 启动/对话系统提示仅注入简洁的 Skill 目录摘要（名称 + 一句话描述）；
- 当用户问题命中某领域时，LLM 先调 ``load_skill(name)`` 加载该 Skill 完整分析框架，
  再按 Skill 指引调用本系统工具采集实时/历史数据作答。
"""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass, field
from typing import Any, Optional

log = logging.getLogger("agents.skills")

_DEFAULT_SKILLS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "skills")

_FRONTMATTER_RE = re.compile(r"^---\s*\n(.*?)\n---\s*\n(.*)$", re.DOTALL)


@dataclass(frozen=True)
class SkillSpec:
    """单个声明式 SKILL 定义。"""

    name: str
    description: str
    tools: tuple[str, ...] = field(default_factory=tuple)
    triggers: tuple[str, ...] = field(default_factory=tuple)
    content: str = ""
    path: str = ""


_CACHE: Optional[dict[str, SkillSpec]] = None


def _parse_list_value(raw: str) -> tuple[str, ...]:
    text = raw.strip()
    if text.startswith("[") and text.endswith("]"):
        text = text[1:-1]
    parts = [p.strip().strip("\"'") for p in text.split(",")]
    return tuple(p for p in parts if p)


def _parse_skill_file(path: str, fallback_name: str) -> Optional[SkillSpec]:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            raw = fh.read()
    except OSError as exc:
        log.warning("读取 SKILL 文件失败 path=%s: %s", path, exc)
        return None

    m = _FRONTMATTER_RE.match(raw)
    if not m:
        return SkillSpec(
            name=fallback_name,
            description=fallback_name,
            content=raw.strip(),
            path=path,
        )

    meta_raw, body = m.group(1), m.group(2).strip()
    meta: dict[str, Any] = {}
    for line in meta_raw.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or ":" not in line:
            continue
        k, v = line.split(":", 1)
        meta[k.strip()] = v.strip().strip("\"'")

    name = str(meta.get("name") or fallback_name).strip()
    description = str(meta.get("description") or name).strip()
    tools = _parse_list_value(str(meta.get("tools") or ""))
    triggers = _parse_list_value(str(meta.get("triggers") or ""))
    return SkillSpec(
        name=name,
        description=description,
        tools=tools,
        triggers=triggers,
        content=body,
        path=path,
    )


def _load_all(skills_dir: Optional[str] = None) -> dict[str, SkillSpec]:
    base = skills_dir or _DEFAULT_SKILLS_DIR
    skills: dict[str, SkillSpec] = {}
    if not os.path.isdir(base):
        return skills
    for entry in sorted(os.listdir(base)):
        sub = os.path.join(base, entry)
        if not os.path.isdir(sub):
            continue
        skill_file = os.path.join(sub, "SKILL.md")
        if not os.path.isfile(skill_file):
            continue
        spec = _parse_skill_file(skill_file, entry)
        if spec is not None:
            skills[spec.name] = spec
    return skills


def reload_skills(skills_dir: Optional[str] = None) -> dict[str, SkillSpec]:
    """重新扫描磁盘 SKILL 目录并刷新缓存（热更新或测试用）。"""
    global _CACHE
    _CACHE = _load_all(skills_dir)
    return _CACHE


def _ensure_loaded() -> dict[str, SkillSpec]:
    global _CACHE
    if _CACHE is None:
        _CACHE = _load_all()
    return _CACHE


def list_skills() -> list[SkillSpec]:
    """列出全部可用 SKILL。"""
    return list(_ensure_loaded().values())


def get_skill(name: str) -> Optional[SkillSpec]:
    """按名称精确查找 SKILL。"""
    key = (name or "").strip()
    return _ensure_loaded().get(key)


def render_skill_catalog() -> str:
    """生成嵌入 system prompt 的紧凑 SKILL 目录，供模型按需调用 ``load_skill``。"""
    skills = list_skills()
    if not skills:
        return ""
    lines = [
        "【可用专业分析技能（SKILL）】遇到对应专题问题时，先调用 `load_skill(name)` 读取分析框架，再调其声明的数据工具取数作答："
    ]
    for s in skills:
        lines.append(f"- `{s.name}`：{s.description}")
    return "\n".join(lines)
