# -*- coding: utf-8 -*-
"""东财板块 K 线采集与归一。

东财 ``push2his.eastmoney.com/api/qt/stock/kline/get`` 以 ``secid=90.{BK码}``
返回板块指数 K 线。响应里的 ``data.klines`` 是逗号分隔字符串数组，字段顺序
**不是 OHLC**：

    日期, 开盘, 收盘, 最高, 最低, 成交量, 成交额, 振幅, 涨跌幅, 涨跌额, 换手率

即**收盘在第 3 位**（下标 2）。按「日期,开,高,低,收」的直觉解析会把收盘当
最高/最低，静默算错，因此本模块严格**按位置**解析并配有逐字段断言测试。

时间归一（写进 ``kline`` 表前）：

- 日线（``klt=101``）、周线（``102``）、月线（``103``）返回纯日期 → 补
  ``00:00:00``（``KLineStore.str_to_ctime`` 要求完整时间串，缺秒会抛
  ``ValueError``）；周线东财已标周五，日期不改。
- 分钟线（``5/15/30/60``）返回 ``YYYY-MM-DD HH:MM``，补 ``:00`` 但不改时刻
  （末根仍是 ``15:00``，与项目约定一致）。
- **周线/月线在周期未走完时就会返回**（东财与 BaoStock 相反）：周线会带着该周
  预期的周五日期、但只含周内已有交易日的数据（周三采集就会出现一根标着未来
  周五的未完成 bar）；月线带着当月当前日。落库前用交易日历判断该 bar 所属
  周/月的最后交易日是否已到，**未走完的周/月 bar 不落**。
- 判断复用 ``IngestUtil.expected_latest_time_key``（只读调用，不修改它），它
  给出「截至 now 已走完的最后一个周/月」；日历不可用时**失败开放**：保留该
  bar 并记 warning（宁可保留也不静默丢数据）。

所有 HTTP 请求都经由 :class:`WebAPI.data.providers.eastmoney_client.EastmoneyClient`
（强制 IPv4、最小间隔 2s、串行、指数退避）。

用法::

    python Data/eastmoney_kline.py --codes BK0995 --klt 101 --beg 20200101
    python Data/eastmoney_kline.py --codes BK0995 BK0812 --klt 101 \
        --beg 20200101 --db-path Data/kl_store.duckdb --max-sectors 2
"""

from __future__ import annotations

import argparse
import logging
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from ChanAnalyse.DataAPI.sector_code import (
    normalize_sector_code as _normalize_sector_code,
    sector_kline_code,
)
from WebAPI.data.providers.eastmoney_client import EastmoneyClient, EastmoneyError

log = logging.getLogger("eastmoney_kline")

KLINE_URL = "https://push2his.eastmoney.com/api/qt/stock/kline/get"

# klt → 项目 kl_type 名称（与 CEnum.KL_TYPE 的 .name 一致）。
KLT_TO_KL_TYPE = {
    5: "K_5M",
    15: "K_15M",
    30: "K_30M",
    60: "K_60M",
    101: "K_DAY",
    102: "K_WEEK",
    103: "K_MON",
}

# 板块指数无复权概念。
SECTOR_AUTYPE = "NONE"
SECTOR_SOURCE = "eastmoney"
# 板块行在 kline 表的独立 code 空间（与个股 sz./sh. 隔离）。
SECTOR_CODE_PREFIX = "bk."
# 东财 K 线成交量单位为「手（100 股）」，库内统一存「股」。
_HANDS_TO_SHARES = 100

_FIELDS1 = "f1,f2,f3,f4,f5,f6"
_FIELDS2 = "f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61"

# 「参数未传入」哨兵：与显式 calendar=None（失败开放）区分。
_UNSET = object()

# 收盘集合竞价后的收盘时刻（分钟数）。
_CLOSE_MINUTES = 15 * 60


#: 北京时间偏移（东财/交易所口径；主机可能是 UTC）。
_BEIJING_TZ = timezone(timedelta(hours=8))


def _beijing_now() -> datetime:
    """当前北京时间（naive，便于与 ``datetime.now()`` 的调用方兼容）。"""
    return datetime.now(_BEIJING_TZ).replace(tzinfo=None)


