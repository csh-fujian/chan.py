# -*- coding: utf-8 -*-
"""SKILL 自动激活、角色保底注入、热重载与 QA 路由接入测试。"""

from __future__ import annotations

import os
import time

import pytest

from WebAPI.agents import context, skill_loader
from WebAPI.agents.registry import AGENTS
from WebAPI.routers import qa as qa_router


def test_structure_and_analysis_agents_always_inject_chan_skill():
    """structure / analysis 角色即使提问不含「缠论」字样，也自动注入 chan-theory-analysis。"""
    for agent_key in ("structure", "analysis"):
        msgs = context.build_messages(
            {}, [], "看看七一二", AGENTS[agent_key], "2026-12-20", "viewer", include_skills=True
        )
        system = msgs[0]["content"]
        assert "【已自动激活的专业分析技能（SKILL）】" in system
        assert "### Skill: `chan-theory-analysis`" in system
        assert "last_sure_pos" in system


def test_trigger_matching_activates_chan_skill_for_fallback_agent():
    """fallback / helper 命中 triggers 时自动激活 chan-theory-analysis 正文。"""
    msgs = context.build_messages(
        {},
        [],
        "从30、60、日线、周线走势和背驰分析七一二",
        AGENTS["fallback"],
        "2026-12-20",
        "viewer",
        include_skills=True,
    )
    system = msgs[0]["content"]
    assert "### Skill: `chan-theory-analysis`" in system
    assert "FULL_AREA" in system


def test_unrelated_question_keeps_catalog_without_injecting_skill_body():
    """无关提问 + fallback 仅保留 SKILL 目录，不注入任何 SKILL 正文。"""
    msgs = context.build_messages(
        {}, [], "你好", AGENTS["fallback"], "2026-12-20", "viewer", include_skills=True
    )
    system = msgs[0]["content"]
    assert "【可用专业分析技能（SKILL）】" in system
    assert "【已自动激活的专业分析技能（SKILL）】" not in system


def test_skill_loader_auto_reloads_on_mtime_change(tmp_path):
    """磁盘 SKILL.md 更新 mtime 后，无需手动 reload_skills 即可读取最新内容。"""
    skill_dir = tmp_path / "demo-skill"
    skill_dir.mkdir()
    skill_file = skill_dir / "SKILL.md"
    skill_file.write_text(
        "---\n"
        "name: demo-skill\n"
        "description: 初始描述\n"
        "tools: [search_stock]\n"
        "triggers: [测试触发词]\n"
        "---\n\n"
        "VERSION_ONE_BODY\n",
        encoding="utf-8",
    )
    try:
        skill_loader.reload_skills(str(tmp_path))
        spec1 = skill_loader.get_skill("demo-skill")
        assert spec1 is not None
        assert "VERSION_ONE_BODY" in spec1.content

        # 修改文件并显式推进 mtime_ns，避免同毫秒文件系统时间戳不变
        old_mtime_ns = os.stat(skill_file).st_mtime_ns
        skill_file.write_text(
            "---\n"
            "name: demo-skill\n"
            "description: 更新描述\n"
            "tools: [search_stock]\n"
            "triggers: [测试触发词]\n"
            "---\n\n"
            "VERSION_TWO_BODY\n",
            encoding="utf-8",
        )
        new_ns = max(time.time_ns(), old_mtime_ns + 1_000_000_000)
        os.utime(skill_file, ns=(new_ns, new_ns))

        spec2 = skill_loader.get_skill("demo-skill")
        assert spec2 is not None
        assert "VERSION_TWO_BODY" in spec2.content
        assert spec2.description == "更新描述"
    finally:
        skill_loader.reload_skills()


@pytest.mark.anyio
async def test_qa_ask_injects_chan_skill_into_system_prompt(monkeypatch):
    """POST /api/qa 传入 code 或缠论关键词时，system_prompt 自动追加 chan-theory-analysis。"""
    import httpx

    from WebAPI import auth
    from WebAPI.app import app

    captured_systems: list[str] = []

    monkeypatch.setattr(qa_router.qa_store, "get_setting", lambda *a, **k: None)
    monkeypatch.setattr(
        qa_router,
        "resolve_llm_config",
        lambda: {"model": "m", "base_url": "http://x", "api_key": "k", "timeout": 1.0},
    )
    monkeypatch.setattr(qa_router, "build_structure_context", lambda code, period: "结构")
    monkeypatch.setattr(qa_router, "build_news_context", lambda code: "")
    monkeypatch.setattr(
        qa_router.qa_store,
        "create_record",
        lambda user_id, question, answer: {"id": 1, "question": question, "answer": answer},
    )

    def fake_stream(system, prompt, timeout, config=None, scene=None):
        captured_systems.append(system)
        yield "ok"

    monkeypatch.setattr(qa_router, "complete_stream", fake_stream)
    app.dependency_overrides[auth.get_current_user] = lambda: {
        "id": 1,
        "username": "admin",
        "role": "admin",
        "is_admin": True,
        "perms": [],
    }
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            headers = {"Authorization": "Bearer test-token"}
            resp = await client.post(
                "/api/qa",
                json={"question": "看看七一二", "code": "sh.603712", "period": "K_DAY"},
                headers=headers,
            )
            assert resp.status_code == 200
            assert len(captured_systems) == 1
            assert "### Skill: `chan-theory-analysis`" in captured_systems[0]

            resp2 = await client.post(
                "/api/qa",
                json={"question": "背驰怎么判定"},
                headers=headers,
            )
            assert resp2.status_code == 200
            assert len(captured_systems) == 2
            assert "### Skill: `chan-theory-analysis`" in captured_systems[1]
    finally:
        app.dependency_overrides.pop(auth.get_current_user, None)
