# -*- coding: utf-8 -*-
"""Progressive Disclosure Skill 工具：`list_skills` 与 `load_skill`。"""

from __future__ import annotations

from typing import Optional

from .. import skill_loader


def reset_session(user_id: Optional[int] = None) -> dict:
    """关闭用户当前企微开放会话并开启新会话（供「新话题/重置对话」意图调用）。"""
    from ...wecom import session_store

    uid = int(user_id) if user_id is not None else 1
    current = session_store.get_open_session(uid, "wecom")
    if current is not None:
        session_store.close_session(int(current["id"]))
    created = session_store.create_session(uid, "wecom")
    return {
        "ok": True,
        "new_session_id": created.get("id") if isinstance(created, dict) else None,
        "message": "已开启新话题，后续提问将在全新会话上下文中处理。",
    }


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
