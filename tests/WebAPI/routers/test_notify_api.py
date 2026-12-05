"""通知路由接口契约：权限、未知事件/渠道 422、渠道配置状态与试发不落投递日志。"""

from __future__ import annotations

import pytest

from WebAPI.notify import route_store
from WebAPI.notify.channels.base import DeliveryResult
from WebAPI.routers import notify as notify_router

pytestmark = pytest.mark.anyio


def _manage_header(login):
    return login(is_admin=False, role="admin", perms=["notify:manage"])


async def test_notify_requires_manage_permission(client, viewer_header):
    resp = await client.get("/api/notify/routes", headers=viewer_header)
    assert resp.status_code == 403


async def test_list_routes_without_pg_is_empty(client, login, monkeypatch):
    monkeypatch.setattr(route_store, "_get_pg_conn", lambda: None)
    header = _manage_header(login)

    resp = await client.get("/api/notify/routes", headers=header)

    assert resp.status_code == 200
    assert resp.json() == []


async def test_upsert_route_unknown_event_returns_422(client, login, monkeypatch):
    header = _manage_header(login)
    resp = await client.put(
        "/api/notify/routes/no.such.event",
        json={"channels": ["in_app"], "min_role": "viewer", "enabled": True},
        headers=header,
    )
    assert resp.status_code == 422


async def test_upsert_route_unknown_channel_returns_422(client, login, monkeypatch):
    header = _manage_header(login)
    resp = await client.put(
        "/api/notify/routes/alert.triggered",
        json={"channels": ["telepathy"], "min_role": "viewer", "enabled": True},
        headers=header,
    )
    assert resp.status_code == 422


async def test_upsert_route_invalid_min_role_returns_422(client, login, monkeypatch):
    def raise_value_error(*args, **kwargs):
        raise ValueError("min_role 只能是 viewer / trader / admin")

    monkeypatch.setattr(route_store, "upsert_route", raise_value_error)
    header = _manage_header(login)

    resp = await client.put(
        "/api/notify/routes/alert.triggered",
        json={"channels": ["in_app"], "min_role": "god", "enabled": True},
        headers=header,
    )

    assert resp.status_code == 422


async def test_upsert_route_without_pg_returns_503(client, login, monkeypatch):
    monkeypatch.setattr(
        route_store,
        "upsert_route",
        lambda event_type, channels, min_role, enabled: {
            "event_type": event_type,
            "channels": channels,
            "min_role": min_role,
            "enabled": enabled,
            "created_at": None,
        },
    )
    header = _manage_header(login)

    resp = await client.put(
        "/api/notify/routes/alert.triggered",
        json={"channels": ["in_app"], "min_role": "viewer", "enabled": True},
        headers=header,
    )

    assert resp.status_code == 503
    assert resp.json()["detail"] == "数据库未配置"


async def test_upsert_route_returns_persisted_row(client, login, monkeypatch):
    monkeypatch.setattr(
        route_store,
        "upsert_route",
        lambda event_type, channels, min_role, enabled: {
            "event_type": event_type,
            "channels": channels,
            "min_role": min_role,
            "enabled": enabled,
            "created_at": 1700000000000,
        },
    )
    header = _manage_header(login)

    resp = await client.put(
        "/api/notify/routes/alert.triggered",
        json={"channels": ["in_app", "wecom_bot"], "min_role": "trader", "enabled": True},
        headers=header,
    )

    assert resp.status_code == 200
    assert resp.json()["channels"] == ["in_app", "wecom_bot"]
    assert resp.json()["created_at"] == 1700000000000


async def test_channels_list_reports_configured_flags(client, login):
    header = _manage_header(login)

    resp = await client.get("/api/notify/channels", headers=header)

    assert resp.status_code == 200
    rows = resp.json()
    names = [row["name"] for row in rows]
    assert names == ["in_app", "wecom_webhook", "wecom_bot", "feishu_webhook", "dingtalk_webhook", "email"]
    assert all(isinstance(row["configured"], bool) for row in rows)


async def test_channel_test_unknown_channel_returns_404(client, login):
    header = _manage_header(login)

    resp = await client.post("/api/notify/channels/telepathy/test", headers=header)

    assert resp.status_code == 404


async def test_channel_test_sends_without_delivery_row(client, login, monkeypatch):
    sent: dict = {}

    class FakeChannel:
        name = "fake"

        def send(self, target, title, body, fmt):
            sent.update(target=target, title=title, body=body, fmt=fmt)
            return DeliveryResult(ok=True, latency_ms=7)

        def is_configured(self):
            return True

    monkeypatch.setitem(notify_router.CHANNELS, "fake", FakeChannel())

    def _forbidden(*args, **kwargs):
        raise AssertionError("试发渠道不得写投递日志")

    monkeypatch.setattr(route_store, "record_delivery", _forbidden)

    header = _manage_header(login)
    resp = await client.post("/api/notify/channels/fake/test", headers=header)

    assert resp.status_code == 200
    assert resp.json() == {"ok": True, "error": None, "latency_ms": 7}
    assert sent["target"] == ""
    assert sent["title"] == "测试消息"
    assert sent["fmt"] == "markdown"


async def test_channel_test_uses_user_id_for_per_user_channels(client, login, monkeypatch):
    sent: dict = {}

    class FakeInApp:
        name = "in_app"

        def send(self, target, title, body, fmt):
            sent["target"] = target
            return DeliveryResult(ok=True, latency_ms=2)

        def is_configured(self):
            return True

    monkeypatch.setitem(notify_router.CHANNELS, "in_app", FakeInApp())
    header = login(id=42, is_admin=False, role="admin", perms=["notify:manage"])

    resp = await client.post("/api/notify/channels/in_app/test", headers=header)

    assert resp.status_code == 200
    assert sent["target"] == "42"


async def test_channel_test_reports_failure(client, login, monkeypatch):
    class FailingChannel:
        name = "failing"

        def send(self, target, title, body, fmt):
            return DeliveryResult(ok=False, error="not configured", latency_ms=1)

        def is_configured(self):
            return False

    monkeypatch.setitem(notify_router.CHANNELS, "failing", FailingChannel())
    header = _manage_header(login)

    resp = await client.post("/api/notify/channels/failing/test", headers=header)

    assert resp.status_code == 200
    assert resp.json() == {"ok": False, "error": "not configured", "latency_ms": 1}


async def test_deliveries_without_pg_is_empty(client, login, monkeypatch):
    monkeypatch.setattr(route_store, "_get_pg_conn", lambda: None)
    header = _manage_header(login)

    resp = await client.get("/api/notify/deliveries?limit=5", headers=header)

    assert resp.status_code == 200
    assert resp.json() == []
