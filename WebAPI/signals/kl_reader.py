# ruff: noqa: BLE001
"""DuckDB 日线只读读取（信号评估/复盘用）。

只读打开 ``kline`` 表；DuckDB 文件缺失、被独占或表结构异常时统一返回空，
**不抛出**——信号同步与收益评估不能因行情库暂不可用而中断。
"""

from __future__ import annotations

import logging
import os

log = logging.getLogger("signals.kl_reader")


def _connect():
    from ..config import DUCKDB_PATH

    if not DUCKDB_PATH or not os.path.exists(DUCKDB_PATH):
        raise FileNotFoundError(DUCKDB_PATH)

    import duckdb

    return duckdb.connect(DUCKDB_PATH, read_only=True)


def daily_bars(
    code: str, autype: str = "QFQ", start: str = "", end: str = ""
) -> list[dict]:
    """取某 code 的日线（升序），元素
    ``{date, open, high, low, close, volume}``。

    ``date`` 统一为 ``YYYY-MM-DD``（``kline.time_key`` 截断到日期）；
    ``start``/``end`` 为闭区间日期过滤（空表示不限）。任何异常返回 ``[]``。
    """
    if not code:
        return []
    conn = None
    try:
        conn = _connect()
        sql = (
            "SELECT time_key, open, high, low, close, volume FROM kline "
            "WHERE code = ? AND kl_type = 'K_DAY' AND autype = ?"
        )
        params: list = [code, autype]
        if start:
            sql += " AND CAST(time_key AS VARCHAR) >= ?"
            params.append(start)
        if end:
            sql += " AND left(CAST(time_key AS VARCHAR), 10) <= ?"
            params.append(end)
        sql += " ORDER BY time_key"
        rows = conn.execute(sql, params).fetchall()
    except Exception as e:
        log.warning("读取日线失败（按空处理）: %s %s", code, type(e).__name__)
        return []
    finally:
        if conn is not None:
            conn.close()

    bars = []
    for time_key, open_, high, low, close, volume in rows:
        if close is None:
            continue
        bars.append(
            {
                "date": str(time_key)[:10],
                "open": _float(open_),
                "high": _float(high),
                "low": _float(low),
                "close": _float(close),
                "volume": _float(volume),
            }
        )
    return bars


def latest_daily_bar_date() -> str | None:
    """最新一根日线的日期（``YYYY-MM-DD``）；无数据/不可用返回 None。"""
    conn = None
    try:
        conn = _connect()
        rows = conn.execute(
            "SELECT max(time_key) FROM kline "
            "WHERE kl_type = 'K_DAY' AND autype = 'QFQ'"
        ).fetchall()
    except Exception as e:
        log.warning("读取最新日线日期失败（按空处理）: %s", type(e).__name__)
        return None
    finally:
        if conn is not None:
            conn.close()

    if not rows or rows[0][0] is None:
        return None
    return str(rows[0][0])[:10]


def _float(value) -> float:
    return float(value) if value is not None else 0.0
