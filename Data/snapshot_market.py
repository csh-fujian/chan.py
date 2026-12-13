#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""收盘后每日市场快照采集：落 DuckDB ``market_daily``（Task 2.2）。

数据来源与口径（见 ``调研与需求分析/_raw/实测记录-phase2接口.md``）：

- 股池 ``/hslt/ztgc|dtgc|zbgc/{date}/{licence}``：家数 = **返回行数**，
  不是读行内字段；非交易日返回确定性 404，**不重试**；
- 连板高度 = 涨停池 ``lbc`` 的最大值；
- 封成比均值 = 涨停池 ∩ 股池逐股调 ``/hsstock/lup/limit/{code}/{licence}``，
  取当日 ``vr``（**百分数原值，不除 100**）的算术均值。
  🔴 **口径是「股池内涨停股封成比均值」，不是全市场**；单次采集逐股调用
  上限 200 次/日。该端点会偶发 upstream 404，单股失败重试 3 次；
- 同一批请求的逐股明细（涨停池/炸板池 + ``vr``/``fr``）落 ``limit_pool_daily``
  （Phase 4 Task 4.0）：**不新增 HTTP 调用**，只是把已拿到的行写进明细表；
- 全市场 ``/hsrl/ssjy/all/{licence}``：涨跌家数用 ``p`` vs ``yc`` 自算，
  并剔除 ``dm`` 首位属于 ``{5, 1}`` 的 ETF/LOF/可转债；成交额只对
  ``dm`` 首位属于 ``{0, 3, 6, 9}`` 的股票口径求和。

所有子项独立 ``try/except``：某项失败只把该列置 ``None``，整体不抛。

用法::

    MAIRUI_LICENCE=<证书> PYTHONPATH=. python Data/snapshot_market.py \\
        --date 2026-12-11 --dry-run
    MAIRUI_LICENCE=<证书> PYTHONPATH=. python Data/snapshot_market.py  # 最近交易日

非交易日（交易日历判定）直接返回：不发请求、不写行。日历不可用时退化为
「股池 404 → 不写行」。
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from typing import Iterable

import pandas as pd

# 允许直接运行本脚本（免 PYTHONPATH）
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from ChanAnalyse.DataAPI.DuckStore import DuckStore  # noqa: E402
from ChanAnalyse.DataAPI.KLineStore import DEFAULT_DB_PATH  # noqa: E402
from ChanAnalyse.DataAPI.mairui_client import MairuiClient  # noqa: E402
from ChanAnalyse.DataAPI.mairui_fields import (  # noqa: E402
    int_or_none,
    normalize_stock_code,
    num_or_none,
    trade_date_of,
)

log = logging.getLogger("snapshot_market")

_LICENCE_ENV = "MAIRUI_LICENCE"
_BEIJING_TZ = timezone(timedelta(hours=8))
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

#: 股票口径的代码首字符：深主板 0 / 创业板 3 / 沪主板 6 / 北交所 9。
_STOCK_PREFIX = frozenset({"0", "3", "6", "9"})

#: ``lup/limit`` 偶发 upstream 404，单股最多尝试次数（含首次）。
_LUP_MAX_ATTEMPTS = 3

#: 封成比逐股调用的每日上限（口径约束，见模块 docstring）。
_SEAL_CALL_LIMIT = 200

#: 缺失源的列（用于「日历不可用时是否写行」的退化判定）。
_CORE_COUNT_COLUMNS = ("limit_up_count", "limit_down_count", "broken_count")


# ---------------------------------------------------------------------------
# 取数
# ---------------------------------------------------------------------------
def _list_or_none(client, path: str, label: str) -> list | None:
    """调接口并返回数组；失败或响应非数组返回 ``None``（不抛）。"""
    try:
        data = client.get(path)
    except Exception as exc:  # 单项失败只丢该项
        log.warning("%s获取失败：%s", label, type(exc).__name__)
        return None
    if isinstance(data, list):
        return data
    log.warning("%s响应不是数组：%s", label, type(data).__name__)
    return None


