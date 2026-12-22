# -*- coding: utf-8 -*-
"""麦蕊（Mairui）K 线数据源适配器。

通过 ``data_src="custom:MairuiAPI.CMairui"`` 接入 ``CChan``：

.. code-block:: python

    CChan(code="sz.000001", data_src="custom:MairuiAPI.CMairui", lv_list=[KL_TYPE.K_DAY])

本模块只负责「项目代码/级别/复权 → 麦蕊参数」的映射与请求编排；
HTTP 错误码、退避重试与限速由 :class:`MairuiClient` 处理。

关键约定：

- 项目代码 ``sz.000001`` ↔ 麦蕊代码 ``000001.SZ``；
- 分钟级（``< K_DAY``）麦蕊只有不复权数据，强制 ``n``，忽略传入的 ``autype``；
- ``pc``（前收价）与 ``sf``（停牌标志）不进入 ``CKLine_Unit``；
- 构造 ``CKLine_Unit`` 前先修正 OHLC，避免脏数据触发 ``KL_DATA_INVALID``；
- 周线/月线 ``t`` 是自然周周日 / 自然月末，归一到该周/月最后一个交易日；
  日历不可用或日期超出覆盖范围时失败开放（保留原始日期 + warning）；
  日历可用但该周期内无交易日（春节/国庆整周休市）时按缺口丢弃；
- 周线/月线只在所属周期走完后才 yield：麦蕊在周期未走完时就返回该 bar，
  这里用「周期最后交易日 vs 截至当前已收盘的最后一个交易日」判定并跳过；
- 停牌 bar（``sf=1``，或**日线及以上** ``v=0`` 且 ``a=0``）默认丢弃，与
  BaoStock 路径下「停牌日是缺口」一致；分钟级 ``v=a=0`` 是真实无成交 bar，
  不按「双 0」丢弃（controller Ruling）；``keep_suspended=True`` 时保留
  （供后续改为打标）；
- ``SetBasciInfo`` 绝不联网（基类 ``__init__`` 末尾无条件调用，且每个级别一个实例）。
"""

from __future__ import annotations

import datetime
import logging
import os
import threading

from ChanAnalyse.Common.CEnum import AUTYPE, DATA_FIELD, KL_TYPE
from ChanAnalyse.Common.CTime import CTime
from ChanAnalyse.KLine.KLine_Unit import CKLine_Unit

from .CommonStockAPI import CCommonStockApi
from .mairui_client import MairuiClient, MairuiError

log = logging.getLogger("mairui")

#: 项目级别 → 麦蕊分时级别参数。
_PERIOD_MAP = {
    KL_TYPE.K_5M: "5",
    KL_TYPE.K_15M: "15",
    KL_TYPE.K_30M: "30",
    KL_TYPE.K_60M: "60",
    KL_TYPE.K_DAY: "d",
    KL_TYPE.K_WEEK: "w",
    KL_TYPE.K_MON: "m",
}

#: 项目复权类型 → 麦蕊除权方式参数。
#:
#: 麦蕊复权有两套口径：``f``/``b`` 为**价差（减法）**复权，``fr``/``br`` 为**等比**
#: 复权（高分红老股早期会算出负价，且与 BaoStock 差异可达 -100%+）。
#: 项目 ``AUTYPE.QFQ`` 与 BaoStock ``adjustflag=2``、``AUTYPE.HFQ`` 与
#: ``adjustflag=1`` 都是等比口径，必须用 ``fr``/``br``。
#: 实测（5 只 × 2010/2015/2020/2024，与 BaoStock 对照）：``fr`` 前复权最大偏差
#: <0.5%；``br`` 后复权归一化（按首日价格缩放）后最大偏差 <0.03%（000001 2020
#: 单年 20.2% 为已知的跨源因子差异），``b`` 最大偏差 16.9% 且逐年漂移。
_DIVIDEND_MAP = {
    AUTYPE.QFQ: "fr",
    AUTYPE.HFQ: "br",
    AUTYPE.NONE: "n",
}

_MARKETS = frozenset({"SH", "SZ", "BJ"})

