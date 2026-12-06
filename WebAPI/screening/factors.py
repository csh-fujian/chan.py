# ruff: noqa: BLE001
"""选股因子：一次 DuckDB 批量读日线 + 均线/量比/突破计算。

- ``load_bars`` 每个运行只做 **一次** 查询：``code IN (?, ...)`` 参数化，
  固定 ``K_DAY/QFQ``，以库内最新日线为锚回看 ``days`` 个交易日（按
  ``days * 2`` 日历日放宽取数，再按代码截取最后 ``days`` 根）。
- DuckDB 缺失/被独占/表结构异常统一返回 ``{}`` 并记一条 warning；选股
  不能因行情库暂不可用而抛出。
- 计算函数只接受序列/bar 列表，便于单测手算，不接触 store。
"""

from __future__ import annotations

import logging
import math
import os
from typing import Any

log = logging.getLogger("screening.factors")

# days 是交易日；转成日历日回看窗口时留一倍冗余（含周末/节假日）。
_CALENDAR_BUFFER = 2


def _connect():
    """只读打开 DuckDB；配置在调用时读取，便于测试 monkeypatch。"""
    from ..config import DUCKDB_PATH

    if not DUCKDB_PATH or not os.path.exists(DUCKDB_PATH):
        raise FileNotFoundError(DUCKDB_PATH)

    import duckdb

    return duckdb.connect(DUCKDB_PATH, read_only=True)


def _clean_codes(codes) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for code in codes or []:
        value = str(code or "").strip()
        if value and value not in seen:
            seen.add(value)
            out.append(value)
    return out


def load_bars(codes: list[str], days: int = 60) -> dict[str, list[dict]]:
    """批量取日线（升序），返回 ``{code: [bar, ...]}``。

    ``time_key`` 兼容 VARCHAR（生产库）与 TIMESTAMP（部分测试库）：先
    ``TRY_CAST`` 再比较锚点。bar 键：``date/open/high/low/close/volume/
    turnover/turnover_rate``。请求但无数据的代码不出现在结果中；任何异常
    返回 ``{}``。
    """
    requested = _clean_codes(codes)
    if not requested:
        return {}
    try:
        lookback_days = max(1, int(days or 60))
    except (TypeError, ValueError):
        lookback_days = 60

    placeholders = ", ".join("?" for _ in requested)
    # 生产库的 time_key 是 VARCHAR（'YYYY-MM-DD HH:MM:SS'），测试库历史上
    # 用过 TIMESTAMP；统一 TRY_CAST 到 TIMESTAMP 后再比较锚点，两种 schema
    # 都可用，坏值按 NULL 排除（不会让整次选股失败）。
    sql = f"""
        SELECT code, time_key, open, high, low, close, volume, turnover,
               turnover_rate
          FROM kline
         WHERE code IN ({placeholders})
           AND kl_type = 'K_DAY'
           AND autype = 'QFQ'
           AND TRY_CAST(time_key AS TIMESTAMP) >= (
                 SELECT max(TRY_CAST(time_key AS TIMESTAMP))
                   FROM kline
                  WHERE kl_type = 'K_DAY' AND autype = 'QFQ'
               ) - INTERVAL '1 day' * ?
         ORDER BY code, TRY_CAST(time_key AS TIMESTAMP)
    """
    params = [*requested, lookback_days * _CALENDAR_BUFFER]

    conn = None
    try:
        conn = _connect()
        rows = conn.execute(sql, params).fetchall()
    except Exception as e:
        log.warning(
            "读取选股日线失败（按空处理）: %s: %s", type(e).__name__, e
        )
        return {}
    finally:
        if conn is not None:
            conn.close()

    grouped: dict[str, list[dict]] = {}
    for row in rows:
        code, time_key, open_, high, low, close, volume, turnover, rate = row
        if close is None:
            continue
        grouped.setdefault(str(code), []).append(
            {
                "date": str(time_key)[:10],
                "open": _float(open_),
                "high": _float(high),
                "low": _float(low),
                "close": _float(close),
                "volume": _float(volume),
                "turnover": _float(turnover),
                "turnover_rate": _float(rate),
            }
        )
    # 只保留最近 days 根（SQL 已按时间升序）。
    for code in grouped:
        grouped[code] = grouped[code][-lookback_days:]
    return grouped


def compute_ma(closes: list[float], n: int) -> float | None:
    """最近 ``n`` 根收盘均线；不足 ``n`` 根或含无效值返回 None。"""
    try:
        window_size = int(n or 0)
    except (TypeError, ValueError):
        return None
    if window_size <= 0 or not closes or len(closes) < window_size:
        return None
    window = closes[-window_size:]
    try:
        values = [float(value) for value in window]
    except (TypeError, ValueError):
        return None
    if any(value != value for value in values):  # NaN
        return None
    return sum(values) / window_size


def compute_volume_ratio(volumes: list[float], n: int = 5) -> float | None:
    """今日量 / 前 ``n`` 日均量；不足 ``n+1`` 根或基期为 0 返回 None。"""
    try:
        window_size = int(n or 0)
    except (TypeError, ValueError):
        return None
    if window_size <= 0 or not volumes or len(volumes) < window_size + 1:
        return None
    try:
        today = float(volumes[-1])
        base = [float(value) for value in volumes[-window_size - 1:-1]]
    except (TypeError, ValueError):
        return None
    mean = sum(base) / window_size
    if mean <= 0:
        return None
    return today / mean


def _series(bars: list[dict], key: str) -> list[float] | None:
    values: list[float] = []
    for bar in bars:
        value = bar.get(key)
        if value is None:
            return None
        try:
            values.append(float(value))
        except (TypeError, ValueError):
            return None
    return values


def breakout_flags(
    bars: list[dict], lookback: int = 20, vol_window: int = 5
) -> dict[str, Any]:
    """突破辅助因子：前 ``lookback`` 日最高、5 日量比、最新涨跌幅（%）。

    数据不足时对应值为 None（不做任何猜测）。
    """
    result: dict[str, Any] = {
        "high_20": None,
        "vol_ratio_5": None,
        "change_pct": None,
    }
    if not bars:
        return result

    try:
        window = int(lookback or 0)
    except (TypeError, ValueError):
        window = 0
    if window > 0 and len(bars) >= window + 1:
        highs = _series(bars[-window - 1:-1], "high")
        if highs:
            result["high_20"] = max(highs)

    try:
        vol_n = int(vol_window or 0)
    except (TypeError, ValueError):
        vol_n = 0
    if vol_n > 0:
        volumes = _series(bars, "volume")
        if volumes is not None:
            result["vol_ratio_5"] = compute_volume_ratio(volumes, vol_n)

    if len(bars) >= 2:
        closes = _series(bars[-2:], "close")
        if closes and closes[-2] > 0:
            result["change_pct"] = (closes[-1] / closes[-2] - 1) * 100
    return result


def _float(value) -> float | None:
    """把库值转成有限浮点；缺失/非法/NaN/Inf 一律返回 None。

    不把缺失的高/成交量/成交额伪装成 0.0，避免突破与流动性判断被静默污染。
    """
    if value is None:
        return None
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if math.isfinite(result) else None
