# -*- coding: utf-8 -*-
"""麦蕊「未走完的周/月 bar」与「停牌 bar」过滤测试。

项目约定（与 ``IngestUtil.expected_latest_time_key`` 一致）：

- 周线/月线 bar 只在所属周/月**走完**后才出现。麦蕊会在周期未走完时就返回
  该 bar（例如周三返回 ``t=<本周周日>``），因此 ``get_kl_data`` 必须比较
  「该 bar 所属周/月的最后交易日」与「截至当前已完整收盘的最后一个交易日」，
  未走完则跳过。
- 停牌 bar：``sf=1``（全级别）或日线及以上 ``v=0`` 且 ``a=0`` 默认丢弃，
  与 BaoStock 路径下「停牌日是缺口」一致；构造参数 ``keep_suspended=True``
  时保留。分钟级 ``v=a=0`` 是真实的无成交 bar（controller Ruling），不丢弃。

全部不触网、不连库；交易日历为本地 ``exchange_calendars`` 的 XSHG，
「当前时间」由 monkeypatch ``_beijing_now`` 冻结，避免依赖运行机器的时钟。
"""

from __future__ import annotations

import datetime

import pytest

from ChanAnalyse.Common.CEnum import DATA_FIELD, KL_TYPE
from ChanAnalyse.DataAPI import MairuiAPI as mairui_mod
from ChanAnalyse.DataAPI.MairuiAPI import CMairui
from ChanAnalyse.DataAPI.mairui_client import MairuiClient

LICENCE = "TEST-LICENCE-FAKE-0000"
BEIJING = datetime.timezone(datetime.timedelta(hours=8))


@pytest.fixture(autouse=True)
def _isolate_calendar(monkeypatch):
    """本文件的用例使用本地 XSHG 日历（不连 PG），并清空进程级日历缓存。"""
    from ChanAnalyse.DataAPI import trade_calendar as tc

    monkeypatch.setattr(mairui_mod, "_calendar", None)
    monkeypatch.setattr(mairui_mod, "_calendar_loaded", False)
    monkeypatch.setattr(mairui_mod, "_calendar_error", None)
    monkeypatch.setattr(mairui_mod, "_warned_fail_open", set())
    monkeypatch.setattr(mairui_mod, "_period_last_cache", {})
    monkeypatch.setattr(tc, "get_mairui_calendar", lambda now=None: None)


@pytest.fixture
def fake_rows(monkeypatch):
    """替换 MairuiClient.get：证书用假值，返回行由测试通过 ``fake_rows`` 设置。"""
    monkeypatch.setenv("MAIRUI_LICENCE", LICENCE)
    state = {"rows": []}

    def fake_get(self, path, params=None, *, pro=False):
        return state["rows"]

    monkeypatch.setattr(MairuiClient, "get", fake_get)
    return state


def _freeze_now(monkeypatch, *args):
    """冻结当前北京时间（``_beijing_now`` 为模块级函数，便于替换）。"""
    frozen = datetime.datetime(*args, tzinfo=BEIJING)
    monkeypatch.setattr(mairui_mod, "_beijing_now", lambda: frozen)


def _row(t, *, o=10.0, h=10.2, low=9.9, c=10.1, v=1000, a=10000.0, pc=10.0, sf=0):
    return {"t": t, "o": o, "h": h, "l": low, "c": c, "v": v, "a": a, "pc": pc, "sf": sf}


def _consume(k_type, **kwargs):
    return list(CMairui("sz.000001", k_type=k_type, **kwargs).get_kl_data())


def _ymd(klu):
    return (klu.time.year, klu.time.month, klu.time.day)


# ------------------------------------------------------------ 未走完的周/月
def test_unfinished_week_bar_is_not_yielded(fake_rows, monkeypatch):
    """周三收盘后，本周（12-07…12-13）最后交易日 12-11 尚未到 → 不 yield。"""
    _freeze_now(monkeypatch, 2026, 12, 9, 15, 30)
    fake_rows["rows"] = [_row("2026-12-13")]

    assert _consume(KL_TYPE.K_WEEK) == []


