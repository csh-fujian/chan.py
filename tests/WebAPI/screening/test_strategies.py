"""策略纯函数契约：命中/未命中、评分公式、理由与默认参数。"""

from __future__ import annotations

import pytest

from WebAPI.screening import strategies


def _ctx(codes=None, bars=None, signals=None) -> strategies.StrategyContext:
    return strategies.StrategyContext(
        codes=list(codes or []),
        bars=dict(bars or {}),
        signals=dict(signals or {}),
    )


def _by_code(results: list[dict]) -> dict[str, dict]:
    return {r["code"]: r for r in results}


def _closes(start: float, step: float, count: int) -> list[float]:
    return [start + step * i for i in range(count)]


def _bars(closes, volumes=None, highs=None) -> list[dict]:
    out = []
    for i, close in enumerate(closes):
        out.append(
            {
                "date": f"2026-01-{i + 1:02d}"
                if i < 31
                else f"2026-02-{i - 30:02d}",
                "open": close,
                "high": highs[i] if highs is not None else close,
                "low": close,
                "close": close,
                "volume": volumes[i] if volumes is not None else 100.0,
                "turnover": 100_000_000.0,
            }
        )
    return out


# ---------------------------------------------------------------- 公共工具


def test_as_float_rejects_nan_and_inf():
    assert strategies._as_float(float("nan")) is None
    assert strategies._as_float(float("inf")) is None
    assert strategies._as_float(float("-inf"), 0.0) == 0.0
    assert strategies._as_float(12.5) == pytest.approx(12.5)


# ---------------------------------------------------------------- bsp_fresh


def _bsp(code, *, type_="2", grade=88.0, status="active", event_id=1):
    return {
        "id": event_id,
        "code": code,
        "type": type_,
        "direction": "buy",
        "grade_score": grade,
        "time_key": "2026-12-04 15:00",
        "status": status,
    }


def test_bsp_fresh_hit_score_and_reason():
    ctx = _ctx(signals={"bsp": [_bsp("sz.000001", type_="2", grade=88.0, event_id=11)]})

    results = strategies.STRATEGIES["bsp_fresh"].evaluate(ctx)

    assert len(results) == 1
    item = results[0]
    assert item["code"] == "sz.000001"
    assert item["score"] == pytest.approx(88.0)
    assert item["signal_event_id"] == 11
    reasons = " ".join(item["reasons"])
    assert "二买" in reasons
    assert "买入" in reasons
    assert "88" in reasons
    assert 1 <= len(item["reasons"]) <= 3


def test_bsp_fresh_sell_labels_are_direction_aware():
    events = [
        _bsp("sz.000001", type_="1", event_id=1),
        _bsp("sz.000002", type_="3b", event_id=2),
    ]
    for event in events:
        event["direction"] = "sell"

    items = _by_code(
        strategies.STRATEGIES["bsp_fresh"].evaluate(_ctx(signals={"bsp": events}))
    )

    first = " ".join(items["sz.000001"]["reasons"])
    second = " ".join(items["sz.000002"]["reasons"])
    assert "一卖" in first and "卖出" in first
    assert "三卖(内)" in second and "卖出" in second


def test_bsp_fresh_type_options_are_direction_neutral():
    schema = strategies.STRATEGIES["bsp_fresh"].params_schema
    types = next(item for item in schema if item["name"] == "types")

    for option in types["options"]:
        assert "买" not in option["label"]
        assert "卖" not in option["label"]


def test_bsp_fresh_filters_status_type_and_min_score():
    ctx = _ctx(
        signals={
            "bsp": [
                _bsp("sz.000001", type_="1", event_id=1),
                _bsp("sz.000002", type_="3a", event_id=2),
                _bsp("sz.000003", type_="2", status="invalidated", event_id=3),
                _bsp("sz.000004", type_="2", grade=40.0, event_id=4),
            ]
        }
    )

    results = strategies.STRATEGIES["bsp_fresh"].evaluate(
        ctx, {"types": ["2", "1"], "min_score": 60}
    )

    assert set(_by_code(results)) == {"sz.000001"}


