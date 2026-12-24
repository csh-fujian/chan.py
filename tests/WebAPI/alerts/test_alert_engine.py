"""预警引擎契约：抑制、事件匹配、行情轮询、去重、日终监控与试算。

全部 IO（行情/日线/存储/通知）均以 monkeypatch 隔离，测试不触网、不连库。
"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from WebAPI.alerts import alert_engine


def _minutes_ago(minutes: int) -> int:
    return int((datetime.now() - timedelta(minutes=minutes)).timestamp() * 1000)


def _rule(**over) -> dict:
    rule = {
        "id": 1,
        "name": "测试规则",
        "owner_user_id": 5,
        "code": "sz.000001",
        "codes": [],
        "rule_type": "price_above",
        "params": {"threshold": 10},
        "condition": "价格上穿 10.00",
        "enabled": True,
        "cooldown_minutes": 0,
        "max_triggers_per_day": 0,
        "last_triggered_at": None,
        "trigger_count": 0,
    }
    rule.update(over)
    return rule


def _event(**over) -> dict:
    event = {
        "id": 101,
        "kind": "bsp",
        "code": "sz.000001",
        "type": "1",
        "direction": "buy",
        "time_key": "2026-12-01 15:00",
        "grade_score": 80.0,
        "dedup_key": "bsp:sz.000001:K_DAY:1:2026-12-01 15:00",
        "payload": {"price": 12.5, "stop": 11.0, "target": 14.0},
    }
    event.update(over)
    return event


def _trigger_row(rule_id: int, code: str, dedup_key: str) -> dict:
    return {
        "id": 1,
        "rule_id": rule_id,
        "code": code,
        "triggered_at": _minutes_ago(0),
        "snapshot": {},
        "message": "",
        "dedup_key": dedup_key,
    }


# ---------------------------------------------------------------- 抑制


def test_cooldown_and_daily_cap_suppress_repeats(monkeypatch):
    rule = _rule(
        cooldown_minutes=240,
        max_triggers_per_day=3,
        last_triggered_at=_minutes_ago(10),
    )
    monkeypatch.setattr(
        alert_engine.alert_store, "count_triggers_since", lambda rid, since: 0
    )

    assert alert_engine._should_fire(rule, "sz.000001", datetime.now()) is False

    rule["last_triggered_at"] = None
    monkeypatch.setattr(
        alert_engine.alert_store, "count_triggers_since", lambda rid, since: 3
    )

    assert alert_engine._should_fire(rule, "sz.000001", datetime.now()) is False


def test_cooldown_expired_and_daily_cap_unreached_fire(monkeypatch):
    rule = _rule(
        cooldown_minutes=60,
        max_triggers_per_day=3,
        last_triggered_at=_minutes_ago(90),
    )
    monkeypatch.setattr(
        alert_engine.alert_store, "count_triggers_since", lambda rid, since: 2
    )

    assert alert_engine._should_fire(rule, "sz.000001", datetime.now()) is True


def test_zero_cooldown_and_daily_cap_bypass_counts(monkeypatch):
    called = []

    def _count(rid, since):
        called.append((rid, since))
        return 999

    monkeypatch.setattr(alert_engine.alert_store, "count_triggers_since", _count)
    rule = _rule(
        cooldown_minutes=0,
        max_triggers_per_day=0,
        last_triggered_at=_minutes_ago(1),
    )

    assert alert_engine._should_fire(rule, "sz.000001", datetime.now()) is True
    assert called == []


# ---------------------------------------------------------------- 事件驱动


def test_on_new_events_matches_type_score_and_codes(monkeypatch):
    typed = _rule(
        id=1,
        rule_type="bsp_new",
        params={"types": ["1"], "min_score": 60},
        codes=["sz.000001"],
    )
    broad = _rule(id=2, rule_type="bsp_new", params={}, codes=[])
    pattern = _rule(id=3, rule_type="pattern_new", params={"types": None},
                    codes=[])

    monkeypatch.setattr(
        alert_engine.alert_store,
        "list_enabled_rules",
        lambda types: [typed, broad, pattern],
    )
    monkeypatch.setattr(
        alert_engine.alert_store,
        "count_triggers_since",
        lambda rid, since: 0,
    )
    recorded = []

    def _record(rule, code, snapshot, message, dedup_key):
        recorded.append((rule["id"], code, dedup_key))
        return _trigger_row(rule["id"], code, dedup_key)

    monkeypatch.setattr(alert_engine.alert_store, "record_trigger", _record)
    sent = []
    monkeypatch.setattr(alert_engine, "notify", lambda msg: sent.append(msg))

    events = [
        _event(id=101, type="1", grade_score=80.0),
        _event(id=102, type="2", grade_score=80.0),      # 类型不匹配
        _event(id=103, type="1", grade_score=50.0),      # 评分不足
        _event(id=104, code="sh.600000"),                # 代码不匹配
        _event(id=105, kind="pattern", type="w_bottom"),  # 类别不匹配
    ]

    triggers = alert_engine.on_new_events(events)

    # 101 命中 typed + broad；102/103/104 仅 broad（broad 不限代码/评分，
    # 103 的评分不足只挡住 typed）；105 是形态事件，只命中 pattern 规则。
    assert (1, "sz.000001", "1:101") in recorded
    assert (2, "sz.000001", "2:101") in recorded
    assert (2, "sz.000001", "2:102") in recorded
    assert (1, "sz.000001", "1:103") not in recorded
    assert (2, "sz.000001", "2:103") in recorded
    assert (2, "sh.600000", "2:104") in recorded
    assert (3, "sz.000001", "3:105") in recorded
    assert len(triggers) == len(recorded) == 6
    assert len(sent) == 6
    assert all(msg.event_type == "alert.triggered" for msg in sent)
    assert "sz.000001" in sent[0].title
    assert "测试规则" in sent[0].body
    assert "12.50" in sent[0].body


def test_on_new_events_skips_when_disabled_or_unmatched(monkeypatch):
    monkeypatch.setattr(
        alert_engine.alert_store, "list_enabled_rules", lambda types: []
    )
    monkeypatch.setattr(
        alert_engine.alert_store,
        "record_trigger",
        lambda *args: pytest.fail("不应写触发记录"),
    )

    assert alert_engine.on_new_events([_event()]) == []
    assert alert_engine.on_new_events([]) == []


# ---------------------------------------------------------------- 去重


def test_dedup_conflict_prevents_double_notify(monkeypatch):
    rule = _rule(id=7, rule_type="price_above", codes=["sz.000001"])
    monkeypatch.setattr(
        alert_engine.alert_store, "list_enabled_rules", lambda types: [rule]
    )
    monkeypatch.setattr(
        alert_engine.alert_store, "count_triggers_since", lambda rid, since: 0
    )
    monkeypatch.setattr(
        alert_engine, "fetch_quotes",
        lambda codes: {"sz.000001": {"code": "sz.000001", "price": 12.0}},
    )
    monkeypatch.setattr(
        alert_engine, "daily_bars",
        lambda code: [{"date": "2026-12-05", "close": 11.0, "volume": 1.0}],
    )
    rows = iter([_trigger_row(7, "sz.000001", "7:sz.000001:x"), None])

    monkeypatch.setattr(
        alert_engine.alert_store, "record_trigger",
        lambda *args: next(rows),
    )
    sent = []
    monkeypatch.setattr(alert_engine, "notify", lambda msg: sent.append(msg))

    now = datetime(2026, 12, 5, 10, 30)
    first = alert_engine.run_quote_rules(now)
    second = alert_engine.run_quote_rules(now)

    assert len(first["triggered"]) == 1
    assert second["triggered"] == []
    assert len(sent) == 1


# ---------------------------------------------------------------- 行情轮询


def test_run_quote_rules_handles_empty_quotes(monkeypatch):
    rule = _rule(rule_type="price_above", params={"threshold": 10})
    monkeypatch.setattr(
        alert_engine.alert_store, "list_enabled_rules", lambda types: [rule]
    )
    monkeypatch.setattr(alert_engine, "fetch_quotes", lambda codes: {})
    monkeypatch.setattr(
        alert_engine,
        "daily_bars",
        lambda code: pytest.fail("无行情时不应读取日线"),
    )

    result = alert_engine.run_quote_rules(datetime(2026, 12, 5, 10, 0))

    assert result["failed"] == 0
    assert result["triggered"] == []
    assert result["skipped"] == 1
    assert result["evaluated"] == 0


def test_run_quote_rules_drops_today_from_history(monkeypatch):
    rule = _rule(rule_type="ma_cross", params={"fast": 1, "slow": 2},
                 codes=["sz.000001"])
    monkeypatch.setattr(
        alert_engine.alert_store, "list_enabled_rules", lambda types: [rule]
    )
    monkeypatch.setattr(
        alert_engine, "fetch_quotes",
        lambda codes: {"sz.000001": {"code": "sz.000001", "price": 12.0}},
    )
    today = "2026-12-05"
    bars = [
        {"date": "2026-12-03", "close": 10.0, "volume": 1.0},
        {"date": "2026-12-04", "close": 11.0, "volume": 1.0},
        {"date": today, "close": 11.5, "volume": 1.0},
    ]
    monkeypatch.setattr(alert_engine, "daily_bars", lambda code: bars)
    seen = {}

    def _evaluate(rule_type, params, quote, history):
        seen["history"] = history
        return True, "命中"

    monkeypatch.setattr(alert_engine, "evaluate_quote_rule", _evaluate)
    monkeypatch.setattr(
        alert_engine.alert_store, "count_triggers_since", lambda rid, since: 0
    )
    monkeypatch.setattr(
        alert_engine.alert_store, "record_trigger",
        lambda rule, code, snapshot, message, dedup_key: _trigger_row(
            rule["id"], code, dedup_key
        ),
    )
    monkeypatch.setattr(alert_engine, "notify", lambda msg: [])

    result = alert_engine.run_quote_rules(datetime(2026, 12, 5, 10, 0))

    assert [bar["date"] for bar in seen["history"]] == [
        "2026-12-03",
        "2026-12-04",
    ]
    assert len(result["triggered"]) == 1


def test_run_quote_rules_isolates_rule_exceptions(monkeypatch):
    bad = _rule(id=1, rule_type="price_above", codes=["sz.000001"])
    good = _rule(id=2, rule_type="price_below", params={"threshold": 20},
                 codes=["sz.000001"])
    monkeypatch.setattr(
        alert_engine.alert_store, "list_enabled_rules", lambda types: [bad, good]
    )
    monkeypatch.setattr(
        alert_engine, "fetch_quotes",
        lambda codes: {"sz.000001": {"code": "sz.000001", "price": 12.0}},
    )
    monkeypatch.setattr(alert_engine, "daily_bars", lambda code: [])

    def _evaluate(rule_type, params, quote, history):
        if rule_type == "price_above":
            raise RuntimeError("指标炸了")
        return True, "命中"

    monkeypatch.setattr(alert_engine, "evaluate_quote_rule", _evaluate)
    monkeypatch.setattr(
        alert_engine.alert_store, "count_triggers_since", lambda rid, since: 0
    )
    monkeypatch.setattr(
        alert_engine.alert_store, "record_trigger",
        lambda rule, code, snapshot, message, dedup_key: _trigger_row(
            rule["id"], code, dedup_key
        ),
    )
    monkeypatch.setattr(alert_engine, "notify", lambda msg: [])

    result = alert_engine.run_quote_rules(datetime(2026, 12, 5, 10, 0))

    assert result["failed"] == 1
    assert len(result["triggered"]) == 1
    assert result["triggered"][0]["rule_id"] == 2


# ---------------------------------------------------------------- 日终


def test_run_eod_builds_quote_from_latest_daily_bar(monkeypatch):
    rule = _rule(id=1, rule_type="price_above", params={"threshold": 10.5})
    monkeypatch.setattr(
        alert_engine.alert_store,
        "list_enabled_rules",
        lambda types: [rule] if "price_above" in types else [],
    )
    monkeypatch.setattr(alert_engine, "_list_monitoring", list)
    monkeypatch.setattr(
        alert_engine, "fetch_quotes",
        lambda codes: pytest.fail("日终不应拉实时行情"),
    )
    monkeypatch.setattr(
        alert_engine, "daily_bars",
        lambda code: [
            {"date": "2026-12-04", "close": 10.0, "volume": 100.0},
            {"date": "2026-12-05", "close": 11.0, "volume": 120.0},
        ],
    )
    captured = {}

    def _record(rule, code, snapshot, message, dedup_key):
        captured.update(snapshot)
        return _trigger_row(rule["id"], code, dedup_key)

    monkeypatch.setattr(alert_engine.alert_store, "record_trigger", _record)
    monkeypatch.setattr(alert_engine, "notify", lambda msg: [])

    result = alert_engine.run_eod(datetime(2026, 12, 5, 15, 30))

    assert result["failed"] == 0
    assert len(result["triggered"]) == 1
    assert captured["price"] == 11.0
    assert captured["pre_close"] == 10.0
    assert captured["volume"] == 120.0


def test_run_eod_monitor_pnl_long_drawdown_triggers(monkeypatch):
    rule = _rule(
        id=9,
        name="浮亏预警",
        rule_type="monitor_pnl",
        params={"threshold": 5},
        codes=[],
    )
    monkeypatch.setattr(
        alert_engine.alert_store,
        "list_enabled_rules",
        lambda types: [rule] if tuple(types) == ("monitor_pnl",) else [],
    )
    monkeypatch.setattr(
        alert_engine,
        "_list_monitoring",
        lambda: [
            {"id": 3, "code": "sz.000001", "entry_price": 100.0},
            {"id": 4, "code": "sh.600000", "entry_price": 50.0},
        ],
    )
    bars = {
        "sz.000001": [{"date": "2026-12-05", "close": 90.0, "volume": 1.0}],
        "sh.600000": [{"date": "2026-12-05", "close": 51.0, "volume": 1.0}],
    }
    monkeypatch.setattr(
        alert_engine, "daily_bars", lambda code: bars.get(code, [])
    )
    monkeypatch.setattr(
        alert_engine.alert_store, "count_triggers_since", lambda rid, since: 0
    )
    recorded = []

    def _record(rule, code, snapshot, message, dedup_key):
        recorded.append((code, snapshot, dedup_key))
        return _trigger_row(rule["id"], code, dedup_key)

    monkeypatch.setattr(alert_engine.alert_store, "record_trigger", _record)
    monkeypatch.setattr(alert_engine, "notify", lambda msg: [])

    result = alert_engine.run_eod(datetime(2026, 12, 5, 15, 30))

    assert len(result["triggered"]) == 1
    code, snapshot, dedup_key = recorded[0]
    assert code == "sz.000001"
    assert snapshot["pnl_pct"] == -10.0
    assert snapshot["monitor_id"] == 3
    assert dedup_key == "9:monitor:3:2026-12-05"


def test_run_eod_skips_monitor_without_close(monkeypatch):
    rule = _rule(id=9, rule_type="monitor_pnl", params={"threshold": 5})
    monkeypatch.setattr(
        alert_engine.alert_store,
        "list_enabled_rules",
        lambda types: [rule] if tuple(types) == ("monitor_pnl",) else [],
    )
    monkeypatch.setattr(
        alert_engine,
        "_list_monitoring",
        lambda: [{"id": 5, "code": "sz.000002", "entry_price": 10.0}],
    )
    monkeypatch.setattr(alert_engine, "daily_bars", lambda code: [])
    monkeypatch.setattr(
        alert_engine.alert_store,
        "record_trigger",
        lambda *args: pytest.fail("无收盘价不应触发"),
    )

    result = alert_engine.run_eod(datetime(2026, 12, 5, 15, 30))

    assert result["skipped"] == 1
    assert result["triggered"] == []


# ---------------------------------------------------------------- 穿越规则


def test_crossing_rule_baseline_then_crossing_and_repeat(monkeypatch):
    rule = _rule(
        id=7,
        rule_type="price_cross_below",
        params={"threshold": 2260},
        code="sz.399006",
        codes=[],
        condition="价格下破 2260.00",
    )
    state: dict[tuple[int, str], tuple[float, str]] = {}

    def _observe(rule_id, code, price, side):
        key = (rule_id, code)
        if key not in state:
            state[key] = (price, side)
            return {"baseline": True, "prev_side": None, "prev_price": None}
        prev_price, prev_side = state[key]
        state[key] = (price, side)
        return {
            "baseline": False,
            "prev_side": prev_side,
            "prev_price": prev_price,
        }

    quotes = {"sz.399006": {"code": "sz.399006", "price": 2263.74}}
    monkeypatch.setattr(alert_engine.alert_store, "record_rule_observation", _observe)
    monkeypatch.setattr(
        alert_engine.alert_store,
        "list_enabled_rules",
        lambda types: [rule] if "price_cross_below" in types else [],
    )
    monkeypatch.setattr(alert_engine, "fetch_quotes", lambda codes: dict(quotes))
    monkeypatch.setattr(
        alert_engine,
        "daily_bars",
        lambda code: pytest.fail("穿越规则不应读取历史日线"),
    )
    recorded: list[tuple[str, dict]] = []
    monkeypatch.setattr(
        alert_engine.alert_store,
        "record_trigger",
        lambda r, code, snapshot, message, dedup_key: recorded.append(
            (code, snapshot)
        )
        or _trigger_row(r["id"], code, dedup_key),
    )
    monkeypatch.setattr(alert_engine, "notify", lambda msg: [])

    first = alert_engine.run_quote_rules(datetime(2026, 12, 5, 10, 0))
    assert first["triggered"] == []
    assert state[(7, "sz.399006")] == (2263.74, "above")

    quotes["sz.399006"]["price"] = 2259.8
    second = alert_engine.run_quote_rules(datetime(2026, 12, 5, 10, 1))
    assert len(second["triggered"]) == 1
    assert len(recorded) == 1
    assert recorded[0][0] == "sz.399006"
    assert "下破" in recorded[0][1]["reason"]
    assert recorded[0][1]["prev_price"] == 2263.74

    # 同侧继续下行不重复触发；回到上方再下破才再次触发。
    quotes["sz.399006"]["price"] = 2258.0
    third = alert_engine.run_quote_rules(datetime(2026, 12, 5, 10, 2))
    assert third["triggered"] == []

    quotes["sz.399006"]["price"] = 2261.0
    fourth = alert_engine.run_quote_rules(datetime(2026, 12, 5, 10, 3))
    assert fourth["triggered"] == []

    quotes["sz.399006"]["price"] = 2259.0
    fifth = alert_engine.run_quote_rules(datetime(2026, 12, 5, 10, 4))
    assert len(fifth["triggered"]) == 1
    assert len(recorded) == 2


def test_crossing_rule_missing_quote_leaves_state_untouched(monkeypatch):
    rule = _rule(
        id=8,
        rule_type="price_cross_above",
        params={"threshold": 10},
        code="sz.399006",
        codes=[],
    )
    called: list = []
    monkeypatch.setattr(
        alert_engine.alert_store,
        "record_rule_observation",
        lambda *args: called.append(args) or {"baseline": False},
    )
    monkeypatch.setattr(
        alert_engine.alert_store, "list_enabled_rules", lambda types: [rule]
    )
    monkeypatch.setattr(alert_engine, "fetch_quotes", lambda codes: {})

    result = alert_engine.run_quote_rules(datetime(2026, 12, 5, 10, 0))

    assert called == []
    assert result["triggered"] == []
    assert result["skipped"] == 1


def test_crossing_state_restart_resumes_from_persisted_side(monkeypatch):
    """新进程从 PG 读到的「上方」侧继续比较：首次行情在下方即按穿越触发。"""
    rule = _rule(
        id=9,
        rule_type="price_cross_below",
        params={"threshold": 2260},
        code="sz.399006",
        codes=[],
    )
    observed: list = []

    def _observe(rule_id, code, price, side):
        observed.append((price, side))
        return {"baseline": False, "prev_side": "above", "prev_price": 2264.0}

    monkeypatch.setattr(alert_engine.alert_store, "record_rule_observation", _observe)
    monkeypatch.setattr(
        alert_engine.alert_store, "list_enabled_rules", lambda types: [rule]
    )
    monkeypatch.setattr(
        alert_engine,
        "fetch_quotes",
        lambda codes: {"sz.399006": {"code": "sz.399006", "price": 2259.0}},
    )
    monkeypatch.setattr(alert_engine.alert_store, "record_trigger",
                        lambda r, code, snapshot, message, dedup_key: _trigger_row(
                            r["id"], code, dedup_key
                        ))
    monkeypatch.setattr(alert_engine, "notify", lambda msg: [])

    result = alert_engine.run_quote_rules(datetime(2026, 12, 5, 10, 0))

    assert observed == [(2259.0, "below")]
    assert len(result["triggered"]) == 1
    assert result["triggered"][0]["rule_id"] == 9


# ---------------------------------------------------------------- 试算


def test_test_rule_crossing_uses_state_without_writing(monkeypatch):
    rule = _rule(
        id=10,
        rule_type="price_cross_below",
        params={"threshold": 2260},
        code="sz.399006",
        codes=[],
    )
    monkeypatch.setattr(alert_engine.alert_store, "get_rule", lambda rule_id: rule)
    monkeypatch.setattr(
        alert_engine.alert_store,
        "get_rule_state",
        lambda rule_id, code: {"last_price": 2263.74, "last_side": "above"},
    )
    monkeypatch.setattr(
        alert_engine,
        "fetch_quotes",
        lambda codes: {"sz.399006": {"code": "sz.399006", "price": 2259.8}},
    )
    monkeypatch.setattr(
        alert_engine.alert_store,
        "record_rule_observation",
        lambda *args: pytest.fail("试算不应写状态"),
    )
    monkeypatch.setattr(
        alert_engine.alert_store,
        "record_trigger",
        lambda *args: pytest.fail("试算不应写触发记录"),
    )
    monkeypatch.setattr(
        alert_engine, "notify", lambda msg: pytest.fail("试算不应发通知")
    )

    result = alert_engine.test_rule(10, datetime(2026, 12, 5, 10, 0))

    assert result["triggered"] is True
    assert "下破" in result["reason"]


def test_test_rule_crossing_without_baseline_reports_it(monkeypatch):
    rule = _rule(
        id=11,
        rule_type="price_cross_below",
        params={"threshold": 2260},
        code="sz.399006",
        codes=[],
    )
    monkeypatch.setattr(alert_engine.alert_store, "get_rule", lambda rule_id: rule)
    monkeypatch.setattr(alert_engine.alert_store, "get_rule_state", lambda r, c: None)
    monkeypatch.setattr(
        alert_engine,
        "fetch_quotes",
        lambda codes: {"sz.399006": {"code": "sz.399006", "price": 2259.8}},
    )

    result = alert_engine.test_rule(11, datetime(2026, 12, 5, 10, 0))

    assert result["triggered"] is False
    assert "观察基线" in result["reason"]


def test_test_rule_writes_nothing_and_returns_quote(monkeypatch):
    rule = _rule(id=4, rule_type="price_above", params={"threshold": 10})
    monkeypatch.setattr(
        alert_engine.alert_store, "get_rule", lambda rule_id: rule
    )
    monkeypatch.setattr(
        alert_engine, "fetch_quotes",
        lambda codes: {"sz.000001": {"code": "sz.000001", "price": 12.0}},
    )
    monkeypatch.setattr(
        alert_engine, "daily_bars",
        lambda code: [{"date": "2026-12-04", "close": 11.0, "volume": 1.0}],
    )
    monkeypatch.setattr(
        alert_engine.alert_store,
        "record_trigger",
        lambda *args: pytest.fail("试算不应写触发记录"),
    )
    monkeypatch.setattr(
        alert_engine, "notify", lambda msg: pytest.fail("试算不应发通知")
    )

    result = alert_engine.test_rule(4, datetime(2026, 12, 5, 10, 0))

    assert result["triggered"] is True
    assert "高于阈值" in result["reason"]
    assert result["quote"]["price"] == 12.0


def test_test_rule_missing_rule_is_safe(monkeypatch):
    monkeypatch.setattr(
        alert_engine.alert_store, "get_rule", lambda rule_id: None
    )

    assert alert_engine.test_rule(404) == {
        "triggered": False,
        "reason": "规则不存在",
        "quote": None,
    }


def test_test_rule_signal_rule_is_not_evaluated(monkeypatch):
    rule = _rule(id=5, rule_type="bsp_new", params={})
    monkeypatch.setattr(
        alert_engine.alert_store, "get_rule", lambda rule_id: rule
    )

    result = alert_engine.test_rule(5)

    assert result["triggered"] is False
    assert result["quote"] is None
    assert "事件驱动" in result["reason"]


# ---------------------------------------------------------------- 盘中调度


def test_in_trading_hours_boundaries():
    assert alert_engine.in_trading_hours(datetime(2026, 12, 7, 9, 29)) is False
    assert alert_engine.in_trading_hours(datetime(2026, 12, 7, 9, 30)) is True
    assert alert_engine.in_trading_hours(datetime(2026, 12, 7, 11, 30)) is True
    assert alert_engine.in_trading_hours(datetime(2026, 12, 7, 11, 31)) is False
    assert alert_engine.in_trading_hours(datetime(2026, 12, 7, 12, 59)) is False
    assert alert_engine.in_trading_hours(datetime(2026, 12, 7, 13, 0)) is True
    assert alert_engine.in_trading_hours(datetime(2026, 12, 7, 15, 0)) is True
    assert alert_engine.in_trading_hours(datetime(2026, 12, 7, 15, 1)) is False
    # 闭区间按秒判断：收市边界 + 1ms 仍算交易时段
    assert alert_engine.in_trading_hours(
        datetime(2026, 12, 7, 11, 30, 0, 1)
    ) is True
    assert alert_engine.in_trading_hours(
        datetime(2026, 12, 7, 15, 0, 0, 1)
    ) is True
    # 周末不评估
    assert alert_engine.in_trading_hours(datetime(2026, 12, 5, 10, 0)) is False
    assert alert_engine.in_trading_hours(datetime(2026, 12, 6, 10, 0)) is False


def test_alert_quote_loop_ticks_and_survives_errors(monkeypatch):
    """每 tick 调一次引擎；单轮异常不退出循环，取消时自然结束。"""
    import asyncio

    from WebAPI import app as app_module

    sleeps: list[int] = []
    ticks: list[int] = []

    async def fake_sleep(seconds):
        sleeps.append(seconds)
        if len(sleeps) == 4:
            raise asyncio.CancelledError()

    def fake_run():
        ticks.append(len(ticks) + 1)
        if len(ticks) == 1:
            raise RuntimeError("行情源不可用")
        return {"evaluated": 1, "triggered": [], "skipped": 0, "failed": 0}

    monkeypatch.setattr(app_module.alert_engine, "ALERT_QUOTE_SECONDS", 5)
    monkeypatch.setattr(
        app_module.alert_engine, "in_trading_hours", lambda now=None: True
    )
    monkeypatch.setattr(app_module.alert_engine, "run_quote_rules", fake_run)
    monkeypatch.setattr(app_module.asyncio, "sleep", fake_sleep)

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(app_module._alert_quote_loop())

    assert sleeps == [5, 5, 5, 5]
    assert ticks == [1, 2, 3]


def test_alert_quote_loop_skips_outside_trading_hours(monkeypatch):
    import asyncio

    from WebAPI import app as app_module

    sleeps: list[int] = []
    ticks: list[int] = []

    async def fake_sleep(seconds):
        sleeps.append(seconds)
        if len(sleeps) == 2:
            raise asyncio.CancelledError()

    monkeypatch.setattr(app_module.alert_engine, "ALERT_QUOTE_SECONDS", 1)
    monkeypatch.setattr(
        app_module.alert_engine, "in_trading_hours", lambda now=None: False
    )
    monkeypatch.setattr(
        app_module.alert_engine,
        "run_quote_rules",
        lambda: ticks.append(1) or {"triggered": []},
    )
    monkeypatch.setattr(app_module.asyncio, "sleep", fake_sleep)

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(app_module._alert_quote_loop())

    assert ticks == []
