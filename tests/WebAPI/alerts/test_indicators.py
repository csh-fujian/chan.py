"""技术指标与行情类规则判定契约（全部构造数据，无网络）。"""

from __future__ import annotations

import math

from WebAPI.alerts import indicators


def _hist(closes, volumes=None):
    volumes = volumes or [100.0] * len(closes)
    return [
        {
            "date": f"2026-11-{i + 1:02d}",
            "open": float(c),
            "high": float(c),
            "low": float(c),
            "close": float(c),
            "volume": float(v),
        }
        for i, (c, v) in enumerate(zip(closes, volumes))
    ]


def _quote(**over):
    quote = {
        "code": "sz.000001",
        "price": 10.0,
        "pre_close": 10.0,
        "open": 10.0,
        "high": 10.0,
        "low": 10.0,
        "volume": 100.0,
    }
    quote.update(over)
    return quote


# ---- 均线 ----


def test_ma_returns_nan_for_insufficient_history():
    values = indicators.ma([1.0, 2.0], 3)

    assert len(values) == 2
    assert all(math.isnan(v) for v in values)
    assert indicators.ma([1.0, 2.0, 3.0], 3)[-1] == 2.0


def test_ma_cross_triggers_when_yesterday_fast_below_slow():
    # 昨日 MA2=5.5 ≤ MA5=8.2；追加今日 20 后 MA2=10.5 > MA5=10.2。
    hist = _hist([10, 10, 10, 10, 10, 10, 1])

    ok, reason = indicators.evaluate_quote_rule(
        "ma_cross", {"fast": 2, "slow": 5}, _quote(price=20.0), hist
    )

    assert ok is True
    assert "MA(2)" in reason and "MA(5)" in reason


def test_ma_cross_requires_prior_below():
    # 单调上升：昨日快线已在慢线上方，不是金叉。
    hist = _hist([1, 2, 3, 4, 5, 6, 7, 8, 9, 10])

    ok, _reason = indicators.evaluate_quote_rule(
        "ma_cross", {"fast": 2, "slow": 5}, _quote(price=11.0), hist
    )

    assert ok is False


def test_ma_cross_insufficient_history_returns_none():
    # slow=5 → 追加当日收盘后需要 6 根；这里只有 4 根历史 + 今日 = 5 根。
    hist = _hist([1, 2, 3, 4])

    assert (
        indicators.evaluate_quote_rule(
            "ma_cross", {"fast": 2, "slow": 5}, _quote(price=5.0), hist
        )
        is None
    )


# ---- 涨跌幅 ----


def test_pct_change_negative_threshold():
    ok, reason = indicators.evaluate_quote_rule(
        "pct_change", {"threshold": -3}, _quote(price=9.5, pre_close=10), []
    )

    assert ok is True
    assert "-5.00%" in reason


def test_pct_change_below_threshold_does_not_trigger():
    ok, _reason = indicators.evaluate_quote_rule(
        "pct_change", {"threshold": 3}, _quote(price=10.1, pre_close=10), []
    )

    assert ok is False


def test_pct_change_without_pre_close_returns_none():
    assert (
        indicators.evaluate_quote_rule(
            "pct_change", {"threshold": 3}, _quote(pre_close=None), []
        )
        is None
    )


# ---- 价格阈值 ----


def test_price_above_and_below():
    assert indicators.evaluate_quote_rule(
        "price_above", {"threshold": 10}, _quote(price=10.2), []
    )[0]
    assert not indicators.evaluate_quote_rule(
        "price_above", {"threshold": 10}, _quote(price=9.9), []
    )[0]
    assert indicators.evaluate_quote_rule(
        "price_below", {"threshold": 10}, _quote(price=9.9), []
    )[0]
    assert not indicators.evaluate_quote_rule(
        "price_below", {"threshold": 10}, _quote(price=10.1), []
    )[0]


def test_zero_or_missing_price_returns_none():
    """停牌/未开盘行情现价为 0：不判定、不触发（None 而非 False）。"""
    for rule_type in ("price_below", "pct_change"):
        assert (
            indicators.evaluate_quote_rule(
                rule_type, {"threshold": 10}, _quote(price=0), []
            )
            is None
        )
        assert (
            indicators.evaluate_quote_rule(
                rule_type, {"threshold": 10}, _quote(price=None), []
            )
            is None
        )


# ---- 穿越类价格规则 ----


def test_cross_below_triggers_only_from_above_to_below():
    crossed, side, reason = indicators.evaluate_crossing(
        "price_cross_below",
        {"threshold": 2260},
        _quote(price=2259.8),
        prev_side="above",
        prev_price=2263.74,
    )

    assert crossed is True
    assert side == "below"
    assert "下破" in reason
    assert "2263.74" in reason and "2259.80" in reason and "2260.00" in reason


def test_cross_below_does_not_trigger_when_still_above_or_already_below():
    still_above = indicators.evaluate_crossing(
        "price_cross_below",
        {"threshold": 2260},
        _quote(price=2261.2),
        prev_side="above",
    )
    already_below = indicators.evaluate_crossing(
        "price_cross_below",
        {"threshold": 2260},
        _quote(price=2258.0),
        prev_side="below",
    )

    assert still_above[0] is False
    assert already_below[0] is False


def test_cross_above_mirrors_below():
    crossed, side, reason = indicators.evaluate_crossing(
        "price_cross_above",
        {"threshold": 10},
        _quote(price=10.1),
        prev_side="below",
        prev_price=9.9,
    )

    assert crossed is True
    assert side == "above"
    assert "上破" in reason