#: A 股收盘时刻（自 00:00 起的分钟数）：15:00 之后当日交易日才算完整收盘。
_CLOSE_MINUTES = 15 * 60
#: 固定东八区：不依赖系统时区与 tzdata，避免判定「当前交易日」时出现时区漂移。
_BEIJING_TZ = datetime.timezone(datetime.timedelta(hours=8))

#: 证书只从环境变量读取，绝不落代码/日志。
_LICENCE_ENV = "MAIRUI_LICENCE"

#: 麦蕊 ``/hsstock/history``、``/hsindex/history``、``/hsstock/today`` 的 ``v``
#: 字段单位均为「手（100 股）」；库内统一存「股」（与历史 BaoStock 及
#: ``WebAPI/data/providers/mairui.py::_HANDS_TO_SHARES`` 口径一致）。
_HANDS_TO_SHARES = 100

#: 共享 HTTP 客户端默认的内层重试次数（不含首次）。灌数侧会显式设为 0，
#: 把重试统一交给 ``download_kl.fetch_with_retry`` 的外层退避（I-5）。
_DEFAULT_CLIENT_RETRIES = 3


def to_mairui_code(code: str) -> str:
    """项目代码转麦蕊代码：``sz.000001`` → ``000001.SZ``。

    同时接受已经是麦蕊格式的代码（``000001.SZ``），统一规范化为
    ``6 位数字.大写市场``；无法识别时抛 ``ValueError``。
    """
    text = str(code).strip()
    if "." not in text:
        raise ValueError(f"无法识别的代码格式（需要 sz.000001 或 000001.SZ）：{code!r}")
    left, right = text.split(".", 1)
    if left.upper() in _MARKETS:
        number, market = right, left.upper()
    elif right.upper() in _MARKETS:
        number, market = left, right.upper()
    else:
        raise ValueError(f"无法识别的市场前缀（仅支持 SH/SZ/BJ）：{code!r}")
    if len(number) != 6 or not number.isdigit():
        raise ValueError(f"无法识别的 6 位证券代码：{code!r}")
    return f"{number}.{market}"


def from_mairui_code(mcode: str) -> str:
    """麦蕊代码转项目代码：``000001.SZ`` → ``sz.000001``。"""
    number, market = to_mairui_code(mcode).split(".")
    return f"{market.lower()}.{number}"


def _num(value) -> float:
    """非价格数值字段转 float；缺失/空串按 0.0 处理。"""
    if value is None or value == "":
        return 0.0
    return float(value)


def _price(row: dict, key: str) -> float | None:
    """读取价格字段；缺失、不可解析或非正数时返回 ``None``（绝不伪造）。"""
    value = row.get(key)
    if value is None or value == "":
        return None
    try:
        price = float(value)
    except (TypeError, ValueError):
        return None
    return price if price > 0 else None


def _parse_time(raw, *, auto: bool) -> CTime:
    """解析麦蕊 ``t`` 字段：``YYYY-MM-DD`` 或 ``YYYY-MM-DD HH:MM:SS``。

    ``auto`` 由 K 线级别决定（日线及以上 ``True``，分钟级 ``False``），
    与字符串是否带时刻无关——避免日线返回 ``00:00:00`` 时被当成当天零点，
    破坏父子级别的时间包含关系。
    """
    if isinstance(raw, CTime):
        return raw
    text = str(raw).strip()
    date_part, _, time_part = text.partition(" ")
    date_digits = "".join(ch for ch in date_part if ch.isdigit())
    if len(date_digits) != 8:
        raise ValueError(f"无法识别的麦蕊时间：{raw!r}")
    year, month, day = int(date_digits[:4]), int(date_digits[4:6]), int(date_digits[6:])

    if not time_part:
        return CTime(year, month, day, 0, 0, auto=auto)

    time_digits = "".join(ch for ch in time_part if ch.isdigit())
    if len(time_digits) == 4:
        time_digits += "00"
    if len(time_digits) != 6:
        raise ValueError(f"无法识别的麦蕊时间：{raw!r}")
    hour, minute, second = int(time_digits[:2]), int(time_digits[2:4]), int(time_digits[4:])
    return CTime(year, month, day, hour, minute, second, auto=auto)