# 归一逻辑唯一实现在 ``DataAPI.sector_code``（第二轮 review M3：这里与
# sector_chan_service 曾各写一份，其中一份不 upper）。保留同名导出供既有调用。
normalize_sector_code = _normalize_sector_code
sector_row_code = sector_kline_code


def normalize_time_key(raw: str) -> str:
    """把东财的时间串补成 ``YYYY-MM-DD HH:MM:SS``。

    - 纯日期 ``2026-12-11`` → ``2026-12-11 00:00:00``（日/周/月线）；
    - ``2026-12-11 15:00`` → ``2026-12-11 15:00:00``（分钟线，时刻不变）；
    - 已含秒的串原样返回。
    """
    s = str(raw).strip()
    if " " not in s:
        return s + " 00:00:00"
    date_part, clock = s.split(" ", 1)
    if clock.count(":") == 1:
        return f"{date_part} {clock}:00"
    return s


def _to_float(value) -> float | None:
    """解析数值；空串 / ``-`` / ``None`` 返回 ``None``。"""
    if value is None:
        return None
    text = str(value).strip()
    if text in ("", "-", "--"):
        return None
    try:
        return float(text)
    except ValueError:
        return None


def parse_kline_row(raw: str) -> dict:
    """按位置解析一行东财 K 线，返回项目列名。

    ``raw`` 形如 ``"2026-12-11,1372.91,1374.01,1400.36,1347.75,41358751,..."``。
    下标：0 日期、1 开盘、**2 收盘**、3 最高、4 最低、5 成交量（手 → 乘 100
    换算为股）、6 成交额、10 换手率（其余振幅/涨跌幅/涨跌额不落库）。
    """
    parts = str(raw).split(",")
    if len(parts) < 7:
        raise ValueError(f"东财 K 线字段不足（{len(parts)} 个）：{raw!r}")

    open_ = _to_float(parts[1])
    close = _to_float(parts[2])
    high = _to_float(parts[3])
    low = _to_float(parts[4])
    if None in (open_, close, high, low):
        raise ValueError(f"东财 K 线 OHLC 无法解析：{raw!r}")

    volume_hands = _to_float(parts[5])
    return {
        "time_key": normalize_time_key(parts[0]),
        "open": open_,
        "high": high,
        "low": low,
        "close": close,
        "volume": None if volume_hands is None else volume_hands * _HANDS_TO_SHARES,
        "turnover": _to_float(parts[6]),
        "turnover_rate": _to_float(parts[10]) if len(parts) > 10 else None,
    }


def _session_dates(cal) -> list[date] | None:
    """把日历的 ``sessions`` 统一成 ``datetime.date`` 列表；取不到时返回 ``None``。

    兼容 ``exchange_calendars``（pandas ``Timestamp`` 索引）、项目日历以及测试
    替身里的 ``datetime.date`` / ``"YYYY-MM-DD"`` 字符串。
    """
    try:
        sessions = cal.sessions
    except AttributeError:
        return None

    out: list[date] = []
    for ts in sessions:
        if isinstance(ts, datetime):
            out.append(ts.date())
        elif isinstance(ts, date):
            out.append(ts)
        else:
            method = getattr(ts, "date", None)
            if callable(method):
                out.append(method())
            else:
                out.append(date.fromisoformat(str(ts)[:10]))
    return out


def _label_date(time_key) -> date | None:
    """把 bar 的 ``time_key`` 前 10 位解析成日期；失败返回 ``None``。"""
    try:
        return date.fromisoformat(str(time_key)[:10])
    except (TypeError, ValueError):
        return None


def _week_key(day: date) -> tuple[int, int]:
    """日期所属的 ISO 周 ``(iso_year, iso_week)``（周一至周日）。"""
    iso = day.isocalendar()
    return (iso.year, iso.week)


def _month_last_session(cal, day: date) -> date | None:
    """``day`` 所在自然月的最后一个交易日；取不到时返回 ``None``。"""
    days = _session_dates(cal)
    if days is None:
        return None
    in_month = [d for d in days if d.year == day.year and d.month == day.month]
    return max(in_month) if in_month else None


