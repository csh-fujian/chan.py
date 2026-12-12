# -*- coding: utf-8 -*-
"""A 股交易日历：麦蕊 ``/tcalendar/list/{year}/{licence}`` 落 PG，失败开放。

背景
----
项目原先在 ``IngestUtil.get_calendar`` 里每次现场构造 ``exchange_calendars`` 的
XSHG 日历（不落库、无缓存，且预计算只覆盖到某年年底）。麦蕊的交易日历接口
按年返回全部交易日，落 PG 后可作为**单一真源**，覆盖范围随接口数据延伸。

设计
----
- 表 ``trade_calendar``：一行一个交易日（``exchange`` 固定 ``XSHG``，A 股共用）；
- 表 ``trade_calendar_fetch``：年度拉取标记（含 404/失败的负缓存），避免每次
  进程启动都重打接口；
- 当年/次年按 24 小时 TTL 刷新（接口每交易日更新）；历史年份只在无标记时拉一次；
- **PG 不可用**（未配置 ``PG_DSN``/连接失败）→ 返回 ``None``，由调用方回退
  ``exchange_calendars``（既有行为）；**麦蕊拉取失败** → 保留 PG 既有日历，
  记录本次尝试后继续使用（失败开放，不抛异常）；
- 许可证只从环境变量 ``MAIRUI_LICENCE`` 读取，绝不写入代码/日志。

``MairuiCalendar`` 实现的是 ``exchange_calendars.ExchangeCalendar`` 中
``IngestUtil``/``Data/download_kl.py`` 实际使用的子集（``is_session`` /
``previous_session`` / ``date_to_session`` / ``sessions`` / ``sessions_in_range``
/ ``first_session`` / ``last_session`` / ``session_offset``），接口形态保持一致。
"""

from __future__ import annotations

import logging
import os
from datetime import date, datetime, timedelta, timezone
from typing import Iterable

import pandas as pd

log = logging.getLogger("trade_calendar")

#: A 股交易日历的通用代理（上交所），与项目其它模块的 ``XSHG`` 约定一致。
EXCHANGE = "XSHG"

#: 当年/次年日历的刷新周期：麦蕊每交易日全量覆盖更新，本地一天一次足够。
REFRESH_TTL = timedelta(hours=24)
#: 进程内日历缓存：避免同一进程内每次 ``get_calendar()`` 都连 PG。
CACHE_TTL = timedelta(hours=1)
#: 首轮历史回填起点：对齐/略早于 ``exchange_calendars`` 的 XSHG 起点（2006-12-12），
#: 保证 ``--check-gaps`` 与 ``session_lookback`` 的可用范围不因换源而收窄。
EARLIEST_BACKFILL_YEAR = 2005

_LICENCE_ENV = "MAIRUI_LICENCE"

