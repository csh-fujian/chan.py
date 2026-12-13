# -*- coding: utf-8 -*-
"""板块分歧 / 分歧转一致（Phase 4 Task 4.3）单元测试。

关键护栏：**强制前后两日**，单日输入必须被拒绝；「昨日分歧 + 今日回升」与
「连续两日一致」必须得到不同 verdict。全部用例不触网、不连 PG。
"""

from __future__ import annotations

import WebAPI.predictions.divergence as dv

YDAY = "2026-12-10"
TODAY = "2026-12-11"


def _sector(day: str, code: str = "BK0475", name: str = "银行", net: float = 5.0):
    return {
        "trade_date": day,
        "sector_type": "csrc_industry",
        "sector_code": code,
        "sector_name": name,
        "net_inflow": net,
        "change_pct": 1.0,
    }


def _pool(
    day: str,
    code: str,
    *,
    pool: str = "limit_up",
    industry: str = "银行",
    seal: float | None = None,
    zbc: int = 0,
):
    return {
        "trade_date": day,
        "code": code,
        "pool": pool,
        "industry": industry,
        "seal_ratio": seal,
        "broken_count": zbc,
    }


def _consistent_day(day: str):
    return [
        _pool(day, "sh.600000", seal=60.0),
        _pool(day, "sh.600001", seal=60.0),
    ]


def _compute(today_pool, yday_pool, flow=None, **kwargs):
    return dv._compute(
        TODAY,
        today_pool,
        yday_pool,
        flow if flow is not None else [_sector(TODAY)],
        yesterday_flow_rows=[_sector(YDAY)],
        **kwargs,
    )


def test_consistent_requires_both_days():
    out = _compute(_consistent_day(TODAY), _consistent_day(YDAY))

    assert out[0]["verdict"] == dv.VERDICT_CONSISTENT
    assert out[0]["axes_json"]["limit_down_available"] is False


def test_entering_divergence_on_rising_broken_rate():
    yday = _consistent_day(YDAY)
    today = [
        _pool(TODAY, "sh.600000", seal=40.0, zbc=2),
        _pool(TODAY, "sh.600002", pool="broken", zbc=2),
        _pool(TODAY, "sh.600003", pool="broken", zbc=1),
    ]

    out = _compute(today, yday)

    assert out[0]["verdict"] == dv.VERDICT_ENTERING
    signals = out[0]["axes_json"]["signals"]
    assert signals["broken_rate_up"] is True
    assert signals["seal_ratio_down"] is True
    assert signals["broken_count_up"] is True


def test_divergence_to_consensus_requires_yesterday_divergent():
    yday = [
        _pool(YDAY, "sh.600000", seal=30.0),
        _pool(YDAY, "sh.600002", pool="broken"),
    ]
    today = [_pool(TODAY, "sh.600000", seal=55.0)]

    out = _compute(today, yday)

    assert out[0]["verdict"] == dv.VERDICT_TO_CONSENSUS
    assert out[0]["axes_json"]["auction_missing"] is True
    assert "竞价缺失" in out[0]["axes_json"]["verdict_basis"]


def test_two_consistent_days_is_not_to_consensus():
    out = _compute(_consistent_day(TODAY), _consistent_day(YDAY))

    assert out[0]["verdict"] == dv.VERDICT_CONSISTENT
    assert out[0]["verdict"] != dv.VERDICT_TO_CONSENSUS


def test_consistent_with_improving_seal_is_not_to_consensus():
    """两日都一致、封成比还回升 + 资金流入 → 仍是「一致」，不得判「分歧转一致」。

    「分歧转一致」必须以**昨日分歧**为前提；只看「今日封成比回升 + 资金转正」会把
    普通的一致日误判成转一致（Review Focus 3）。
    """
    yday = _consistent_day(YDAY)
    today = [
        _pool(TODAY, "sh.600000", seal=65.0),
        _pool(TODAY, "sh.600001", seal=65.0),
    ]

    out = _compute(today, yday)

    signals = out[0]["axes_json"]["signals"]
    assert signals["seal_ratio_rebound"] is True
    assert signals["capital_inflow"] is True
    assert out[0]["verdict"] == dv.VERDICT_CONSISTENT
    assert out[0]["verdict"] != dv.VERDICT_TO_CONSENSUS