#: 交易日历名（上交所，A 股交易日的通用代理）。
_CALENDAR_NAME = "XSHG"
_calendar = None
_calendar_loaded = False
_calendar_error: str | None = None
#: 已告警过的失败开放原因（避免逐行刷屏）。
_warned_fail_open: set = set()
#: ``(id(日历), freq) → {Period: 该周期最后一个交易日}``，避免逐根 bar 全量扫描 sessions。
_period_last_cache: dict = {}


def _with_coverage_filler(primary, filler):
    """以 ``primary``（PG/麦蕊日历）为真源，用 ``filler``（XSHG）补其未覆盖区间。

    PG 日历当前只有「当年+上年」（接口公布新一年后自动延伸），而 XSHG 预计算
    覆盖 2006-2026：只用 PG 会让 2025 年前的周/月 bar 全部退化为保留原始日期。
    因此重叠区间**严格用 PG**（单一真源），只有 PG 起点之前/终点之后的历史与
    尾部才取 XSHG 的 session。两者都不可用时由调用方失败开放。
    """
    if primary is None or filler is None:
        return primary if primary is not None else filler

    import pandas as pd

    from .trade_calendar import MairuiCalendar

    p = pd.DatetimeIndex(primary.sessions)
    f = pd.DatetimeIndex(filler.sessions)
    head = f[f < p[0]]
    tail = f[f > p[-1]]
    if len(head) == 0 and len(tail) == 0:
        return primary  # PG 已覆盖 XSHG 的全部区间：直接用它
    merged = pd.DatetimeIndex(list(head) + list(p) + list(tail))
    return MairuiCalendar(merged)


def _get_calendar():
    """懒加载并缓存交易日历；不可用时返回 ``None``（失败开放）。

    单一真源优先：先取 T9 落 PG 的麦蕊日历（``trade_calendar.get_mairui_calendar``，
    当年+上年，接口公布新一年后自动延伸）；PG 未覆盖的历史/尾部区间用
    ``exchange_calendars`` 的 XSHG 补齐（见 :func:`_with_coverage_filler`）。
    PG 完全不可用时退回 XSHG；两者都不可用时返回 ``None``。

    加载失败的详细原因留给 :func:`normalize_bar_time` 在真正需要归一时告警，
    这样没有周/月线请求的进程不会产生无关 warning。
    """
    global _calendar, _calendar_loaded, _calendar_error
    if not _calendar_loaded:
        _calendar_loaded = True
        pg_error = "PG/麦蕊日历不可用（未配置 PG_DSN 或加载失败）"
        pg_cal = None
        try:
            from . import trade_calendar as _trade_calendar

            pg_cal = _trade_calendar.get_mairui_calendar()
        except Exception as exc:  # 依赖缺失/导入失败等：回退 XSHG
            pg_error = f"{type(exc).__name__}: {exc}"

        xshg = None
        xshg_error = None
        try:
            import exchange_calendars as xcals

            xshg = xcals.get_calendar(_CALENDAR_NAME)
        except Exception as exc:  # 缺少可选依赖或日历加载失败
            xshg_error = f"{type(exc).__name__}: {exc}"

        _calendar = _with_coverage_filler(pg_cal, xshg)
        if _calendar is not None:
            log.debug("交易日历就绪（PG=%s, XSHG=%s，覆盖 %s ~ %s）",
                      pg_cal is not None, xshg is not None,
                      _calendar.first_session.date(), _calendar.last_session.date())
        else:
            _calendar_error = f"{pg_error}; XSHG: {xshg_error}"
    return _calendar


def _period_of(day: datetime.date, freq: str):
    """``datetime.date`` → pandas ``Period``（``freq`` 为 ``"W"`` 周一至周日 / ``"M"``）。"""
    import pandas as pd

    return pd.Timestamp(day).to_period(freq)


def _period_last_sessions(cal, freq: str) -> dict:
    """``freq`` 的自然周期 → 该周期最后一个交易日；日历首次使用时算一次并缓存。"""
    key = (id(cal), freq)
    cached = _period_last_cache.get(key)
    if cached is not None:
        return cached

    sessions = cal.sessions
    periods = sessions.to_period(freq)
    cached = {}
    # sessions 升序，后写入的即为该周期的最后一个交易日
    for session, period in zip(sessions, periods):
        cached[period] = session.date()
    _period_last_cache[key] = cached
    return cached