_DDL_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS trade_calendar (
        exchange   VARCHAR NOT NULL,
        trade_date DATE NOT NULL,
        source     VARCHAR NOT NULL DEFAULT 'mairui',
        fetched_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        PRIMARY KEY (exchange, trade_date)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS trade_calendar_fetch (
        exchange   VARCHAR NOT NULL,
        year       INT NOT NULL,
        fetched_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        PRIMARY KEY (exchange, year)
    )
    """,
)

#: 进程内缓存（含失败结果，避免反复重试）。
_calendar_cache = None
_calendar_cache_at: datetime | None = None
#: 历史覆盖不足的 warning 去重（每进程一次）。
_range_warned = False


def _ensure_tables(conn) -> None:
    """建交易日历两表（幂等）；与 ``WebAPI/init.sql`` / ``update-win.sql`` 保持一致。"""
    with conn.cursor() as cur:
        for stmt in _DDL_STATEMENTS:
            cur.execute(stmt)
    conn.commit()


# ---------------------------------------------------------------------------
# 日历对象（exchange_calendars 子集）
# ---------------------------------------------------------------------------


class MairuiCalendar:
    """由麦蕊/PG 交易日列表构造的只读日历。

    ``sessions`` 为升序、已归一化到零点的 ``pd.DatetimeIndex``，与
    ``exchange_calendars`` 的用法保持一致（下游会调用 ``.to_period`` 等）。
    """

    name = EXCHANGE

    def __init__(self, sessions: Iterable):
        index = pd.DatetimeIndex(pd.to_datetime(list(sessions))).normalize()
        index = index.unique().sort_values()
        if len(index) == 0:
            raise ValueError("交易日历为空")
        self._sessions = index

    # ---- 基本属性 ----
    @property
    def sessions(self) -> pd.DatetimeIndex:
        return self._sessions

    @property
    def first_session(self) -> pd.Timestamp:
        return self._sessions[0]

    @property
    def last_session(self) -> pd.Timestamp:
        return self._sessions[-1]

    # ---- 判定与换算 ----
    @staticmethod
    def _ts(value) -> pd.Timestamp:
        ts = pd.Timestamp(value)
        if ts.tzinfo is not None:
            ts = ts.tz_localize(None)
        return ts.normalize()

    def is_session(self, value) -> bool:
        """是否交易日。

        与 ``exchange_calendars`` 一致：``value`` **晚于日历覆盖上限**时抛
        ``ValueError``（而不是返回 False）。否则越界会被下游误判为「非交易日」，
        导致 ``expected_latest_time_key`` 返回一个过期日期、灌数被永久跳过。
        ``value`` 早于覆盖起始时仍返回 False（该路径在 ``date_to_session`` 会抛错，
        调用方按无法判定失败开放）。
        """
        ts = self._ts(value)
        if ts > self._sessions[-1]:
            raise ValueError(
                f"日期 {ts.date()} 超出交易日历覆盖范围（止于 {self._sessions[-1].date()}）"
            )
        pos = int(self._sessions.searchsorted(ts, side="left"))
        return pos < len(self._sessions) and self._sessions[pos] == ts

    def date_to_session(self, value, direction: str = "next") -> pd.Timestamp:
        """返回不早于/不晚于 ``value`` 的最近交易日（``value`` 本身是交易日则原样返回）。

        ``value`` 晚于覆盖上限时抛 ``ValueError``（镜像 ``exchange_calendars`` 的
        ``DateOutOfBounds``，避免把「未知的未来」当成「已确定的非交易日」）。
        """
        ts = self._ts(value)
        if ts > self._sessions[-1]:
            raise ValueError(
                f"日期 {ts.date()} 超出交易日历覆盖范围（止于 {self._sessions[-1].date()}）"
            )
        if direction in ("previous", "prev"):
            pos = int(self._sessions.searchsorted(ts, side="right")) - 1
        elif direction in ("next",):
            pos = int(self._sessions.searchsorted(ts, side="left"))
        else:
            raise ValueError(f"不支持的 direction：{direction!r}（可选 next/previous）")
        if pos < 0 or pos >= len(self._sessions):
            raise ValueError(f"日期 {ts.date()} 超出交易日历覆盖范围")
        return self._sessions[pos]

    def previous_session(self, value) -> pd.Timestamp:
        """严格早于 ``value`` 的最近交易日（``value`` 必须是交易日）。"""
        ts = self._ts(value)
        pos = int(self._sessions.searchsorted(ts, side="left")) - 1
        if pos < 0:
            raise ValueError(f"日期 {ts.date()} 之前没有交易日")
        return self._sessions[pos]

    def next_session(self, value) -> pd.Timestamp:
        """严格晚于 ``value`` 的最近交易日（``value`` 必须是交易日）。"""
        ts = self._ts(value)
        pos = int(self._sessions.searchsorted(ts, side="right"))
        if pos >= len(self._sessions):
            raise ValueError(f"日期 {ts.date()} 之后没有交易日")
        return self._sessions[pos]

    def session_offset(self, value, offset: int) -> pd.Timestamp:
        """从交易日 ``value`` 前后移动 ``offset`` 个交易日。"""
        ts = self._ts(value)
        pos = int(self._sessions.searchsorted(ts, side="left"))
        if pos >= len(self._sessions) or self._sessions[pos] != ts:
            raise ValueError(f"日期 {ts.date()} 不是交易日")
        target = pos + int(offset)
        if target < 0 or target >= len(self._sessions):
            raise ValueError(f"偏移 {offset} 超出交易日历覆盖范围")
        return self._sessions[target]

    def sessions_in_range(self, start, end) -> pd.DatetimeIndex:
        lo, hi = self._ts(start), self._ts(end)
        return self._sessions[(self._sessions >= lo) & (self._sessions <= hi)]


# ---------------------------------------------------------------------------
# 麦蕊接口
# ---------------------------------------------------------------------------


def _licence() -> str:
    return os.environ.get(_LICENCE_ENV, "").strip()


def parse_year_dates(data, year: int) -> list[date]:
    """把 ``["20260105", "2026-01-06", ...]`` 解析为该年份的交易日（去重升序）。

    无法解析的项与其它年份的日期直接忽略（接口正常只返回当年日期）。
    """
    if not isinstance(data, list):
        raise ValueError(f"交易日历响应不是数组：{type(data).__name__}")
    out: set[date] = set()
    for item in data:
        text = str(item).strip().replace("-", "").replace("/", "")
        if len(text) != 8 or not text.isdigit():
            continue
        try:
            day = date(int(text[:4]), int(text[4:6]), int(text[6:]))
        except ValueError:
            continue
        if day.year == year:
            out.add(day)
    return sorted(out)


def fetch_mairui_year(year: int, *, client=None, licence: str | None = None) -> list[date]:
    """调 ``/tcalendar/list/{year}/{licence}`` 并解析为日期列表。"""
    licence = (licence or _licence()).strip()
    if not licence:
        raise RuntimeError(f"未配置 {_LICENCE_ENV}，无法获取麦蕊交易日历")
    if client is None:
        from .mairui_client import MairuiClient

        client = MairuiClient(licence)
    data = client.get(f"/tcalendar/list/{year}/{licence}")
    return parse_year_dates(data, year)


# ---------------------------------------------------------------------------
# PG 存取
# ---------------------------------------------------------------------------


def _naive_cn(value: datetime | None) -> datetime | None:
    """统一成 naive UTC 之外的可比较时间：aware 一律转 UTC 后去掉 tzinfo。"""
    if value is None:
        return None
    if value.tzinfo is not None:
        return value.astimezone(timezone.utc).replace(tzinfo=None)
    return value


class PgCalendarStore:
    """交易日历的 PG 存取层；``connect()`` 在 PG 不可用时返回 ``None``。"""

    def __init__(self, conn):
        self._conn = conn

    @classmethod
    def connect(cls):
        """按 ``PG_DSN`` 建连；未配置或连接失败返回 ``None``（不抛）。"""
        dsn = os.environ.get("PG_DSN", "").strip()
        if not dsn or dsn.lower() in ("none", "off", "0"):
            return None
        try:
            import psycopg2

            # connect_timeout：PG 主机黑洞时 Data 脚本启动不至于长时间挂住。
            return cls(psycopg2.connect(dsn, connect_timeout=5))
        except Exception as e:  # 依赖缺失/连接失败/权限问题：失败开放
            log.warning("交易日历 PG 不可用，回退 exchange_calendars：%s", e)
            return None

    def ensure_tables(self) -> None:
        _ensure_tables(self._conn)

    def fresh_years(self, years: Iterable[int], now: datetime) -> list[int]:
        """返回需要拉取的年份：无标记的年份 + 当年/次年的过期标记。"""
        with self._conn.cursor() as cur:
            cur.execute(
                "SELECT year, fetched_at FROM trade_calendar_fetch WHERE exchange=%s",
                (EXCHANGE,),
            )
            markers = {int(row[0]): row[1] for row in cur.fetchall()}

        now_cmp = _naive_cn(now)
        due: list[int] = []
        for year in years:
            last = _naive_cn(markers.get(year))
            if last is None:
                due.append(year)
            elif year >= now.year and (now_cmp - last) >= REFRESH_TTL:
                due.append(year)
        return due

    def replace_year(self, year: int, sessions: list[date], now: datetime) -> None:
        """整年替换（空响应只记标记，保留既有行）。"""
        if sessions:
            start = date(year, 1, 1)
            end = date(year + 1, 1, 1)
            with self._conn.cursor() as cur:
                cur.execute(
                    "DELETE FROM trade_calendar "
                    "WHERE exchange=%s AND trade_date >= %s AND trade_date < %s",
                    (EXCHANGE, start, end),
                )
                cur.executemany(
                    "INSERT INTO trade_calendar (exchange, trade_date, source, fetched_at) "
                    "VALUES (%s, %s, 'mairui', %s) ON CONFLICT DO NOTHING",
                    [(EXCHANGE, day, now) for day in sessions],
                )
        self.mark_year(year, now)

    def mark_year(self, year: int, now: datetime) -> None:
        with self._conn.cursor() as cur:
            cur.execute(
                "INSERT INTO trade_calendar_fetch (exchange, year, fetched_at) "
                "VALUES (%s, %s, %s) "
                "ON CONFLICT (exchange, year) DO UPDATE SET fetched_at = EXCLUDED.fetched_at",
                (EXCHANGE, int(year), now),
            )
        self._conn.commit()

    def load_sessions(self) -> list[date]:
        with self._conn.cursor() as cur:
            cur.execute(
                "SELECT trade_date FROM trade_calendar WHERE exchange=%s ORDER BY trade_date",
                (EXCHANGE,),
            )
            return [row[0] for row in cur.fetchall()]

    def close(self) -> None:
        try:
            self._conn.close()
        except Exception:  # pragma: no cover - 关闭失败不影响结果
            pass


# ---------------------------------------------------------------------------
# 组装
# ---------------------------------------------------------------------------


def _desired_years(now: datetime) -> list[int]:
    """本年优先，其次下一年（四季度起），再按年回填历史到 ``EARLIEST_BACKFILL_YEAR``。

    顺序有意义：``ensure_calendar`` 遇到可重试错误会中止后续年份（避免网络故障时
    对每年都等满重试退避），故最重要的当年必须排在最前。历史年份只在
    ``trade_calendar_fetch`` 无标记时才会真正拉取（即首轮回填一次）。
    """
    years = [now.year]
    if now.month >= 10:
        years.append(now.year + 1)
    years.extend(range(now.year - 1, EARLIEST_BACKFILL_YEAR - 1, -1))
    return years


def _warn_range_insufficient(first_year: int) -> None:
    """历史覆盖不足时告警一次（逐年回填失败/接口不提供更早年份）。"""
    global _range_warned
    if _range_warned:
        return
    _range_warned = True
    log.warning(
        "交易日历仅覆盖自 %d 年（目标自 %d 年起）：历史缺口检测与早期 "
        "session_lookback 的范围受限（失败开放）",
        first_year,
        EARLIEST_BACKFILL_YEAR,
    )


def _default_client_factory(licence: str):
    from .mairui_client import MairuiClient

    return MairuiClient(licence)


def ensure_calendar(
    now: datetime | None = None,
    *,
    store: PgCalendarStore | None = None,
    client_factory=None,
    licence: str | None = None,
) -> MairuiCalendar | None:
    """确保 PG 有可用交易日历并返回日历对象；任一环节不可用时返回 ``None``。

    ``store``/``client_factory``/``licence`` 仅供测试注入；生产调用直接无参。
    """
    now = now or datetime.now()
    owns_store = store is None
    if store is None:
        store = PgCalendarStore.connect()
    if store is None:
        return None

    try:
        store.ensure_tables()
        try:
            due = store.fresh_years(_desired_years(now), now)
        except Exception as e:  # 标记表异常：仍尝试用存量日历
            log.warning("读取交易日历年度标记失败（继续用存量）：%s", e)
            due = []

        if due:
            licence_text = (licence or _licence()).strip()
            if not licence_text:
                log.debug("未配置 %s，跳过麦蕊交易日历拉取", _LICENCE_ENV)
            else:
                factory = client_factory or _default_client_factory
                client = None
                try:
                    client = factory(licence_text)
                except Exception as e:  # 客户端构造失败：仍用既有日历（失败开放）
                    log.warning("麦蕊交易日历客户端不可用（失败开放）：%s", e)
                if client is not None:
                    for year in due:
                        try:
                            sessions = fetch_mairui_year(
                                year, client=client, licence=licence_text
                            )
                            store.replace_year(year, sessions, now)
                        except Exception as e:
                            # 失败开放：保留既有日历。
                            log.warning(
                                "麦蕊交易日历 %d 年拉取失败（失败开放，保留既有日历）：%s",
                                year,
                                e,
                            )
                            # 可重试（网络/限频）类错误不做负缓存：下个进程可重试；
                            # 永久错误（404 未公布下一年节假日等）记标记，避免每次重打。
                            retryable = bool(getattr(e, "retryable", True))
                            if not retryable:
                                try:
                                    store.mark_year(year, now)
                                except Exception:
                                    pass
                            else:
                                # 后续年份大概率同样失败（MairuiClient 已退避重试 3 次）
                                break

        sessions = store.load_sessions()
        if not sessions:
            return None
        first = sessions[0]
        first_year = first.year if hasattr(first, "year") else int(str(first)[:4])
        if first_year > EARLIEST_BACKFILL_YEAR:
            _warn_range_insufficient(first_year)
        return MairuiCalendar(sessions)
    except Exception as e:
        log.warning("加载交易日历失败（失败开放）：%s", e)
        return None
    finally:
        if owns_store and store is not None:
            store.close()


def get_mairui_calendar(now: datetime | None = None) -> MairuiCalendar | None:
    """进程内带缓存的 ``ensure_calendar``（成功/失败都缓存，TTL 1 小时）。"""
    global _calendar_cache, _calendar_cache_at
    now = now or datetime.now()
    if _calendar_cache_at is not None and (now - _calendar_cache_at) < CACHE_TTL:
        return _calendar_cache
    try:
        _calendar_cache = ensure_calendar(now)
    except Exception as e:  # 兜底：ensure_calendar 自身已失败开放
        log.warning("交易日历加载异常（失败开放）：%s", e)
        _calendar_cache = None
    _calendar_cache_at = now
    return _calendar_cache


def reset_cache() -> None:
    """清空进程内缓存（测试或证书/配置变更后调用）。"""
    global _calendar_cache, _calendar_cache_at, _range_warned
    _calendar_cache = None
    _calendar_cache_at = None
    _range_warned = False
