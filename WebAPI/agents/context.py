# -*- coding: utf-8 -*-
"""
agent 上下文构造 — system 提示词 + 历史窗口 + 当前问题（design §8.3）。

与 router 的上下文职责分离：router 只带路由所需的多轮对话；本模块负责
业务 agent 的最终 messages，历史窗口由 `wecom_setting.max_history_turns`
控制（默认 8 轮 user/assistant 对），保证手机端回答简洁。
"""

import logging
from typing import Any

from .registry import AgentSpec
from ..wecom import settings as wecom_settings

log = logging.getLogger("agents.context")

DEFAULT_MAX_HISTORY_TURNS = 8

# 输出风格约束（与任务契约一致，测试写死关键片段）
_STYLE_SUFFIX = "回答用简洁中文，手机端阅读，默认不超过 300 字。"


def max_history_turns() -> int:
    """读设置中的历史轮数；设置库/值异常时回退默认 8。"""
    try:
        value = wecom_settings.get_setting("max_history_turns", DEFAULT_MAX_HISTORY_TURNS)
        turns = int(value)
        return turns if turns >= 0 else DEFAULT_MAX_HISTORY_TURNS
    except Exception:
        log.warning("读取 max_history_turns 失败，使用默认 %s", DEFAULT_MAX_HISTORY_TURNS)
        return DEFAULT_MAX_HISTORY_TURNS


def _slice_history(history: list[dict], max_turns: int) -> list[dict]:
    """只保留最近 max_turns 轮 user/assistant，丢弃空内容与非对话角色。"""
    cleaned: list[dict] = []
    for item in history or []:
        if not isinstance(item, dict):
            continue
        role = item.get("role")
        content = item.get("content")
        if role not in ("user", "assistant") or content is None:
            continue
        if not str(content).strip():
            continue
        cleaned.append({"role": role, "content": content})

    if max_turns <= 0:
        return []
    return cleaned[-max_turns * 2 :]


def build_messages(
    session: dict,
    history: list[dict],
    question: str,
    spec: AgentSpec,
    today: str,
    user_role: str,
    *,
    include_skills: bool = False,
) -> list[dict]:
    """
    构造业务 agent 的 messages。

    - system：agent 默认提示词 + （可选）渐进披露 SKILL 目录 + 日期/角色/输出风格约束；
    - history：最近 max_history_turns 轮 user/assistant 对；
    - 末尾追加当前用户问题。
    """
    _ = session
    skill_block = ""
    if include_skills:
        from . import skill_loader

        blocks: list[str] = []
        catalog = skill_loader.render_skill_catalog()
        if catalog:
            blocks.append(catalog)
        active_skills = skill_loader.match_skills(question, agent_key=spec.key)
        active_block = skill_loader.render_active_skills(active_skills)
        if active_block:
            blocks.append(active_block)
        if blocks:
            skill_block = "\n\n" + "\n\n".join(blocks)
    system = (
        f"{spec.default_prompt}"
        f"{skill_block}\n\n"
        f"今天是 {today}，当前用户角色 {user_role}。{_STYLE_SUFFIX}"
    )
    messages: list[dict[str, Any]] = [{"role": "system", "content": system}]
    messages.extend(_slice_history(history, max_history_turns()))
    messages.append({"role": "user", "content": question or ""})
    return messages