def test_cross_first_observation_returns_baseline_without_trigger():
    crossed, side, _reason = indicators.evaluate_crossing(
        "price_cross_below",
        {"threshold": 2260},
        _quote(price=2250.0),
        prev_side=None,
    )

    assert crossed is False
    assert side == "below"


def test_cross_equality_counts_as_crossed_for_below_and_above():
    below_crossed, below_side, _ = indicators.evaluate_crossing(
        "price_cross_below",
        {"threshold": 10},
        _quote(price=10.0),
        prev_side="above",
    )
    above_crossed, above_side, _ = indicators.evaluate_crossing(
        "price_cross_above",
        {"threshold": 10},
        _quote(price=10.0),
        prev_side="below",
    )

    assert below_crossed is True and below_side == "below"
    assert above_crossed is True and above_side == "above"


def test_cross_invalid_threshold_or_price_returns_none():
    assert (
        indicators.evaluate_crossing(
            "price_cross_below", {"threshold": 0}, _quote(price=9), prev_side="above"
        )
        is None
    )
    assert (
        indicators.evaluate_crossing(
            "price_cross_below", {"threshold": 10}, _quote(price=0), prev_side="above"
        )
        is None
    )



# ---- 量比 ----


def test_volume_ratio_uses_prior_five_days():
    hist = _hist([10, 10, 10, 10, 10], volumes=[100, 100, 100, 100, 100])

    ok, reason = indicators.evaluate_quote_rule(
        "volume_ratio", {"threshold": 2.0}, _quote(volume=250), hist
    )

    assert ok is True
    assert "2.50" in reason


def test_volume_ratio_insufficient_history_returns_none():
    hist = _hist([10, 10, 10, 10], volumes=[100, 100, 100, 100])

    assert (
        indicators.evaluate_quote_rule(
            "volume_ratio", {"threshold": 2.0}, _quote(volume=250), hist
        )
        is None
    )


# ---- RSI（Wilder 平滑）----


def test_rsi_matches_hand_computed_wilder_values():
    # 收盘 [10, 11, 12, 11, 10]，period=2：
    # 首值 avg_gain=1, avg_loss=0 → 100；随后 50；随后 25。
    values = indicators.rsi([10, 11, 12, 11, 10], period=2)

    assert len(values) == 5
    assert math.isnan(values[0]) and math.isnan(values[1])
    assert values[2] == 100.0
    assert values[3] == 50.0
    assert values[4] == 25.0


def test_rsi_threshold_triggers_above_and_below():
    hist = _hist([10, 11, 12])

    ok, reason = indicators.evaluate_quote_rule(
        "rsi_threshold",
        {"period": 2, "threshold": 70, "above": True},
        _quote(price=13.0),
        hist,
    )
    assert ok is True
    assert "RSI(2)" in reason

    ok_below, _ = indicators.evaluate_quote_rule(
        "rsi_threshold",
        {"period": 2, "threshold": 70, "above": False},
        _quote(price=13.0),
        hist,
    )
    assert ok_below is False

    falling = _hist([12, 11, 10])
    ok_falling, _ = indicators.evaluate_quote_rule(
        "rsi_threshold",
        {"period": 2, "threshold": 30, "above": False},
        _quote(price=9.0),
        falling,
    )
    assert ok_falling is True


def test_insufficient_history_returns_none():
    assert (
        indicators.evaluate_quote_rule(
            "rsi_threshold",
            {"period": 14, "threshold": 70, "above": True},
            _quote(),
            [],
        )
        is None
    )


# ---- MACD ----


def _ema(values, span):
    alpha = 2.0 / (span + 1)
    out = []
    prev = values[0]
    for value in values:
        prev = value if not out else alpha * value + (1 - alpha) * prev
        out.append(prev)
    return out


def test_macd_matches_ema_definition():
    closes = [10 + (i % 7) * 0.3 for i in range(40)]

    dif, dea = indicators.macd(closes)

    fast = _ema(closes, 12)
    slow = _ema(closes, 26)
    expected_dif = [f - s for f, s in zip(fast, slow)]
    expected_dea = _ema(expected_dif, 9)
    assert len(dif) == len(dea) == len(closes)
    assert abs(dif[-1] - expected_dif[-1]) < 1e-9
    assert abs(dea[-1] - expected_dea[-1]) < 1e-9


def test_macd_cross_triggers_when_dif_crosses_today():
    # 34 根递减 + 今日跳涨：昨日 DIF 仍在 DEA 下方，今日上穿。
    hist = _hist([40 - i for i in range(34)])

    ok, reason = indicators.evaluate_quote_rule(
        "macd_cross", {}, _quote(price=100.0), hist
    )

    assert ok is True
    assert "上穿" in reason


def test_macd_cross_already_above_yesterday_does_not_trigger():
    # 昨日大跳后 DIF 已在 DEA 上方（金叉发生在昨日），今日不重复触发。
    hist = _hist([40 - i for i in range(33)] + [100])

    ok, _reason = indicators.evaluate_quote_rule(
        "macd_cross", {}, _quote(price=101.0), hist
    )

    assert ok is False


def test_macd_cross_needs_35_bars():
    hist_34 = _hist([10 + i * 0.1 for i in range(33)])

    assert (
        indicators.evaluate_quote_rule(
            "macd_cross", {}, _quote(price=13.5), hist_34
        )
        is None
    )

    hist_35 = _hist([10 + i * 0.1 for i in range(34)])
    result = indicators.evaluate_quote_rule(
        "macd_cross", {}, _quote(price=13.5), hist_35
    )
    assert isinstance(result, tuple) and isinstance(result[0], bool)


# ---- 其它 ----


def test_signal_rule_types_are_not_quote_evaluated():
    assert (
        indicators.evaluate_quote_rule("bsp_new", {}, _quote(), []) is None
    )
