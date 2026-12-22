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
_BASE_DIR: Optional[str] = None
_CACHE_SIG: Optional[tuple] = None

# 角色保底激活：结构解读与单股综合分析始终携带缠论 SKILL
_ROLE_DEFAULT_SKILLS: dict[str, tuple[str, ...]] = {
    "structure": ("chan-theory-analysis",),
    "analysis": ("chan-theory-analysis",),
}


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


def _dir_signature(base: str) -> tuple:
    """扫描 ``<base>/*/SKILL.md`` 的 ``(目录名, st_mtime_ns)`` 用于热重载判定。"""
    if not os.path.isdir(base):
        return ()
    entries: list[tuple[str, int]] = []
    for entry in sorted(os.listdir(base)):
        sub = os.path.join(base, entry)
        if not os.path.isdir(sub):
            continue
        skill_file = os.path.join(sub, "SKILL.md")
        if not os.path.isfile(skill_file):
            continue
        try:
            mtime_ns = os.stat(skill_file).st_mtime_ns
        except OSError:
            continue
        entries.append((entry, mtime_ns))
    return tuple(entries)


def reload_skills(skills_dir: Optional[str] = None) -> dict[str, SkillSpec]:
    """重新扫描磁盘 SKILL 目录并刷新缓存（热更新或测试用）。"""
    global _CACHE, _BASE_DIR, _CACHE_SIG
    base = skills_dir or _DEFAULT_SKILLS_DIR
    _BASE_DIR = skills_dir
    _CACHE = _load_all(base)
    _CACHE_SIG = _dir_signature(base)
    return _CACHE


def _ensure_loaded() -> dict[str, SkillSpec]:
    global _CACHE, _CACHE_SIG
    base = _BASE_DIR or _DEFAULT_SKILLS_DIR
    sig = _dir_signature(base)
    if _CACHE is None or sig != _CACHE_SIG:
        _CACHE = _load_all(base)
        _CACHE_SIG = sig
    return _CACHE


def list_skills() -> list[SkillSpec]:
    """列出全部可用 SKILL。"""
    return list(_ensure_loaded().values())


def get_skill(name: str) -> Optional[SkillSpec]:
    """按名称精确查找 SKILL。"""
    key = (name or "").strip()
    return _ensure_loaded().get(key)


def match_skills(
    question: str,
    *,
    agent_key: Optional[str] = None,
    max_skills: int = 2,
) -> list[SkillSpec]:
    """按角色保底与 triggers 关键词匹配需要自动激活的 SKILL（去重，最多 max_skills 个）。"""
    if max_skills <= 0:
        return []
    skills = _ensure_loaded()
    selected: list[SkillSpec] = []
    seen: set[str] = set()

    # 1) 角色保底激活
    for default_name in _ROLE_DEFAULT_SKILLS.get((agent_key or "").strip(), ()):
        spec = skills.get(default_name)
        if spec is not None and spec.name not in seen:
            selected.append(spec)
            seen.add(spec.name)
            if len(selected) >= max_skills:
                return selected

    # 2) 触发词匹配（大小写不敏感子串；按命中数降序，同分按名称升序）
    text = (question or "").lower()
    if text:
        scored: list[tuple[int, str, SkillSpec]] = []
        for spec in skills.values():
            if spec.name in seen:
                continue
            hits = sum(1 for kw in spec.triggers if kw and kw.lower() in text)
            if hits > 0:
                scored.append((hits, spec.name, spec))
        scored.sort(key=lambda item: (-item[0], item[1]))
        for _, _, spec in scored:
            selected.append(spec)
            seen.add(spec.name)
            if len(selected) >= max_skills:
                break

    return selected


def render_active_skills(skills: list[SkillSpec]) -> str:
    """将已自动激活的 SKILL 正文拼接为注入 system prompt 的指导块。"""
    if not skills:
        return ""
    parts = [
        "【已自动激活的专业分析技能（SKILL）】以下技能已按当前问题与角色自动加载，请直接严格遵循其规则口径与数据工具作答（无需重复调用 load_skill 加载这些技能）："
    ]
    for s in skills:
        tools_str = ", ".join(s.tools) if s.tools else "无"
        parts.append(f"### Skill: `{s.name}`\n推荐工具：{tools_str}\n{s.content}")
    return "\n\n".join(parts)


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
