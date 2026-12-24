"""价格预警对话工具：所有者注入、校验、失败不谎报。"""

from __future__ import annotations

from WebAPI.agents.tools import alert_tools


def _rule(**over):
    rule = {
        "id": 12,
        "owner_user_id": 42,
        "code": "sz.399006",
        "stock_name": "创业板指",
        "rule_type": "price_cross_below",
        "params": {"threshold": 2260},
        "condition": "价格下破 2260.00",
        "enabled": True,
    }
    rule.update(over)
    return rule


def test_create_price_alert_forces_owner_and_defaults(monkeypatch):
    captured: dict = {}
    monkeypatch.setattr(
        alert_tools.watch_service,
        "resolve_target_strict",
        lambda q: {"ok": True, "target": {"code": "sz.399006", "name": "创业板指", "target_type": "index"}},
    )

    def _create(data):
        captured.update(data)
        return _rule(owner_user_id=data["owner_user_id"])

    monkeypatch.setattr(alert_tools.alert_store, "create_rule", _create)
    monkeypatch.setattr(
        alert_tools,
        "fetch_quotes",
        lambda codes: {"sz.399006": {"code": "sz.399006", "price": 2263.74}},
    )

    text = alert_tools.create_price_alert("创业板指", "below", 2260, user_id=42)

    assert captured["owner_user_id"] == 42
    assert captured["rule_type"] == "price_cross_below"
    assert captured["params"] == {"threshold": 2260.0}
    assert captured["cooldown_minutes"] == 0
    assert captured["max_triggers_per_day"] == 0
    assert "#12" in text
    assert "价格下破 2260.00" in text
    assert "2263.74" in text
    assert "不会自动下单" in text


def test_create_price_alert_already_below_explains_baseline(monkeypatch):
    monkeypatch.setattr(
        alert_tools.watch_service,
        "resolve_target_strict",
        lambda q: {"ok": True, "target": {"code": "sz.399006", "name": "创业板指", "target_type": "index"}},
    )
    monkeypatch.setattr(
        alert_tools.alert_store, "create_rule", lambda data: _rule()
    )
    monkeypatch.setattr(
        alert_tools,
        "fetch_quotes",
        lambda codes: {"sz.399006": {"code": "sz.399006", "price": 2250.0}},
    )

    text = alert_tools.create_price_alert("创业板指", "below", 2260, user_id=42)

    assert "首次只建立基线" in text
    assert "已创建价格提醒" in text


def test_create_price_alert_rejects_invalid_threshold(monkeypatch):
    monkeypatch.setattr(
        alert_tools.alert_store,
        "create_rule",
        lambda data: (_ for _ in ()).throw(AssertionError("不应创建")),
    )

    assert "必须为正数" in alert_tools.create_price_alert(
        "创业板指", "below", 0, user_id=42
    )
    assert "必须为正数" in alert_tools.create_price_alert(
        "创业板指", "below", -1, user_id=42
    )


def test_create_price_alert_ambiguous_target_does_not_create(monkeypatch):
    monkeypatch.setattr(
        alert_tools.watch_service,
        "resolve_target_strict",
        lambda q: {
            "ok": False,
            "error": "匹配到多个标的，请提供完整名称或代码。",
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

    text = alert_tools.create_price_alert("同名", "below", 10, user_id=42)

    assert "多个标的" in text
    assert "sz.000001" in text and "sh.600000" in text


def test_create_price_alert_store_failure_does_not_invent_id(monkeypatch):
    monkeypatch.setattr(
        alert_tools.watch_service,
        "resolve_target_strict",
        lambda q: {"ok": True, "target": {"code": "sz.399006", "name": "创业板指", "target_type": "index"}},
    )
    monkeypatch.setattr(alert_tools.alert_store, "create_rule", lambda data: {})
    monkeypatch.setattr(alert_tools, "fetch_quotes", lambda codes: {})

    text = alert_tools.create_price_alert("创业板指", "below", 2260, user_id=42)

    assert "失败" in text
    assert "#" not in text


def test_list_my_alerts_uses_current_owner_only(monkeypatch):
    seen: list[dict] = []

    def _list(owner_user_id=None, is_admin=False):
        seen.append({"owner_user_id": owner_user_id, "is_admin": is_admin})
        return [_rule(owner_user_id=owner_user_id)]

    monkeypatch.setattr(alert_tools.alert_store, "list_rules", _list)

    text = alert_tools.list_my_alerts(user_id=42)

    assert seen == [{"owner_user_id": 42, "is_admin": False}]
    assert "#12" in text and "价格下破 2260.00" in text


def test_list_my_alerts_storage_unavailable_is_honest(monkeypatch):
    monkeypatch.setattr(alert_tools.alert_store, "list_rules", lambda **k: [])
    monkeypatch.setattr(alert_tools.alert_store, "is_available", lambda: False)

    text = alert_tools.list_my_alerts(user_id=42)

    assert "暂不可用" in text
    assert "还没有设置" not in text


def test_delete_or_disable_other_users_rule_is_not_found(monkeypatch):
    monkeypatch.setattr(
        alert_tools.alert_store,
        "get_rule",
        lambda rule_id: _rule(owner_user_id=99),
    )
    monkeypatch.setattr(
        alert_tools.alert_store,
        "delete_rule",
        lambda rule_id: (_ for _ in ()).throw(AssertionError("不应删除")),
    )
    monkeypatch.setattr(
        alert_tools.alert_store,
        "update_rule",
        lambda rule_id, patch: (_ for _ in ()).throw(AssertionError("不应更新")),
    )

    assert "未找到" in alert_tools.delete_alert(12, user_id=42)
    assert "未找到" in alert_tools.set_alert_enabled(12, False, user_id=42)


def test_disable_own_rule_updates_enabled(monkeypatch):
    monkeypatch.setattr(alert_tools.alert_store, "get_rule", lambda rule_id: _rule())
    captured: dict = {}

    def _update(rule_id, patch):
        captured.update({"rule_id": rule_id, "patch": patch})
        return _rule(enabled=patch["enabled"])

    monkeypatch.setattr(alert_tools.alert_store, "update_rule", _update)

    text = alert_tools.set_alert_enabled(12, False, user_id=42)

    assert captured == {"rule_id": 12, "patch": {"enabled": False}}
    assert "停用" in text


def test_delete_own_rule(monkeypatch):
    monkeypatch.setattr(alert_tools.alert_store, "get_rule", lambda rule_id: _rule())
    monkeypatch.setattr(alert_tools.alert_store, "delete_rule", lambda rule_id: True)

    assert "已删除" in alert_tools.delete_alert(12, user_id=42)


def test_missing_user_id_is_rejected(monkeypatch):
    monkeypatch.setattr(
        alert_tools.alert_store,
        "create_rule",
        lambda data: (_ for _ in ()).throw(AssertionError("不应创建")),
    )

    assert "无法识别当前用户" in alert_tools.create_price_alert(
        "创业板指", "below", 2260
    )
    assert "无法识别当前用户" in alert_tools.list_my_alerts()
