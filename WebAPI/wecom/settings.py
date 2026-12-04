# -*- coding: utf-8 -*-
"""
企微问答设置 DAO — wecom_setting（key/value JSONB）读写（design §7.3）。

键与默认值见 DEFAULTS（设计 §7.3 表）：默认角色、按角色限流/超时、
上下文轮数、路由置信度阈值。读写不缓存，后台 PUT 后热生效。

连接约定与 qa_store / session_store 一致：强依赖 PG——连接失败直接 503、
不做内存回退；惰性建表 + 原生 SQL（psycopg2）。
"""

import logging
from typing import Any

from fastapi import HTTPException

from ..config import PG_DSN

log = logging.getLogger("wecom.settings")

# design §7.3 默认值（DB 未覆盖时使用；null = 不限）
DEFAULTS: dict[str, Any] = {
    "default_role": "viewer",
    "limit.viewer": {"per_minute": 6, "per_day": 200, "llm_timeout": 90},
    "limit.trader": {"per_minute": 12, "per_day": 500, "llm_timeout": 120},
    "limit.admin": {"per_minute": None, "per_day": None, "llm_timeout": 180},
    "max_history_turns": 8,
    "router_confidence_min": 0.6,
}

# role_limit 返回的三键恒存在；未知角色回退 viewer
_LIMIT_KEYS = ("per_minute", "per_day", "llm_timeout")


def _get_pg_conn():
    """获取 PG 连接，PG_DSN 未配置或 PG 不可达时抛 503（无内存回退）。"""
    if not PG_DSN:
        raise HTTPException(status_code=503, detail="数据库暂时不可用，请稍后重试")
    import psycopg2

    try:
        return psycopg2.connect(PG_DSN)
    except psycopg2.OperationalError as e:
        log.warning("PG 不可达: %s", e)
        raise HTTPException(
            status_code=503, detail="数据库暂时不可用，请稍后重试"
        ) from e


def _ensure_tables():
    """惰性建表（与 update-win.sql 的幂等 DDL 一致）。"""
    conn = _get_pg_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS wecom_setting (
                    key        TEXT PRIMARY KEY,
                    value      JSONB NOT NULL,
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
                """
            )
        conn.commit()
    finally:
        conn.close()


# ---- 读写 ----

def get_setting(key: str, default: Any = None) -> Any:
    """读取设置：DB JSONB 优先，其次内置 DEFAULTS，最后 default。"""
    _ensure_tables()
    conn = _get_pg_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT value FROM wecom_setting WHERE key = %s", (key,))
            row = cur.fetchone()
        if row is not None:
            return row[0]
    finally:
        conn.close()
    return DEFAULTS.get(key, default)


def set_setting(key: str, value: Any) -> None:
    """写入/覆盖设置（JSONB；updated_at 同步刷新）。"""
    from psycopg2.extras import Json

    _ensure_tables()
    conn = _get_pg_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """INSERT INTO wecom_setting (key, value)
                   VALUES (%s, %s)
                   ON CONFLICT (key) DO UPDATE
                       SET value = EXCLUDED.value, updated_at = NOW()""",
                (key, Json(value)),
            )
        conn.commit()
    finally:
        conn.close()


def all_settings() -> dict[str, Any]:
    """全部设置：内置 DEFAULTS 与 DB 行合并（DB 覆盖默认）。"""
    _ensure_tables()
    conn = _get_pg_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT key, value FROM wecom_setting")
            rows = dict(cur.fetchall())
    finally:
        conn.close()
    return {**DEFAULTS, **rows}


def role_limit(role_code: str, is_admin: bool) -> dict[str, Any]:
    """按角色取限流/超时：admin → limit.admin；未知角色 → limit.viewer。

    per_minute / per_day / llm_timeout 三键恒存在；None 表示不限。
    """
    if is_admin:
        key = "limit.admin"
    elif role_code in ("viewer", "trader", "admin"):
        key = "limit.%s" % role_code
    else:
        key = "limit.viewer"

    raw = get_setting(key)
    if not isinstance(raw, dict):
        raw = {}
    fallback = DEFAULTS.get(key) or DEFAULTS["limit.viewer"]
    return {k: raw.get(k, fallback.get(k)) for k in _LIMIT_KEYS}