def _week_last_session(cal, day: date) -> date | None:
    """``day`` 所在 ISO 周的最后一个交易日；取不到时返回 ``None``。"""
    days = _session_dates(cal)
    if days is None:
        return None
    key = _week_key(day)
    in_week = [d for d in days if _week_key(d) == key]
    return max(in_week) if in_week else None


def _completed_session(cal, now: datetime | None = None) -> date | None:
    """截至 ``now`` 已完整收盘的最后一个交易日；无法判定时返回 ``None``。

    只依赖日历的 ``sessions`` 属性（exchange_calendars / 项目日历均具备）：
    当日 15:00 前退回上一交易日，非交易日同样取此前最近的交易日。
    """
    if now is None:
        now = _beijing_now()
    all_days = _session_dates(cal)
    if not all_days:
        return None

    today = now.date()
    prior = [d for d in all_days if d <= today]
    if not prior:
        return None
    if prior[-1] == today and now.hour * 60 + now.minute < _CLOSE_MINUTES:
        prior = prior[:-1]
    return prior[-1] if prior else None


def _latest_completed_week_from_sessions(cal, now: datetime | None = None):
    """仅用 ``cal.sessions`` 推算已走完的最后一个 ISO 周（``expected_latest_time_key`` 的兜底）。"""
    as_of = _completed_session(cal, now)
    if as_of is None:
        return None
    last = _week_last_session(cal, as_of)
    if last is not None and last > as_of:
        # as_of 所在周还没走完 → 取上一周最后一个交易日。
        key = _week_key(as_of)
        days = _session_dates(cal) or []
        prior = [d for d in days if _week_key(d) < key]
        if not prior:
            return None
        last = max(prior)
    return _week_key(last) if last is not None else None


def latest_completed_week(cal, now: datetime | None = None):
    """已走完的最后一个 ISO 周 ``(iso_year, iso_week)``；无法判定返回 ``None``。

    优先复用 ``IngestUtil.expected_latest_time_key(K_WEEK)``（只读调用）：
    ``lag_minutes=0``，因为这里过滤的是数据源**已经返回**的 bar，不涉及发布
    延迟。该函数不可用或返回 ``None`` 时，回退到仅依赖 ``cal.sessions`` 的
    本地判定（兼容只暴露 ``sessions`` 的测试替身日历）。
    """
    try:
        from ChanAnalyse.Common.CEnum import KL_TYPE
        from ChanAnalyse.DataAPI.IngestUtil import expected_latest_time_key

        latest = expected_latest_time_key(
            KL_TYPE.K_WEEK, cal=cal, now=now, lag_minutes=0
        )
    except Exception as exc:  # 日历/依赖不可用：回退本地判定
        log.debug("expected_latest_time_key 不可用，回退 sessions 判定：%s", exc)
        latest = None

    if latest:
        day = _label_date(latest)
        if day is not None:
            return _week_key(day)
    return _latest_completed_week_from_sessions(cal, now)


def is_unfinished_week(time_key: str, cal, now: datetime | None = None) -> bool:
    """该周线 bar 所属周是否尚未走完。

    周线在东财会带着该周**预期的周五日期**返回，即便只过了周三。判断依据是
    该 bar 标注日期所属 ISO 周是否晚于「已走完的最后一个周」；日历不可用时
    返回 ``False``（失败开放：保留）。
    """
    if cal is None:
        return False
    day = _label_date(time_key)
    if day is None:
        return False
    latest = latest_completed_week(cal, now)
    if latest is None:
        return False
    return _week_key(day) > latest


def is_unfinished_month(time_key: str, cal, as_of: date | None) -> bool:
    """该月线 bar 所属月是否尚未走完（``as_of`` 之后还有交易日）。

    日历或 ``as_of`` 不可用时返回 ``False``（失败开放：保留）。
    """
    if cal is None or as_of is None:
        return False
    day = _label_date(time_key)
    if day is None:
        return False
    last = _month_last_session(cal, day)
    return last is not None and last > as_of


def _filter_unfinished_week(rows: list[dict], cal, now):
    if cal is None:
        log.warning("交易日历不可用，无法判定周线是否走完，按失败开放保留")
        return rows
    latest = latest_completed_week(cal, now)
    if latest is None:
        log.warning("无法判定已走完的周，周线未走完过滤跳过（失败开放）")
        return rows

    kept: list[dict] = []
    for row in rows:
        day = _label_date(row.get("time_key"))
        if day is not None and _week_key(day) > latest:
            log.debug("东财周线未走完，跳过：%s", row.get("time_key"))
            continue
        kept.append(row)
    return kept


