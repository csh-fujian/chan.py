"""alert_rule / alert_trigger / notification 的 PG 持久化契约（schema 隔离由 conftest 负责）。"""

from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone

import pytest

from tests.conftest import use_pg
from WebAPI.alerts import alert_store

TEST_PG_DSN = os.environ.get("TEST_PG_DSN")

pytestmark = pytest.mark.skipif(not TEST_PG_DSN, reason="需要 TEST_PG_DSN")


def _rule_data(**over) -> dict:
    data = {
        "name": "测试规则",
        "owner_user_id": 1,
        "market": "cn",
        "code": "sz.000001",
        "codes": [],
        "kl_type": "K_DAY",
        "rule_type": "price_above",
        "params": {"threshold": 12.5},
        "enabled": True,
        "cooldown_minutes": 240,
        "max_triggers_per_day": 3,
    }
    data.update(over)
    return data


RULE_KEYS = {
    "id",
    "name",
    "owner_user_id",
    "market",
    "code",
    "codes",
    "stock_name",
    "kl_type",
    "rule_type",
    "params",
    "condition",
    "enabled",
    "cooldown_minutes",
    "max_triggers_per_day",
    "trigger_count",
    "last_triggered_at",
    "created_at",
}


def test_rule_state_observation_baseline_then_crossing(pg_conn, monkeypatch):
    use_pg(monkeypatch, alert_store, pg_conn)
    alert_store.ensure_tables()
    alert_store.ensure_tables()  # 幂等

    first = alert_store.record_rule_observation(
        99, "sz.399006", 2263.74, "above"
    )
    assert first == {"baseline": True, "prev_side": None, "prev_price": None}
    state = alert_store.get_rule_state(99, "sz.399006")
    assert state["last_side"] == "above"
    assert state["last_price"] == 2263.74
    assert isinstance(state["observed_at"], int)

    second = alert_store.record_rule_observation(
        99, "sz.399006", 2259.80, "below"
    )
    assert second == {
        "baseline": False,
        "prev_side": "above",
        "prev_price": 2263.74,
    }
    state = alert_store.get_rule_state(99, "sz.399006")
    assert state["last_side"] == "below"
    assert state["last_price"] == 2259.80

    # 规则删除后状态一并清理
    rule = alert_store.create_rule(
        _rule_data(rule_type="price_cross_below", params={"threshold": 2260})
    )
    alert_store.record_rule_observation(rule["id"], "sz.399006", 2259.0, "below")
    assert alert_store.delete_rule(rule["id"]) is True
    assert alert_store.get_rule_state(rule["id"], "sz.399006") is None


def test_rule_state_degrades_without_pg(monkeypatch):
    monkeypatch.setattr(alert_store, "_get_pg_conn", lambda: None)
    assert alert_store.record_rule_observation(1, "sz.000001", 10.0, "above") is None
    assert alert_store.get_rule_state(1, "sz.000001") is None


def test_build_condition_cross_texts():
    assert (
        alert_store.build_condition("price_cross_below", {"threshold": 2260})
        == "价格下破 2260.00"
    )
    assert (
        alert_store.build_condition("price_cross_above", {"threshold": 12.5})
        == "价格上破 12.50"
    )


def test_create_rule_generates_condition_and_codes_fallback(pg_conn, monkeypatch):
    use_pg(monkeypatch, alert_store, pg_conn)

    rule = alert_store.create_rule(_rule_data())

    assert rule["id"] > 0
    assert rule["condition"] == "价格上穿 12.50"
    assert rule["codes"] == ["sz.000001"]
    assert rule["stock_name"] == "sz.000001"
    assert rule["trigger_count"] == 0
    assert rule["last_triggered_at"] is None
    assert rule["enabled"] is True


def test_create_rule_multiple_codes_condition_ma_cross(pg_conn, monkeypatch):
    use_pg(monkeypatch, alert_store, pg_conn)

    rule = alert_store.create_rule(
        _rule_data(
            rule_type="ma_cross",
            params={"fast": 5, "slow": 20},
            codes=["sz.000001", "sh.600000"],
        )
    )

    assert rule["condition"] == "MA(5) 上穿 MA(20)"
    assert rule["codes"] == ["sz.000001", "sh.600000"]


