"""预警中心接口契约：校验、归属（404 不泄漏存在性）、通知只读本人。"""

from __future__ import annotations

import pytest

from WebAPI.alerts import alert_engine, alert_store
from WebAPI.routers import alerts as alerts_router

pytestmark = pytest.mark.anyio

ALERT_READ = {"is_admin": False, "role": "trader", "perms": ["menu:alerts"]}
ALERT_WRITE = {
    "is_admin": False,
    "role": "trader",
    "perms": ["menu:alerts", "alert:manage"],
}


def _rule(owner_user_id: int = 1, **overrides) -> dict:
    rule = {
        "id": 5,
        "name": "突破",
        "owner_user_id": owner_user_id,
        "market": "cn",
        "code": "sh.600000",
        "codes": ["sh.600000"],
        "kl_type": "K_DAY",
        "rule_type": "price_above",
        "params": {"threshold": 10.0},
        "condition": "价格上穿 10.00",
        "enabled": True,
        "cooldown_minutes": 240,
        "max_triggers_per_day": 3,
        "trigger_count": 0,
        "last_triggered_at": None,
        "created_at": 1700000000000,
    }
    rule.update(overrides)
    return rule


def _patch_pg(monkeypatch):
    """模拟 PG 可用（写接口的 503 前置检查放行）。"""
    monkeypatch.setattr(alerts_router, "PG_DSN", "postgresql://test/db")


async def test_alerts_rules_require_menu_permission(client, viewer_header):
    resp = await client.get("/api/alerts/rules", headers=viewer_header)
    assert resp.status_code == 403


async def test_create_rule_without_manage_permission_is_403(client, login):
    header = login(**ALERT_READ)
    resp = await client.post(
        "/api/alerts/rules",
        json={"rule_type": "price_above", "code": "sh.600000", "params": {"threshold": 1}},
        headers=header,
    )
    assert resp.status_code == 403


async def test_create_rule_missing_threshold_returns_422(client, login):
    header = login(is_admin=True)
    resp = await client.post(
        "/api/alerts/rules",
        json={"rule_type": "price_above", "code": "sh.600000", "params": {}},
        headers=header,
    )
    assert resp.status_code == 422


@pytest.mark.parametrize("threshold", [0, -1, "abc", None])
async def test_create_cross_rule_non_positive_threshold_returns_422(
    client, login, threshold
):
    header = login(is_admin=True)
    resp = await client.post(
        "/api/alerts/rules",
        json={
            "rule_type": "price_cross_below",
            "code": "sz.399006",
            "params": {"threshold": threshold},
        },
        headers=header,
    )
    assert resp.status_code == 422
    if threshold is not None:
        assert "阈值" in resp.json()["detail"]


async def test_create_cross_rule_accepts_positive_threshold(client, login, monkeypatch):
    _patch_pg(monkeypatch)
    captured: dict = {}

    def fake_create(data):
        captured.update(data)
        return _rule(rule_type=data["rule_type"], params=data["params"])

    monkeypatch.setattr(alert_store, "create_rule", fake_create)
    header = login(id=42, **ALERT_WRITE)
    resp = await client.post(
        "/api/alerts/rules",
        json={
            "rule_type": "price_cross_above",
            "code": "sz.399006",
            "params": {"threshold": 2260},
        },
        headers=header,
    )

    assert resp.status_code == 200
    assert captured["rule_type"] == "price_cross_above"
    assert captured["params"]["threshold"] == 2260
    assert captured["owner_user_id"] == 42


async def test_create_rule_unknown_type_returns_422(client, login):
    header = login(is_admin=True)
    resp = await client.post(
        "/api/alerts/rules",
        json={"rule_type": "no_such_rule", "code": "sh.600000", "params": {}},
        headers=header,
    )
    assert resp.status_code == 422


async def test_create_quote_rule_without_code_returns_422(client, login):
    header = login(is_admin=True)
    resp = await client.post(
        "/api/alerts/rules",
        json={"rule_type": "price_above", "params": {"threshold": 1}},
        headers=header,
    )
    assert resp.status_code == 422


async def test_create_rule_forces_owner_to_current_user(client, login, monkeypatch):
    _patch_pg(monkeypatch)
    captured: dict = {}

    def fake_create(data):
        captured.update(data)
        return _rule(owner_user_id=data["owner_user_id"])

    monkeypatch.setattr(alert_store, "create_rule", fake_create)

    header = login(id=42, **ALERT_WRITE)
    resp = await client.post(
        "/api/alerts/rules",
        json={
            "rule_type": "price_above",
            "code": "sh.600000",
            "params": {"threshold": 1},
            "owner_user_id": 999,
        },
        headers=header,
    )

    assert resp.status_code == 200
    assert captured["owner_user_id"] == 42
    assert resp.json()["owner_user_id"] == 42


async def test_create_rule_without_pg_returns_503(client, login, monkeypatch):
    monkeypatch.setattr(alerts_router, "PG_DSN", "")
    header = login(is_admin=True)

    resp = await client.post(
        "/api/alerts/rules",
        json={"rule_type": "price_above", "code": "sh.600000", "params": {"threshold": 1}},
        headers=header,
    )

    assert resp.status_code == 503
    assert resp.json()["detail"] == "数据库未配置"