def _filter_unfinished_month(rows: list[dict], cal, now):
    """剔除未走完的月线；**日历不可用时丢弃而不是保留**。

    与周线不同，月线未走完时东财给的 ``time_key`` 是「当月当前日」（如
    ``2026-12-11``），走完后才变月末（``2026-12-31``）。若失败开放保留，
    两次运行会写出同月的两根主键不同的 ``K_MON``（一根不完整），且不完整的
    那根永远不会被覆盖。宁可缺一根月线，也不写不稳定键。
    """
    if cal is None:
        log.warning(
            "交易日历不可用，月线 time_key 不稳定（未走完=当月当前日）；"
            "为避免同月重复行，本次丢弃月线（%d 行）",
            len(rows),
        )
        return []
    as_of = _completed_session(cal, now)
    if as_of is None:
        log.warning(
            "无法判定已收盘交易日，月线 time_key 是否稳定未知；"
            "为避免同月重复行，本次丢弃月线（%d 行）",
            len(rows),
        )
        return []
    return [r for r in rows if not is_unfinished_month(r.get("time_key"), cal, as_of)]


def filter_unfinished_period(
    rows: list[dict],
    klt: int,
    cal,
    now: datetime | None = None,
) -> list[dict]:
    """过滤未走完的周/月线 bar；其它级别原样返回。

    东财在周/月未走完时就会返回该 bar：周线标着该周预期的周五、但只含周内已
    有交易日的数据；月线标着当月当前日。落库前必须剔除，否则会写入未来
    ``time_key`` 或不完整的周期数据。

    失败策略不同：周线 fail-open **保留**（周键是稳定周五，后续写入能覆盖）；
    月线 fail-closed **丢弃**（未走完的键是当月当前日，保留会与月末行并存）。
    """
    if klt == 102:
        return _filter_unfinished_week(rows, cal, now)
    if klt == 103:
        return _filter_unfinished_month(rows, cal, now)
    return rows


def get_calendar():
    """获取 A 股交易日历（失败开放返回 ``None``）。

    复用 ``IngestUtil.get_calendar``：优先麦蕊日历（落 PG），不可用时回退
    ``exchange_calendars`` 的 XSHG。仅在周/月线（``klt=102/103``）需要判定时调用。
    """
    try:
        from ChanAnalyse.DataAPI.IngestUtil import get_calendar as _get_calendar

        return _get_calendar()
    except Exception as exc:  # 日历依赖缺失/加载失败：失败开放
        log.warning("交易日历不可用：%s", exc)
        return None


def fetch_sector_kline(
    sector_code: str,
    klt: int,
    beg: str,
    end: str,
    *,
    client: EastmoneyClient | None = None,
    calendar=_UNSET,
    now: datetime | None = None,
) -> list[dict]:
    """拉取单个板块单一周期的 K 线，返回已归一的项目 K 线行。

    ``klt`` 取 5/15/30/60/101/102/103；``beg``/``end`` 为 ``YYYYMMDD``。
    响应 ``data`` 为空（板块无数据/代码无效）时返回空列表，不抛。

    ``calendar``/``now`` 仅用于月线未走完过滤，测试可显式传入以获得确定性。
    """
    klt = int(klt)
    if klt not in KLT_TO_KL_TYPE:
        raise ValueError(
            f"不支持的 klt：{klt}（可选：{sorted(KLT_TO_KL_TYPE)}）"
        )
    if client is None:
        client = EastmoneyClient()

    params = {
        "secid": f"90.{normalize_sector_code(sector_code)}",
        "fields1": _FIELDS1,
        "fields2": _FIELDS2,
        "klt": klt,
        "fqt": 1,
        "beg": str(beg),
        "end": str(end),
    }
    payload = client.get(KLINE_URL, params)

    data = payload.get("data") or {}
    klines = data.get("klines") or []
    if not isinstance(klines, list):
        log.warning("东财 K 线返回 klines 不是数组：%s", type(klines).__name__)
        return []

    rows: list[dict] = []
    for raw in klines:
        try:
            rows.append(parse_kline_row(raw))
        except ValueError as exc:
            log.warning("东财 K 线行解析失败，跳过：%s", exc)

    if klt in (102, 103) and rows:
        cal = calendar if calendar is not _UNSET else get_calendar()
        rows = filter_unfinished_period(rows, klt, cal, now)
    return rows


