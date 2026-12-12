"""水位判定（expected_latest_time_key）边界测试。

覆盖「已是最新就不请求接口」判定的五类边界：日线收盘后 / 日线盘中、
分钟级最后一根已收盘 bar、周线是否走完、交易日历不可用时失败开放。

全部用例都把 ``IngestUtil.get_calendar`` 换成固定日历（或 ``None``），并把
``now`` 固定为北京时间 naive datetime：不触网、不连 PG、不依赖运行当天。
"""

from __future__ import annotations

from datetime import datetime

import pytest

from ChanAnalyse.Common.CEnum import KL_TYPE
from ChanAnalyse.DataAPI import IngestUtil

# 固定日期说明：2024-01-02（周二）是交易日；2024-01-01 元旦休市，
# 上一交易日为 2023-12-29（周五）。


@pytest.fixture
def shanghai_calendar(monkeypatch):
    """把 get_calendar 固定为 XSHG 日历，返回该日历对象。"""
    import exchange_calendars as xcals

    cal = xcals.get_calendar("XSHG")
    monkeypatch.setattr(IngestUtil, "get_calendar", lambda: cal)
    return cal


def test_daily_expects_session_at_0000_when_after_close(shanghai_calendar):
    """日线：交易日收盘后，本应存在的最新日线是当日 00:00:00。"""
    got = IngestUtil.expected_latest_time_key(
        KL_TYPE.K_DAY, now=datetime(2024, 1, 2, 15, 30)
    )

    assert got == "2024-01-02 00:00:00"


def test_daily_returns_none_before_close(shanghai_calendar):
    """日线：交易日盘中（未收盘），当日日线尚不可见 → 水位退到上一交易日。

    函数名沿用计划；实现并不返回 None，而是按 `_visible_session` 退到上一交易日。
    """
    got = IngestUtil.expected_latest_time_key(
        KL_TYPE.K_DAY, now=datetime(2024, 1, 2, 10, 0)
    )

    assert got == "2023-12-29 00:00:00"


def test_minute_returns_last_closed_bar_close_time(shanghai_calendar):
    """5 分钟线：取最后一根已收盘 bar，并扣除默认的数据发布延迟（30 分钟）。"""
    # 默认 30 分钟发布延迟：10:07 时 10:05 的 bar 尚未发布，故水位为 09:35。
    assert (
        IngestUtil.expected_latest_time_key(
            KL_TYPE.K_5M, now=datetime(2024, 1, 2, 10, 7)
        )
        == "2024-01-02 09:35:00"
    )
    # 关掉发布延迟时，10:07 的最后一根已收盘 bar 是 10:05。
    assert (
        IngestUtil.expected_latest_time_key(
            KL_TYPE.K_5M, now=datetime(2024, 1, 2, 10, 7), lag_minutes=0
        )
        == "2024-01-02 10:05:00"
    )


def test_weekly_only_after_week_finished(shanghai_calendar):
    """周线：本周未走完取上一周最后交易日；本周走完取本周最后交易日。"""
    mid_week = IngestUtil.expected_latest_time_key(
        KL_TYPE.K_WEEK, now=datetime(2024, 1, 3, 10, 0)
    )
    week_done = IngestUtil.expected_latest_time_key(
        KL_TYPE.K_WEEK, now=datetime(2024, 1, 5, 16, 0)
    )

    assert mid_week == "2023-12-29 00:00:00"
    assert week_done == "2024-01-05 00:00:00"


def test_returns_none_when_calendar_unavailable(monkeypatch):
    """交易日历不可用 → 返回 None（失败开放，调用方照常请求）。"""
    monkeypatch.setattr(IngestUtil, "get_calendar", lambda: None)

    got = IngestUtil.expected_latest_time_key(
        KL_TYPE.K_DAY, now=datetime(2024, 1, 2, 15, 30)
    )

    assert got is None