def test_finished_week_bar_is_yielded(fake_rows, monkeypatch):
    """周六：本周最后一个交易日（周五 12-11）已过去 → 本周 bar 照常 yield。"""
    _freeze_now(monkeypatch, 2026, 12, 12, 10, 0)
    fake_rows["rows"] = [
        _row("2026-12-06"),   # 上一周 → 最后交易日 12-04
        _row("2026-12-13"),   # 本周 → 最后交易日 12-11
    ]

    klus = _consume(KL_TYPE.K_WEEK)

    assert [_ymd(k) for k in klus] == [(2026, 12, 4), (2026, 12, 11)]


def test_unfinished_month_bar_is_not_yielded(fake_rows, monkeypatch):
    """12-09 时 12 月尚未走完（最后交易日 12-31）→ 只保留已走完的 11 月 bar。"""
    _freeze_now(monkeypatch, 2026, 12, 9, 15, 30)
    fake_rows["rows"] = [
        _row("2026-11-30"),   # 11 月已走完 → 最后交易日 11-30
        _row("2026-12-31"),   # 12 月未走完 → 丢弃
    ]

    klus = _consume(KL_TYPE.K_MON)

    assert [_ymd(k) for k in klus] == [(2026, 11, 30)]


def test_week_bar_on_last_session_before_close_is_not_yielded(fake_rows, monkeypatch):
    """周五盘中（13:00）虽已是本周最后一个交易日，但尚未收盘 → 本周 bar 仍不 yield。"""
    _freeze_now(monkeypatch, 2026, 12, 11, 10, 0)
    fake_rows["rows"] = [_row("2026-12-13")]

    assert _consume(KL_TYPE.K_WEEK) == []


def test_week_bar_on_last_session_after_close_is_yielded(fake_rows, monkeypatch):
    """周五收盘后（15:00）本周已走完 → 本周 bar yield。"""
    _freeze_now(monkeypatch, 2026, 12, 11, 15, 0)
    fake_rows["rows"] = [_row("2026-12-13")]

    [klu] = _consume(KL_TYPE.K_WEEK)

    assert _ymd(klu) == (2026, 12, 11)


def test_unfinished_filter_fails_open_without_calendar(fake_rows, monkeypatch):
    """日历不可用无法判定是否走完 → 失败开放：保留 bar（时间退回麦蕊原始日期）。"""
    _freeze_now(monkeypatch, 2026, 12, 9, 15, 30)
    monkeypatch.setattr(mairui_mod, "_get_calendar", lambda: None)
    monkeypatch.setattr(mairui_mod, "_warned_fail_open", set())
    fake_rows["rows"] = [_row("2026-12-13")]

    [klu] = _consume(KL_TYPE.K_WEEK)

    assert _ymd(klu) == (2026, 12, 13)


def test_cross_year_week_normalized_to_year_end(fake_rows, monkeypatch):
    """跨年周（2026-12-28…2027-01-03）：最后交易日 2026-12-31，年末已收盘 → yield。"""
    _freeze_now(monkeypatch, 2026, 12, 31, 15, 30)
    fake_rows["rows"] = [_row("2027-01-03")]

    [klu] = _consume(KL_TYPE.K_WEEK)

    assert _ymd(klu) == (2026, 12, 31)


def test_holiday_week_without_sessions_is_dropped(fake_rows, monkeypatch):
    """春节整周无交易日（2026-02-16…02-22）：日历可用 → 按缺口丢弃该 bar。"""
    _freeze_now(monkeypatch, 2026, 12, 12, 10, 0)
    fake_rows["rows"] = [_row("2026-02-22")]

    assert _consume(KL_TYPE.K_WEEK) == []


def test_holiday_week_dropped_but_neighbouring_weeks_kept(fake_rows, monkeypatch):
    """整周休市只丢该周：前后有交易日的周线照常归一到最后交易日。"""
    _freeze_now(monkeypatch, 2026, 12, 12, 10, 0)
    fake_rows["rows"] = [
        _row("2026-02-15"),   # 前一周 → 2026-02-13
        _row("2026-02-22"),   # 春节整周休市 → 丢弃
        _row("2026-03-01"),   # 后一周 → 2026-02-27
    ]

    klus = _consume(KL_TYPE.K_WEEK)

    assert [_ymd(k) for k in klus] == [(2026, 2, 13), (2026, 2, 27)]