def fetch_sector_klines(
    codes: list[str],
    klt: int,
    beg: str,
    end: str,
    *,
    max_sectors: int | None = None,
    client: EastmoneyClient | None = None,
    calendar=_UNSET,
    now: datetime | None = None,
) -> dict[str, list[dict]]:
    """批量拉取多个板块的同一周期 K 线，返回 ``{板块码: [行]}``。

    ``max_sectors`` 限制本次实际请求的板块数（调用量预算：每板块一次请求、
    间隔 ≥ 2s）。所有板块共用一个客户端，保证串行与控频；单个板块失败只记
    warning 并把该板块记为空列表，不影响其它板块（失败开放）。
    """
    if client is None:
        client = EastmoneyClient()

    selected = list(codes)
    if max_sectors is not None:
        selected = selected[: max(0, int(max_sectors))]

    cal = calendar
    if klt in (102, 103) and cal is _UNSET:
        cal = get_calendar()

    result: dict[str, list[dict]] = {}
    for code in selected:
        try:
            result[code] = fetch_sector_kline(
                code, klt, beg, end,
                client=client, calendar=cal, now=now,
            )
        except EastmoneyError as exc:
            log.warning("东财板块 K 线获取失败：code=%s klt=%s：%s", code, klt, exc)
            result[code] = []
    return result


def build_frame(rows: list[dict], sector_code: str, klt: int):
    """把归一行转成 ``KLineStore.upsert`` 用的 DataFrame。

    ``code='bk.{BK码}'``、``autype='NONE'``、``source='eastmoney'``；板块指数
    无复权概念，**绝不使用** ``autype_for()``（它对 ``K_DAY`` 返回 ``QFQ``）。
    """
    import pandas as pd

    kl_type = KLT_TO_KL_TYPE.get(int(klt))
    if kl_type is None:
        raise ValueError(f"不支持的 klt：{klt}")
    code = sector_row_code(sector_code)

    records = [
        {
            "code": code,
            "kl_type": kl_type,
            "autype": SECTOR_AUTYPE,
            "time_key": row["time_key"],
            "open": row["open"],
            "high": row["high"],
            "low": row["low"],
            "close": row["close"],
            "volume": row.get("volume"),
            "turnover": row.get("turnover"),
            "turnover_rate": row.get("turnover_rate"),
            "source": SECTOR_SOURCE,
        }
        for row in rows
    ]
    return pd.DataFrame(records)


def ingest_sector_kline(
    rows: list[dict],
    sector_code: str,
    klt: int,
    store,
    *,
    calendar=_UNSET,
    now: datetime | None = None,
) -> int:
    """把归一行幂等写入 ``kline`` 表（写模式 ``KLineStore``），返回写入行数。

    落库侧再执行一次「未走完的周/月线不落」断言：即使调用方漏过滤，也不会把
    未完成的周线（周五未来日期）或月线写进库。``KLineStore.upsert`` 的
    ``INSERT OR REPLACE`` 保证幂等。
    """
    klt = int(klt)
    if not rows:
        return 0
    if klt in (102, 103):
        cal = calendar if calendar is not _UNSET else get_calendar()
        rows = filter_unfinished_period(rows, klt, cal, now)
        if not rows:
            return 0
    valid = _drop_invalid_ohlc(rows, sector_code, klt)
    if not valid:
        return 0
    return store.upsert(build_frame(valid, sector_code, klt))