def test_rule_dict_key_contract_and_epoch_ms(pg_conn, monkeypatch):
    use_pg(monkeypatch, alert_store, pg_conn)

    rule = alert_store.create_rule(_rule_data())

    assert set(rule) == RULE_KEYS
    assert "notify_level" not in rule
    assert isinstance(rule["created_at"], int)
    assert rule["last_triggered_at"] is None

    listed = alert_store.list_rules(owner_user_id=1)
    assert len(listed) == 1
    assert set(listed[0]) == RULE_KEYS

    trigger = alert_store.record_trigger(
        rule, "sz.000001", {"price": 12.6}, "价格突破", "dedup-ms"
    )
    assert isinstance(trigger["triggered_at"], int)
    assert isinstance(alert_store.get_rule(rule["id"])["last_triggered_at"], int)

    notification = alert_store.create_notification(
        5, "标题", "正文", "alert", "1"
    )
    assert isinstance(notification["created_at"], int)
    assert notification["read_at"] is None
    alert_store.mark_read(notification["id"], 5)
    refreshed = alert_store.list_notifications(5)[0]
    assert isinstance(refreshed["read_at"], int)


def test_create_rule_dedupes_codes_preserving_order(pg_conn, monkeypatch):
    use_pg(monkeypatch, alert_store, pg_conn)

    rule = alert_store.create_rule(
        _rule_data(codes=["sz.000001", "sh.600000", "sz.000001"])
    )

    assert rule["codes"] == ["sz.000001", "sh.600000"]


def test_zero_cooldown_and_daily_cap_are_honored(pg_conn, monkeypatch):
    use_pg(monkeypatch, alert_store, pg_conn)

    created = alert_store.create_rule(
        _rule_data(cooldown_minutes=0, max_triggers_per_day=0)
    )
    assert created["cooldown_minutes"] == 0
    assert created["max_triggers_per_day"] == 0

    rule = alert_store.create_rule(_rule_data())
    assert rule["cooldown_minutes"] == 240
    updated = alert_store.update_rule(
        rule["id"], {"cooldown_minutes": 0, "max_triggers_per_day": 0}
    )
    assert updated["cooldown_minutes"] == 0
    assert updated["max_triggers_per_day"] == 0


def test_update_rule_recomputes_condition_and_delete(pg_conn, monkeypatch):
    use_pg(monkeypatch, alert_store, pg_conn)
    rule = alert_store.create_rule(_rule_data())

    updated = alert_store.update_rule(
        rule["id"],
        {"rule_type": "rsi_threshold", "params": {"period": 14, "threshold": 70,
                                                   "above": True}},
    )

    assert updated["rule_type"] == "rsi_threshold"
    assert updated["condition"] == "RSI(14) 高于 70"
    assert alert_store.update_rule(99999, {"name": "x"}) is None

    assert alert_store.delete_rule(rule["id"]) is True
    assert alert_store.get_rule(rule["id"]) is None
    assert alert_store.delete_rule(rule["id"]) is False


def test_record_trigger_dedups_and_counts(pg_conn, monkeypatch):
    use_pg(monkeypatch, alert_store, pg_conn)
    rule = alert_store.create_rule(_rule_data())

    first = alert_store.record_trigger(
        rule, "sz.000001", {"price": 12.6}, "价格突破", "dedup-1"
    )

    assert first is not None
    assert first["code"] == "sz.000001"
    assert first["snapshot"] == {"price": 12.6}

    second = alert_store.record_trigger(
        rule, "sz.000001", {"price": 12.7}, "价格突破", "dedup-1"
    )

    assert second is None
    refreshed = alert_store.get_rule(rule["id"])
    assert refreshed["trigger_count"] == 1
    assert refreshed["last_triggered_at"] is not None
    assert len(alert_store.list_triggers(rule["id"])) == 1

    alert_store.record_trigger(
        rule, "sz.000001", {"price": 12.8}, "价格突破", "dedup-2"
    )
    assert alert_store.count_triggers_since(
        rule["id"],
        datetime.now(timezone.utc) - timedelta(minutes=5),  # noqa: UP017
    ) == 2
    assert alert_store.count_triggers_since(
        rule["id"],
        datetime.now(timezone.utc) + timedelta(minutes=5),  # noqa: UP017
    ) == 0
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)  # noqa: UP017
    assert alert_store.count_triggers_since(rule["id"], now_ms - 300_000) == 2
    assert alert_store.count_triggers_since(rule["id"], now_ms + 300_000) == 0


