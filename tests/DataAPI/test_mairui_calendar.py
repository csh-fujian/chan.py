# -*- coding: utf-8 -*-
"""麦蕊交易日历测试（不触网、不连 PG）。

覆盖：
1. ``/tcalendar/list/{year}/{licence}`` 返回的 YYYYMMDD 数组被解析并落 PG，
   之后从 PG 载入为可用的交易日历（``is_session``/``previous_session`` 等）；
2. 麦蕊/PG 任一不可用时**失败开放**，回退 ``exchange_calendars``（现有行为）；
3. 拉取失败时保留 PG 既有日历，并记录年度尝试时间（避免每次调用都打接口）；
4. ``MairuiCalendar`` 对 ``download_kl``/``IngestUtil`` 所需的会话接口实现正确。

许可证只从环境变量 ``MAIRUI_LICENCE`` 读取；这里的值只是测试占位符。
"""

from __future__ import annotations

import logging
from datetime import date, datetime

import pandas as pd
import pytest

import ChanAnalyse.DataAPI.IngestUtil as IngestUtil
from ChanAnalyse.Common.CEnum import KL_TYPE
from ChanAnalyse.DataAPI import trade_calendar as tc

LICENCE = "TEST-LICENCE-FAKE-0000"


@pytest.fixture(autouse=True)
def _reset_module_cache():
    tc.reset_cache()
    yield
    tc.reset_cache()


# ---------------------------------------------------------------------------
# 替身：PG 存储 + 麦蕊 HTTP
# ---------------------------------------------------------------------------


class FakeStore:
    """``PgCalendarStore`` 的最小替身（不碰 psycopg2）。"""

    def __init__(self, sessions=(), due=()):
        self._sessions = sorted(set(date.fromisoformat(s) for s in sessions))
        self.due = list(due)
        self.replacements = {}
        self.marked = []
        self.ensure_called = 0
        self.closed = False

    def ensure_tables(self):
        self.ensure_called += 1

    def fresh_years(self, years, now):
        return [y for y in years if y in self.due]

    def replace_year(self, year, sessions, now):
        self.replacements[year] = list(sessions)
        self._sessions = sorted(set(self._sessions) | set(sessions))

    def mark_year(self, year, now):
        self.marked.append(year)

    def load_sessions(self):
        return list(self._sessions)

    def close(self):
        self.closed = True


class FakeClientError(RuntimeError):
    """带麦蕊 ``retryable`` 标记的异常（区分永久错误与网络/限频错误）。"""

    def __init__(self, message: str, retryable: bool):
        super().__init__(message)
        self.retryable = retryable


class FakeClient:
    """记录请求路径；按路径返回预设响应。"""

    def __init__(self, responses=None, error=None):
        self.responses = responses or {}
        self.error = error
        self.paths = []

    def get(self, path, params=None, *, pro=False):
        self.paths.append(path)
        if self.error is not None:
            raise self.error
        try:
            return self.responses[path]
        except KeyError:  # pragma: no cover - 测试自身错误
            raise AssertionError(f"未预期的麦蕊路径：{path}")


# ---------------------------------------------------------------------------
# 1. 麦蕊日历载入
# ---------------------------------------------------------------------------


def test_calendar_from_mairui_loads_existing_sessions():
    """PG 已有当年日历时，直接构造日历，不发起请求。"""
    store = FakeStore(sessions=["2026-01-05", "2026-01-06", "2026-01-07"])
    client = FakeClient()

    cal = tc.ensure_calendar(
        now=datetime(2026, 12, 12),
        store=store,
        client_factory=lambda licence: client,
        licence=LICENCE,
    )

    assert isinstance(cal, tc.MairuiCalendar)
    assert cal.is_session("2026-01-05") is True
    assert cal.is_session("2026-01-04") is False
    assert client.paths == []  # 已新鲜，不请求
    assert store.ensure_called == 1
    assert store.closed is False  # store 由调用方传入，不由 ensure_calendar 关闭


