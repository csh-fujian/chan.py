"""每日复盘与情绪快照的 PG 持久化。

- ``market_review``：每日复盘（``UNIQUE(trade_date, market)``，重复写入覆盖
  ``payload`` / ``markdown`` / ``llm_used``；``id`` 保持不变，``created_at``
  刷新为最近一次生成时间）；
- ``market_sentiment_snapshot``：当日广度快照（主键 ``(trade_date, market)``，
  覆盖写 ``breadth`` 并刷新 ``updated_at``）。

口径与其它 store 一致：惰性建表；``_get_pg_conn`` 探测失败时读取返回空值并
记一次 warning；写入（upsert）在 PG 不可用时抛 ``StoreUnavailable``，由路由
映射为 503。时间对外统一为毫秒 epoch，日期为 ``YYYY-MM-DD``。
"""

from __future__ import annotations

import logging
import time
from datetime import date, datetime
from typing import Any

import psycopg2
from psycopg2.extras import Json

from ..config import PG_DSN

log = logging.getLogger("review.store")


class StoreUnavailable(RuntimeError):
    """PG 未配置/不可达（写接口据此 503）。"""


_pg_down = False
# PG 连接失败后的熔断窗口：期间直接返回 None，避免每个读请求都等连接超时。
_PG_DOWN_SECONDS = 30.0
_pg_down_until = 0.0


def _get_pg_conn():
    """获取 PG 连接；未配置、不可达或处于熔断窗口返回 None（降级）。"""
    global _pg_down, _pg_down_until
    if not PG_DSN:
        return None
    now = time.monotonic()
    if _pg_down_until > now:
        return None
    try:
        conn = psycopg2.connect(PG_DSN, connect_timeout=2)
    except psycopg2.OperationalError as e:
        _pg_down_until = now + _PG_DOWN_SECONDS
        if not _pg_down:
            log.warning(
                "PG 不可达，复盘存储降级为只读空模式（%.0fs 内不再重试）: %s",
                _PG_DOWN_SECONDS,
                e,
            )
            _pg_down = True
        return None
    if _pg_down:
        log.info("PG 连接已恢复")
        _pg_down = False
    _pg_down_until = 0.0
    return conn


_REVIEW_COLS = "id, trade_date, market, payload, markdown, llm_used, created_at"
_SENTIMENT_COLS = "trade_date, market, breadth, updated_at"