def test_list_rules_owner_scope_and_admin(pg_conn, monkeypatch):
    use_pg(monkeypatch, alert_store, pg_conn)
    alert_store.create_rule(_rule_data(owner_user_id=1, code="sz.000001"))
    alert_store.create_rule(_rule_data(owner_user_id=2, code="sh.600000"))
    alert_store.create_rule(_rule_data(owner_user_id=2, code="sh.600001"))

    own = alert_store.list_rules(owner_user_id=2)
    assert len(own) == 2
    assert {r["owner_user_id"] for r in own} == {2}

    everything = alert_store.list_rules(owner_user_id=2, is_admin=True)
    assert len(everything) == 3
    assert {r["owner_user_id"] for r in everything} == {1, 2}

    assert alert_store.list_rules(owner_user_id=None) == []


def test_list_enabled_rules_filters_type(pg_conn, monkeypatch):
    use_pg(monkeypatch, alert_store, pg_conn)
    alert_store.create_rule(_rule_data(rule_type="price_above"))
    alert_store.create_rule(_rule_data(rule_type="volume_ratio",
                                       params={"threshold": 2}))
    alert_store.create_rule(_rule_data(rule_type="price_below",
                                       params={"threshold": 9}, enabled=False))

    rules = alert_store.list_enabled_rules(("price_above", "price_below"))

    assert [r["rule_type"] for r in rules] == ["price_above"]
    assert alert_store.list_enabled_rules(()) == []


def test_notifications_pagination_and_mark_read(pg_conn, monkeypatch):
    use_pg(monkeypatch, alert_store, pg_conn)

    first = alert_store.create_notification(
        5, "标题一", "正文一", "alert", "1"
    )
    alert_store.create_notification(5, "标题二", "正文二", "alert", "2")
    alert_store.create_notification(6, "别人的", "正文", None, None)

    assert first["ref_id"] == "1"
    assert first["read_at"] is None
    assert len(alert_store.list_notifications(5)) == 2
    assert len(alert_store.list_notifications(5, unread_only=True)) == 2
    assert alert_store.mark_read(first["id"], 6) is False
    assert alert_store.mark_read(first["id"], 5) is True
    assert len(alert_store.list_notifications(5, unread_only=True)) == 1
    assert alert_store.mark_all_read(5) == 1
    assert alert_store.mark_all_read(5) == 0
    assert alert_store.list_notifications(5, unread_only=True) == []


def test_store_degrades_without_pg(monkeypatch):
    monkeypatch.setattr(alert_store, "_get_pg_conn", lambda: None)

    assert alert_store.create_rule(_rule_data()) == {}
    assert alert_store.get_rule(1) is None
    assert alert_store.list_rules(owner_user_id=1) == []
    assert alert_store.list_enabled_rules(("price_above",)) == []
    assert alert_store.update_rule(1, {"name": "x"}) is None
    assert alert_store.delete_rule(1) is False
    assert alert_store.count_triggers_since(
        1, datetime.now(timezone.utc)  # noqa: UP017
    ) == 0
    assert alert_store.record_trigger(
        {"id": 1}, "sz.000001", {}, "m", "k"
    ) is None
    assert alert_store.list_triggers(1) == []
    assert alert_store.list_notifications(1) == []
    assert alert_store.mark_read(1, 1) is False
    assert alert_store.mark_all_read(1) == 0
    with pytest.raises(RuntimeError):
        alert_store.create_notification(1, "t", "b", None, None)