def test_calendar_from_mairui_fetches_missing_year_and_persists():
    """缺失年份调 ``/tcalendar/list/{year}/{licence}``，解析 YYYYMMDD 并落库。"""
    store = FakeStore(due=[2026])
    client = FakeClient(
        {f"/tcalendar/list/2026/{LICENCE}": ["20260105", "20260106", "20260108"]}
    )

    cal = tc.ensure_calendar(
        now=datetime(2026, 12, 12),
        store=store,
        client_factory=lambda licence: client,
        licence=LICENCE,
    )

    assert client.paths == [f"/tcalendar/list/2026/{LICENCE}"]
    assert store.replacements[2026] == [
        date(2026, 1, 5),
        date(2026, 1, 6),
        date(2026, 1, 8),
    ]
    assert cal.sessions.tolist() == [
        pd.Timestamp("2026-01-05"),
        pd.Timestamp("2026-01-06"),
        pd.Timestamp("2026-01-08"),
    ]


def test_calendar_requests_current_previous_and_next_year():
    """年末运行会同时尝试本年/下一年/上一年（当年优先），为跨年周月归一留出覆盖。"""
    store = FakeStore(due=[2025, 2026, 2027])
    client = FakeClient(
        {
            f"/tcalendar/list/2025/{LICENCE}": ["20250102"],
            f"/tcalendar/list/2026/{LICENCE}": ["20260105"],
            f"/tcalendar/list/2027/{LICENCE}": ["20270104"],
        }
    )

    cal = tc.ensure_calendar(
        now=datetime(2026, 12, 12),
        store=store,
        client_factory=lambda licence: client,
        licence=LICENCE,
    )

    assert client.paths == [
        f"/tcalendar/list/2026/{LICENCE}",
        f"/tcalendar/list/2027/{LICENCE}",
        f"/tcalendar/list/2025/{LICENCE}",
    ]
    assert cal.first_session == pd.Timestamp("2025-01-02")
    assert cal.last_session == pd.Timestamp("2027-01-04")


def test_calendar_fetch_failure_keeps_existing_and_marks_attempt():
    """麦蕊永久错误（如 404）：失败开放，保留 PG 既有日历，并记录尝试（负缓存）。"""
    store = FakeStore(sessions=["2026-01-05"], due=[2026])
    client = FakeClient(error=FakeClientError("404", retryable=False))

    cal = tc.ensure_calendar(
        now=datetime(2026, 12, 12),
        store=store,
        client_factory=lambda licence: client,
        licence=LICENCE,
    )

    assert isinstance(cal, tc.MairuiCalendar)
    assert cal.sessions.tolist() == [pd.Timestamp("2026-01-05")]
    assert store.marked == [2026]


def test_calendar_retryable_failure_is_not_negative_cached():
    """网络/限频错误：不做负缓存（下个进程可重试），本次仍用既有日历。"""
    store = FakeStore(sessions=["2026-01-05"], due=[2026])
    client = FakeClient(error=FakeClientError("503", retryable=True))

    cal = tc.ensure_calendar(
        now=datetime(2026, 12, 12),
        store=store,
        client_factory=lambda licence: client,
        licence=LICENCE,
    )

    assert isinstance(cal, tc.MairuiCalendar)
    assert cal.sessions.tolist() == [pd.Timestamp("2026-01-05")]
    assert store.marked == []


def test_calendar_without_stored_sessions_and_fetch_failure_returns_none():
    """无 PG 存量且拉取失败 → 返回 None，由 get_calendar 回退 exchange_calendars。"""
    store = FakeStore(due=[2026])
    client = FakeClient(error=FakeClientError("404", retryable=False))

    cal = tc.ensure_calendar(
        now=datetime(2026, 12, 12),
        store=store,
        client_factory=lambda licence: client,
        licence=LICENCE,
    )

    assert cal is None


def test_calendar_requires_licence_from_env(monkeypatch):
    """无证书时不请求接口，仅用 PG 存量（失败开放）。"""
    monkeypatch.delenv("MAIRUI_LICENCE", raising=False)
    store = FakeStore(sessions=["2026-01-05"], due=[2026])

    cal = tc.ensure_calendar(now=datetime(2026, 12, 12), store=store)

    assert cal.is_session("2026-01-05") is True
    assert store.replacements == {}
    assert store.marked == []