def _ensure_tables() -> None:
    conn = _get_pg_conn()
    if conn is None:
        return
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS market_review (
                    id         SERIAL PRIMARY KEY,
                    trade_date DATE NOT NULL,
                    market     VARCHAR DEFAULT 'cn',
                    payload    JSONB,
                    markdown   TEXT,
                    llm_used   BOOL DEFAULT FALSE,
                    created_at TIMESTAMPTZ DEFAULT NOW(),
                    UNIQUE (trade_date, market)
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS market_sentiment_snapshot (
                    trade_date DATE NOT NULL,
                    market     VARCHAR DEFAULT 'cn',
                    breadth    JSONB,
                    updated_at TIMESTAMPTZ DEFAULT NOW(),
                    PRIMARY KEY (trade_date, market)
                )
                """
            )
        conn.commit()
    except Exception as e:
        conn.rollback()
        log.warning("建复盘表失败: %s", e)
    finally:
        conn.close()


def ensure_tables() -> None:
    """惰性建表（对外入口；内部各函数也会先调用）。"""
    _ensure_tables()


def is_available() -> bool:
    """PG 当前是否可达：探测一次连接后立即关闭（写接口区分 503 用）。"""
    conn = _get_pg_conn()
    if conn is None:
        return False
    try:
        conn.close()
    except Exception:
        pass
    return True


def _ms(value) -> int | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return int(value.timestamp() * 1000)
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _date_text(value) -> str:
    if value is None:
        return ""
    if isinstance(value, (date, datetime)):
        return value.strftime("%Y-%m-%d")
    return str(value)[:10]


def _reject_future(day: str) -> None:
    """拒绝未来交易日写入（历史可以查看，但不能把实时数据写成未来日期）。"""
    try:
        parsed = datetime.strptime(day, "%Y-%m-%d").date()
    except ValueError:
        return
    if parsed > date.today():
        raise ValueError("不支持写入未来日期的复盘")


def _clamp_limit(value, default: int, maximum: int = 1000) -> int:
    """``limit`` 容错：非数字用默认值，小于 1 按 1，大于上限截断。"""
    try:
        number = int(value)
    except (TypeError, ValueError):
        number = int(default)
    return max(1, min(number, maximum))


def _json_value(value, fallback):
    return value if value is not None else fallback


def _row_to_review(row) -> dict:
    return {
        "id": int(row[0]),
        "trade_date": _date_text(row[1]),
        "market": row[2] or "cn",
        "payload": _json_value(row[3], {}),
        "markdown": row[4] or "",
        "llm_used": bool(row[5]),
        "created_at": _ms(row[6]),
    }


def _row_to_sentiment(row) -> dict:
    return {
        "trade_date": _date_text(row[0]),
        "market": row[1] or "cn",
        "breadth": _json_value(row[2], {}),
        "updated_at": _ms(row[3]),
    }


# ---- 复盘 ----

def _upsert_review_row(
    cur,
    day: str,
    market: str,
    payload: Any,
    markdown: str,
    llm_used: bool,
):
    """在给定游标上写（或覆盖）复盘行，返回 RETURNING 行。"""
    cur.execute(
        f"""
        INSERT INTO market_review
            (trade_date, market, payload, markdown, llm_used)
        VALUES (%s, %s, %s, %s, %s)
        ON CONFLICT (trade_date, market) DO UPDATE
           SET payload    = EXCLUDED.payload,
               markdown   = EXCLUDED.markdown,
               llm_used   = EXCLUDED.llm_used,
               created_at = NOW()
        RETURNING {_REVIEW_COLS}
        """,
        (
            day,
            market,
            Json(_json_value(payload, {})),
            str(markdown or ""),
            bool(llm_used),
        ),
    )
    return cur.fetchone()


def _upsert_sentiment_row(cur, day: str, market: str, breadth: Any):
    """在给定游标上写（或覆盖）情绪快照行，返回 RETURNING 行。"""
    cur.execute(
        f"""
        INSERT INTO market_sentiment_snapshot
            (trade_date, market, breadth)
        VALUES (%s, %s, %s)
        ON CONFLICT (trade_date, market) DO UPDATE
           SET breadth    = EXCLUDED.breadth,
               updated_at = NOW()
        RETURNING {_SENTIMENT_COLS}
        """,
        (day, market, Json(_json_value(breadth, {}))),
    )
    return cur.fetchone()


def upsert_review(
    trade_date,
    market: str = "cn",
    payload: Any = None,
    markdown: str = "",
    llm_used: bool = False,
) -> dict:
    """写入（或覆盖）某日某市场的复盘；PG 不可用抛 ``StoreUnavailable``。"""
    _ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        raise StoreUnavailable("复盘存储不可用")

    day = _date_text(trade_date)
    if not day:
        raise ValueError("trade_date 不能为空")
    _reject_future(day)

    try:
        with conn.cursor() as cur:
            row = _upsert_review_row(
                cur, day, str(market or "cn"), payload, markdown, llm_used
            )
        conn.commit()
        return _row_to_review(row)
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def upsert_review_with_sentiment(
    trade_date,
    market: str = "cn",
    payload: Any = None,
    markdown: str = "",
    llm_used: bool = False,
    breadth: Any = None,
) -> dict:
    """同一事务写入复盘与情绪快照（全成/全败）。

    返回 ``{"review": ..., "sentiment": ...}``；PG 不可用抛
    ``StoreUnavailable``。中途任一写入失败整体回滚，避免只落复盘没有广度
    （或反之）的半写状态。
    """
    _ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        raise StoreUnavailable("复盘存储不可用")

    day = _date_text(trade_date)
    if not day:
        raise ValueError("trade_date 不能为空")
    _reject_future(day)
    market = str(market or "cn")

    try:
        with conn.cursor() as cur:
            review_row = _upsert_review_row(
                cur, day, market, payload, markdown, llm_used
            )
            sentiment_row = _upsert_sentiment_row(cur, day, market, breadth)
        conn.commit()
        return {
            "review": _row_to_review(review_row),
            "sentiment": _row_to_sentiment(sentiment_row),
        }
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()



def get_review(trade_date, market: str = "cn") -> dict | None:
    """某日某市场的复盘；不存在或 PG 不可用返回 None。"""
    _ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        return None
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"""
                SELECT {_REVIEW_COLS}
                  FROM market_review
                 WHERE trade_date = %s AND market = %s
                """,
                (_date_text(trade_date), str(market or "cn")),
            )
            row = cur.fetchone()
    except Exception as e:
        log.warning("读取复盘失败: %s", e)
        return None
    finally:
        conn.close()
    return _row_to_review(row) if row else None


def list_reviews(
    from_: str = "",
    to: str = "",
    market: str = "cn",
    limit: int = 60,
) -> list[dict]:
    """复盘历史（交易日倒序，最多 ``limit`` 条）；PG 不可用返回空列表。

    ``from_`` 对应查询参数 ``from``（Python 关键字避免冲突）；为空表示不限。
    """
    _ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        return []

    where: list[str] = []
    values: list[Any] = []
    start = _date_text(from_)
    if start:
        where.append("trade_date >= %s")
        values.append(start)
    end = _date_text(to)
    if end:
        where.append("trade_date <= %s")
        values.append(end)
    if market:
        where.append("market = %s")
        values.append(str(market))
    clause = f"WHERE {' AND '.join(where)}" if where else ""

    try:
        with conn.cursor() as cur:
            cur.execute(
                f"""
                SELECT {_REVIEW_COLS}
                  FROM market_review
                  {clause}
                 ORDER BY trade_date DESC, id DESC
                 LIMIT %s
                """,
                (*values, _clamp_limit(limit, 60)),
            )
            rows = cur.fetchall()
    except Exception as e:
        log.warning("读取复盘历史失败: %s", e)
        return []
    finally:
        conn.close()
    return [_row_to_review(row) for row in rows]


# ---- 情绪快照 ----

def upsert_sentiment(
    trade_date,
    market: str = "cn",
    breadth: Any = None,
) -> dict:
    """写入（或覆盖）某日某市场的广度快照；PG 不可用抛 ``StoreUnavailable``。"""
    _ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        raise StoreUnavailable("复盘存储不可用")

    day = _date_text(trade_date)
    if not day:
        raise ValueError("trade_date 不能为空")
    _reject_future(day)

    try:
        with conn.cursor() as cur:
            row = _upsert_sentiment_row(
                cur, day, str(market or "cn"), breadth
            )
        conn.commit()
        return _row_to_sentiment(row)
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def get_sentiment(trade_date, market: str = "cn") -> dict | None:
    """某日某市场的广度快照；不存在或 PG 不可用返回 None。"""
    _ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        return None
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"""
                SELECT {_SENTIMENT_COLS}
                  FROM market_sentiment_snapshot
                 WHERE trade_date = %s AND market = %s
                """,
                (_date_text(trade_date), str(market or "cn")),
            )
            row = cur.fetchone()
    except Exception as e:
        log.warning("读取情绪快照失败: %s", e)
        return None
    finally:
        conn.close()
    return _row_to_sentiment(row) if row else None


__all__ = [
    "StoreUnavailable",
    "ensure_tables",
    "get_review",
    "get_sentiment",
    "is_available",
    "list_reviews",
    "upsert_review",
    "upsert_review_with_sentiment",
    "upsert_sentiment",
]
