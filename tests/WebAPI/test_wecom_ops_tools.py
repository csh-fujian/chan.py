"""企微操作工具串联：买点查询、自选、监测、价格提醒与权限拒绝。"""

from __future__ import annotations

import json

from WebAPI.agents import runner
from WebAPI.agents.registry import AGENTS
from WebAPI.agents.tools import alert_tools, market_scan
from WebAPI.chan_watch import service as watch_service

SPEC = AGENTS["ops"]


def _call(name, args, *, role="viewer", user_id=42, **kwargs):
    return runner._call_tool(
        SPEC,
        name,
        json.dumps(args),
        role,
        user_id=user_id,
        enable_skills=True,
        channel="wecom",
        wecom_userid="csh",
        session_id=11,
        is_super_admin=False,
        **kwargs,
    )


def test_query_recent_bsp_tool_returns_signal_list(monkeypatch):
    monkeypatch.setattr(
        market_scan.bsp_store,
        "query_bsp",
        lambda **kwargs: {
            "items": [
                {
                    "code": "sz.000001",
                    "name": "平安银行",
                    "bsp_date": "2026-12-23",
                    "time_key": "2026-12-23 10:30:00",
                    "kl_type": "30m",
                    "bsp_type": "2B",
                    "is_buy": True,
                    "is_sure": True,
                    "grade_score": 82,
                }
            ],
            "total": 1,
        },
    )

    text, ok, _ = _call("query_recent_bsp", {"days": 1, "period": "30m"})

    assert ok is True
    assert "sz.000001" in text
    assert "2B" in text


def test_add_watchlist_viewer_denied_and_trader_allowed(monkeypatch):
    added: list = []
    monkeypatch.setattr(
        "WebAPI.agents.tools.monitor.watchlist_store.list_folders",
        lambda: [{"id": 1, "name": "默认自选"}],
    )
    monkeypatch.setattr(
        "WebAPI.agents.tools.monitor.watchlist_store.add_stock",
        lambda folder_id, code: added.append((folder_id, code)) or True,
    )

    denied, ok, _ = _call("add_watchlist", {"code": "sz.000001"}, role="viewer")
    assert ok is False
    assert "交易员权限" in denied
    assert added == []

    allowed, _, _ = _call("add_watchlist", {"code": "sz.000001"}, role="trader")
    assert "已加入自选" in allowed
    assert added == [(1, "sz.000001")]


def test_bind_chan_monitor_uses_injected_user_id(monkeypatch):
    captured: dict = {}

    def _bind(uid, target, periods=None):
        captured.update({"uid": uid, "target": target, "periods": periods})
        return {"ok": True, "subscription": {"code": "sz.399006", "name": "创业板指"}}

    monkeypatch.setattr(watch_service, "bind_target", _bind)

    text, ok, _ = _call("bind_chan_monitor", {"target": "创业板指"})

    assert ok is True
    assert captured["uid"] == 42
    assert captured["target"] == "创业板指"
    assert "sz.399006" in text


def test_create_price_alert_via_tool_forces_owner(monkeypatch):
    captured: dict = {}
    monkeypatch.setattr(
        alert_tools.watch_service,
        "resolve_target_strict",
        lambda q: {
            "ok": True,
            "target": {"code": "sz.399006", "name": "创业板指", "target_type": "index"},
        },
    )
    monkeypatch.setattr(
        alert_tools.alert_store,
        "create_rule",
        lambda data: captured.update(data) or {
            "id": 33,
            "owner_user_id": data["owner_user_id"],
            "code": "sz.399006",
            "condition": "价格下破 2260.00",
        },
    )
    monkeypatch.setattr(
        alert_tools,
        "fetch_quotes",
        lambda codes: {"sz.399006": {"code": "sz.399006", "price": 2263.74}},
    )

    text, ok, _ = _call(
        "create_price_alert",
        {"code": "创业板指", "direction": "below", "threshold": 2260},
    )

    assert ok is True
    assert captured["owner_user_id"] == 42
    assert "#33" in text
    assert "不会自动下单" in text


def test_ambiguous_target_does_not_create_alert(monkeypatch):
    monkeypatch.setattr(
        alert_tools.watch_service,
        "resolve_target_strict",
        lambda q: {
            "ok": False,
            "error": "匹配到多个标的",
            "candidates": [
                {"code": "sz.000001", "name": "同名"},
                {"code": "sh.600000", "name": "同名"},
            ],
        },
    )
    monkeypatch.setattr(
        alert_tools.alert_store,
        "create_rule",
        lambda data: (_ for _ in ()).throw(AssertionError("不应创建")),
    )

    text, _, _ = _call(
        "create_price_alert",
        {"code": "同名", "direction": "below", "threshold": 10},
    )

    assert "多个标的" in text
    assert "#" not in text
