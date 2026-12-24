# ruff: noqa: BLE001
"""
通知路由与投递日志的 PG 持久化（design D4）。

连接约定与 ``tasks/task_store`` 一致：``PG_DSN`` 未配置或 PG 不可达时
``_get_pg_conn()`` 返回 None，查询返回空、投递日志降级为内存回显，不抛异常。
表结构（``notify_route`` / ``notify_delivery``）由本模块惰性 DDL 维护，
``WebAPI/update-win.sql`` / ``update-mac.sql`` 只是变更记录。

``get_route`` 对缺失行回退到 ``DEFAULT_ROUTES``（种子即默认值）；未登记的事件
类型返回 ``enabled=False``，由 notifier 视为「未路由」。
"""

from __future__ import annotations

import json
import logging
import textwrap
from typing import Any

from ..config import PG_DSN

log = logging.getLogger("notify.route")

MIN_ROLES = ("viewer", "trader", "admin")

# event_type → (默认渠道, 默认最低角色)；种子与 get_route 缺省回退共用同一份。
DEFAULT_ROUTES: dict[str, tuple[list[str], str]] = {
    "signal.new_bsp": (["in_app"], "viewer"),
    "signal.new_pattern": (["in_app"], "viewer"),
    "signal.new_strategy": (["in_app"], "viewer"),
    "alert.triggered": (["in_app", "wecom_bot"], "viewer"),
    "task.failed": (["in_app"], "trader"),
    "review.daily": (["in_app", "wecom_webhook"], "viewer"),
    "system.data_source_down": (["in_app", "wecom_webhook"], "viewer"),
    # Phase 4 Task 4.5：3 个本阶段新增 + Phase 3 已登记未接路由的 2 个。
    # 未登记时 get_route 返回 enabled=False、routers/notify.py 返回 422。
    "prediction.market_sentiment": (["in_app", "wecom_webhook"], "viewer"),
    "prediction.sector_flow": (["in_app", "wecom_webhook"], "viewer"),
    "prediction.sector_mainline": (["in_app", "wecom_webhook"], "viewer"),
    "prediction.sector_ebb": (["in_app", "wecom_webhook"], "viewer"),
    "prediction.sector_divergence": (["in_app", "wecom_webhook"], "viewer"),
    # 代码任务结果回推：按 outbox 行 owner_user_id 单播给发起人。
    "dev.job": (["wecom_bot", "in_app"], "viewer"),
}

EVENT_TYPES = tuple(DEFAULT_ROUTES)

_ROUTE_COLS = "event_type, channels, min_role, enabled, created_at"
_DELIVERY_COLS = (
    "id, event_type, event_key, task_id, channel, target, status, attempts, "
    "error, latency_ms, created_at"
)


def _seed_sql() -> str:
    """种子路由 SQL（与 update-*.sql 中的块逐字一致）。"""
    values = ",\n".join(
        f"    ('{event_type}', '{json.dumps(channels)}'::jsonb, '{min_role}')"
        for event_type, (channels, min_role) in DEFAULT_ROUTES.items()
    )
    return (
        "INSERT INTO notify_route (event_type, channels, min_role, enabled)\n"
        "SELECT v.event_type, v.channels, v.min_role, TRUE\n"
        "FROM (VALUES\n"
        f"{values}\n"
        ") AS v(event_type, channels, min_role)\n"
        "WHERE NOT EXISTS (\n"
        "    SELECT 1 FROM notify_route r WHERE r.event_type = v.event_type\n"
        ")"
    )


_DDL_RAW = (
    """
    CREATE TABLE IF NOT EXISTS notify_route (
        event_type VARCHAR PRIMARY KEY,
        channels   JSONB NOT NULL DEFAULT '[]',
        min_role   VARCHAR NOT NULL DEFAULT 'viewer',
        enabled    BOOLEAN NOT NULL DEFAULT TRUE,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS notify_delivery (
        id         SERIAL PRIMARY KEY,
        event_type VARCHAR,
        event_key  VARCHAR,
        task_id    INT,
        channel    VARCHAR,
        target     VARCHAR,
        status     VARCHAR,
        attempts   INT DEFAULT 1,
        error      TEXT,
        latency_ms INT,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_notify_delivery_created
        ON notify_delivery (created_at DESC)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_notify_delivery_channel_status
        ON notify_delivery (channel, status)
    """,
    # has_ok_delivery(event_key, today_only=False) 按 event_key 查全部历史
    # （Phase 4 m1：跨零点重跑不能重复推送）。没有这条索引该查询会退化成全表
    # 扫描，且是每个事件扫一次；存量库由 ensure_tables 惰性补建。
    """
    CREATE INDEX IF NOT EXISTS idx_notify_delivery_event_key
        ON notify_delivery (event_key, status)
    """,
    _seed_sql(),
)