def test_bsp_fresh_keeps_best_event_per_code_and_defaults_score():
    ctx = _ctx(
        signals={
            "bsp": [
                _bsp("sz.000001", grade=70.0, event_id=1),
                _bsp("sz.000001", grade=95.0, event_id=2),
                _bsp("sz.000002", grade=None, event_id=3),
            ]
        }
    )

    items = _by_code(strategies.STRATEGIES["bsp_fresh"].evaluate(ctx))

    assert items["sz.000001"]["score"] == pytest.approx(95.0)
    assert items["sz.000001"]["signal_event_id"] == 2
    assert items["sz.000002"]["score"] == pytest.approx(50.0)


# ---------------------------------------------------------------- pattern_pending


def _pattern(code, *, name="w_bottom", score=75.0, direction="buy", invalid=False):
    return {
        "code": code,
        "pattern_type": name,
        "score": score,
        "direction": direction,
        "invalid": invalid,
        "detail": {"predict": {"outcome": "pending"}},
    }


def test_pattern_pending_hit_score_and_reason():
    ctx = _ctx(signals={"pattern": [_pattern("sz.000001", score=75.0)]})

    results = strategies.STRATEGIES["pattern_pending"].evaluate(ctx)

    assert len(results) == 1
    assert results[0]["score"] == pytest.approx(75.0)
    reasons = " ".join(results[0]["reasons"])
    assert "W底" in reasons
    assert "待确认" in reasons
    assert results[0]["signal_event_id"] is None


def test_pattern_pending_filters_direction_score_and_invalid():
    ctx = _ctx(
        signals={
            "pattern": [
                _pattern("sz.000001", score=80.0),
                _pattern("sz.000002", score=80.0, direction="sell"),
                _pattern("sz.000003", score=40.0),
                _pattern("sz.000004", score=90.0, invalid=True),
            ]
        }
    )

    results = strategies.STRATEGIES["pattern_pending"].evaluate(
        ctx, {"min_score": 60, "direction": "buy"}
    )

    assert set(_by_code(results)) == {"sz.000001"}


def test_pattern_pending_requires_pending_outcome():
    """策略自身过滤 outcome：confirmed 与缺少 predict 的行都不算待确认。"""
    confirmed = _pattern("sz.000001", score=80.0)
    confirmed["detail"] = {"predict": {"outcome": "confirmed"}}
    missing = _pattern("sz.000002", score=80.0)
    missing["detail"] = {}
    non_dict = _pattern("sz.000003", score=80.0)
    non_dict["detail"] = None
    pending = _pattern("sz.000004", score=80.0)

    results = strategies.STRATEGIES["pattern_pending"].evaluate(
        _ctx(signals={"pattern": [confirmed, missing, non_dict, pending]})
    )

    assert set(_by_code(results)) == {"sz.000004"}


# ---------------------------------------------------------------- strategy_active


def _strategy(code, *, state="running", is_buy=True, payload=None):
    return {
        "code": code,
        "state": state,
        "is_buy": is_buy,
        "payload": payload or {},
        "signal_date": "2026-12-04",
    }


def test_strategy_active_default_score_and_state_reason():
    ctx = _ctx(signals={"strategy": [_strategy("sz.000001", state="triggered")]})

    results = strategies.STRATEGIES["strategy_active"].evaluate(ctx)

    assert len(results) == 1
    assert results[0]["score"] == pytest.approx(100.0)
    assert "已触发" in " ".join(results[0]["reasons"])


def test_strategy_active_filters_states_and_direction():
    ctx = _ctx(
        signals={
            "strategy": [
                _strategy("sz.000001", state="running"),
                _strategy("sz.000002", state="expired"),
                _strategy("sz.000003", state="running", is_buy=False),
            ]
        }
    )

    results = strategies.STRATEGIES["strategy_active"].evaluate(
        ctx, {"states": ["running"], "is_buy": True}
    )

    assert set(_by_code(results)) == {"sz.000001"}