def _seal_candidates(
    zt_rows: Iterable, codes: Iterable[str] | None
) -> list[tuple[str, str]]:
    """涨停池中可参与封成比计算的股票（去重、按股池过滤、保持涨停池顺序）。

    返回 ``[(归一代码, 6 位裸代码), ...]``，最多 ``_SEAL_CALL_LIMIT`` 只。
    ``codes`` 为 ``None`` 表示不额外过滤（用涨停池全部）。
    """
    wanted: set[str] | None = None
    if codes is not None:
        wanted = {normalize_stock_code(code) for code in codes}
        wanted.discard(None)

    seen: set[str] = set()
    result: list[tuple[str, str]] = []
    for row in zt_rows:
        if not isinstance(row, dict):
            continue
        normalized = normalize_stock_code(row.get("dm"))
        if normalized is None or normalized in seen:
            continue
        if wanted is not None and normalized not in wanted:
            continue
        seen.add(normalized)
        result.append((normalized, normalized.split(".", 1)[1]))
        if len(result) >= _SEAL_CALL_LIMIT:
            break
    return result


def _fetch_seal_metrics(
    client, bare_code: str, trade_date: str, licence: str
) -> dict | None:
    """取单股当日的封成比 ``vr`` / 封流比 ``fr``；无当日记录返回 ``None``。

    与股池 404 不同，``lup/limit`` 的 404 是 upstream 偶发抽风，必须重试。
    只有 ``dr`` 缺省或为 1（涨停）时才认这两个值：``dr=0/2`` 的行是同日
    无涨停/跌停的占位（``vr``/``fr`` 常为 0），不能当封成比写库。
    """
    path = f"/hsstock/lup/limit/{bare_code}/{licence}"
    for attempt in range(1, _LUP_MAX_ATTEMPTS + 1):
        try:
            data = client.get(path)
        except Exception as exc:
            log.warning(
                "lup/limit %s 第 %d/%d 次失败：%s",
                bare_code,
                attempt,
                _LUP_MAX_ATTEMPTS,
                type(exc).__name__,
            )
            continue
        if not isinstance(data, list):
            return None
        for item in data:
            if not isinstance(item, dict):
                continue
            if trade_date_of(item.get("t")) != trade_date:
                continue
            direction = int_or_none(item.get("dr"))
            if direction is not None and direction != 1:
                continue
            return {
                "seal_ratio": num_or_none(item.get("vr")),
                "seal_flow_ratio": num_or_none(item.get("fr")),
            }
        return None
    return None


#: 股池 ``hy`` 及文档重复导致的 ``hy2`` / ``hy_2`` 等变体。
_HY_KEY_RE = re.compile(r"^hy(?:\d+|_.*)?$", re.IGNORECASE)


def _industry_of(row: dict, *, label: str = "") -> str | None:
    """取股池行的行业（``hy``），**第一个非空值**；多个不同值时记 warning。

    文档把 ``hy`` 重复写了 6 次（``_raw/hsdata.txt``）。标准 JSON 解析会
    折叠同名键，但为防上游改成 ``hy2``/``hy_3`` 等形态，这里按出现顺序
    扫一遍所有 ``hy*`` 键，取第一个非空字符串。
    """
    values: list[str] = []
    for key, value in row.items():
        if not isinstance(key, str) or not _HY_KEY_RE.match(key):
            continue
        text = str(value).strip() if value is not None else ""
        if text:
            values.append(text)
    if len(set(values)) > 1:
        log.warning("%s 出现多个不同的 hy 值 %s，取第一个", label or "股池行", values)
    return values[0] if values else None



