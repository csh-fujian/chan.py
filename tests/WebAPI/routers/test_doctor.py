"""系统诊断接口契约：正常聚合、逐项故障降级（始终 200）、manage 权限。

各段独立 try/except：任一探测抛错只把该段置为不可用，不影响其他段与响应码。
"""

from __future__ import annotations

import pytest

from WebAPI.alerts import alert_store
from WebAPI.news import news_store
from WebAPI.notify import route_store
from WebAPI.portfolio import portfolio_store
from WebAPI.review import review_store
from WebAPI.routers import system as system_router
from WebAPI.screening import screener_store
from WebAPI.signals import kl_reader
from WebAPI.tasks import task_store

pytestmark = pytest.mark.anyio


class _FakeChannel:
    def __init__(self, configured: bool) -> None:
        self._configured = configured

    def is_configured(self) -> bool:
        return self._configured


class _FakeManager:
    def __init__(self, rows: list[dict]) -> None:
        self._rows = rows

    def health(self) -> list[dict]:
        return self._rows


_HEALTH_ROWS = [
    {
        "provider": "tencent",
        "api_name": "quote",
        "last_success_at": 1700000000000,
        "last_failure_at": None,
        "consecutive_failures": 0,
        "avg_latency_ms": 45,
        "breaker_open_until": None,
        "last_error": None,
    },
    {
        "provider": "sina",
        "api_name": "quote",
        "last_success_at": None,
        "last_failure_at": 1700000000000,
        "consecutive_failures": 3,
        "avg_latency_ms": None,
        "breaker_open_until": 1700000300000,
        "last_error": "timeout",
    },
]


def _install_healthy(monkeypatch) -> None:
    """把全部探测替换为健康的假实现（测试不触达真实 PG/DuckDB/网络）。"""
    monkeypatch.setattr(task_store, "is_available", lambda: True)

    def fake_list_runs(kind="", status="", limit=50):
        if status == "running":
            return [{"id": 3}, {"id": 2}]
        if status == "failed":
            return [{"id": 1}]
        return []

    monkeypatch.setattr(task_store, "list_runs", fake_list_runs)
    monkeypatch.setattr(kl_reader, "latest_daily_bar_date", lambda: "2026-12-05")
    monkeypatch.setattr(
        system_router,
        "resolve_llm_config",
        lambda: {
            "base_url": "https://llm.example/v1",
            "api_key": "sk-test",
            "model": "gpt-test",
            "timeout": 30,
            "provider": "openai",
            "source": "pg",
        },
    )
    monkeypatch.setattr(system_router, "get_manager", lambda: _FakeManager(_HEALTH_ROWS))
    monkeypatch.setattr(
        system_router,
        "CHANNELS",
        {"in_app": _FakeChannel(True), "email": _FakeChannel(False)},
    )
    monkeypatch.setattr(
        route_store,
        "list_routes",
        lambda: [
            {"event_type": "a", "enabled": True},
            {"event_type": "b", "enabled": False},
            {"event_type": "c", "enabled": True},
        ],
    )
    monkeypatch.setattr(
        route_store,
        "list_deliveries",
        lambda channel="", status="", limit=100: (
            [{"id": 1, "status": "failed"}, {"id": 2, "status": "failed"}]
            if status == "failed"
            else []
        ),
    )
    for store in (portfolio_store, review_store, news_store, screener_store, alert_store):
        monkeypatch.setattr(store, "is_available", lambda: True)


async def test_doctor_aggregates_healthy_sections(client, user_header, monkeypatch):
    _install_healthy(monkeypatch)

    resp = await client.get("/api/system/doctor", headers=user_header)

    assert resp.status_code == 200
    body = resp.json()
    assert isinstance(body["checked_at"], int) and body["checked_at"] > 0

    assert body["pg"]["ok"] is True
    assert isinstance(body["pg"]["detail"], str)

    assert body["duckdb"] == {
        "ok": True,
        "latest_bar": "2026-12-05",
        "detail": "",
    }

    assert body["llm"] == {
        "configured": True,
        "provider": "openai",
        "model": "gpt-test",
        "detail": "",
    }

    assert body["data_sources"] == [
        {
            "provider": "tencent",
            "api_name": "quote",
            "consecutive_failures": 0,
            "breaker_open_until": None,
            "last_error": None,
        },
        {
            "provider": "sina",
            "api_name": "quote",
            "consecutive_failures": 3,
            "breaker_open_until": 1700000300000,
            "last_error": "timeout",
        },
    ]

    assert body["notify"]["ok"] is True
    assert body["notify"]["channels"] == [
        {"name": "in_app", "configured": True},
        {"name": "email", "configured": False},
    ]
    assert body["notify"]["routes_enabled"] == 2
    assert body["notify"]["recent_failed"] == 2

    assert body["tasks"] == {
        "ok": True,
        "running": 2,
        "recent_failed": 1,
    }

    assert body["features"] == {
        "portfolio": True,
        "review": True,
        "news": True,
        "screening": True,
        "alerts": True,
    }


