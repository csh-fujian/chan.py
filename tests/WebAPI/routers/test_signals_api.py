"""信号中心接口契约：权限、分页附 outcomes、ms 时间戳与 404。"""

from __future__ import annotations

import pytest

from WebAPI.routers import signals as signals_router
from WebAPI.signals import signal_store

pytestmark = pytest.mark.anyio


def _event(**overrides) -> dict:
    event = {
        "id": 7,
        "kind": "bsp",
        "market": "cn",
        "code": "sh.600000",
        "kl_type": "K_DAY",
        "type": "1buy",
        "direction": "buy",
        "time_key": "2026-12-05",
        "dedup_key": "bsp:sh.600000:1buy:2026-12-05",
        "grade_score": 60.0,
        "payload": {},
        "source_ref": "bsp",
        "status": "active",
        "backfilled": False,
        "first_seen_at": 1700000000000,
        "last_seen_at": 1700000000000,
        "closed_at": None,
    }
    event.update(overrides)
    return event


async def test_signals_requires_menu_permission(client, viewer_header):
    resp = await client.get("/api/signals", headers=viewer_header)
    assert resp.status_code == 403


async def test_list_signals_attaches_outcomes_and_keeps_ms(client, user_header, monkeypatch):
    calls: list[int] = []

    def fake_list(**kwargs):
        calls.append(kwargs)
        return {"items": [_event()], "total": 1, "page": 1, "page_size": 20}

    monkeypatch.setattr(signal_store, "list_events", fake_list)
    monkeypatch.setattr(
        signal_store,
        "list_outcomes_many",
        lambda event_ids: {
            event_id: [{"horizon": 1, "signal_event_id": event_id}]
            for event_id in event_ids
        },
    )

    resp = await client.get("/api/signals?kind=bsp&page=1&page_size=20", headers=user_header)

    assert resp.status_code == 200
    data = resp.json()
    assert data["total"] == 1
    assert data["items"][0]["first_seen_at"] == 1700000000000
    assert data["items"][0]["outcomes"] == [{"horizon": 1, "signal_event_id": 7}]
    assert calls[0]["kind"] == "bsp"
    assert calls[0]["page_size"] == 20


async def test_list_signals_batches_outcomes_in_one_store_call(client, user_header, monkeypatch):
    events = [_event(id=event_id) for event_id in (1, 2, 3)]
    monkeypatch.setattr(
        signal_store,
        "list_events",
        lambda **kwargs: {"items": events, "total": 3, "page": 1, "page_size": 20},
    )
    seen: list[list[int]] = []

    def fake_many(event_ids):
        seen.append(list(event_ids))
        return {event_id: [{"horizon": 1, "signal_event_id": event_id}] for event_id in event_ids}

    monkeypatch.setattr(signal_store, "list_outcomes_many", fake_many)

    resp = await client.get("/api/signals", headers=user_header)

    assert resp.status_code == 200
    assert seen == [[1, 2, 3]]
    assert [item["outcomes"][0]["signal_event_id"] for item in resp.json()["items"]] == [1, 2, 3]


async def test_list_signals_clamps_page_size(client, user_header, monkeypatch):
    seen: list[dict] = []

    def fake_list(**kwargs):
        seen.append(kwargs)
        return {"items": [], "total": 0, "page": 1, "page_size": kwargs["page_size"]}

    monkeypatch.setattr(signal_store, "list_events", fake_list)

    resp = await client.get("/api/signals?page_size=100000", headers=user_header)

    assert resp.status_code == 200
    assert seen[0]["page_size"] == 200
    assert resp.json()["page_size"] == 200


async def test_get_unknown_signal_returns_404(client, user_header, monkeypatch):
    monkeypatch.setattr(signal_store, "get_event", lambda event_id: None)

    resp = await client.get("/api/signals/999999", headers=user_header)

    assert resp.status_code == 404


async def test_close_unknown_signal_returns_404(client, user_header, monkeypatch):
    # 模拟「PG 可用但没有该行」：可用性探测为 True，store 返回 None。
    monkeypatch.setattr(signals_router, "PG_DSN", "postgresql://test/db")
    monkeypatch.setattr(signal_store, "is_available", lambda: True)
    monkeypatch.setattr(signal_store, "get_event", lambda event_id: None)
    monkeypatch.setattr(signal_store, "close_event", lambda event_id: False)

    resp = await client.post("/api/signals/999999/close", headers=user_header)

    assert resp.status_code == 404


async def test_close_unreachable_pg_returns_503(client, user_header, monkeypatch):
    # PG_DSN 已配置但不可达：探测返回 False → 503（不能伪装成 404）。
    monkeypatch.setattr(signals_router, "PG_DSN", "postgresql://test/db")
    monkeypatch.setattr(signal_store, "_get_pg_conn", lambda: None)
    monkeypatch.setattr(signal_store, "get_event", lambda event_id: None)

    resp = await client.post("/api/signals/7/close", headers=user_header)

    assert resp.status_code == 503
    assert resp.json()["detail"] == "数据库未配置"


async def test_close_signal_returns_success(client, user_header, monkeypatch):
    monkeypatch.setattr(signals_router, "PG_DSN", "postgresql://test/db")
    monkeypatch.setattr(signal_store, "get_event", lambda event_id: _event(id=event_id))
    monkeypatch.setattr(signal_store, "close_event", lambda event_id: True)

    resp = await client.post("/api/signals/7/close", headers=user_header)

    assert resp.status_code == 200
    assert resp.json() == {"success": True}


async def test_close_without_pg_returns_503(client, user_header, monkeypatch):
    monkeypatch.setattr(signals_router, "PG_DSN", "")

    resp = await client.post("/api/signals/7/close", headers=user_header)

    assert resp.status_code == 503
    assert resp.json()["detail"] == "数据库未配置"


async def test_stats_passthrough(client, user_header, monkeypatch):
    seen: list[dict] = []

    def fake_stats(group_by="type", kind="", date_from="", date_to=""):
        seen.append({"group_by": group_by, "kind": kind})
        return [{"key": "bsp", "total": 2}]

    monkeypatch.setattr(signal_store, "stats", fake_stats)

    resp = await client.get("/api/signals/stats?group_by=kind&kind=bsp", headers=user_header)

    assert resp.status_code == 200
    assert resp.json() == [{"key": "bsp", "total": 2}]
    assert seen == [{"group_by": "kind", "kind": "bsp"}]


async def test_list_signals_without_pg_is_empty(client, user_header, monkeypatch):
    monkeypatch.setattr(signal_store, "_get_pg_conn", lambda: None)

    resp = await client.get("/api/signals", headers=user_header)

    assert resp.status_code == 200
    assert resp.json() == {"items": [], "total": 0, "page": 1, "page_size": 20}