# ---------------------------------------------------------------------------
# 采集（纯函数式）
# ---------------------------------------------------------------------------
def _pool_detail_rows(
    trade_date: str,
    zt_rows: list | None,
    zb_rows: list | None,
    seal_metrics: dict[str, dict],
    collected_at: str,
) -> list[dict]:
    """把涨停池/炸板池的逐行明细转成 ``limit_pool_daily`` 行。

    - 代码统一为项目格式（``normalize_stock_code``），无法识别时跳过并告警；
    - ``(trade_date, code)`` 是主键：同一代码重复出现时保留第一行；
    - ``seal_ratio`` / ``seal_flow_ratio`` 只对涨停池且在 ``seal_metrics``
      里的股票有值（炸板股/未请求的股票显式 ``None``）。
    """
    rows: dict[str, dict] = {}
    for pool, pool_rows in (("limit_up", zt_rows), ("broken", zb_rows)):
        for item in pool_rows or []:
            if not isinstance(item, dict):
                continue
            code = normalize_stock_code(item.get("dm"))
            if code is None:
                log.warning("%s 池的代码无法识别，跳过：%r", pool, item.get("dm"))
                continue
            if code in rows:
                log.warning("%s 在 %s 池重复出现，保留第一行", code, pool)
                continue
            metrics = seal_metrics.get(code, {}) if pool == "limit_up" else {}
            rows[code] = {
                "trade_date": trade_date,
                "code": code,
                "name": (str(item.get("mc")).strip() or None)
                if item.get("mc") is not None
                else None,
                "industry": _industry_of(item, label=code),
                "pool": pool,
                "change_pct": num_or_none(item.get("zf")),
                "turnover": num_or_none(item.get("cje")),
                "streak": int_or_none(item.get("lbc")),
                "broken_count": int_or_none(item.get("zbc")),
                "seal_amount": num_or_none(item.get("zj")),
                "seal_ratio": metrics.get("seal_ratio"),
                "seal_flow_ratio": metrics.get("seal_flow_ratio"),
                "source": "mairui",
                "collected_at": collected_at,
            }
    return list(rows.values())


def collect_market_daily(
    client,
    trade_date: str,
    *,
    codes: Iterable[str] | None = None,
    licence: str | None = None,
    include_live_market: bool = True,
) -> dict:
    """只返回 ``market_daily`` 行（``collect_market_snapshot`` 的兼容包装）。"""
    row, _ = collect_market_snapshot(
        client,
        trade_date,
        codes=codes,
        licence=licence,
        include_live_market=include_live_market,
    )
    return row