def test_strategy_active_uses_payload_score_when_numeric():
    ctx = _ctx(
        signals={
            "strategy": [
                _strategy("sz.000001", payload={"score": 93.5}),
                _strategy("sz.000002", payload={"score": "bad"}),
            ]
        }
    )

    items = _by_code(strategies.STRATEGIES["strategy_active"].evaluate(ctx))

    assert items["sz.000001"]["score"] == pytest.approx(93.5)
    assert items["sz.000002"]["score"] == pytest.approx(100.0)


# ---------------------------------------------------------------- ma_trend


def test_ma_trend_hand_computed_score():
    # 线性上行：close[i] = 10 + 0.1*i, i=0..29
    closes = _closes(10.0, 0.1, 30)
    ctx = _ctx(codes=["sz.000001"], bars={"sz.000001": _bars(closes)})

    results = strategies.STRATEGIES["ma_trend"].evaluate(ctx)

    assert len(results) == 1
    # MA5=12.70, MA10=12.45, MA20=11.95, close=12.90
    # MA20 五根前 = mean(10.5..12.4) = 11.45
    # 斜率 = (11.95/11.45-1)*100 = 4.366812...%；score = 50 + 4.366812*5
    assert results[0]["score"] == pytest.approx(71.83, abs=0.01)
    reasons = " ".join(results[0]["reasons"])
    assert "MA" in reasons
    assert "多头" in reasons
    assert results[0]["signal_event_id"] is None


def test_ma_trend_misses_downtrend_short_bars_and_missing_code():
    down = _closes(20.0, -0.1, 30)
    ctx = _ctx(
        codes=["sz.000001", "sz.000002", "sz.000003"],
        bars={
            "sz.000001": _bars(down),
            "sz.000002": _bars(_closes(10.0, 0.1, 24)),  # 不足 slow+5=25
        },
    )

    assert strategies.STRATEGIES["ma_trend"].evaluate(ctx) == []


def test_ma_trend_needs_only_slow_plus_five_bars():
    # slow=20 时恰好 25 根即可（MA20 与 5 日前的 MA20 都要算得出）。
    ctx = _ctx(codes=["sz.000001"], bars={"sz.000001": _bars(_closes(10.0, 0.1, 25))})

    results = strategies.STRATEGIES["ma_trend"].evaluate(ctx)

    assert len(results) == 1
    assert "上行" in " ".join(results[0]["reasons"])


def test_ma_trend_custom_params():
    ctx = _ctx(codes=["sz.000001"], bars={"sz.000001": _bars(_closes(10.0, 0.1, 20))})

    results = strategies.STRATEGIES["ma_trend"].evaluate(
        ctx, {"fast": 3, "mid": 5, "slow": 10}
    )

    assert len(results) == 1
    assert 50.0 < results[0]["score"] <= 100.0


# ---------------------------------------------------------------- volume_breakout


def _volume_bars(today_close=10.5, today_volume=200.0, today_high=11.0):
    bars = _bars([9.5] * 20 + [9.5] * 5, volumes=[100.0] * 25,
                 highs=[10.0] * 25)
    bars.append(
        {
            "date": "2026-02-01",
            "open": 10.0,
            "high": today_high,
            "low": 9.9,
            "close": today_close,
            "volume": today_volume,
            "turnover": 100_000_000.0,
        }
    )
    return bars


def test_volume_breakout_hand_computed_score():
    ctx = _ctx(codes=["sz.000001"], bars={"sz.000001": _volume_bars()})

    results = strategies.STRATEGIES["volume_breakout"].evaluate(ctx)

    assert len(results) == 1
    # 量比 = 200 / mean(前 5 日 100) = 2.0；score = 50 + min(50, 2.0*10) = 70
    assert results[0]["score"] == pytest.approx(70.0)
    reasons = " ".join(results[0]["reasons"])
    assert "放量突破" in reasons
    assert "量比 2.00" in reasons
    assert "量比 2.00 > 1.50" in reasons


