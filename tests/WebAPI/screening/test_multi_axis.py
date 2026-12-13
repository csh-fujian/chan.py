# -*- coding: utf-8 -*-
"""多轴打分策略契约（Phase 5 Task 5.4）：缺轴显式、不归一、纯函数。"""

from __future__ import annotations

import pytest

from WebAPI.screening import strategies


def _bsp(**over):
    event = {
        "id": 7,
        "code": "sz.000001",
        "type": "1",
        "direction": "buy",
        "grade_score": 100.0,
        "status": "active",
        "time_key": "2026-12-11 15:00",
        "payload": {"stop": 9.0, "target": 12.0},
    }
    event.update(over)
    return event


def _ctx(**over) -> strategies.StrategyContext:
    base = {
        "codes": ["sz.000001"],
        "bars": {},
        "signals": {"bsp": [_bsp()]},
        "money_flow": {
            "sz.000001": {
                "main_net": 1e8,
                "main_net_ratio": 0.06,
                "consecutive_days": 3,
                "retail_net": -1e7,
            }
        },
        "sectors": {
            "sz.000001": {
                "is_mainline": True,
                "trend_aligned": True,
                "rank_pct": 0.05,
            }
        },
        "factors": {"sz.000001": {"f": {"value": 1.0, "pct": 1.0}}},
        "sentiment": {"cycle": "发酵", "broken_ratio": 0.10},
    }
    base.update(over)
    return strategies.StrategyContext(**base)


def test_all_axes_present_scores_100_max():
    results = strategies.STRATEGIES["multi_axis"].evaluate(_ctx())

    assert len(results) == 1
    item = results[0]
    assert item["score"] == pytest.approx(100.0)
    assert item["axes"] == {
        "structure": 40.0,
        "money_flow": 20.0,
        "sectors": 20.0,
        "factors": 10.0,
        "sentiment": 10.0,
    }


def test_missing_axis_scores_zero_and_states_reason():
    ctx = _ctx(
        money_flow=None, sectors=None, factors=None, sentiment=None
    )

    item = strategies.STRATEGIES["multi_axis"].evaluate(ctx)[0]

    assert item["score"] == pytest.approx(40.0)
    assert item["axes"]["money_flow"] == 0
    assert item["axes"]["sectors"] == 0
    assert item["axes"]["factors"] == 0
    assert item["axes"]["sentiment"] == 0
    assert "缺" in " ".join(item["reasons"])


def test_score_not_normalized_when_axis_missing():
    """缺轴时总分不得按剩余权重归一（40 分不是 100 分）。"""
    ctx = _ctx(money_flow=None, sectors=None, factors=None, sentiment=None)

    item = strategies.STRATEGIES["multi_axis"].evaluate(ctx)[0]

    assert item["score"] == pytest.approx(40.0)
    assert item["score"] != pytest.approx(100.0)


def test_reasons_limited_to_three():
    item = strategies.STRATEGIES["multi_axis"].evaluate(_ctx())[0]

    assert 1 <= len(item["reasons"]) <= 3


def test_evaluate_is_pure_no_store_access(monkeypatch):
    def boom(*args, **kwargs):
        raise AssertionError("multi_axis 不得访问 store/行情库")

    monkeypatch.setattr(strategies.factors, "load_bars", boom)
    monkeypatch.setattr(strategies.factors, "breakout_flags", boom)

    assert strategies.STRATEGIES["multi_axis"].evaluate(_ctx())


def test_stop_target_carried_from_bsp_payload():
    item = strategies.STRATEGIES["multi_axis"].evaluate(_ctx())[0]

    assert item["stop"] == pytest.approx(9.0)
    assert item["target"] == pytest.approx(12.0)
    assert item["direction"] == "buy"


def test_sell_signals_are_excluded():
    ctx = _ctx(signals={"bsp": [_bsp(direction="sell")]})

    assert strategies.STRATEGIES["multi_axis"].evaluate(ctx) == []


def test_min_score_filters_low_total():
    params = {"min_score": 90}
    ctx = _ctx(money_flow=None, sectors=None, factors=None, sentiment=None)

    assert strategies.STRATEGIES["multi_axis"].evaluate(ctx, params) == []


def test_registered_in_strategies_with_requires():
    spec = strategies.STRATEGIES["multi_axis"]

    assert spec.evaluate is strategies._eval_multi_axis
    assert spec.requires == [
        "signals:bsp",
        "money_flow",
        "sectors",
        "sentiment",
        "factors",
    ]


def test_no_advice_words_in_reasons():
    item = strategies.STRATEGIES["multi_axis"].evaluate(_ctx())[0]
    text = " ".join(item["reasons"])

    for word in ("推荐买入", "满仓", "买入建议", "强烈推荐"):
        assert word not in text