def _coverage_bounds(cal) -> tuple[datetime.date | None, datetime.date | None]:
    """日历覆盖区间 ``(首个交易日, 最后一个交易日)``；取不到时返回 ``(None, None)``。"""
    try:
        return cal.first_session.date(), cal.last_session.date()
    except Exception:
        try:
            sessions = cal.sessions
            return sessions[0].date(), sessions[-1].date()
        except Exception:
            return None, None


def _last_trading_day(cal, period, freq: str) -> datetime.date | None:
    """``period`` 所在自然周/月的最后一个交易日在日历内存在时返回其日期，否则 ``None``。

    与 ``IngestUtil._last_period_session`` 的差异：那边用于推算「此刻应有的最新
    time_key」，周期尚未走完时回退上一周期；这里只做历史 bar 的时间归一，总是
    取原始日期所在周期的最后一个交易日，**不判断周期是否走完**——未走完 bar 的
    过滤由调用方（``get_kl_data`` 中的 ``_is_unfinished_period_bar``）负责。
    """
    try:
        return _period_last_sessions(cal, freq).get(period)
    except Exception as exc:
        log.warning("交易日历归一失败（%s %s）：%s", freq, period, exc)
        return None


def _warn_once(key, msg, *args) -> None:
    """同一失败原因只告警一次，避免整段历史逐根 bar 刷屏。"""
    if key in _warned_fail_open:
        return
    _warned_fail_open.add(key)
    log.warning(msg, *args)


def normalize_bar_time(t_raw: str, k_type: KL_TYPE) -> CTime | None:
    """把麦蕊 ``t`` 归一为项目约定的 time_key 语义。

    - 日线及以上：``00:00:00`` + ``auto=True``（读回落在当日 23:59，成为分钟线父级）；
    - 分钟线：保留原始收盘时刻，``auto=False``；
    - 周线/月线：麦蕊标自然周周日 / 自然月末，统一映射到该周/月最后一个交易日。
      日历不可用、日期超出日历覆盖范围时保留原日期（失败开放，warning）；
      **日历可用但该周期内没有任何交易日**（春节/国庆整周休市等）时返回
      ``None``——项目约定「无交易日 = 缺口」，丢弃该 bar，不产出 time_key
      落在非交易日的幻影周/月 bar。
    """
    auto = k_type.value >= KL_TYPE.K_DAY.value
    time = _parse_time(t_raw, auto=auto)
    if k_type not in (KL_TYPE.K_WEEK, KL_TYPE.K_MON):
        return time

    freq = "W" if k_type is KL_TYPE.K_WEEK else "M"
    day = datetime.date(time.year, time.month, time.day)

    cal = _get_calendar()
    if cal is None:
        _warn_once(
            ("calendar_unavailable", k_type),
            "交易日历不可用（%s），%s 线保留原始日期 %s（失败开放）",
            _calendar_error or "未知原因", k_type.name, day,
        )
        return time

    period = _period_of(day, freq)
    last = _last_trading_day(cal, period, freq)
    if last is not None:
        if last == day:
            return time
        return CTime(last.year, last.month, last.day, 0, 0, auto=True)

    first, covered_until = _coverage_bounds(cal)
    if covered_until is not None and period.start_time.date() > covered_until:
        _warn_once(
            ("calendar_coverage_after", k_type),
            "%s 交易日历仅覆盖到 %s，%s 线 %s 及之后未归一（失败开放，保留原始日期）",
            _CALENDAR_NAME, covered_until, k_type.name, day,
        )
        return time
    if first is not None and period.end_time.date() < first:
        _warn_once(
            ("calendar_coverage_before", k_type),
            "%s 交易日历仅覆盖自 %s，%s 线 %s 及之前未归一（失败开放，保留原始日期）",
            _CALENDAR_NAME, first, k_type.name, day,
        )
        return time

    # 日历可用且覆盖该周期，但周期内没有交易日：按「无交易日 = 缺口」丢弃。
    _warn_once(
        ("calendar_empty_period", k_type, period),
        "%s 周期内无交易日，%s 线 %s 丢弃（按缺口处理）",
        period, k_type.name, day,
    )
    return None


def _beijing_now() -> datetime.datetime:
    """当前北京时间；独立成函数便于测试冻结时间（monkeypatch）。"""
    return datetime.datetime.now(_BEIJING_TZ)


