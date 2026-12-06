"""系统诊断接口契约：正常聚合、逐项故障降级（始终 200）、PG 不可达语义、manage 权限。

各段独立 try/except：任一探测抛错只把该段置为不可用，不影响其他段与响应码；
对外 detail 只返回受控类别，不泄露原始异常文本。
"""

from __future__ import annotations

import json

import pytest
from fastapi import HTTPException

from WebAPI import llm_store
from WebAPI.alerts import alert_store
from WebAPI.data import health_store
from WebAPI.news import news_store
from WebAPI.notify import route_store
from WebAPI.portfolio import portfolio_store
from WebAPI.review import review_store
from WebAPI.routers import system as system_router
from WebAPI.screening import screener_store
from WebAPI.signals import kl_reader
from WebAPI.tasks import task_store

pytestmark = pytest.mark.anyio

_PG_MODULES = (task_store, route_store, alert_store, health_store)


class _FakeChannel:
    def __init__(self, configured: bool) -> None:
        self._configured = configured

    def is_configured(self) -> bool:
        return self._configured


class _FakePgConn:
    def close(self) -> None:
        pass


class _FakeDuckdbConn:
    def close(self) -> None:
        pass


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
    _clear_llm_env(monkeypatch)
    for mod in _PG_MODULES:
        monkeypatch.setattr(mod, "PG_DSN", "postgresql://test/db", raising=False)
        monkeypatch.setattr(mod, "_get_pg_conn", lambda: _FakePgConn())

    def fake_list_runs(kind="", status="", limit=50):
        if status == "running":
            return [{"id": 3}, {"id": 2}]
        if status == "failed":
            return [{"id": 1}]
        return []

    monkeypatch.setattr(task_store, "list_runs", fake_list_runs)
    monkeypatch.setattr(kl_reader, "_connect", lambda: _FakeDuckdbConn())
    monkeypatch.setattr(kl_reader, "latest_daily_bar_date", lambda: "2026-12-05")
    monkeypatch.setattr(
        system_router,
        "resolve_llm_config",
        lambda: {
            "base_url": "https://llm.example/v1",
            "api_key": "sk-secret",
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


def _clear_llm_env(monkeypatch) -> None:
    for name in ("LLM_BASE_URL", "LLM_API_KEY", "LLM_MODEL"):
        monkeypatch.delenv(name, raising=False)


def _install_pg_down(monkeypatch) -> None:
    """PG_DSN 已配置但连接返回 None（模拟可达性失败），其余探测保持健康。

    llm_store 的 _get_pg_conn 会抛 503：若诊断误走 resolve_llm_config，
    该异常会被降级成「探测失败」，从而暴露分支错误。
    """

    def llm_pg_503():
        raise HTTPException(status_code=503, detail="数据库暂时不可用，请稍后重试")

    for mod in _PG_MODULES:
        monkeypatch.setattr(mod, "PG_DSN", "postgresql://test/db", raising=False)
        monkeypatch.setattr(mod, "_get_pg_conn", lambda: None)
    monkeypatch.setattr(llm_store, "PG_DSN", "postgresql://test/db", raising=False)
    monkeypatch.setattr(llm_store, "_get_pg_conn", llm_pg_503)
    _clear_llm_env(monkeypatch)

    monkeypatch.setattr(kl_reader, "_connect", lambda: _FakeDuckdbConn())
    monkeypatch.setattr(kl_reader, "latest_daily_bar_date", lambda: "2026-12-05")
    monkeypatch.setattr(
        system_router,
        "CHANNELS",
        {"in_app": _FakeChannel(True)},
    )
    for store in (portfolio_store, review_store, news_store, screener_store, alert_store):
        monkeypatch.setattr(store, "is_available", lambda: True)


def _install_pg_unconfigured(monkeypatch) -> None:
    """PG_DSN 为空：与「已配置但不可达」区分。"""

    def llm_pg_503():
        raise HTTPException(status_code=503, detail="数据库暂时不可用，请稍后重试")

    for mod in _PG_MODULES:
        monkeypatch.setattr(mod, "PG_DSN", "", raising=False)
        monkeypatch.setattr(mod, "_get_pg_conn", lambda: None)
    monkeypatch.setattr(llm_store, "PG_DSN", "", raising=False)
    monkeypatch.setattr(llm_store, "_get_pg_conn", llm_pg_503)
    _clear_llm_env(monkeypatch)

    monkeypatch.setattr(kl_reader, "_connect", lambda: _FakeDuckdbConn())
    monkeypatch.setattr(kl_reader, "latest_daily_bar_date", lambda: "2026-12-05")
    monkeypatch.setattr(
        system_router,
        "CHANNELS",
        {"in_app": _FakeChannel(True)},
    )
    for store in (portfolio_store, review_store, news_store, screener_store, alert_store):
        monkeypatch.setattr(store, "is_available", lambda: True)


async def test_doctor_aggregates_healthy_sections(client, user_header, monkeypatch):
    _install_healthy(monkeypatch)

    resp = await client.get("/api/system/doctor", headers=user_header)

    assert resp.status_code == 200
    body = resp.json()
    # checked_at 为毫秒 epoch（13 位，直至 2286 年）
    assert isinstance(body["checked_at"], int)
    assert len(str(body["checked_at"])) == 13

    assert body["pg"]["ok"] is True
    assert body["pg"]["detail"] == "PostgreSQL 连接正常"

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
    # api_key 永不出现在响应中
    assert "api_key" not in json.dumps(body)
    assert "sk-secret" not in resp.text

    assert body["data_sources"]["ok"] is True
    assert body["data_sources"]["detail"] == ""
    assert body["data_sources"]["items"] == [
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
    assert body["notify"]["detail"] == ""
    assert body["notify"]["channels"] == [
        {"name": "in_app", "configured": True},
        {"name": "email", "configured": False},
    ]
    assert body["notify"]["routes_enabled"] == 2
    assert body["notify"]["recent_failed"] == 2

    assert body["tasks"] == {
        "ok": True,
        "detail": "",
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
        raise RuntimeError("pg down secret")

    monkeypatch.setattr(task_store, "is_available", boom)

    resp = await client.get("/api/system/doctor", headers=user_header)

    assert resp.status_code == 200
    body = resp.json()
    assert body["pg"]["ok"] is False
    assert body["pg"]["detail"] == "探测失败"
    assert "pg down secret" not in resp.text
    # 其他段不受影响（LLM 因 PG 探测失败改走 env-only，未配置 env 即依赖 PG）
    assert body["duckdb"]["ok"] is True
    assert body["llm"]["configured"] is False
    assert body["llm"]["detail"] == "依赖 PG，无法判定"


async def test_doctor_duckdb_missing_file_still_200(client, user_header, monkeypatch):
    _install_healthy(monkeypatch)

    def boom():
        raise FileNotFoundError("kl_store.duckdb")

    monkeypatch.setattr(kl_reader, "_connect", boom)

    resp = await client.get("/api/system/doctor", headers=user_header)

    assert resp.status_code == 200
    body = resp.json()
    assert body["duckdb"]["ok"] is False
    assert body["duckdb"]["latest_bar"] is None
    assert body["duckdb"]["detail"] == "DuckDB 不可用"
    assert body["pg"]["ok"] is True


async def test_doctor_duckdb_empty_but_readable_is_ok(client, user_header, monkeypatch):
    _install_healthy(monkeypatch)
    monkeypatch.setattr(kl_reader, "latest_daily_bar_date", lambda: None)

    resp = await client.get("/api/system/doctor", headers=user_header)

    assert resp.status_code == 200
    assert resp.json()["duckdb"] == {
        "ok": True,
        "latest_bar": None,
        "detail": "无日线数据",
    }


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
    assert body["duckdb"]["detail"] == "探测失败"
    assert body["pg"]["ok"] is True


async def test_doctor_llm_probe_failure_still_200(client, user_header, monkeypatch):
    _install_healthy(monkeypatch)

    def boom():
        # 真实路径：llm_store._get_pg_conn 抛 HTTPException(503)
        raise HTTPException(status_code=503, detail="数据库暂时不可用，请稍后重试")

    monkeypatch.setattr(system_router, "resolve_llm_config", boom)

    resp = await client.get("/api/system/doctor", headers=user_header)

    assert resp.status_code == 200
    body = resp.json()
    assert body["llm"]["configured"] is False
    assert body["llm"]["provider"] == ""
    assert body["llm"]["model"] == ""
    assert body["llm"]["detail"] == "探测失败"
    assert "数据库暂时不可用" not in resp.text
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
    assert body["data_sources"] == {"ok": False, "detail": "探测失败", "items": []}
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
    assert body["notify"]["detail"] == "探测失败"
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
    assert body["tasks"]["detail"] == "探测失败"
    assert body["tasks"]["running"] == 0
    assert body["tasks"]["recent_failed"] == 0
    assert body["notify"]["ok"] is True


async def test_doctor_features_single_failure_isolated(client, user_header, monkeypatch):
    _install_healthy(monkeypatch)

    def boom():
        raise RuntimeError("portfolio store down")

    monkeypatch.setattr(portfolio_store, "is_available", boom)

    resp = await client.get("/api/system/doctor", headers=user_header)

    assert resp.status_code == 200
    body = resp.json()
    assert body["features"] == {
        "portfolio": False,
        "review": True,
        "news": True,
        "screening": True,
        "alerts": True,
    }


async def test_doctor_pg_unreachable_marks_dependent_sections_red(
    client, user_header, monkeypatch
):
    _install_pg_down(monkeypatch)

    resp = await client.get("/api/system/doctor", headers=user_header)

    assert resp.status_code == 200
    body = resp.json()
    assert body["pg"] == {"ok": False, "detail": "PG 不可达"}

    # 健康表在 PG 不可达时静默返回 []，必须显示为失败而不是绿色空表
    assert body["data_sources"] == {
        "ok": False,
        "detail": "PG 不可达",
        "items": [],
    }

    assert body["notify"]["ok"] is False
    assert body["notify"]["detail"] == "PG 不可达"
    assert body["notify"]["routes_enabled"] == 0
    assert body["notify"]["recent_failed"] == 0

    assert body["tasks"]["ok"] is False
    assert body["tasks"]["detail"] == "PG 不可达"
    assert body["tasks"]["running"] == 0
    assert body["tasks"]["recent_failed"] == 0

    # 不调用会抛 503 的 resolve_llm_config；未配置 env 时明确「依赖 PG，无法判定」
    assert body["llm"]["configured"] is False
    assert body["llm"]["detail"] == "依赖 PG，无法判定"


async def test_doctor_llm_env_fallback_when_pg_unreachable(
    client, user_header, monkeypatch
):
    _install_pg_down(monkeypatch)
    monkeypatch.setenv("LLM_BASE_URL", "https://env.example/v1")
    monkeypatch.setenv("LLM_API_KEY", "sk-env")
    monkeypatch.setenv("LLM_MODEL", "env-model")

    resp = await client.get("/api/system/doctor", headers=user_header)

    assert resp.status_code == 200
    body = resp.json()
    assert body["pg"]["ok"] is False
    assert body["llm"] == {
        "configured": True,
        "provider": "env",
        "model": "env-model",
        "detail": "",
    }
    assert "sk-env" not in resp.text


async def test_doctor_llm_env_without_api_key_when_pg_unreachable(
    client, user_header, monkeypatch
):
    """env 兜底只要求 base_url+model（与 resolve_llm_config 一致）：本地端点可无 key。"""
    _install_pg_down(monkeypatch)
    monkeypatch.setenv("LLM_BASE_URL", "http://localhost:11434/v1")
    monkeypatch.setenv("LLM_MODEL", "local-model")

    resp = await client.get("/api/system/doctor", headers=user_header)

    assert resp.status_code == 200
    body = resp.json()
    assert body["pg"]["ok"] is False
    assert body["llm"] == {
        "configured": True,
        "provider": "env",
        "model": "local-model",
        "detail": "",
    }


async def test_doctor_pg_unconfigured_is_distinct_from_unreachable(
    client, user_header, monkeypatch
):
    _install_pg_unconfigured(monkeypatch)

    resp = await client.get("/api/system/doctor", headers=user_header)

    assert resp.status_code == 200
    body = resp.json()
    assert body["pg"] == {"ok": False, "detail": "PG 未配置"}
    assert body["data_sources"] == {
        "ok": False,
        "detail": "PG 未配置",
        "items": [],
    }
    assert body["notify"]["ok"] is False
    assert body["notify"]["detail"] == "PG 未配置"
    assert body["tasks"]["ok"] is False
    assert body["tasks"]["detail"] == "PG 未配置"
    assert body["llm"]["detail"] == "PG 未配置，LLM 仅能靠 env"


async def test_doctor_requires_manage(client, viewer_header):
    resp = await client.get("/api/system/doctor", headers=viewer_header)

    assert resp.status_code == 403