def test_divergence_to_ebb_hands_off():
    yday = [
        _pool(YDAY, "sh.600000", seal=30.0),
        _pool(YDAY, "sh.600002", pool="broken"),
    ]
    today = [
        _pool(TODAY, "sh.600000", seal=25.0),
        _pool(TODAY, "sh.600002", pool="broken"),
    ]

    out = _compute(today, yday, flow=[_sector(TODAY, net=-5.0)])

    assert out[0]["verdict"] == dv.VERDICT_TO_EBB
    handoff = out[0]["axes_json"]["handoff"]
    assert handoff["kind"] == "sector_ebb"
    assert handoff["dedup_key"] == "sector_ebb:sector:BK0475:2026-12-11"
    assert out[0]["evidence_json"]["handoff"] == handoff


def test_missing_auction_degrades_gracefully():
    yday = [
        _pool(YDAY, "sh.600000", seal=30.0),
        _pool(YDAY, "sh.600002", pool="broken"),
    ]
    today = [_pool(TODAY, "sh.600000", seal=55.0)]

    out = _compute(today, yday, auction={})

    assert out[0]["verdict"] == dv.VERDICT_TO_CONSENSUS
    assert out[0]["axes_json"]["auction_missing"] is True
    assert out[0]["axes_json"]["signals"]["auction_high"] is None


def test_single_day_input_is_rejected(caplog):
    with caplog.at_level("WARNING", logger="predictions.divergence"):
        out = dv.compute_divergence(
            [_pool(TODAY, "sh.600000", seal=60.0)],
            [],
            [_sector(TODAY)],
            trade_date=TODAY,
        )

    assert out == []
    assert any("单日截面" in record.message for record in caplog.records)


def test_insufficient_history_yields_none():
    """昨日与今日没有共同板块 → 没有可判定行（不硬塞状态）。"""
    yday = [_pool(YDAY, "sh.600000", industry="银行", seal=60.0)]
    today = [_pool(TODAY, "sh.600001", industry="券商", seal=60.0)]

    out = dv._compute(
        TODAY,
        today,
        yday,
        [_sector(TODAY, code="BK2", name="券商")],
        yesterday_flow_rows=[_sector(YDAY, code="BK1", name="银行")],
    )

    assert out == []


def test_previous_trading_day_survives_long_holiday(monkeypatch):
    """m8：长假后前一交易日可能超出 10 个自然日，回看窗口已放宽到 30 日。"""
    seen: dict = {}

    def fake_range(start, end):
        seen["start"] = start
        return [{"trade_date": "2026-01-08"}, {"trade_date": "2026-01-20"}]

    monkeypatch.setattr(dv.kl_reader, "sector_daily_range", fake_range)

    assert dv._previous_trading_day("2026-01-20") == "2026-01-08"
    assert seen["start"] == "2025-12-21"


def test_score_is_none_for_divergence_states():
    """m3：状态判定不输出强度分值，避免「一致」与「进入分歧」都显示很强。"""
    consistent = _compute(_consistent_day(TODAY), _consistent_day(YDAY))[0]
    entering = _compute(
        [
            _pool(TODAY, "sh.600000", seal=40.0, zbc=2),
            _pool(TODAY, "sh.600002", pool="broken", zbc=2),
        ],
        _consistent_day(YDAY),
    )[0]

    assert consistent["score"] is None
    assert consistent["qual"] is None
    assert entering["score"] is None


def test_unmatched_sector_is_logged(caplog):
    """m7：无明确规则可套时仍不写行，且**汇总行**要能查到丢弃数量。

    只断言「无明确规则」不够——逐板块日志在 m7 之前就有同样字样，那样测不出
    汇总是否新增。这里断言汇总行本身（含分类计数）。
    """
    yday = _consistent_day(YDAY)
    today = [
        _pool(TODAY, f"sh.60000{i}", seal=60.0) for i in range(4)
    ]

    with caplog.at_level("INFO", logger="predictions.divergence"):
        out = _compute(today, yday)

    assert out == []
    summary = [
        record.message
        for record in caplog.records
        if "个板块未写状态行" in record.message
    ]
    assert summary, "缺少丢弃汇总日志"
    assert "无明确规则可套 1" in summary[0]


def test_dropped_summary_covers_data_missing_paths(caplog):
    """m7：数据缺失类丢弃也必须进汇总，不能只统计 else 分支。"""
    yday = _consistent_day(YDAY)
    # 今日池行没有封成比 → _is_divergent/_is_consistent 返回 None → 走数据缺失分支
    today = [_pool(TODAY, "sh.600000", seal=None)]

    with caplog.at_level("INFO", logger="predictions.divergence"):
        out = _compute(today, yday)

    assert out == []
    summary = [
        record.message
        for record in caplog.records
        if "个板块未写状态行" in record.message
    ]
    assert summary, "数据缺失类丢弃未进汇总"
    assert "池摘要缺封成比或炸板率 1" in summary[0]
