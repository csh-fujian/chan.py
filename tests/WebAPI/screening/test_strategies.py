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
    assert "88" in reasons
    assert 1 <= len(item["reasons"]) <= 3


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
    assert results[0]["score"] == pytest.approx(80.0)
    assert "triggered" in " ".join(results[0]["reasons"])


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
    assert items["sz.000002"]["score"] == pytest.approx(80.0)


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
            "sz.000002": _bars(_closes(10.0, 0.1, 25)),  # 不足 slow+6
        },
    )

    assert strategies.STRATEGIES["ma_trend"].evaluate(ctx) == []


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
    # 量比 = 200 / mean(前 5 日 100) = 2.0；score = 50 + (2.0-1)*25 = 75
    assert results[0]["score"] == pytest.approx(75.0)
    reasons = " ".join(results[0]["reasons"])
    assert "放量突破" in reasons
    assert "量比 2.00" in reasons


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
    assert results[0]["score"] == pytest.approx(56.25)


# ---------------------------------------------------------------- schema / defaults


def test_all_strategies_declare_schema_and_defaults():
    assert set(strategies.STRATEGIES) == {
        "bsp_fresh",
        "pattern_pending",
        "strategy_active",
        "ma_trend",
        "volume_breakout",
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
