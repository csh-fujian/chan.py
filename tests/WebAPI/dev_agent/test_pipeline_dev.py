"""问答管线的确定性确认拦截与新提案确认提示补行。"""

from __future__ import annotations

import asyncio

from WebAPI.agents import pipeline
from WebAPI.agents.registry import AGENTS
from WebAPI.agents.router import RouteResult
from WebAPI.agents.runner import AgentRunResult


def _user():
    return {
        "id": 7,
        "wecom_userid": "csh",
        "role": "admin",
        "is_admin": True,
        "enabled": True,
        "blocked": False,
    }


def _session():
    return {"id": 11, "channel": "wecom", "last_code": None, "last_period": None}


def test_pipeline_confirm_intercept_skips_router_and_llm(monkeypatch):
    persisted: list = []
    emitted: list = []
    monkeypatch.setattr(pipeline, "_load_history_sync", lambda *a: [])
    monkeypatch.setattr(
        pipeline.dev_flow,
        "maybe_handle_confirmation",
        lambda user, session, text: {
            "content": "已受理代码改动任务 #5。",
            "agent": "dev",
            "intent": "dev_confirm",
            "status": "ok",
        },
    )
    monkeypatch.setattr(
        pipeline,
        "route",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("不应再路由")),
    )
    monkeypatch.setattr(
        pipeline,
        "_persist",
        lambda *a, **k: persisted.append(k) or {"role": "assistant", **k},
    )
    monkeypatch.setattr(pipeline, "_touch", lambda *a, **k: None)

    async def on_delta(delta):
        emitted.append(delta)

    async def _run():
        return await pipeline.run(_user(), _session(), "确认修改 5", on_delta)

    result = asyncio.run(_run())

    assert result["route"].agent_key == "dev"
    assert persisted and persisted[0]["agent"] == "dev"
    assert persisted[0]["content"].startswith("已受理")
    assert emitted == ["已受理代码改动任务 #5。"]


def test_pipeline_appends_confirmation_hint_for_new_proposal(monkeypatch):
    emitted: list = []
    persisted: list = []
    monkeypatch.setattr(pipeline, "_load_history_sync", lambda *a: [])
    monkeypatch.setattr(
        pipeline.dev_flow, "maybe_handle_confirmation", lambda *a: None
    )
    monkeypatch.setattr(
        pipeline, "route", lambda *a, **k: RouteResult(agent_key="ops", confidence=0.9)
    )
    monkeypatch.setattr(pipeline, "effective_agents", lambda: {"ops": AGENTS["ops"]})
    monkeypatch.setattr(pipeline.context, "build_messages", lambda *a, **k: [])
    monkeypatch.setattr(pipeline.skill_loader, "match_skills", lambda *a, **k: [])
    monkeypatch.setattr(pipeline, "_llm_timeout", lambda *a: 10.0)
    monkeypatch.setattr(
        pipeline,
        "run_agent",
        lambda *a, **k: AgentRunResult(
            content="已登记提案",
            tool_calls=[
                {"name": "propose_code_change", "ok": True, "ms": 1, "chars": 10}
            ],
            tokens_in=1,
            tokens_out=1,
            status="ok",
            error=None,
        ),
    )
    monkeypatch.setattr(
        pipeline.job_store,
        "list_active_proposals",
        lambda **kwargs: [{"id": 42, "status": "proposed"}],
    )
    monkeypatch.setattr(
        pipeline,
        "_persist",
        lambda *a, **k: persisted.append(k) or {"role": "assistant", **k},
    )
    monkeypatch.setattr(pipeline, "_touch", lambda *a, **k: None)

    async def on_delta(delta):
        emitted.append(delta)

    async def _run():
        return await pipeline.run(_user(), _session(), "给系统加个功能", on_delta)

    asyncio.run(_run())

    joined = "".join(emitted)
    assert "确认修改 42" in joined
    assert "已登记提案" in persisted[0]["content"]
    assert "确认修改 42" in persisted[0]["content"]