def test_calendar_pg_unavailable_returns_none(monkeypatch):
    """PG 不可用（connect 返回 None）→ 返回 None，交给 exchange_calendars。"""
    monkeypatch.setattr(tc.PgCalendarStore, "connect", classmethod(lambda cls: None))
    assert tc.ensure_calendar(now=datetime(2026, 12, 12)) is None


# ---------------------------------------------------------------------------
# 2. IngestUtil.get_calendar：优先麦蕊，失败回退 exchange_calendars
# ---------------------------------------------------------------------------


def test_get_calendar_prefers_mairui(monkeypatch):
    cal = tc.MairuiCalendar(["2026-01-05", "2026-01-06"])
    monkeypatch.setattr(tc, "get_mairui_calendar", lambda now=None: cal)

    assert IngestUtil.get_calendar() is cal


def test_calendar_from_mairui_falls_back_to_exchange_calendars(monkeypatch):
    """麦蕊日历不可用 → 回退 exchange_calendars（现有行为，不抛异常）。"""
    import exchange_calendars as xcals

    sentinel = object()
    monkeypatch.setattr(tc, "get_mairui_calendar", lambda now=None: None)
    monkeypatch.setattr(xcals, "get_calendar", lambda name: sentinel)

    assert IngestUtil.get_calendar() is sentinel


def test_get_calendar_returns_none_when_both_sources_fail(monkeypatch):
    import exchange_calendars as xcals

    monkeypatch.setattr(tc, "get_mairui_calendar", lambda now=None: None)

    def _boom(name):
        raise RuntimeError("no calendar")

    monkeypatch.setattr(xcals, "get_calendar", _boom)

    assert IngestUtil.get_calendar() is None


# ---------------------------------------------------------------------------
# 3. 缓存
# ---------------------------------------------------------------------------


def test_get_mairui_calendar_is_cached(monkeypatch):
    calls = []

    def _fake_ensure(now=None):
        calls.append(now)
        return tc.MairuiCalendar(["2026-01-05"])

    monkeypatch.setattr(tc, "ensure_calendar", _fake_ensure)

    first = tc.get_mairui_calendar()
    second = tc.get_mairui_calendar()

    assert first is second
    assert len(calls) == 1


def test_get_mairui_calendar_caches_failure(monkeypatch):
    calls = []

    def _fake_ensure(now=None):
        calls.append(now)
        return None

    monkeypatch.setattr(tc, "ensure_calendar", _fake_ensure)

    assert tc.get_mairui_calendar() is None
    assert tc.get_mairui_calendar() is None
    assert len(calls) == 1


def test_get_mairui_calendar_swallows_unexpected_error(monkeypatch):
    def _boom(now=None):
        raise RuntimeError("unexpected")

    monkeypatch.setattr(tc, "ensure_calendar", _boom)

    assert tc.get_mairui_calendar() is None


# ---------------------------------------------------------------------------
# 4. MairuiCalendar 的会话接口（download_kl / IngestUtil 需要）
# ---------------------------------------------------------------------------


@pytest.fixture
def calendar():
    # 01-07 留空（周三休市），便于验证「覆盖范围内非交易日」与「超出覆盖」的区别
    return tc.MairuiCalendar(
        ["2026-01-05", "2026-01-06", "2026-01-08", "2026-01-09"]
    )


def test_calendar_is_session_accepts_date_str_and_timestamp(calendar):
    assert calendar.is_session(date(2026, 1, 5))
    assert calendar.is_session("2026-01-05")
    assert calendar.is_session(pd.Timestamp("2026-01-05"))
    assert not calendar.is_session("2026-01-07")  # 覆盖范围内、非交易日


def test_calendar_date_to_session_and_previous_next(calendar):
    assert calendar.date_to_session("2026-01-04", direction="next") == pd.Timestamp(
        "2026-01-05"
    )
    assert calendar.date_to_session("2026-01-07", direction="previous") == pd.Timestamp(
        "2026-01-06"
    )
    assert calendar.date_to_session("2026-01-07", direction="next") == pd.Timestamp(
        "2026-01-08"
    )
    assert calendar.previous_session("2026-01-08") == pd.Timestamp("2026-01-06")
    assert calendar.next_session("2026-01-06") == pd.Timestamp("2026-01-08")


