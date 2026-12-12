# -*- coding: utf-8 -*-
"""麦蕊 bar 时间的 time_key 语义归一测试。

约定（与项目库内 time_key 一致）：

- 日线：日期 + 00:00:00，``auto=True``（读回时落在当日 23:59，成为分钟线父级）；
- 分钟线：原样保留收盘时刻，``auto=False``；
- 周线/月线：麦蕊 ``t`` 是自然周周日 / 自然月末，统一归一到该周/月
  最后一个交易日，时间取 00:00:00。

全部不触网、不连库；交易日历为本地 ``exchange_calendars``（XSHG）。
"""

from __future__ import annotations

import logging

import pandas as pd
import pytest

from ChanAnalyse.Common.CEnum import KL_TYPE
from ChanAnalyse.DataAPI import MairuiAPI as mairui_mod
from ChanAnalyse.DataAPI.MairuiAPI import CMairui, normalize_bar_time
from ChanAnalyse.DataAPI.mairui_client import MairuiClient

LICENCE = "TEST-LICENCE-FAKE-0000"


def _ymdhms(ct):
    return (ct.year, ct.month, ct.day, ct.hour, ct.minute, ct.second)


def test_daily_gets_0000_time():
    """日线 ``t`` 是纯日期：补 00:00:00，且 auto=True（父级语义）。"""
    ct = normalize_bar_time("2026-12-11", KL_TYPE.K_DAY)

    assert _ymdhms(ct) == (2026, 12, 11, 0, 0, 0)
    assert ct.auto is True


def test_minute_keeps_close_time_unchanged():
    """分钟线 ``t`` 已是收盘时刻：原样保留，不得加偏移，auto=False。"""
    ct = normalize_bar_time("2026-12-11 15:00:00", KL_TYPE.K_5M)

    assert _ymdhms(ct) == (2026, 12, 11, 15, 0, 0)
    assert ct.auto is False


def test_weekly_sunday_maps_to_last_trading_day():
    """周线自然周周日 → 该周最后一个交易日（周五）。"""
    # 2026-12-13 是周日，所在周最后交易日为 2026-12-11（周五）
    ct = normalize_bar_time("2026-12-13", KL_TYPE.K_WEEK)

    assert _ymdhms(ct) == (2026, 12, 11, 0, 0, 0)
    assert ct.auto is True


def test_monthly_maps_to_last_trading_day():
    """月线自然月末 → 该月最后一个交易日。"""
    # 2026-10-31 是周六，10 月最后交易日为 2026-10-30（周五）
    ct = normalize_bar_time("2026-10-31", KL_TYPE.K_MON)

    assert _ymdhms(ct) == (2026, 10, 30, 0, 0, 0)
    assert ct.auto is True


def test_first_minute_bar_is_0935_for_5m():
    """5 分钟线首根为 09:35（麦蕊直接给收盘时刻，不做 bar 边界推算）。"""
    ct = normalize_bar_time("2026-12-11 09:35:00", KL_TYPE.K_5M)

    assert (ct.hour, ct.minute, ct.second) == (9, 35, 0)


def test_calendar_unavailable_keeps_raw_date_and_warns(monkeypatch, caplog):
    """日历不可用时失败开放：保留原始日期并记 warning，不抛异常。"""
    monkeypatch.setattr(mairui_mod, "_get_calendar", lambda: None)
    monkeypatch.setattr(mairui_mod, "_warned_fail_open", set())

    with caplog.at_level(logging.WARNING, logger="mairui"):
        ct = normalize_bar_time("2026-12-13", KL_TYPE.K_WEEK)

    assert _ymdhms(ct) == (2026, 12, 13, 0, 0, 0)
    assert any("失败开放" in record.getMessage() for record in caplog.records)


def test_get_kl_data_weekly_uses_last_trading_day(monkeypatch):
    """周线归一必须真正接入 get_kl_data，而不只是孤立函数可用。"""
    monkeypatch.setenv("MAIRUI_LICENCE", LICENCE)
    rows = [{
        "t": "2026-12-13", "o": 10.0, "h": 10.5, "l": 9.9, "c": 10.2,
        "v": 100, "a": 1000.0,
    }]
    monkeypatch.setattr(MairuiClient, "get",
                        lambda self, path, params=None, *, pro=False: rows)

    [klu] = list(CMairui("sz.000001", k_type=KL_TYPE.K_WEEK).get_kl_data())

    assert (klu.time.year, klu.time.month, klu.time.day) == (2026, 12, 11)
    assert (klu.time.hour, klu.time.minute) == (0, 0)


# ------------------------------------------------------------ 日历覆盖边界
class _FakeCalendar:
    """只提供归一逻辑用到的字段，模拟「日历只覆盖到某一天」。"""

    def __init__(self, sessions):
        self.sessions = pd.DatetimeIndex(sessions)
        self.first_session = self.sessions[0]
        self.last_session = self.sessions[-1]


@pytest.fixture
def short_calendar(monkeypatch):
    """把日历替换成仅覆盖 2026-12-28 … 2026-12-31 的假日历。"""
    cal = _FakeCalendar(["2026-12-28", "2026-12-29", "2026-12-30", "2026-12-31"])
    monkeypatch.setattr(mairui_mod, "_get_calendar", lambda: cal)
    monkeypatch.setattr(mairui_mod, "_warned_fail_open", set())
    monkeypatch.setattr(mairui_mod, "_period_last_cache", {})
    return cal


def test_week_beyond_calendar_coverage_warns_with_cutoff(short_calendar, caplog):
    """超出日历覆盖：保留原日期，warning 必须带覆盖截止日，便于运维发现。"""
    with caplog.at_level(logging.WARNING, logger="mairui"):
        ct = normalize_bar_time("2027-01-10", KL_TYPE.K_WEEK)

    assert _ymdhms(ct) == (2027, 1, 10, 0, 0, 0)
    messages = [record.getMessage() for record in caplog.records]
    assert any("2026-12-31" in msg and "未归一" in msg for msg in messages)


def test_partial_week_at_calendar_boundary_still_maps(short_calendar):
    """跨覆盖截止日的那一周仍有交易日：照常归一到截止日，而不是失败开放。"""
    # 2027-01-03（周日）属于 2026-12-28 起的那一周，最后交易日 2026-12-31
    ct = normalize_bar_time("2027-01-03", KL_TYPE.K_WEEK)

    assert _ymdhms(ct) == (2026, 12, 31, 0, 0, 0)


def test_out_of_coverage_warns_only_once(short_calendar, caplog):
    """整段历史逐根 bar 不刷屏：同一失败原因只告警一次。"""
    with caplog.at_level(logging.WARNING, logger="mairui"):
        normalize_bar_time("2027-01-10", KL_TYPE.K_WEEK)
        normalize_bar_time("2027-01-17", KL_TYPE.K_WEEK)

    messages = [record.getMessage() for record in caplog.records]
    assert len([msg for msg in messages if "未归一" in msg]) == 1


def test_weekly_cross_year_week_stays_in_one_period():
    """跨年周：2026-01-04（周日）属于 2025-12-29 起的那一周，归一到 2025-12-31。"""
    ct = normalize_bar_time("2026-01-04", KL_TYPE.K_WEEK)

    assert _ymdhms(ct) == (2025, 12, 31, 0, 0, 0)