def collect_market_snapshot(
    client,
    trade_date: str,
    *,
    codes: Iterable[str] | None = None,
    licence: str | None = None,
    include_live_market: bool = True,
) -> tuple[dict, list[dict]]:
    """采集 ``trade_date`` 的市场快照与涨停池明细。

    返回 ``(market_row, detail_rows)``：前者是一行 ``market_daily``，后者是
    ``limit_pool_daily`` 的逐股明细。两者来自**同一批 HTTP 响应**，不重复
    请求（Task 4.0 的硬约束）。

    :param client: 具备 ``get(path)`` 的麦蕊客户端（测试可注入 fake）。
    :param trade_date: 交易日 ``YYYY-MM-DD``；股池接口路径直接使用。
    :param codes: 可选股池清单，用于把封成比逐股调用限制在「涨停池 ∩ 股池」；
        ``None`` 表示用涨停池全部（仍受 200 次/日上限约束）。
    :param licence: 麦蕊证书；缺省读环境变量 ``MAIRUI_LICENCE``。

    每个子项独立失败：取不到（含上游 404/异常）的列一律 ``None``，绝不用 0
    冒充（0 与「没取到」在质量门里语义不同）。
    """
    licence = (licence or os.environ.get(_LICENCE_ENV, "")).strip()
    row: dict = {
        "trade_date": trade_date,
        "limit_up_count": None,
        "limit_down_count": None,
        "broken_count": None,
        "broken_rate": None,
        "max_streak": None,
        "seal_ratio_mean": None,
        "turnover_total": None,
        "up_count": None,
        "down_count": None,
        "flat_count": None,
        "source": "mairui",
        "collected_at": datetime.now(_BEIJING_TZ).isoformat(timespec="seconds"),
    }

    zt_rows = _list_or_none(
        client, f"/hslt/ztgc/{trade_date}/{licence}", "涨停池"
    )
    dt_rows = _list_or_none(
        client, f"/hslt/dtgc/{trade_date}/{licence}", "跌停池"
    )
    zb_rows = _list_or_none(
        client, f"/hslt/zbgc/{trade_date}/{licence}", "炸板池"
    )

    if zt_rows is not None:
        row["limit_up_count"] = len(zt_rows)
        streaks = [
            int_or_none(item.get("lbc"))
            for item in zt_rows
            if isinstance(item, dict)
        ]
        streaks = [streak for streak in streaks if streak is not None]
        row["max_streak"] = max(streaks) if streaks else None

    if dt_rows is not None:
        row["limit_down_count"] = len(dt_rows)

    if zb_rows is not None:
        row["broken_count"] = len(zb_rows)

    if row["limit_up_count"] is not None and row["broken_count"] is not None:
        denominator = row["limit_up_count"] + row["broken_count"]
        row["broken_rate"] = (
            row["broken_count"] / denominator if denominator else None
        )

    # 封成比：涨停池 ∩ 股池，逐股取当日 vr/fr（同一批请求同时供明细表使用）。
    candidates = _seal_candidates(zt_rows or [], codes)
    seal_metrics: dict[str, dict] = {}
    vr_values = []
    for code, bare in candidates:
        metrics = _fetch_seal_metrics(client, bare, trade_date, licence)
        if metrics is None:
            continue
        seal_metrics[code] = metrics
        if metrics.get("seal_ratio") is not None:
            vr_values.append(metrics["seal_ratio"])
    if vr_values:
        row["seal_ratio_mean"] = sum(vr_values) / len(vr_values)

    # 全市场：股票口径自算涨跌家数与成交额。
    # 关键：只有真的取到有效值才写数值；「接口成功但字段全缺 / 股票被过滤光」
    # 时保持 None（0 会被 Phase 3 当成「全市场 0 家上涨」）。
    # 回补历史时传 include_live_market=False：该接口既无日期参数（只用当日），
    # 又有 1 次/分钟限流（回补 120 天会卡 2 小时）。
    all_rows = (
        _list_or_none(client, f"/hsrl/ssjy/all/{licence}", "全市场快照")
        if include_live_market
        else None
    )
    if all_rows is not None:
        # 全市场快照**没有日期参数**，永远返回服务端最新交易日截面。
        # 回补历史时必须丢弃，否则会把「今天」的涨跌家数/成交额盖到每一天
        # （实测：回补 12-10 与 12-11 得到完全相同的 2945/2495/182）。
        snapshot_days = {
            trade_date_of(item.get("t"))
            for item in all_rows
            if isinstance(item, dict)
        }
        snapshot_days.discard(None)
        if snapshot_days and trade_date not in snapshot_days:
            log.warning(
                "全市场快照日期 %s 与目标日 %s 不符，跳过全市场字段（历史不可回补）",
                sorted(snapshot_days)[:3],
                trade_date,
            )
            all_rows = None
    if all_rows is not None:
        stock_rows = [
            item
            for item in all_rows
            if isinstance(item, dict)
            and str(item.get("dm") or "")[:1] in _STOCK_PREFIX
        ]
        turnover = 0.0
        amount_seen = False
        up = down = flat = 0
        price_seen = False
        for item in stock_rows:
            amount = num_or_none(item.get("cje"))
            if amount is not None:
                turnover += amount
                amount_seen = True
            price = num_or_none(item.get("p"))
            prev_close = num_or_none(item.get("yc"))
            # 用 `not` 而不是 `is None`：停牌股 `p` 实测可能为 0（§2.9 有 4% 零值），
            # 0 价不能算「下跌」，否则全市场下跌家数被停牌股灌水。成交额仍按
            # `cje` 计入 turnover_total，不受此判断影响。
            if not price or not prev_close:
                continue
            price_seen = True
            if price > prev_close:
                up += 1
            elif price < prev_close:
                down += 1
            else:
                flat += 1
        if amount_seen:
            row["turnover_total"] = turnover
        if price_seen:
            row["up_count"] = up
            row["down_count"] = down
            row["flat_count"] = flat

    detail_rows = _pool_detail_rows(
        trade_date,
        zt_rows,
        zb_rows,
        seal_metrics,
        row["collected_at"],
    )
    return row, detail_rows