def test_unfinished_week_filtered_with_pg_calendar(fake_rows, monkeypatch):
    """I-1：XSHG 止于 2026-12-31，但 PG 日历覆盖 2027 → 未走完过滤仍生效。"""
    from ChanAnalyse.DataAPI.trade_calendar import MairuiCalendar

    _freeze_now(monkeypatch, 2027, 1, 6, 15, 30)  # 周三收盘后
    cal = MairuiCalendar([
        "2026-12-28", "2026-12-29", "2026-12-30", "2026-12-31",
        "2027-01-04", "2027-01-05", "2027-01-06", "2027-01-07", "2027-01-08",
    ])
    monkeypatch.setattr(mairui_mod, "_get_calendar", lambda: cal)
    fake_rows["rows"] = [_row("2027-01-10")]  # 本周最后交易日 01-08 尚未到

    assert _consume(KL_TYPE.K_WEEK) == []


def test_finished_week_yielded_with_pg_calendar(fake_rows, monkeypatch):
    """同一 PG 日历下，2027-01-08 收盘后本周已走完 → 归一为 01-08 并 yield。"""
    from ChanAnalyse.DataAPI.trade_calendar import MairuiCalendar

    _freeze_now(monkeypatch, 2027, 1, 8, 15, 30)
    cal = MairuiCalendar([
        "2026-12-28", "2026-12-29", "2026-12-30", "2026-12-31",
        "2027-01-04", "2027-01-05", "2027-01-06", "2027-01-07", "2027-01-08",
    ])
    monkeypatch.setattr(mairui_mod, "_get_calendar", lambda: cal)
    fake_rows["rows"] = [_row("2027-01-10")]

    [klu] = _consume(KL_TYPE.K_WEEK)

    assert _ymd(klu) == (2027, 1, 8)


# ---------------------------------------------------------------- 停牌 bar
def _suspended_row(t="2026-12-10"):
    # 停牌：sf=1、v=0、a=0、OHLC 全等于前收，是合法 K 线
    return _row(t, o=10.0, h=10.0, low=10.0, c=10.0, v=0, a=0, pc=10.0, sf=1)


def test_suspended_bar_is_dropped_by_default(fake_rows):
    fake_rows["rows"] = [
        _row("2026-12-09", c=10.1),
        _suspended_row(),
        _row("2026-12-11", c=10.3),
    ]

    klus = _consume(KL_TYPE.K_DAY)

    assert [_ymd(k) for k in klus] == [(2026, 12, 9), (2026, 12, 11)]


def test_zero_volume_bar_dropped_even_without_sf_flag(fake_rows):
    """日线 ``sf`` 未置位但成交量为 0 且成交额为 0，同样视为停牌缺口。"""
    fake_rows["rows"] = [
        _row("2026-12-09"),
        _row("2026-12-10", o=10.0, h=10.0, low=10.0, c=10.0, v=0, a=0, sf=0),
    ]

    assert [_ymd(k) for k in _consume(KL_TYPE.K_DAY)] == [(2026, 12, 9)]


def test_minute_zero_volume_bar_is_kept(fake_rows):
    """分钟级 ``v=a=0`` 是真实无成交 bar（controller Ruling）→ 保留；``sf=1`` 仍丢弃。"""
    fake_rows["rows"] = [
        _row("2026-12-11 10:00:00", o=10.0, h=10.0, low=10.0, c=10.0, v=0, a=0, sf=0),
        _row("2026-12-11 10:05:00", v=0, a=0, sf=0),
        _row("2026-12-11 10:10:00", v=0, a=0, sf=1),  # 明确停牌标志 → 丢
    ]

    klus = _consume(KL_TYPE.K_5M)

    assert [(k.time.hour, k.time.minute) for k in klus] == [(10, 0), (10, 5)]
    assert all(k.trade_info.metric[DATA_FIELD.FIELD_VOLUME] == 0 for k in klus)


def test_suspended_bar_kept_when_configured(fake_rows):
    """``keep_suspended=True``：停牌 bar 保留（OHLC 合法、volume=0）。"""
    fake_rows["rows"] = [_row("2026-12-09", c=10.1), _suspended_row()]

    klus = _consume(KL_TYPE.K_DAY, keep_suspended=True)

    assert [_ymd(k) for k in klus] == [(2026, 12, 9), (2026, 12, 10)]
    suspended = klus[-1]
    assert (suspended.open, suspended.high, suspended.low, suspended.close) == (10.0, 10.0, 10.0, 10.0)
    assert suspended.trade_info.metric[DATA_FIELD.FIELD_VOLUME] == 0