def test_volume_breakout_misses_without_volume_or_breakout():
    low_volume = _volume_bars(today_volume=120.0)
    no_breakout = _volume_bars(today_close=9.8, today_high=9.9)
    ctx = _ctx(
        codes=["sz.000001", "sz.000002", "sz.000003"],
        bars={
            "sz.000001": low_volume,
            "sz.000002": no_breakout,
            "sz.000003": _volume_bars()[:25],  # 不足 lookback+6
        },
    )

    assert strategies.STRATEGIES["volume_breakout"].evaluate(ctx) == []


def test_volume_breakout_custom_params():
    ctx = _ctx(codes=["sz.000001"], bars={"sz.000001": _volume_bars(today_volume=125.0)})

    results = strategies.STRATEGIES["volume_breakout"].evaluate(
        ctx, {"lookback": 10, "vol_ratio": 1.2}
    )

    assert len(results) == 1
    # 量比 1.25；score = 50 + min(50, 1.25*10) = 62.5
    assert results[0]["score"] == pytest.approx(62.5)


def test_volume_breakout_needs_max_lookback_plus_one_and_six():
    # lookback=5 时只需 6 根（max(5+1, 6)），不必 lookback+6=11 根。
    bars = _bars([9.5] * 5, volumes=[100.0] * 5, highs=[10.0] * 5)
    bars.append(
        {
            "date": "2026-02-01",
            "open": 10.0,
            "high": 11.0,
            "low": 9.9,
            "close": 10.5,
            "volume": 200.0,
            "turnover": 100_000_000.0,
        }
    )
    assert len(bars) == 6

    results = strategies.STRATEGIES["volume_breakout"].evaluate(
        _ctx(codes=["sz.000001"], bars={"sz.000001": bars}),
        {"lookback": 5, "vol_ratio": 1.5},
    )

    assert len(results) == 1
    assert results[0]["score"] == pytest.approx(70.0)


# ---------------------------------------------------------------- schema / defaults


def test_all_strategies_declare_schema_and_defaults():
    assert set(strategies.STRATEGIES) == {
        "bsp_fresh",
        "pattern_pending",
        "strategy_active",
        "ma_trend",
        "volume_breakout",
        "multi_axis",
    }
    for spec in strategies.STRATEGIES.values():
        assert spec.key and spec.name and spec.description
        assert spec.params_schema
        for item in spec.params_schema:
            assert set(item) >= {"name", "label", "type", "default"}
            assert item["type"] in {"int", "float", "bool", "select", "multi"}
        assert set(spec.defaults) == {item["name"] for item in spec.params_schema}


def test_defaults_are_applied_when_params_missing():
    ctx = _ctx(
        codes=["sz.000001"],
        bars={"sz.000001": _bars(_closes(10.0, 0.1, 30))},
        signals={"bsp": [_bsp("sz.000001")], "pattern": [], "strategy": []},
    )

    for spec in strategies.STRATEGIES.values():
        assert isinstance(spec.evaluate(ctx), list)


def test_all_strategies_expose_shared_hard_filter_params():
    names = {"min_price", "max_price", "min_mv", "min_amount"}
    for spec in strategies.STRATEGIES.values():
        schema = {item["name"]: item for item in spec.params_schema}
        assert names <= set(schema)
        for name in names:
            assert schema[name]["default"] is None


# ---------------------------------------------------------------- 硬过滤


def _bars_one(close: float, turnover: float) -> list[dict]:
    return [{"date": "2026-12-05", "open": close, "high": close, "low": close,
             "close": close, "volume": 100.0, "turnover": turnover}]


def _filter(candidates, *, st_codes=None, stocks=None, **kwargs):
    return strategies.apply_hard_filters(
        candidates,
        bars={
            "sz.000001": _bars_one(10.0, 500_000_000.0),
            "sz.000002": _bars_one(5.0, 500_000_000.0),
            "sz.000003": _bars_one(10.0, 1_000_000.0),
            "sz.000004": _bars_one(10.0, 500_000_000.0),
        },
        stocks=stocks
        or {
            "sz.000001": {"price": 10.0, "total_mv": 100.0},
            "sz.000002": {"price": 5.0, "total_mv": 100.0},
            "sz.000003": {"price": 10.0, "total_mv": 50.0},
            "sz.000004": {"price": 10.0, "total_mv": 100.0},
        },
        st_codes=st_codes,
        **kwargs,
    )