# 去缩进后的语句：update-*.sql 追加的块与本块逐字一致。
_DDL = tuple(textwrap.dedent(sql).strip() for sql in _DDL_RAW)

# PG 连接失败降级状态（仅状态翻转时记一次日志，防止每个事件刷屏）
_pg_down = False


def _get_pg_conn():
    """获取 PG 连接，PG_DSN 未配置或 PG 不可达时返回 None（降级为无数据库模式）。"""
    global _pg_down
    if not PG_DSN:
        return None
    import psycopg2

    try:
        conn = psycopg2.connect(PG_DSN, connect_timeout=2)
    except psycopg2.OperationalError as e:
        if not _pg_down:
            log.warning("PG 不可达，通知路由降级为无数据库模式: %s", e)
            _pg_down = True
        return None
    if _pg_down:
        log.info("PG 连接已恢复")
        _pg_down = False
    return conn


def ensure_tables() -> None:
    """惰性建表并补齐默认路由（幂等）。"""
    conn = _get_pg_conn()
    if conn is None:
        return
    try:
        with conn.cursor() as cur:
            for sql in _DDL:
                cur.execute(sql)
        conn.commit()
    finally:
        conn.close()


# ---- 行转换 ----

def _ms_epoch(value) -> int | None:
    """TIMESTAMPTZ → 毫秒 epoch；None 原样返回。"""
    if value is None:
        return None
    return int(value.timestamp() * 1000)


def _row_to_route(row: tuple) -> dict[str, Any]:
    """(event_type, channels, min_role, enabled, created_at) → 路由字典。"""
    return {
        "event_type": row[0],
        "channels": list(row[1] or []),
        "min_role": row[2] or "viewer",
        "enabled": bool(row[3]),
        "created_at": _ms_epoch(row[4]),
    }


def _row_to_delivery(row: tuple) -> dict[str, Any]:
    """投递日志行 → 字典（created_at 为毫秒 epoch）。"""
    return {
        "id": row[0],
        "event_type": row[1],
        "event_key": row[2],
        "task_id": row[3],
        "channel": row[4],
        "target": row[5],
        "status": row[6],
        "attempts": row[7],
        "error": row[8],
        "latency_ms": row[9],
        "created_at": _ms_epoch(row[10]),
    }


def _fallback_route(event_type: str) -> dict[str, Any]:
    """未入库时的路由：已登记事件用默认种子，未知事件视为未路由。"""
    if event_type in DEFAULT_ROUTES:
        channels, min_role = DEFAULT_ROUTES[event_type]
        return {
            "event_type": event_type,
            "channels": list(channels),
            "min_role": min_role,
            "enabled": True,
            "created_at": None,
        }
    return {
        "event_type": event_type,
        "channels": [],
        "min_role": "viewer",
        "enabled": False,
        "created_at": None,
    }


# ---- 路由 ----

def list_routes() -> list[dict[str, Any]]:
    """全部路由（按 event_type 排序）。"""
    ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        return []
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT {_ROUTE_COLS} FROM notify_route ORDER BY event_type"
            )
            rows = cur.fetchall()
    finally:
        conn.close()
    return [_row_to_route(row) for row in rows]


def get_route(event_type: str) -> dict[str, Any]:
    """单个事件的路由；缺失或 PG 不可用时回退默认种子。"""
    ensure_tables()
    conn = _get_pg_conn()
    if conn is not None:
        try:
            with conn.cursor() as cur:
                cur.execute(
                    f"SELECT {_ROUTE_COLS} FROM notify_route WHERE event_type = %s",
                    (event_type,),
                )
                row = cur.fetchone()
        finally:
            conn.close()
        if row:
            return _row_to_route(row)
    return _fallback_route(event_type)