def _completed_session(cal, now: datetime.datetime | None = None) -> datetime.date | None:
    """截至 ``now`` 已经完整收盘的最后一个交易日；无法判定时返回 ``None``（失败开放）。

    - 交易日：15:00 收盘后才算走完，否则退回上一交易日（周五盘中不含当日）；
    - 非交易日（周末/节假日）：退回此前最近的交易日。

    与 ``IngestUtil._visible_session(..., intraday=False)`` 语义一致，这里本地实现
    以避免为过滤逻辑引入 ``IngestUtil``（其依赖 DuckDB 等较重模块）。

    **有意不叠加** ``IngestUtil.DEFAULT_BAR_LAG_MINUTES``（30 分钟发布延迟）：
    这里过滤的是数据源**已经返回**的 bar，只要该 bar 自身已包含收盘数据即可；
    发布延迟只影响「本应请求到哪根 bar」的判断，与本过滤器无关。
    """
    import pandas as pd

    if now is None:
        now = _beijing_now()
    day = now.date()
    minutes = now.hour * 60 + now.minute
    try:
        today = pd.Timestamp(day)
        if cal.is_session(today):
            if minutes >= _CLOSE_MINUTES:
                return day
            return cal.previous_session(today).date()
        return cal.date_to_session(today, direction="previous").date()
    except Exception as exc:
        _warn_once(
            ("session_asof",),
            "交易日历判定当前交易日失败（%s），跳过未走完过滤（失败开放）：%s", day, exc,
        )
        return None


def _is_unfinished_period_bar(t_raw, k_type: KL_TYPE, as_of: datetime.date) -> bool:
    """周/月 bar 所属周期在 ``as_of`` 时是否尚未走完（未走完 → 应跳过）。

    ``as_of`` 是「截至当前已完整收盘的最后一个交易日」。日历不可用、日期超出
    覆盖范围或 ``t`` 无法解析时返回 ``False``（失败开放：保留该 bar；解析错误
    仍由 :func:`_create_item_dict` 抛出带上下文的 ``ValueError``）。
    """
    if k_type not in (KL_TYPE.K_WEEK, KL_TYPE.K_MON) or t_raw is None:
        return False
    cal = _get_calendar()
    if cal is None:
        return False
    try:
        time = _parse_time(t_raw, auto=True)
    except ValueError:
        return False
    day = datetime.date(time.year, time.month, time.day)
    freq = "W" if k_type is KL_TYPE.K_WEEK else "M"
    last = _last_trading_day(cal, _period_of(day, freq), freq)
    return last is not None and last > as_of


def _is_suspended_row(row: dict, k_type: KL_TYPE | None = None) -> bool:
    """判定停牌 bar：``sf=1``（全级别），或日线及以上 ``v``/``a`` 均为 0。

    **按 controller Ruling**：分钟级 ``v=a=0`` 是真实的无成交 bar（低流动性标的
    在 5 分钟连续竞价内确实可能零成交，OHLC=最近成交价），不是停牌，因此
    「双 0」判定只对日线及以上生效；``sf=1`` 是明确的停牌标志，保持全级别生效。

    ``k_type`` 省略时按分钟级处理（只认 ``sf``）：唯一这样调用的是
    ``Data/intraday_poll.CMairuiToday``（仅支持分钟级；该文件属于 T7，本任务不触碰）。

    「双 0」还要求 ``v``、``a`` 两个字段都存在，避免数据源未提供成交量字段时
    把整段历史误判为停牌。
    """
    sf = row.get("sf")
    if sf is not None and sf != "":
        try:
            if float(sf) == 1:
                return True
        except (TypeError, ValueError):
            pass
    if k_type is None or k_type.value < KL_TYPE.K_DAY.value:
        return False
    if "v" not in row or "a" not in row:
        return False
    try:
        return _num(row["v"]) == 0 and _num(row["a"]) == 0
    except (TypeError, ValueError):
        return False


def _format_bound(value) -> str | None:
    """把 begin/end 日期转成麦蕊要求的 ``YYYYMMDD`` / ``YYYYMMDDhhmmss``。"""
    if value is None or value == "":
        return None
    if isinstance(value, datetime.datetime):
        return value.strftime("%Y%m%d%H%M%S")
    if isinstance(value, datetime.date):
        return value.strftime("%Y%m%d")
    digits = "".join(ch for ch in str(value) if ch.isdigit())
    if len(digits) == 8:
        return digits
    if len(digits) == 12:
        return digits + "00"
    if len(digits) == 14:
        return digits
    raise ValueError(f"无法识别的日期范围参数：{value!r}")