def _codes(candidates) -> list[str]:
    return [c["code"] for c in candidates]


def test_hard_filter_excludes_st():
    candidates = [{"code": c} for c in ("sz.000001", "sz.000004")]
    assert _codes(_filter(candidates, st_codes={"sz.000004"})) == ["sz.000001"]


def test_hard_filter_price_range():
    candidates = [{"code": c} for c in ("sz.000001", "sz.000002")]
    assert _codes(_filter(candidates, min_price=8, max_price=20)) == ["sz.000001"]


def test_hard_filter_total_mv():
    candidates = [{"code": c} for c in ("sz.000001", "sz.000003")]
    assert _codes(_filter(candidates, min_mv=60)) == ["sz.000001"]


def test_hard_filter_min_amount_in_ten_thousand_yuan():
    candidates = [{"code": c} for c in ("sz.000001", "sz.000003")]
    # 500,000,000 元 = 50,000 万元达标；1,000,000 元 = 100 万元不达标
    assert _codes(_filter(candidates, min_amount=1000)) == ["sz.000001"]


def test_hard_filter_zero_values_mean_unset():
    """UI 空输入常落成 0：0 不是有效门槛，不得把整批过滤空。"""
    candidates = [{"code": c} for c in ("sz.000001", "sz.999999")]

    kept = strategies.apply_hard_filters(
        candidates,
        bars={"sz.000001": _bars_one(10.0, 500_000_000.0)},
        stocks={},
        min_price=0,
        max_price=0,
        min_mv=0,
        min_amount=0,
    )

    # sz.999999 无 bar/meta：四个门槛都未设置时也必须保留。
    assert _codes(kept) == ["sz.000001", "sz.999999"]


def test_hard_filter_max_price_zero_does_not_filter():
    candidates = [{"code": c} for c in ("sz.000001", "sz.000002")]
    assert _codes(_filter(candidates, max_price=0)) == ["sz.000001", "sz.000002"]


def test_hard_filter_min_amount_zero_accepts_missing_turnover():
    candidates = [{"code": "sz.999999"}]
    assert _codes(
        strategies.apply_hard_filters(
            candidates, bars={"sz.999999": [{"close": 10.0}]}, min_amount=0
        )
    ) == ["sz.999999"]


# ---------------------------------------------------------------- Phase 5 Task 5.1


def test_context_new_fields_default_to_none():
    ctx = strategies.StrategyContext()

    assert ctx.money_flow is None
    assert ctx.sectors is None
    assert ctx.sentiment is None
    assert ctx.factors is None


def test_spec_requires_defaults_empty_for_legacy_specs():
    # frozen dataclass 的 requires 必须有默认值，否则现有策略构造失败。
    assert strategies.STRATEGIES["ma_trend"].requires == []
    assert strategies.STRATEGIES["volume_breakout"].requires == []


def test_signal_strategies_declare_requires():
    assert strategies.STRATEGIES["bsp_fresh"].requires == ["signals:bsp"]
    assert strategies.STRATEGIES["pattern_pending"].requires == ["signals:pattern"]
    assert strategies.STRATEGIES["strategy_active"].requires == ["signals:strategy"]


def test_all_legacy_strategies_tolerate_all_none_context():
    """四个新字段全 None 时，现有策略不得抛 KeyError/TypeError。"""
    ctx = _ctx(codes=["sz.000001"], bars={"sz.000001": _bars(_closes(10, 1, 30))})

    for key in (
        "bsp_fresh",
        "pattern_pending",
        "strategy_active",
        "ma_trend",
        "volume_breakout",
    ):
        assert isinstance(strategies.STRATEGIES[key].evaluate(ctx, None), list)