async def test_rules_list_is_limited_to_owner_for_non_admin(client, login, monkeypatch):
    seen: list[dict] = []

    def fake_list(owner_user_id=None, is_admin=False):
        seen.append({"owner_user_id": owner_user_id, "is_admin": is_admin})
        return [_rule(owner_user_id=owner_user_id)]

    monkeypatch.setattr(alert_store, "list_rules", fake_list)

    header = login(id=42, **ALERT_READ)
    resp = await client.get("/api/alerts/rules", headers=header)

    assert resp.status_code == 200
    assert seen == [{"owner_user_id": 42, "is_admin": False}]


async def test_admin_lists_all_rules(client, login, monkeypatch):
    monkeypatch.setattr(alert_store, "list_rules", lambda owner_user_id=None, is_admin=False: [])
    header = login(is_admin=True)

    resp = await client.get("/api/alerts/rules", headers=header)

    assert resp.status_code == 200
    assert resp.json() == []


async def test_update_other_users_rule_returns_404(client, login, monkeypatch):
    _patch_pg(monkeypatch)
    monkeypatch.setattr(alert_store, "get_rule", lambda rule_id: _rule(owner_user_id=99))

    called: list = []
    monkeypatch.setattr(alert_store, "update_rule", lambda rule_id, patch: called.append(1))

    header = login(id=42, **ALERT_WRITE)
    resp = await client.put(
        "/api/alerts/rules/5",
        json={"name": "rename"},
        headers=header,
    )

    assert resp.status_code == 404
    assert called == []


async def test_delete_other_users_rule_returns_404(client, login, monkeypatch):
    _patch_pg(monkeypatch)
    monkeypatch.setattr(alert_store, "get_rule", lambda rule_id: _rule(owner_user_id=99))
    monkeypatch.setattr(alert_store, "delete_rule", lambda rule_id: True)

    header = login(id=42, **ALERT_WRITE)
    resp = await client.delete("/api/alerts/rules/5", headers=header)

    assert resp.status_code == 404


async def test_update_strips_owner_user_id(client, login, monkeypatch):
    _patch_pg(monkeypatch)
    monkeypatch.setattr(alert_store, "get_rule", lambda rule_id: _rule(owner_user_id=42))
    captured: dict = {}

    def fake_update(rule_id, patch):
        captured.update(patch)
        return _rule(owner_user_id=42, id=rule_id)

    monkeypatch.setattr(alert_store, "update_rule", fake_update)

    header = login(id=42, **ALERT_WRITE)
    resp = await client.put(
        "/api/alerts/rules/5",
        json={"name": "rename", "owner_user_id": 99},
        headers=header,
    )

    assert resp.status_code == 200
    assert "owner_user_id" not in captured
    assert captured["name"] == "rename"


async def test_update_rule_to_invalid_type_returns_422(client, login, monkeypatch):
    _patch_pg(monkeypatch)
    monkeypatch.setattr(alert_store, "get_rule", lambda rule_id: _rule(owner_user_id=42))
    monkeypatch.setattr(alert_store, "update_rule", lambda rule_id, patch: _rule())

    header = login(id=42, **ALERT_WRITE)
    resp = await client.put(
        "/api/alerts/rules/5",
        json={"rule_type": "nope"},
        headers=header,
    )

    assert resp.status_code == 422


async def test_enable_and_disable_rule(client, login, monkeypatch):
    _patch_pg(monkeypatch)
    monkeypatch.setattr(alert_store, "get_rule", lambda rule_id: _rule(owner_user_id=42))
    patches: list[dict] = []

    def fake_update(rule_id, patch):
        patches.append(patch)
        return _rule(owner_user_id=42, **patch)

    monkeypatch.setattr(alert_store, "update_rule", fake_update)

    header = login(id=42, **ALERT_WRITE)
    resp = await client.post("/api/alerts/rules/5/disable", headers=header)
    assert resp.status_code == 200
    assert resp.json()["enabled"] is False

    resp = await client.post("/api/alerts/rules/5/enable", headers=header)
    assert resp.status_code == 200
    assert resp.json()["enabled"] is True
    assert patches == [{"enabled": False}, {"enabled": True}]


async def test_triggers_require_ownership(client, login, monkeypatch):
    monkeypatch.setattr(alert_store, "get_rule", lambda rule_id: _rule(owner_user_id=99))
    monkeypatch.setattr(alert_store, "list_triggers", lambda rule_id, limit=50: [{"id": 1}])

    header = login(id=42, **ALERT_READ)
    resp = await client.get("/api/alerts/rules/5/triggers", headers=header)

    assert resp.status_code == 404