def _repair_ohlc(item: dict) -> None:
    """``CKLine_Unit.check()`` 之前把 OHLC 修正自洽：high 最大、low 最小。"""
    o = item[DATA_FIELD.FIELD_OPEN]
    h = item[DATA_FIELD.FIELD_HIGH]
    l = item[DATA_FIELD.FIELD_LOW]
    c = item[DATA_FIELD.FIELD_CLOSE]
    true_low = min(o, h, l, c)
    true_high = max(o, h, l, c)
    if l == true_low and h == true_high:
        return
    log.warning(
        "麦蕊 OHLC 不一致已修正：low %.4f->%.4f, high %.4f->%.4f [open=%s high=%s low=%s close=%s]",
        l, true_low, h, true_high, o, h, l, c,
    )
    item[DATA_FIELD.FIELD_LOW] = true_low
    item[DATA_FIELD.FIELD_HIGH] = true_high


def _dividend_for(k_type: KL_TYPE, autype: AUTYPE) -> str:
    """级别 + 复权类型 → 麦蕊除权方式；分钟级强制 ``n``。"""
    if k_type.value < KL_TYPE.K_DAY.value:
        return "n"  # 麦蕊分钟级只有不复权数据，忽略传入的 autype
    if autype not in _DIVIDEND_MAP:
        raise ValueError(f"不支持的复权类型：{autype!r}")
    return _DIVIDEND_MAP[autype]


def _is_index_code(code: str) -> bool:
    """沪市 000xxx / 深市 399xxx 属于指数，历史行情必须走 ``/hsindex``。

    ``/hsstock/history`` 对这些代码会返回六位数字相同的**股票**数据（例如
    ``sh.000001`` 会拿到平安银行的行情），不能用来补齐指数。
    """
    try:
        number, market = to_mairui_code(code).split(".")
    except Exception:
        return False
    return (market == "SH" and number.startswith("000")) or (
        market == "SZ" and number.startswith("399")
    )


def _create_item_dict(row: dict, code: str, *, k_type: KL_TYPE) -> dict | None:
    """麦蕊一行 K 线 → ``CKLine_Unit`` 构造字典（pc/sf 不映射）。

    价格字段缺失或非正数时返回 ``None``（该行由调用方跳过并记 warning）；
    周/月 bar 所属周期内无交易日时同样返回 ``None``（按缺口丢弃）；
    四价齐全且为正、仅 high/low 关系不对时，才进入 ``_repair_ohlc``。
    """
    if "t" not in row:
        raise ValueError(f"麦蕊 K 线缺少时间字段 t：code={code} row={row!r}")
    try:
        time = normalize_bar_time(row["t"], k_type)
    except ValueError as exc:
        raise ValueError(f"麦蕊 K 线时间无法解析：code={code} row={row!r} ({exc})") from None
    if time is None:
        log.debug("麦蕊 %s 线周期内无交易日，按缺口丢弃：code=%s time=%s",
                  k_type.name, code, row.get("t"))
        return None

    prices = {}
    for key in ("o", "h", "l", "c"):
        price = _price(row, key)
        if price is None:
            log.warning("麦蕊 K 线价格缺失或非正，跳过：code=%s time=%s row=%s",
                        code, row.get("t"), row)
            return None
        prices[key] = price

    item = {
        DATA_FIELD.FIELD_TIME: time,
        DATA_FIELD.FIELD_OPEN: prices["o"],
        DATA_FIELD.FIELD_HIGH: prices["h"],
        DATA_FIELD.FIELD_LOW: prices["l"],
        DATA_FIELD.FIELD_CLOSE: prices["c"],
    }
    if "v" in row:
        item[DATA_FIELD.FIELD_VOLUME] = _num(row["v"]) * _HANDS_TO_SHARES
    if "a" in row:
        item[DATA_FIELD.FIELD_TURNOVER] = _num(row["a"])
    _repair_ohlc(item)
    return item