def _drop_invalid_ohlc(rows: list[dict], sector_code: str, klt: int) -> list[dict]:
    """剔除 OHLC 关系非法的行（与 ``IngestUtil.validate`` 同规则）。

    东财对停牌/异常日会给全 ``-`` 或 0 价：不拦会以 0 价入库并参与缠论计算。
    """
    kept: list[dict] = []
    dropped = 0
    for row in rows:
        o, h, lo, c = (
            row.get("open"), row.get("high"), row.get("low"), row.get("close")
        )
        ok = (
            None not in (o, h, lo, c)
            and min(o, h, lo, c) > 0
            and h >= max(o, c)
            and lo <= min(o, c)
            and h >= lo
        )
        if ok:
            kept.append(row)
        else:
            dropped += 1
    if dropped:
        log.warning(
            "东财板块 K 线剔除 OHLC 非法行：%s klt=%s 丢弃 %d / %d",
            normalize_sector_code(sector_code),
            klt,
            dropped,
            len(rows),
        )
    return kept


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="采集东财板块 K 线（可选落 DuckDB）")
    src = p.add_mutually_exclusive_group(required=True)
    src.add_argument("--codes", nargs="+",
                     help="板块码，如 BK0995（也接受 bk.BK0995）")
    src.add_argument("--codes-file",
                     help="板块列表文件：兼容 7.2 的 {\"sectors\":[{\"code\":..}]}、"
                          "裸码数组，或每行一个裸码")
    p.add_argument("--klt", type=int, default=101, choices=sorted(KLT_TO_KL_TYPE),
                   help="周期：5/15/30/60/101(日)/102(周)/103(月)，默认 101")
    p.add_argument("--beg", default="19900101", help="起始日期 YYYYMMDD")
    p.add_argument("--end", default=None,
                   help="结束日期 YYYYMMDD（默认今天）")
    p.add_argument("--max-sectors", type=int, default=None,
                   help="本次最多采集的板块数（调用量预算）")
    p.add_argument("--db-path", default=None,
                   help="DuckDB 库路径；给出时才落库（写模式）")
    p.add_argument("--min-interval", type=float, default=2.0,
                   help="请求最小间隔秒数（默认 2.0）")
    p.add_argument("--verbose", action="store_true", help="打印 DEBUG 日志")
    args = p.parse_args(argv)
    end = args.end or datetime.now().strftime("%Y%m%d")

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    codes = args.codes or _read_codes_file(args.codes_file)
    if not codes:
        log.error("未解析出任何板块码：%s", args.codes_file)
        return 1

    client = EastmoneyClient(min_interval=args.min_interval)
    # 月线需要交易日历判定未走完；只解析一次，取数与落库共用同一份。
    calendar = get_calendar() if args.klt in (102, 103) else None
    data = fetch_sector_klines(
        codes, args.klt, args.beg, end,
        max_sectors=args.max_sectors, client=client, calendar=calendar,
    )

    store = None
    if args.db_path:
        from ChanAnalyse.DataAPI.KLineStore import KLineStore

        store = KLineStore(args.db_path)

    try:
        for code, rows in data.items():
            written = 0
            if store is not None:
                written = ingest_sector_kline(
                    rows, code, args.klt, store, calendar=calendar,
                )
            span = ""
            if rows:
                span = f"{rows[0]['time_key']} ~ {rows[-1]['time_key']}"
            print(
                f"{normalize_sector_code(code)}\t{args.klt}\trows={len(rows)}"
                f"\twritten={written}\t{span}"
            )
    finally:
        if store is not None:
            store.close()

    # data 对失败板块也含空列表，不能只看它非空；按「至少一个板块取到行」判定。
    total_rows = sum(len(rows) for rows in data.values())
    if total_rows == 0:
        log.error("所有板块均未取到 K 线（%d 个）", len(data))
        return 1
    return 0


def _read_codes_file(path: str) -> list[str]:
    """读板块列表文件：``{"sectors":[{"code":...}]}`` / 裸码数组 / 每行一个裸码。"""
    import json

    text = Path(path).read_text(encoding="utf-8-sig")
    try:
        payload = json.loads(text)
    except ValueError:
        payload = None
    if isinstance(payload, dict) and isinstance(payload.get("sectors"), list):
        return [
            str(item.get("code"))
            for item in payload["sectors"]
            if isinstance(item, dict) and item.get("code")
        ]
    if isinstance(payload, list):
        return [
            str(item.get("code") if isinstance(item, dict) else item)
            for item in payload
            if (isinstance(item, dict) and item.get("code")) or isinstance(item, str)
        ]
    return [line.strip() for line in text.splitlines() if line.strip()]


if __name__ == "__main__":
    raise SystemExit(main())