# ---------------------------------------------------------------------------
# 交易日历与落库
# ---------------------------------------------------------------------------
def is_session_day(trade_date: str) -> bool | None:
    """``trade_date`` 是否交易日；日历不可用返回 ``None``（失败开放）。"""
    try:
        from ChanAnalyse.DataAPI.IngestUtil import get_calendar

        calendar = get_calendar()
        if calendar is None:
            return None
        return bool(calendar.is_session(trade_date))
    except Exception as exc:
        log.warning("交易日历不可用（失败开放）：%s", type(exc).__name__)
        return None


def _default_trade_date() -> str:
    """最近交易日：优先交易日历，取不到时退回今天（北京时间）。"""
    today = datetime.now(_BEIJING_TZ).date()
    try:
        from ChanAnalyse.DataAPI.IngestUtil import get_calendar

        calendar = get_calendar()
        if calendar is not None:
            session = calendar.date_to_session(
                pd.Timestamp(today), direction="previous"
            )
            return session.strftime("%Y-%m-%d")
    except Exception as exc:
        log.warning("最近交易日解析失败，退回今天：%s", type(exc).__name__)
    return today.isoformat()


def _load_codes(path: str) -> list[str]:
    """读取股池清单（每行一个代码，忽略空行与 ``#`` 注释）。"""
    codes: list[str] = []
    with open(path, encoding="utf-8") as handle:
        for line in handle:
            text = line.strip()
            if not text or text.startswith("#"):
                continue
            codes.append(text)
    return codes


def upsert_market_daily(db_path: str, row: dict) -> int:
    """把一行快照幂等写入 ``market_daily``（按 ``trade_date`` 覆盖）。"""
    with DuckStore(db_path) as store:
        return store.upsert("market_daily", pd.DataFrame([row]))


def upsert_limit_pool_daily(db_path: str, rows: list[dict]) -> int:
    """把涨停/炸板逐股明细幂等写入 ``limit_pool_daily``（按主键覆盖）。"""
    if not rows:
        return 0
    with DuckStore(db_path) as store:
        return store.upsert("limit_pool_daily", pd.DataFrame(rows))


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="采集每日市场快照并落库 market_daily"
    )
    parser.add_argument(
        "--date",
        default=None,
        help="交易日 YYYY-MM-DD（默认最近交易日）",
    )
    parser.add_argument(
        "--db-path", default=DEFAULT_DB_PATH, help="DuckDB 库路径"
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="只打印 JSON，不落库"
    )
    parser.add_argument(
        "--codes-file",
        default=None,
        help="股池清单文件（每行一个代码，用于封成比逐股过滤）",
    )
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    licence = (os.environ.get(_LICENCE_ENV) or "").strip()
    if not licence:
        print(
            f"错误：未设置环境变量 {_LICENCE_ENV}，无法采集麦蕊数据。",
            file=sys.stderr,
        )
        return 2

    trade_date = args.date or _default_trade_date()
    if not _DATE_RE.match(trade_date):
        print(
            f"错误：--date 需要 YYYY-MM-DD，收到 {trade_date!r}",
            file=sys.stderr,
        )
        return 2

    session = is_session_day(trade_date)
    if session is False:
        log.info("%s 非交易日，不采集也不写库", trade_date)
        return 0

    codes = _load_codes(args.codes_file) if args.codes_file else None
    client = MairuiClient(licence)
    row, detail_rows = collect_market_snapshot(
        client, trade_date, codes=codes, licence=licence
    )

    # 交易日历不可用时退化为「股池 404 → 不写行」：三个核心计数全缺说明
    # 股池端点没数据（大概率非交易日），此时不落一行空值。
    if session is None and all(
        row[column] is None for column in _CORE_COUNT_COLUMNS
    ):
        log.warning(
            "%s 交易日历不可用且股池无数据（疑似非交易日），不写库",
            trade_date,
        )
        return 0

    if args.dry_run:
        print(
            json.dumps(
                {"market_daily": row, "limit_pool_daily": detail_rows},
                ensure_ascii=False,
                indent=2,
                default=str,
            )
        )
        return 0

    written = upsert_market_daily(args.db_path, row)
    detail_written = upsert_limit_pool_daily(args.db_path, detail_rows)
    print(
        f"market_daily {trade_date}: 已写入 {written} 行；"
        f"limit_pool_daily: {detail_written} 行 → {args.db_path}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