async def test_test_rule_writes_nothing(client, login, monkeypatch):
    _patch_pg(monkeypatch)
    monkeypatch.setattr(alert_store, "is_available", lambda: True)
    monkeypatch.setattr(alert_store, "get_rule", lambda rule_id: _rule(owner_user_id=42))
    monkeypatch.setattr(
        alert_engine,
        "test_rule",
        lambda rule_id: {"triggered": False, "reason": "无实时行情", "quote": None},
    )

    def _forbidden(*args, **kwargs):
        raise AssertionError("试算接口不得写触发记录")

    monkeypatch.setattr(alert_store, "record_trigger", _forbidden)
    monkeypatch.setattr(alert_store, "create_notification", _forbidden)

    header = login(id=42, **ALERT_WRITE)
    resp = await client.post("/api/alerts/rules/5/test", headers=header)

    assert resp.status_code == 200
    assert resp.json()["triggered"] is False


async def test_test_rule_unreachable_pg_returns_503(client, login, monkeypatch):
    _patch_pg(monkeypatch)
    monkeypatch.setattr(alert_store, "is_available", lambda: False)
    called: list = []
    monkeypatch.setattr(alert_engine, "test_rule", lambda rule_id: called.append(rule_id))

    header = login(id=42, **ALERT_WRITE)
    resp = await client.post("/api/alerts/rules/5/test", headers=header)

    assert resp.status_code == 503
    assert resp.json()["detail"] == "数据库未配置"
    assert called == []


async def test_update_unreachable_pg_returns_503(client, login, monkeypatch):
    _patch_pg(monkeypatch)
    monkeypatch.setattr(alert_store, "_get_pg_conn", lambda: None)
    monkeypatch.setattr(alert_store, "get_rule", lambda rule_id: None)
    called: list = []
    monkeypatch.setattr(
        alert_store, "update_rule", lambda rule_id, patch: called.append((rule_id, patch))
    )

    header = login(id=42, **ALERT_WRITE)
    resp = await client.put(
        "/api/alerts/rules/5", json={"name": "rename"}, headers=header
    )

    assert resp.status_code == 503
    assert resp.json()["detail"] == "数据库未配置"
    assert called == []


async def test_notifications_list_only_current_user(client, login, monkeypatch):
    seen: list[tuple] = []

    def fake_list(user_id, unread_only=False, limit=100):
        seen.append((user_id, unread_only, limit))
        return [{"id": 1, "user_id": user_id, "read_at": None}]

    monkeypatch.setattr(alert_store, "list_notifications", fake_list)

    header = login(id=42, **ALERT_READ)
    resp = await client.get(
        "/api/alerts/notifications?unread_only=true&limit=5", headers=header
    )

    assert resp.status_code == 200
    assert seen == [(42, True, 5)]
    assert all(item["user_id"] == 42 for item in resp.json())


async def test_mark_notification_read(client, login, monkeypatch):
    _patch_pg(monkeypatch)
    monkeypatch.setattr(alert_store, "is_available", lambda: True)
    seen: list[tuple] = []
    monkeypatch.setattr(
        alert_store, "mark_read", lambda notif_id, user_id: seen.append((notif_id, user_id)) or True
    )

    header = login(id=42, **ALERT_READ)
    resp = await client.post("/api/alerts/notifications/3/read", headers=header)

    assert resp.status_code == 200
    assert resp.json() == {"success": True}
    assert seen == [(3, 42)]


async def test_mark_notification_read_without_pg_returns_503(client, login, monkeypatch):
    monkeypatch.setattr(alerts_router, "PG_DSN", "")
    header = login(id=42, **ALERT_READ)

    resp = await client.post("/api/alerts/notifications/3/read", headers=header)

    assert resp.status_code == 503
    assert resp.json()["detail"] == "数据库未配置"


async def test_mark_notification_read_unreachable_pg_returns_503(
    client, login, monkeypatch
):
    _patch_pg(monkeypatch)
    monkeypatch.setattr(alert_store, "_get_pg_conn", lambda: None)
    called: list = []
    monkeypatch.setattr(
        alert_store, "mark_read", lambda *a, **kw: called.append(a) or True
    )
    header = login(id=42, **ALERT_READ)

    resp = await client.post("/api/alerts/notifications/3/read", headers=header)

    assert resp.status_code == 503
    assert resp.json()["detail"] == "数据库未配置"
    assert called == []


async def test_mark_all_notifications_read(client, login, monkeypatch):
    _patch_pg(monkeypatch)
    monkeypatch.setattr(alert_store, "is_available", lambda: True)
    monkeypatch.setattr(alert_store, "mark_all_read", lambda user_id: 4)

    header = login(id=42, **ALERT_READ)
    resp = await client.post("/api/alerts/notifications/read-all", headers=header)

    assert resp.status_code == 200
    assert resp.json() == {"success": True, "updated": 4}


async def test_mark_all_notifications_read_unreachable_pg_returns_503(
    client, login, monkeypatch
):
    _patch_pg(monkeypatch)
    monkeypatch.setattr(alert_store, "_get_pg_conn", lambda: None)
    called: list = []
    monkeypatch.setattr(
        alert_store, "mark_all_read", lambda user_id: called.append(user_id) or 0
    )
    header = login(id=42, **ALERT_READ)

    resp = await client.post("/api/alerts/notifications/read-all", headers=header)

    assert resp.status_code == 503
    assert resp.json()["detail"] == "数据库未配置"
    assert called == []
