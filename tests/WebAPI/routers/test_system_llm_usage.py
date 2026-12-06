"""系统 LLM 用量接口：manage 权限、月份校验与参数透传（离线）。"""

from __future__ import annotations

from datetime import datetime

import pytest

from WebAPI.routers import system as system_router

pytestmark = pytest.mark.anyio

ITEM = {
    "id": 1,
    "scene": "qa",
    "provider": "preset-a",
    "model": "m-1",
    "prompt_tokens": 10,
    "completion_tokens": 5,
    "latency_ms": 120,
    "cost": 0.04,
    "created_at": 1764892800000,
}

SUMMARY = {
    "total_cost": 0.04,
    "total_calls": 1,
    "by_scene": [{"scene": "qa", "calls": 1, "cost": 0.04, "prompt_tokens": 10, "completion_tokens": 5}],
    "by_model": [
        {"provider": "preset-a", "model": "m-1", "calls": 1, "cost": 0.04, "prompt_tokens": 10, "completion_tokens": 5}
    ],
}


@pytest.fixture
def fake_usage(monkeypatch):
    seen: dict = {}

    def fake_list(month="", scene="", limit=200):
        seen["list"] = {"month": month, "scene": scene, "limit": limit}
        return [ITEM]

    def fake_summary(month=""):
        seen["summary"] = month
        return SUMMARY

    def fake_cost(month=""):
        seen["cost"] = month
        return 0.04

    monkeypatch.setattr(system_router, "list_usage", fake_list)
    monkeypatch.setattr(system_router, "month_summary", fake_summary)
    monkeypatch.setattr(system_router, "month_cost", fake_cost)
    return seen


async def test_usage_endpoints_require_manage(client, viewer_header):
    for path in (
        "/api/system/llm/usage",
        "/api/system/llm/usage/summary",
        "/api/system/llm/budget",
    ):
        resp = await client.get(path, headers=viewer_header)
        assert resp.status_code == 403, path


async def test_usage_list_passes_filters(client, user_header, fake_usage):
    resp = await client.get(
        "/api/system/llm/usage?month=2026-11&scene=qa&limit=25",
        headers=user_header,
    )

    assert resp.status_code == 200
    assert resp.json() == {"items": [ITEM], "summary": SUMMARY}
    assert fake_usage["list"] == {"month": "2026-11", "scene": "qa", "limit": 25}
    assert fake_usage["summary"] == "2026-11"


async def test_usage_list_defaults(client, user_header, fake_usage):
    resp = await client.get("/api/system/llm/usage", headers=user_header)

    assert resp.status_code == 200
    assert fake_usage["list"] == {"month": "", "scene": "", "limit": 100}
    # 空月份交给 store 回退当前本地月。
    assert fake_usage["summary"] == ""


async def test_usage_invalid_month_returns_422(client, user_header, fake_usage):
    resp = await client.get(
        "/api/system/llm/usage?month=2026-13", headers=user_header
    )

    assert resp.status_code == 422
    assert "summary" not in fake_usage


async def test_usage_summary_endpoint(client, user_header, fake_usage):
    resp = await client.get(
        "/api/system/llm/usage/summary?month=2026-11", headers=user_header
    )

    assert resp.status_code == 200
    assert resp.json() == SUMMARY
    assert fake_usage["summary"] == "2026-11"


async def test_budget_endpoint_reports_current_month(
    client, user_header, fake_usage, monkeypatch
):
    monkeypatch.setenv("LLM_MONTHLY_BUDGET", "1")

    resp = await client.get("/api/system/llm/budget", headers=user_header)

    assert resp.status_code == 200
    body = resp.json()
    assert body == {
        "month": datetime.now().strftime("%Y-%m"),
        "cost": 0.04,
        "budget": 1.0,
        "exceeded": False,
    }
