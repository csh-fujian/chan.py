"""选股接口契约：权限、策略清单、运行创建/查询与一键推广幂等。"""

from __future__ import annotations

from datetime import date

import pytest

from WebAPI import monitor_store, watchlist_store
from WebAPI.routers import screener as screener_router
from WebAPI.screening import factors, runner, screener_store
from WebAPI.screening.strategies import STRATEGIES

pytestmark = pytest.mark.anyio

_RUN = {
    "id": 3,
    "strategy_key": "ma_trend",
    "params": {"fast": 5},
    "universe": "computed",
    "as_of": "2026-12-05",
    "status": "queued",
    "task_run_id": 9,
    "item_count": 0,
    "error": None,
    "created_at": 1,
    "finished_at": None,
}

_ITEMS = [
    {
        "id": 1,
        "run_id": 3,
        "code": "sh.600000",
        "name": "浦发银行",
        "industries": ["银行"],
        "price": 10.0,
        "change_pct": 1.0,
        "score": 88.0,
        "reasons": ["均线多头排列"],
        "signal_event_id": None,
    },
    {
        "id": 2,
        "run_id": 3,
        "code": "sz.000001",
        "name": "平安银行",
        "industries": ["银行"],
        "price": 12.0,
        "change_pct": 2.0,
        "score": 75.0,
        "reasons": ["均线多头排列"],
        "signal_event_id": None,
    },
]


def _use_pg(monkeypatch):
    monkeypatch.setattr(screener_router, "PG_DSN", "postgresql://test/db")


def _run_ready(monkeypatch, run=_RUN, items=_ITEMS):
    monkeypatch.setattr(screener_store, "get_run", lambda run_id: dict(run))
    monkeypatch.setattr(screener_store, "list_items", lambda run_id: list(items))


async def test_strategies_requires_menu_permission(client, viewer_header):
    resp = await client.get("/api/screener/strategies", headers=viewer_header)
    assert resp.status_code == 403


async def test_strategies_lists_builtin_definitions(client, user_header):
    resp = await client.get("/api/screener/strategies", headers=user_header)

    assert resp.status_code == 200
    body = resp.json()
    assert [item["key"] for item in body] == list(STRATEGIES)
    first = body[0]
    assert set(first) == {"key", "name", "description", "params_schema", "defaults"}
    assert first["defaults"] == {
        schema["name"]: schema["default"] for schema in first["params_schema"]
    }


async def test_create_run_unknown_strategy_returns_422(client, user_header, monkeypatch):
    monkeypatch.setattr(screener_router, "PG_DSN", "")

    resp = await client.post(
        "/api/screener/runs", json={"strategy_key": "nope"}, headers=user_header
    )

    assert resp.status_code == 422
    assert "未知选股策略" in resp.json()["detail"]


async def test_create_run_without_pg_returns_503(client, user_header, monkeypatch):
    monkeypatch.setattr(screener_router, "PG_DSN", "")
    called: list = []
    monkeypatch.setattr(
        screener_store,
        "create_run",
        lambda *args, **kwargs: called.append(args) or 1,
    )

    async def fake_submit(*args, **kwargs):
        called.append("submit")
        return 1

    monkeypatch.setattr(screener_router.task_manager, "submit", fake_submit)

    resp = await client.post(
        "/api/screener/runs",
        json={"strategy_key": "ma_trend"},
        headers=user_header,
    )

    assert resp.status_code == 503
    assert resp.json()["detail"] == "数据库未配置"
    assert called == []


async def test_create_run_creates_run_then_submits(client, user_header, monkeypatch):
    _use_pg(monkeypatch)
    monkeypatch.setattr(screener_store, "create_run", lambda *args, **kwargs: 42)
    captured: dict = {}

    async def fake_submit(kind, fn, params=None):
        captured.update(kind=kind, fn=fn, params=params)
        return 7

    monkeypatch.setattr(screener_router.task_manager, "submit", fake_submit)

    resp = await client.post(
        "/api/screener/runs",
        json={"strategy_key": "ma_trend", "params": {"fast": 5}},
        headers=user_header,
    )

    assert resp.status_code == 200
    assert resp.json() == {"run_id": 42, "task_run_id": 7}
    assert captured["kind"] == "screening"
    assert captured["params"]["run_id"] == 42
    assert captured["params"]["fast"] == 5

    ran: list = []
    monkeypatch.setattr(runner, "run_run", lambda run_id: ran.append(run_id) or {})
    captured["fn"](99)
    assert ran == [42]


async def test_list_runs_passes_limit(client, user_header, monkeypatch):
    seen: list = []

    def fake_list(limit=50):
        seen.append(limit)
        return [dict(_RUN)]

    monkeypatch.setattr(screener_store, "list_runs", fake_list)

    resp = await client.get("/api/screener/runs?limit=5", headers=user_header)

    assert resp.status_code == 200
    assert resp.json()[0]["id"] == 3
    assert seen == [5]


async def test_get_run_returns_items(client, user_header, monkeypatch):
    _run_ready(monkeypatch)

    resp = await client.get("/api/screener/runs/3", headers=user_header)

    assert resp.status_code == 200
    body = resp.json()
    assert body["id"] == 3
    assert [item["code"] for item in body["items"]] == ["sh.600000", "sz.000001"]


async def test_get_run_missing_returns_404(client, user_header, monkeypatch):
    monkeypatch.setattr(screener_store, "get_run", lambda run_id: None)

    resp = await client.get("/api/screener/runs/999", headers=user_header)

    assert resp.status_code == 404


