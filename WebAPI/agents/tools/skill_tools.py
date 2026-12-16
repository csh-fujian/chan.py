# -*- coding: utf-8 -*-
"""Progressive Disclosure Skill 工具：`list_skills` 与 `load_skill`。"""

from __future__ import annotations

from .. import skill_loader


def list_skills() -> dict:
    """列出当前系统内置的全部专业分析技能（名称、简介、关联工具）。"""
    skills = skill_loader.list_skills()
    return {
        "ok": True,
        "count": len(skills),
        "skills": [
            {
                "name": s.name,
                "description": s.description,
                "tools": list(s.tools),
                "triggers": list(s.triggers),
            }
            for s in skills
        ],
    }


def load_skill(name: str) -> dict:
    """加载指定名称的 SKILL 完整规则与推理框架文档。"""
    spec = skill_loader.get_skill(name)
    if spec is None:
        available = [s.name for s in skill_loader.list_skills()]
        return {
            "ok": False,
            "error": f"未找到技能 {name!r}，可用技能：{available}",
        }
    return {
        "ok": True,
        "name": spec.name,
        "description": spec.description,
        "recommended_tools": list(spec.tools),
        "instructions": spec.content,
    }
