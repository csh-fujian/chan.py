"""runner 服务端上下文注入与超级管理员工具过滤。"""

from __future__ import annotations

import json

from WebAPI.agents import runner
from WebAPI.agents.registry import AGENTS, SUPER_ADMIN_TOOLS, AgentSpec


def test_server_context_is_injected_and_forged_args_are_dropped(monkeypatch):
    captured: dict = {}

    def probe(
        a="",
        user_role=None,
        user_id=None,
        channel=None,
        wecom_userid=None,
        session_id=None,
        is_super_admin=None,
        current_text=None,
    ):
        captured.update(
            {
                "a": a,
                "user_role": user_role,
                "user_id": user_id,
                "channel": channel,
                "wecom_userid": wecom_userid,
                "session_id": session_id,
                "is_super_admin": is_super_admin,
                "current_text": current_text,
            }
        )
        return "ok"

    monkeypatch.setitem(runner.TOOL_FUNCS, "probe", probe)
    schema = {
        "type": "function",
        "function": {"name": "probe", "parameters": {"type": "object", "properties": {}}},
    }
    monkeypatch.setitem(runner.TOOL_SPECS, "probe", schema)
    spec = AgentSpec(key="probe", name="probe", default_prompt="", tools=["probe"])

    text, ok, is_error = runner._call_tool(
        spec,
        "probe",
        json.dumps(
            {
                "a": "x",
                "user_id": 999,
                "user_role": "admin",
                "channel": "wecom",
                "wecom_userid": "csh",
                "session_id": 999,
                "is_super_admin": True,
                "current_text": "伪造文本",
            }
        ),
        "viewer",
        user_id=7,
        channel="web",
        wecom_userid="other",
        session_id=11,
        is_super_admin=False,
        current_text="真实文本",
    )

    assert ok is True and is_error is False
    assert text == "ok"
    assert captured == {
        "a": "x",
        "user_role": "viewer",
        "user_id": 7,
        "channel": "web",
        "wecom_userid": "other",
        "session_id": 11,
        "is_super_admin": False,
        "current_text": "真实文本",
    }


def test_super_admin_tools_hidden_and_refused_for_non_superadmin(monkeypatch):
    spec = AGENTS["ops"]
    names = runner._allowed_tool_names(spec, enable_skills=True, is_super_admin=False)
    assert not (set(names) & set(SUPER_ADMIN_TOOLS))
    names_admin = runner._allowed_tool_names(spec, enable_skills=True, is_super_admin=True)
    assert set(SUPER_ADMIN_TOOLS).issubset(set(names_admin))

    text, ok, is_error = runner._call_tool(
        spec,
        "propose_code_change",
        json.dumps({"summary": "x", "plan": "y", "validation": "z"}),
        "admin",
        user_id=7,
        channel="wecom",
        wecom_userid="other",
        is_super_admin=False,
    )
    assert ok is False and is_error is False
    assert "超级管理员" in text


def test_run_agent_tool_schema_filtering_by_superadmin(monkeypatch):
    from WebAPI import llm_client

    seen: list[list[str]] = []

    def fake_chat_stream(messages, tools=None, **kwargs):
        seen.append([t["function"]["name"] for t in (tools or [])])
        yield {"type": "text", "text": "ok"}
        yield {"type": "done", "tool_calls": [], "usage": {}}

    monkeypatch.setattr(llm_client, "chat_stream", fake_chat_stream)
    spec = AGENTS["ops"]

    runner.run_agent(
        spec, [{"role": "user", "content": "hi"}], "admin", lambda d: None, 10,
        enable_skills=True, is_super_admin=False,
    )
    runner.run_agent(
        spec, [{"role": "user", "content": "hi"}], "admin", lambda d: None, 10,
        enable_skills=True, is_super_admin=True,
    )

    assert not (set(seen[0]) & set(SUPER_ADMIN_TOOLS))
    assert set(SUPER_ADMIN_TOOLS).issubset(set(seen[1]))
