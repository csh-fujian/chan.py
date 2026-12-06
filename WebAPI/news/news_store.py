# ruff: noqa: BLE001
"""新闻条目的 PG 持久化。

- 表 ``news_item``：同一 ``content_hash`` 只保留一条（``ON CONFLICT DO NOTHING``），
  重复采集天然幂等；``content_hash = sha1(f"{source}|{code}|{title}|{url}")``。
- 读取同其它 store：PG 不可达返回空值并记 warning，不抛出；惰性建表；
  对外时间统一为毫秒 epoch。
- 写入（``upsert_items``）是明确的可失败操作：PG 未配置/不可达/写失败抛
  ``StoreUnavailable``，由路由返回 503、采集服务把当日记入 ``failed_dates``。"""

from __future__ import annotations

import hashlib
import json
import logging
import math
from datetime import date, datetime, time
from typing import Any

import psycopg2
from psycopg2.extras import execute_values

from ..config import PG_DSN

log = logging.getLogger("news.store")


class StoreUnavailable(RuntimeError):
    """PG 不可达或新闻写入失败（调用方据此 503 / 记失败日）。"""


_COLS = (
    "id, source, market, code, title, url, published_at, summary, "
    "content_hash, raw, created_at"
)

_pg_down = False


def _get_pg_conn():
    """获取 PG 连接；PG_DSN 未配置或不可达返回 None（降级）。"""
    global _pg_down
    if not PG_DSN:
        return None
    try:
        conn = psycopg2.connect(PG_DSN, connect_timeout=2)
    except psycopg2.OperationalError as e:
        if not _pg_down:
            log.warning("PG 不可达，新闻存储降级为空模式: %s", e)
            _pg_down = True
        return None
    if _pg_down:
        log.info("PG 连接已恢复")
        _pg_down = False
    return conn