class CMairui(CCommonStockApi):
    """麦蕊历史 K 线数据源（``/hsstock/history``）。"""

    #: 类级共享的 HTTP 客户端：并发请求共用同一限速器。
    _client: MairuiClient | None = None
    _client_licence: str | None = None
    #: 共享客户端的内层重试次数；灌数侧 do_init(retries=0) 统一交给外层退避。
    _client_retries: int = _DEFAULT_CLIENT_RETRIES
    #: 共享客户端的 QPS 上限（None = 用 MairuiClient 默认/环境变量）。
    _client_max_qps: float | None = None
    #: 客户端创建/替换串行化，避免多线程首次并发请求各建一个限速器。
    _client_lock = threading.RLock()

    def __init__(
        self,
        code,
        k_type=KL_TYPE.K_DAY,
        begin_date=None,
        end_date=None,
        autype=AUTYPE.QFQ,
        keep_suspended: bool = False,
    ):
        super(CMairui, self).__init__(code, k_type, begin_date, end_date, autype)
        #: 停牌 bar 是否保留。默认丢弃（停牌日是缺口）；置 True 时保留并入库，
        #: 供后续改为「保留 + 打标」使用（需同步核对量能判据对 volume=0 的假设）。
        self.keep_suspended = keep_suspended

    # ------------------------------------------------------------------ 数据
    def get_kl_data(self):
        """按时间升序 yield ``CKLine_Unit``。

        传输层/接口错误（``MairuiError``）上抛给调用方，由灌数侧重试/统计连续失败；
        行级问题（坏行、停牌、未走完周/月）仍失败开放（跳过该行）。

        过滤规则：

        - 停牌 bar：``sf=1`` 全级别丢弃；日线及以上 ``v=0`` 且 ``a=0`` 也视为停牌
          （分钟级零成交是真实 bar，不按「双 0」丢弃——controller Ruling）；
          ``keep_suspended=True`` 时保留；
        - 周线/月线在所属周期最后一个交易日收盘前不 yield（麦蕊会提前返回未走完的 bar）。
        """
        period = _PERIOD_MAP.get(self.k_type)
        if period is None:
            raise ValueError(f"MairuiAPI 不支持该级别：{self.k_type}")

        mcode = to_mairui_code(self.code)
        is_index = _is_index_code(self.code)
        dividend = _dividend_for(self.k_type, self.autype)
        licence = self._licence()
        client = self._client_for()

        params = {}
        begin = _format_bound(self.begin_date)
        end = _format_bound(self.end_date)
        if begin is not None:
            params["st"] = begin
        if end is not None:
            params["et"] = end

        if is_index:
            # 指数历史接口不带除权方式；指数本身也不复权。hsstock 对指数
            # 代码会按同号股票返回行情（sh.000001 → 平安银行），必须分流。
            path = f"/hsindex/history/{mcode}/{period}/{licence}"
        else:
            path = f"/hsstock/history/{mcode}/{period}/{dividend}/{licence}"
        try:
            rows = client.get(path, params)
        except MairuiError as exc:
            # 传输层/接口错误必须上抛：灌数侧（download_kl.fetch_with_retry）需要据此
            # 退避重试并统计连续失败；在此吞掉会让重试与批量中止机制变成死代码。
            # 行级问题（坏行/停牌/未走完）仍在下方逐行失败开放。
            log.warning("麦蕊取数失败：code=%s retryable=%s code=%s",
                        self.code, exc.retryable, exc.code)
            raise

        if not isinstance(rows, list):
            log.warning("麦蕊返回不是数组，失败开放：type=%s", type(rows).__name__)
            return

        # 周/月未走完过滤的基准交易日：只算一次；日历不可用时为 None（失败开放，不过滤）。
        as_of = None
        if self.k_type in (KL_TYPE.K_WEEK, KL_TYPE.K_MON):
            cal = _get_calendar()
            if cal is not None:
                as_of = _completed_session(cal)

        items = []
        for row in rows:
            if not self.keep_suspended and _is_suspended_row(row, self.k_type):
                log.debug("麦蕊停牌 bar 丢弃：code=%s time=%s", self.code, row.get("t"))
                continue
            if as_of is not None and _is_unfinished_period_bar(row.get("t"), self.k_type, as_of):
                log.debug("麦蕊 %s 线未走完，跳过：code=%s time=%s as_of=%s",
                          self.k_type.name, self.code, row.get("t"), as_of)
                continue
            item = _create_item_dict(row, self.code, k_type=self.k_type)
            if item is not None:
                items.append(item)

        # 过滤后几乎无数据时告警（只一次）：避免「全被过滤」被误读为数据源故障。
        if rows and len(items) * 2 < len(rows):
            _warn_once(
                ("bar_filter", self.code, self.k_type.name),
                "麦蕊 %s 线过滤后仅剩 %d/%d 根 bar（停牌/未走完被剔除）：code=%s，"
                "若长期为 0 请检查数据源返回",
                self.k_type.name, len(items), len(rows), self.code,
            )
        # 麦蕊文档称按交易时间升序返回，但 CChan 有单调性硬校验，这里仍显式排序。
        items.sort(key=lambda item: (
            item[DATA_FIELD.FIELD_TIME].year,
            item[DATA_FIELD.FIELD_TIME].month,
            item[DATA_FIELD.FIELD_TIME].day,
            item[DATA_FIELD.FIELD_TIME].hour,
            item[DATA_FIELD.FIELD_TIME].minute,
            item[DATA_FIELD.FIELD_TIME].second,
        ))
        for item in items:
            yield CKLine_Unit(item)

    def SetBasciInfo(self):
        """只按代码前缀判断是否个股，绝不发请求。"""
        self.name = None
        number, market = to_mairui_code(self.code).split(".")
        if market == "SH" and number.startswith("000"):
            self.is_stock = False      # 沪市 000xxx 为指数（如 sh.000001）
        elif market == "SZ" and number.startswith("399"):
            self.is_stock = False      # 深市 399xxx 为指数
        else:
            self.is_stock = True

    # ------------------------------------------------------------------ 生命周期
    @classmethod
    def do_init(cls, retries: int | None = None, max_qps: float | None = None):
        """从环境变量读取证书并建立共享客户端；缺失时抛清晰错误。

        ``retries``：内层重试次数（不含首次）。灌数侧传 0，只保留
        ``download_kl.fetch_with_retry`` 的外层退避与连续失败统计，避免内外
        两层叠成 4×4=16 次请求（I-5）。缺省保持 3。

        ``max_qps``：并发拉取时的全局限速；None 保持当前设置（首次则用
        ``MairuiClient`` 默认值 90 QPS 或 ``MAIRUI_MAX_QPS``）。
        """
        if retries is not None:
            cls._client_retries = max(0, int(retries))
        if max_qps is not None:
            cls._client_max_qps = max(0.0, float(max_qps))
        cls._client_for()

    @classmethod
    def relogin(cls) -> bool:
        """证书与重试设置未变时复用现有客户端，返回是否真正重建（I-5）。"""
        licence = cls._licence()
        client = cls._client
        if (
            client is not None
            and cls._client_licence == licence
            and client.retries == cls._client_retries
            and client.configured_max_qps == cls._client_max_qps
        ):
            return False
        cls._client = None
        cls._client_licence = None
        cls._client_for()
        return True

    @classmethod
    def do_close(cls):
        """释放共享客户端（requests.Session 无需显式登出），恢复默认重试次数。"""
        with cls._client_lock:
            cls._client = None
            cls._client_licence = None
            cls._client_retries = _DEFAULT_CLIENT_RETRIES
            cls._client_max_qps = None

    # ------------------------------------------------------------------ 证书
    @classmethod
    def _licence(cls) -> str:
        licence = os.environ.get(_LICENCE_ENV, "").strip()
        if not licence:
            raise RuntimeError(
                f"麦蕊数据源需要环境变量 {_LICENCE_ENV}（证书），当前未设置"
            )
        return licence

    @classmethod
    def _client_for(cls) -> MairuiClient:
        licence = cls._licence()
        with cls._client_lock:
            client = cls._client
            if (
                client is None
                or cls._client_licence != licence
                or client.retries != cls._client_retries
                or client.configured_max_qps != cls._client_max_qps
            ):
                client = MairuiClient(
                    licence,
                    retries=cls._client_retries,
                    max_qps=cls._client_max_qps,
                )
                cls._client = client
                cls._client_licence = licence
            return client