def upsert_route(
    event_type: str, channels: list[str], min_role: str, enabled: bool
) -> dict[str, Any]:
    """新建或覆盖路由；min_role 非法抛 ValueError（路由器映射 422）。"""
    if min_role not in MIN_ROLES:
        raise ValueError(f"min_role 只能是 {' / '.join(MIN_ROLES)}")
    names = [str(name) for name in (channels or [])]
    ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        # 写接口在 router 层按 503 处理；这里仅回显，避免日志写入路径抛错。
        return {
            "event_type": event_type,
            "channels": names,
            "min_role": min_role,
            "enabled": bool(enabled),
            "created_at": None,
        }
    from psycopg2.extras import Json

    try:
        with conn.cursor() as cur:
            cur.execute(
                f"""
                INSERT INTO notify_route (event_type, channels, min_role, enabled)
                VALUES (%s, %s, %s, %s)
                ON CONFLICT (event_type) DO UPDATE
                SET channels = EXCLUDED.channels,
                    min_role = EXCLUDED.min_role,
                    enabled = EXCLUDED.enabled
                RETURNING {_ROUTE_COLS}
                """,
                (event_type, Json(names), min_role, bool(enabled)),
            )
            row = cur.fetchone()
        conn.commit()
    finally:
        conn.close()
    return _row_to_route(row)


# ---- 投递日志 ----

def record_delivery(
    event_type: str = "",
    event_key: str | None = None,
    task_id: int | None = None,
    channel: str = "",
    target: str = "",
    status: str = "ok",
    attempts: int = 1,
    error: str | None = None,
    latency_ms: int = 0,
) -> dict[str, Any]:
    """写一条投递记录；无 PG 或写失败时回显 ``{"id": None, **fields}``。"""
    fields = {
        "event_type": event_type,
        "event_key": event_key,
        "task_id": task_id,
        "channel": channel,
        "target": target,
        "status": status,
        "attempts": attempts,
        "error": error,
        "latency_ms": latency_ms,
    }
    ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        return {"id": None, **fields}
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO notify_delivery
                    (event_type, event_key, task_id, channel, target, status,
                     attempts, error, latency_ms)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                RETURNING id, created_at
                """,
                (
                    event_type,
                    event_key,
                    task_id,
                    channel,
                    target,
                    status,
                    attempts,
                    error,
                    latency_ms,
                ),
            )
            row = cur.fetchone()
        conn.commit()
    except Exception as e:  # 日志失败不得影响通知主流程
        log.warning("写投递日志失败: %s", type(e).__name__)
        return {"id": None, **fields}
    finally:
        conn.close()
    return {**fields, "id": row[0], "created_at": _ms_epoch(row[1])}


def list_deliveries(
    channel: str = "", status: str = "", limit: int = 100
) -> list[dict[str, Any]]:
    """按 channel/status 过滤的投递记录（新 id 在前）。"""
    if int(limit) <= 0:
        return []
    ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        return []
    conditions: list[str] = []
    params: list[Any] = []
    if channel:
        conditions.append("channel = %s")
        params.append(channel)
    if status:
        conditions.append("status = %s")
        params.append(status)
    where = ("WHERE " + " AND ".join(conditions)) if conditions else ""
    params.append(int(limit))
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT {_DELIVERY_COLS} FROM notify_delivery {where} "
                "ORDER BY id DESC LIMIT %s",
                params,
            )
            rows = cur.fetchall()
    finally:
        conn.close()
    return [_row_to_delivery(row) for row in rows]


def has_ok_delivery(event_key: str, today_only: bool = True) -> bool:
    """该 ``event_key`` 是否已有成功投递（默认只看今天）。

    用于复盘等「同一事件重复生成」的推送去重：有成功记录即跳过本次投递。
    PG 不可用/查询失败返回 ``False``（不阻断正常推送）。
    """
    key = str(event_key or "").strip()
    if not key:
        return False
    ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        return False
    sql = (
        "SELECT 1 FROM notify_delivery "
        "WHERE event_key = %s AND status = 'ok'"
    )
    if today_only:
        sql += " AND created_at >= date_trunc('day', NOW())"
    sql += " LIMIT 1"
    try:
        with conn.cursor() as cur:
            cur.execute(sql, (key,))
            return cur.fetchone() is not None
    except Exception as e:  # 去重查询失败不应阻断推送
        log.warning("查询通知去重记录失败（继续推送）: %s", e)
        return False
    finally:
        conn.close()
