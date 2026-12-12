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
  日历不可用时失败开放（保留原始日期 + warning）；
- ``SetBasciInfo`` 绝不联网（基类 ``__init__`` 末尾无条件调用，且每个级别一个实例）。
"""

from __future__ import annotations

import datetime
import logging
import os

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
_DIVIDEND_MAP = {
    AUTYPE.QFQ: "f",
    AUTYPE.HFQ: "b",
    AUTYPE.NONE: "n",
}

_MARKETS = frozenset({"SH", "SZ", "BJ"})

#: 证书只从环境变量读取，绝不落代码/日志。
_LICENCE_ENV = "MAIRUI_LICENCE"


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


def _get_calendar():
    """懒加载并缓存 XSHG 交易日历；不可用时返回 ``None``（失败开放）。

    加载失败的详细原因留给 :func:`normalize_bar_time` 在真正需要归一时告警，
    这样没有周/月线请求的进程不会产生无关 warning。
    """
    global _calendar, _calendar_loaded, _calendar_error
    if not _calendar_loaded:
        _calendar_loaded = True
        try:
            import exchange_calendars as xcals

            _calendar = xcals.get_calendar(_CALENDAR_NAME)
        except Exception as exc:  # 缺少可选依赖或日历加载失败
            _calendar = None
            _calendar_error = f"{type(exc).__name__}: {exc}"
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
    time_key」，周期尚未走完时回退上一周期；这里只做历史 bar 的时间归一，
    麦蕊只返回已走完的周/月，因此总是取原始日期所在周期的最后一个交易日，
    周期是否走完由调用方（T6 的未走完过滤）负责。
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


def normalize_bar_time(t_raw: str, k_type: KL_TYPE) -> CTime:
    """把麦蕊 ``t`` 归一为项目约定的 time_key 语义。

    - 日线及以上：``00:00:00`` + ``auto=True``（读回落在当日 23:59，成为分钟线父级）；
    - 分钟线：保留原始收盘时刻，``auto=False``；
    - 周线/月线：麦蕊标自然周周日 / 自然月末，统一映射到该周/月最后一个交易日。
      日历不可用、日期超出日历覆盖范围（如 XSHG 仅预计算到某年年底）或该周期
      内无交易日时保留原日期（失败开放），并给出带覆盖边界的 warning。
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
    elif first is not None and period.end_time.date() < first:
        _warn_once(
            ("calendar_coverage_before", k_type),
            "%s 交易日历仅覆盖自 %s，%s 线 %s 及之前未归一（失败开放，保留原始日期）",
            _CALENDAR_NAME, first, k_type.name, day,
        )
    else:
        _warn_once(
            ("calendar_empty_period", k_type, period),
            "%s 周期内无交易日，%s 线保留原始日期 %s（失败开放）",
            period, k_type.name, day,
        )
    return time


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


def _create_item_dict(row: dict, code: str, *, k_type: KL_TYPE) -> dict | None:
    """麦蕊一行 K 线 → ``CKLine_Unit`` 构造字典（pc/sf 不映射）。

    价格字段缺失或非正数时返回 ``None``（该行由调用方跳过并记 warning）；
    四价齐全且为正、仅 high/low 关系不对时，才进入 ``_repair_ohlc``。
    """
    if "t" not in row:
        raise ValueError(f"麦蕊 K 线缺少时间字段 t：code={code} row={row!r}")
    try:
        time = normalize_bar_time(row["t"], k_type)
    except ValueError as exc:
        raise ValueError(f"麦蕊 K 线时间无法解析：code={code} row={row!r} ({exc})") from None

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
        item[DATA_FIELD.FIELD_VOLUME] = _num(row["v"])
    if "a" in row:
        item[DATA_FIELD.FIELD_TURNOVER] = _num(row["a"])
    _repair_ohlc(item)
    return item


class CMairui(CCommonStockApi):
    """麦蕊历史 K 线数据源（``/hsstock/history``）。"""

    #: 类级共享的 HTTP 客户端：多个级别的顺序请求共用同一限速状态。
    _client: MairuiClient | None = None
    _client_licence: str | None = None

    def __init__(
        self,
        code,
        k_type=KL_TYPE.K_DAY,
        begin_date=None,
        end_date=None,
        autype=AUTYPE.QFQ,
    ):
        super(CMairui, self).__init__(code, k_type, begin_date, end_date, autype)

    # ------------------------------------------------------------------ 数据
    def get_kl_data(self):
        """按时间升序 yield ``CKLine_Unit``；取数失败时失败开放（yield 空）。"""
        period = _PERIOD_MAP.get(self.k_type)
        if period is None:
            raise ValueError(f"MairuiAPI 不支持该级别：{self.k_type}")

        mcode = to_mairui_code(self.code)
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

        path = f"/hsstock/history/{mcode}/{period}/{dividend}/{licence}"
        try:
            rows = client.get(path, params)
        except MairuiError as exc:
            log.warning("麦蕊取数失败开放：code=%s retryable=%s (%s)",
                        exc.code, exc.retryable, type(self).__name__)
            return

        if not isinstance(rows, list):
            log.warning("麦蕊返回不是数组，失败开放：type=%s", type(rows).__name__)
            return

        items = []
        for row in rows:
            item = _create_item_dict(row, self.code, k_type=self.k_type)
            if item is not None:
                items.append(item)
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
    def do_init(cls):
        """从环境变量读取证书并建立共享客户端；缺失时抛清晰错误。"""
        cls._client_for()

    @classmethod
    def do_close(cls):
        """释放共享客户端（requests.Session 无需显式登出）。"""
        cls._client = None
        cls._client_licence = None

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
        if cls._client is None or cls._client_licence != licence:
            cls._client = MairuiClient(licence)
            cls._client_licence = licence
        return cls._client