async def test_doctor_pg_probe_failure_still_200(client, user_header, monkeypatch):
    _install_healthy(monkeypatch)

    def boom():
        raise RuntimeError("pg down")

    monkeypatch.setattr(task_store, "is_available", boom)

    resp = await client.get("/api/system/doctor", headers=user_header)

    assert resp.status_code == 200
    body = resp.json()
    assert body["pg"]["ok"] is False
    assert body["pg"]["detail"]
    # 其他段不受影响
    assert body["duckdb"]["ok"] is True
    assert body["llm"]["configured"] is True


async def test_doctor_duckdb_probe_failure_still_200(client, user_header, monkeypatch):
    _install_healthy(monkeypatch)

    def boom():
        raise RuntimeError("duckdb corrupt")

    monkeypatch.setattr(kl_reader, "latest_daily_bar_date", boom)

    resp = await client.get("/api/system/doctor", headers=user_header)

    assert resp.status_code == 200
    body = resp.json()
    assert body["duckdb"]["ok"] is False
    assert body["duckdb"]["latest_bar"] is None
    assert body["duckdb"]["detail"]
    assert body["pg"]["ok"] is True


async def test_doctor_llm_probe_failure_still_200(client, user_header, monkeypatch):
    _install_healthy(monkeypatch)

    def boom():
        raise RuntimeError("llm store broken")

    monkeypatch.setattr(system_router, "resolve_llm_config", boom)

    resp = await client.get("/api/system/doctor", headers=user_header)

    assert resp.status_code == 200
    body = resp.json()
    assert body["llm"]["configured"] is False
    assert body["llm"]["provider"] == ""
    assert body["llm"]["model"] == ""
    assert body["llm"]["detail"]
    assert body["pg"]["ok"] is True


async def test_doctor_llm_unconfigured_is_not_an_error(client, user_header, monkeypatch):
    _install_healthy(monkeypatch)
    monkeypatch.setattr(system_router, "resolve_llm_config", lambda: None)

    resp = await client.get("/api/system/doctor", headers=user_header)

    assert resp.status_code == 200
    assert resp.json()["llm"] == {
        "configured": False,
        "provider": "",
        "model": "",
        "detail": "LLM 未配置",
    }


async def test_doctor_data_probe_failure_still_200(client, user_header, monkeypatch):
    _install_healthy(monkeypatch)

    def boom():
        raise RuntimeError("manager unavailable")

    monkeypatch.setattr(system_router, "get_manager", boom)

    resp = await client.get("/api/system/doctor", headers=user_header)

    assert resp.status_code == 200
    body = resp.json()
    assert body["data_sources"] == []
    assert body["notify"]["ok"] is True


async def test_doctor_notify_probe_failure_still_200(client, user_header, monkeypatch):
    _install_healthy(monkeypatch)

    def boom():
        raise RuntimeError("notify store down")

    monkeypatch.setattr(route_store, "list_routes", boom)

    resp = await client.get("/api/system/doctor", headers=user_header)

    assert resp.status_code == 200
    body = resp.json()
    assert body["notify"]["ok"] is False
    assert body["notify"]["detail"]
    assert body["notify"]["channels"] == []
    assert body["notify"]["routes_enabled"] == 0
    assert body["notify"]["recent_failed"] == 0
    assert body["tasks"]["ok"] is True


async def test_doctor_tasks_probe_failure_still_200(client, user_header, monkeypatch):
    _install_healthy(monkeypatch)

    def boom(kind="", status="", limit=50):
        raise RuntimeError("task store down")

    monkeypatch.setattr(task_store, "list_runs", boom)

    resp = await client.get("/api/system/doctor", headers=user_header)

    assert resp.status_code == 200
    body = resp.json()
    assert body["tasks"]["ok"] is False
    assert body["tasks"]["detail"]
    assert body["tasks"]["running"] == 0
    assert body["tasks"]["recent_failed"] == 0
    assert body["notify"]["ok"] is True


async def test_doctor_requires_manage(client, viewer_header):
    resp = await client.get("/api/system/doctor", headers=viewer_header)

    assert resp.status_code == 403