async def test_promote_watchlist_is_idempotent(client, user_header, monkeypatch):
    _use_pg(monkeypatch)
    _run_ready(monkeypatch)
    existing: set[tuple[int, str]] = set()

    def fake_add(folder_id, code):
        key = (folder_id, code)
        if key in existing:
            return False
        existing.add(key)
        return True

    monkeypatch.setattr(watchlist_store, "add_stock", fake_add)

    first = await client.post(
        "/api/screener/runs/3/promote",
        json={"target": "watchlist", "folder_id": 1},
        headers=user_header,
    )
    second = await client.post(
        "/api/screener/runs/3/promote",
        json={"target": "watchlist", "folder_id": 1},
        headers=user_header,
    )

    assert first.status_code == 200
    assert first.json() == {"added": 2, "skipped": 0}
    assert second.status_code == 200
    assert second.json() == {"added": 0, "skipped": 2}


async def test_promote_monitor_skips_existing_code(client, user_header, monkeypatch):
    _use_pg(monkeypatch)
    _run_ready(monkeypatch)
    monkeypatch.setattr(
        monitor_store,
        "list_monitoring",
        lambda *args, **kwargs: [{"code": "sh.600000", "status": "monitoring"}],
    )
    monkeypatch.setattr(
        factors,
        "load_bars",
        lambda codes, days=1: {
            "sh.600000": [{"close": 10.0}],
            "sz.000001": [{"close": 20.0}],
        },
    )
    created: list = []

    def fake_create(code, kl_type, price, start, group_id=None):
        created.append((code, kl_type, price, start, group_id))
        return {"id": len(created)}

    monkeypatch.setattr(monitor_store, "create_monitor", fake_create)

    resp = await client.post(
        "/api/screener/runs/3/promote",
        json={"target": "monitor", "group_id": 3},
        headers=user_header,
    )

    assert resp.status_code == 200
    assert resp.json() == {"added": 1, "skipped": 1}
    assert created == [
        ("sz.000001", "K_DAY", 20.0, date.today().isoformat(), 3)
    ]


async def test_promote_skips_code_without_price(client, user_header, monkeypatch):
    _use_pg(monkeypatch)
    _run_ready(monkeypatch)
    monkeypatch.setattr(monitor_store, "list_monitoring", lambda *a, **k: [])
    monkeypatch.setattr(factors, "load_bars", lambda codes, days=1: {"sh.600000": []})
    created: list = []
    monkeypatch.setattr(
        monitor_store,
        "create_monitor",
        lambda *args, **kwargs: created.append(args) or {"id": 1},
    )

    resp = await client.post(
        "/api/screener/runs/3/promote",
        json={"target": "monitor"},
        headers=user_header,
    )

    assert resp.status_code == 200
    assert resp.json() == {"added": 0, "skipped": 2}
    assert created == []


async def test_promote_without_pg_returns_503(client, user_header, monkeypatch):
    monkeypatch.setattr(screener_router, "PG_DSN", "")
    called: list = []
    monkeypatch.setattr(
        watchlist_store, "add_stock", lambda *args: called.append(args) or True
    )

    resp = await client.post(
        "/api/screener/runs/3/promote",
        json={"target": "watchlist", "folder_id": 1},
        headers=user_header,
    )

    assert resp.status_code == 503
    assert resp.json()["detail"] == "数据库未配置"
    assert called == []


async def test_promote_monitor_is_idempotent(client, user_header, monkeypatch):
    _use_pg(monkeypatch)
    _run_ready(monkeypatch)
    monitoring: list[dict] = []
    monkeypatch.setattr(
        monitor_store, "list_monitoring", lambda *a, **k: [dict(r) for r in monitoring]
    )
    monkeypatch.setattr(
        factors,
        "load_bars",
        lambda codes, days=1: {
            "sh.600000": [{"close": 10.0}],
            "sz.000001": [{"close": 20.0}],
        },
    )

    def fake_create(code, kl_type, price, start, group_id=None):
        monitoring.append({"code": code, "status": "monitoring"})
        return {"id": len(monitoring)}

    monkeypatch.setattr(monitor_store, "create_monitor", fake_create)

    first = await client.post(
        "/api/screener/runs/3/promote",
        json={"target": "monitor", "group_id": 3},
        headers=user_header,
    )
    second = await client.post(
        "/api/screener/runs/3/promote",
        json={"target": "monitor", "group_id": 3},
        headers=user_header,
    )

    assert first.status_code == 200
    assert first.json() == {"added": 2, "skipped": 0}
    assert second.status_code == 200
    assert second.json() == {"added": 0, "skipped": 2}
    assert len(monitoring) == 2


async def test_promote_requires_existing_run(client, user_header, monkeypatch):
    _use_pg(monkeypatch)
    monkeypatch.setattr(screener_store, "get_run", lambda run_id: None)

    resp = await client.post(
        "/api/screener/runs/999/promote",
        json={"target": "watchlist", "folder_id": 1},
        headers=user_header,
    )

    assert resp.status_code == 404


async def test_promote_watchlist_requires_folder_id(client, user_header, monkeypatch):
    _use_pg(monkeypatch)
    _run_ready(monkeypatch)

    resp = await client.post(
        "/api/screener/runs/3/promote",
        json={"target": "watchlist"},
        headers=user_header,
    )

    assert resp.status_code == 422


async def test_promote_rejects_unknown_target(client, user_header, monkeypatch):
    _use_pg(monkeypatch)
    _run_ready(monkeypatch)

    resp = await client.post(
        "/api/screener/runs/3/promote",
        json={"target": "portfolio"},
        headers=user_header,
    )

    assert resp.status_code == 422