def _ensure_tables() -> None:
    conn = _get_pg_conn()
    if conn is None:
        return
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS news_item (
                    id           BIGSERIAL PRIMARY KEY,
                    source       VARCHAR,
                    market       VARCHAR DEFAULT 'cn',
                    code         VARCHAR,
                    title        VARCHAR,
                    url          VARCHAR,
                    published_at TIMESTAMPTZ,
                    summary      TEXT,
                    content_hash VARCHAR UNIQUE,
                    raw          JSONB DEFAULT '{}',
                    created_at   TIMESTAMPTZ DEFAULT NOW()
                )
                """
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_news_item_code_published "
                "ON news_item (code, published_at DESC)"
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_news_item_published "
                "ON news_item (published_at DESC)"
            )
        conn.commit()
    except Exception as e:
        conn.rollback()
        log.warning("建新闻表失败: %s", e)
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


def _text(value) -> str:
    if value is None:
        return ""
    text = str(value).strip()
    if text.lower() in ("nan", "none", "null"):
        return ""
    return text


def _clamp_limit(value, default: int, maximum: int = 500) -> int:
    """``limit`` 容错：非数字用默认值，小于 1 按 1，大于上限截断。"""
    try:
        number = int(value)
    except (TypeError, ValueError):
        number = int(default)
    return max(1, min(number, maximum))


def content_hash(source: str, code: str, title: str, url: str) -> str:
    """去重键：``sha1("{source}|{code}|{title}|{url}")``。"""
    raw = f"{source or ''}|{code or ''}|{title or ''}|{url or ''}"
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()


def _published(value):
    """入库时间：date/datetime/毫秒/ISO 字符串；空值返回 None。"""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value
    if isinstance(value, date):
        return datetime.combine(value, time.min)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            return datetime.fromtimestamp(float(value) / 1000.0)
        except (OverflowError, OSError, ValueError):
            return None
    text = str(value).strip()
    return text or None


def _json_safe(value):
    """把 NaN/Infinity 转 None：PostgreSQL 的 jsonb 不接受 ``NaN`` 字面量，
    而 AkShare DataFrame 的缺失值常是 ``float('nan')``，否则整批写入会失败。"""
    if isinstance(value, float) and (math.isnan(value) or math.isinf(value)):
        return None
    if isinstance(value, dict):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    return value


def _raw_json(value) -> str:
    if not isinstance(value, (dict, list)):
        value = {} if value is None else {"value": value}
    return json.dumps(_json_safe(value), ensure_ascii=False, default=str)


def _row_to_item(row) -> dict:
    (
        item_id,
        source,
        market,
        code,
        title,
        url,
        published_at,
        summary,
        hash_value,
        raw,
        created_at,
    ) = row
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (TypeError, ValueError):
            raw = {}
    return {
        "id": int(item_id),
        "source": source or "",
        "market": market or "cn",
        "code": code or "",
        "title": title or "",
        "url": url or "",
        "published_at": _ms(published_at),
        "summary": summary,
        "content_hash": hash_value or "",
        "raw": raw if isinstance(raw, dict) else {},
        "created_at": _ms(created_at),
    }


def upsert_items(items: list[dict]) -> int:
    """批量写入新闻；``content_hash`` 冲突时跳过，返回实际插入条数。

    只要求 ``title`` 非空：RSS 等全局来源没有股票代码，``code`` 允许为空串
    （不会出现在按代码查询的 ``latest_for_codes`` 结果中）。

    写入是显式可失败操作：PG 未配置/不可达/写失败抛 ``StoreUnavailable``
    （空列表无需触库，直接返回 0）。
    """
    deduped: dict[str, tuple] = {}
    for item in items or []:
        if not isinstance(item, dict):
            continue
        source = _text(item.get("source"))
        code = _text(item.get("code"))
        title = _text(item.get("title"))
        url = _text(item.get("url"))
        if not title:
            continue
        hash_value = _text(item.get("content_hash")) or content_hash(
            source, code, title, url
        )
        deduped[hash_value] = (
            source,
            _text(item.get("market")) or "cn",
            code,
            title,
            url,
            _published(item.get("published_at")),
            _text(item.get("summary")) or None,
            hash_value,
            _raw_json(item.get("raw")),
        )

    values: list[Any] = list(deduped.values())
    if not values:
        return 0

    _ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        raise StoreUnavailable("数据库不可用")
    try:
        with conn.cursor() as cur:
            execute_values(
                cur,
                """
                INSERT INTO news_item
                    (source, market, code, title, url, published_at,
                     summary, content_hash, raw)
                VALUES %s
                ON CONFLICT (content_hash) DO NOTHING
                """,
                values,
                template=(
                    "(%s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb)"
                ),
            )
            inserted = max(0, int(cur.rowcount or 0))
        conn.commit()
        return inserted
    except Exception as e:
        conn.rollback()
        log.warning("写入新闻失败: %s", e)
        raise StoreUnavailable(f"写入新闻失败: {e}") from e
    finally:
        conn.close()


def list_news(
    code: str = "",
    source: str = "",
    date_from: str = "",
    date_to: str = "",
    limit: int = 100,
) -> list[dict]:
    """新闻列表：可选代码/来源/日期过滤，发布时间倒序（空值最后）。"""
    _ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        return []

    conditions: list[str] = []
    params: list[Any] = []
    if code:
        conditions.append("code = %s")
        params.append(str(code))
    if source:
        conditions.append("source = %s")
        params.append(str(source))
    if date_from:
        conditions.append("published_at >= %s::date")
        params.append(str(date_from))
    if date_to:
        conditions.append("published_at < (%s::date + INTERVAL '1 day')")
        params.append(str(date_to))
    where_sql = ("WHERE " + " AND ".join(conditions)) if conditions else ""

    batch = _clamp_limit(limit, default=100)
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"""
                SELECT {_COLS}
                  FROM news_item
                  {where_sql}
                 ORDER BY published_at DESC NULLS LAST, id DESC
                 LIMIT %s
                """,
                params + [batch],
            )
            rows = cur.fetchall()
    except Exception as e:
        log.warning("列出新闻失败: %s", e)
        return []
    finally:
        conn.close()
    return [_row_to_item(row) for row in rows]


def latest_for_codes(codes: list[str], limit: int = 5) -> dict[str, list[dict]]:
    """每个代码最近 ``limit`` 条新闻；请求的代码一个不少（无数据给空列表）。"""
    requested = list(dict.fromkeys(str(code) for code in (codes or []) if code))
    empty = {code: [] for code in requested}
    if not requested:
        return empty

    _ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        return empty
    batch = _clamp_limit(limit, default=5)
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"""
                SELECT {_COLS}
                  FROM (
                        SELECT {_COLS},
                               ROW_NUMBER() OVER (
                                   PARTITION BY code
                                   ORDER BY published_at DESC NULLS LAST, id DESC
                               ) AS rn
                          FROM news_item
                         WHERE code = ANY(%s)
                       ) ranked
                 WHERE rn <= %s
                 ORDER BY code, published_at DESC NULLS LAST, id DESC
                """,
                (requested, batch),
            )
            rows = cur.fetchall()
    except Exception as e:
        log.warning("按代码读取新闻失败: %s", e)
        return empty
    finally:
        conn.close()

    grouped = {code: [] for code in requested}
    for row in rows:
        item = _row_to_item(row)
        if item["code"] in grouped:
            grouped[item["code"]].append(item)
    return grouped


__all__ = [
    "StoreUnavailable",
    "content_hash",
    "ensure_tables",
    "is_available",
    "latest_for_codes",
    "list_news",
    "upsert_items",
]
