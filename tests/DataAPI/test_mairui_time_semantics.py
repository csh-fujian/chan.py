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


@pytest.fixture(autouse=True)
def _isolate_calendar(monkeypatch):
    """本文件的用例默认使用本地 XSHG 日历（不连 PG），并清空进程级缓存。"""
    from ChanAnalyse.DataAPI import trade_calendar as tc

    monkeypatch.setattr(mairui_mod, "_calendar", None)
    monkeypatch.setattr(mairui_mod, "_calendar_loaded", False)
    monkeypatch.setattr(mairui_mod, "_calendar_error", None)
    monkeypatch.setattr(mairui_mod, "_warned_fail_open", set())
    monkeypatch.setattr(mairui_mod, "_period_last_cache", {})
    monkeypatch.setattr(tc, "get_mairui_calendar", lambda now=None: None)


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


# ---------------------------------------------------- 单一真源：PG 日历优先
def _mairui_calendar(days):
    """用真实的 MairuiCalendar（PG 日历同款）构造测试日历。"""
    from ChanAnalyse.DataAPI.trade_calendar import MairuiCalendar

    return MairuiCalendar(days)


def test_get_calendar_prefers_pg_over_xshg_in_overlap(monkeypatch):
    """I-1：重叠区间以 PG 为准（XSHG 有而 PG 无的日期不得被当成交易日）。"""
    import pandas as pd

    from ChanAnalyse.DataAPI import trade_calendar as tc

    # PG 故意漏掉 2026-12-30（XSHG 有），用来证明重叠区 PG 说了算
    pg = _mairui_calendar(
        ["2026-12-28", "2026-12-29", "2026-12-31",
         "2027-01-04", "2027-01-05", "2027-01-06", "2027-01-07", "2027-01-08"]
    )
    monkeypatch.setattr(tc, "get_mairui_calendar", lambda now=None: pg)

    cal = mairui_mod._get_calendar()

    assert cal.is_session(pd.Timestamp("2026-12-30")) is False   # PG 说了算
    assert cal.is_session(pd.Timestamp("2027-01-08")) is True    # PG 延伸的 2027
    # PG 未覆盖的历史区间由 XSHG 补齐（否则 2025 年前的周线无法归一）。
    # XSHG 起点随 exchange_calendars 版本不同（2006-12-13 / 2006-12-25），
    # 这里比较「与当前库的 XSHG 起点一致」，而不是写死某一天。
    import exchange_calendars as xc

    assert cal.first_session == xc.get_calendar("XSHG").first_session


def test_narrow_pg_calendar_keeps_historical_normalization(monkeypatch):
    """PG 只有当年+上年时，历史周线仍按 XSHG 补齐后归一（不退化）。"""
    from ChanAnalyse.DataAPI import trade_calendar as tc

    pg = _mairui_calendar(["2026-12-28", "2026-12-29", "2026-12-30", "2026-12-31"])
    monkeypatch.setattr(tc, "get_mairui_calendar", lambda now=None: pg)

    ct = normalize_bar_time("2010-01-03", KL_TYPE.K_WEEK)

    assert _ymdhms(ct) == (2009, 12, 31, 0, 0, 0)


def test_2027_week_normalized_with_pg_calendar(monkeypatch):
    """I-1：XSHG 止于 2026-12-31，但 PG 日历覆盖 2027 → 周线仍归一到最后交易日。"""
    from ChanAnalyse.DataAPI import trade_calendar as tc

    cal = _mairui_calendar(
        ["2027-01-04", "2027-01-05", "2027-01-06", "2027-01-07", "2027-01-08",
         "2027-01-11", "2027-01-12"]
    )
    monkeypatch.setattr(tc, "get_mairui_calendar", lambda now=None: cal)

    ct = normalize_bar_time("2027-01-10", KL_TYPE.K_WEEK)

    assert _ymdhms(ct) == (2027, 1, 8, 0, 0, 0)
    assert ct.auto is True


def test_get_calendar_falls_back_to_xshg(monkeypatch):
    """I-1：PG 日历不可用时回退 XSHG（现有行为）。"""
    from ChanAnalyse.DataAPI import trade_calendar as tc

    monkeypatch.setattr(tc, "get_mairui_calendar", lambda now=None: None)

    cal = mairui_mod._get_calendar()

    assert cal is not None and cal.name == "XSHG"


def test_get_calendar_falls_back_when_pg_raises(monkeypatch):
    """I-1：PG 日历抛异常也不能影响归一（回退 XSHG）。"""
    from ChanAnalyse.DataAPI import trade_calendar as tc

    def _boom(now=None):
        raise RuntimeError("pg down")

    monkeypatch.setattr(tc, "get_mairui_calendar", _boom)

    cal = mairui_mod._get_calendar()

    assert cal is not None and cal.name == "XSHG"


# ------------------------------------------- 周期内无交易日 → 丢弃（I-4）
def test_holiday_week_without_sessions_is_dropped(monkeypatch, caplog):
    """日历可用且整周休市（春节 2026-02-16…02-22）：按缺口丢弃，不再产幻影 bar。"""
    with caplog.at_level(logging.WARNING, logger="mairui"):
        assert normalize_bar_time("2026-02-22", KL_TYPE.K_WEEK) is None

    messages = [r.getMessage() for r in caplog.records]
    assert any("周期内无交易日" in m and "丢弃" in m for m in messages), messages


def test_empty_month_between_covered_months_is_dropped(monkeypatch):
    """日历覆盖该月前后但该月无 session：月线同样丢弃（区分越界与空周期）。"""
    cal = _mairui_calendar(
        ["2026-11-02", "2026-11-03", "2027-01-04", "2027-01-05"]
    )
    monkeypatch.setattr(mairui_mod, "_get_calendar", lambda: cal)

    assert normalize_bar_time("2026-12-31", KL_TYPE.K_MON) is None