def test_calendar_raises_after_last_session(calendar):
    """超出覆盖上限必须抛错（镜像 exchange_calendars），不能返回 False/末日。"""
    with pytest.raises(ValueError, match="超出交易日历覆盖范围"):
        calendar.is_session("2026-01-10")
    with pytest.raises(ValueError, match="超出交易日历覆盖范围"):
        calendar.date_to_session("2026-01-10", direction="previous")
    with pytest.raises(ValueError, match="超出交易日历覆盖范围"):
        calendar.date_to_session("2026-01-10", direction="next")


def test_calendar_below_first_still_returns_false(calendar):
    """覆盖起始之前保持既有行为：is_session 返回 False（date_to_session 会抛）。"""
    assert not calendar.is_session("2024-01-05")
    with pytest.raises(ValueError):
        calendar.date_to_session("2024-01-05", direction="previous")


def test_expected_latest_time_key_returns_none_beyond_calendar():
    """日历止于 2026-12-31、now 已到 2027：必须判为「无法判定」而非跳过灌数。"""
    cal = tc.MairuiCalendar(["2026-12-30", "2026-12-31"])
    now = datetime(2027, 1, 4, 10, 0)

    assert IngestUtil.expected_latest_time_key(KL_TYPE.K_DAY, cal=cal, now=now) is None
    assert IngestUtil.expected_latest_time_key(KL_TYPE.K_5M, cal=cal, now=now) is None
    assert IngestUtil.expected_latest_time_key(KL_TYPE.K_WEEK, cal=cal, now=now) is None


def test_push_scheduler_fails_open_beyond_calendar(monkeypatch):
    """推送开关：日历覆盖外按工作日兜底（周一 True、周六 False），不压制推送。"""
    from WebAPI.wecom import push_scheduler

    cal = tc.MairuiCalendar(["2026-12-30", "2026-12-31"])
    monkeypatch.setattr(push_scheduler, "get_calendar", lambda: cal)
    monkeypatch.setattr(push_scheduler, "_CAL_LOADED", False)
    monkeypatch.setattr(push_scheduler, "_CAL", None)
    monkeypatch.setattr(push_scheduler, "_CAL_WARNED", False)

    assert push_scheduler.is_trading_day(date(2027, 1, 4)) is True  # 周一
    assert push_scheduler.is_trading_day(date(2027, 1, 2)) is False  # 周六


def test_calendar_previous_session_raises_before_first(calendar):
    with pytest.raises(ValueError):
        calendar.previous_session("2026-01-05")


def test_calendar_sessions_in_range_is_inclusive(calendar):
    got = calendar.sessions_in_range("2026-01-06", "2026-01-08")
    assert got.tolist() == [pd.Timestamp("2026-01-06"), pd.Timestamp("2026-01-08")]


def test_calendar_session_offset(calendar):
    assert calendar.session_offset("2026-01-08", -2) == pd.Timestamp("2026-01-05")
    assert calendar.session_offset("2026-01-05", 3) == pd.Timestamp("2026-01-09")
    with pytest.raises(ValueError):
        calendar.session_offset("2026-01-05", -1)


def test_desired_years_backfills_history():
    years = tc._desired_years(datetime(2026, 12, 12))
    assert years[0] == 2026  # 当年优先
    assert years[1] == 2027  # 四季度起的下一年
    assert years[-1] == tc.EARLIEST_BACKFILL_YEAR
    assert 2015 in years and 2006 in years


def test_range_insufficient_warns_once(caplog):
    store = FakeStore(sessions=["2026-01-05"])
    with caplog.at_level(logging.WARNING, logger="trade_calendar"):
        tc.ensure_calendar(now=datetime(2026, 12, 12), store=store, licence=LICENCE)
        tc.ensure_calendar(now=datetime(2026, 12, 12), store=store, licence=LICENCE)
    msgs = [r.message for r in caplog.records if "仅覆盖自" in r.message]
    assert len(msgs) == 1


def test_calendar_parse_filters_non_dates_and_other_years():
    got = tc.parse_year_dates(
        ["20260105", "2026-01-06", "", "bad", "20270104"], year=2026
    )
    assert got == [date(2026, 1, 5), date(2026, 1, 6)]
