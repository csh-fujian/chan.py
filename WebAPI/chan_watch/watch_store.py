# -*- coding: utf-8 -*-
"""
缠论走势监测订阅与告警去重存储（PG + 内存降级）。

表结构由 `_ensure_tables_once()` 惰性维护，同时已记录在 `init.sql` 与 `update-mac.sql`。
"""

from __future__ import annotations

import json
import logging
import threading
from datetime import datetime, timezone
from typing import Any, Optional

from ..config import PG_DSN

log = logging.getLogger("chan_watch.store")

DEFAULT_INDICES: tuple[tuple[str, str, str], ...] = (
    ("sh.000001", "上证指数", "index"),
    ("sz.399006", "创业板指", "index"),
    ("sh.000688", "科创50", "index"),
)
DEFAULT_PERIODS: tuple[str, ...] = ("5m", "15m", "30m", "60m")

_INDEX_THRESHOLD_PCT = 1.0
_STOCK_THRESHOLD_PCT = 3.0

_pg_down = False
_tables_ensured_key: Any = None
_tables_ensured_lock = threading.Lock()

# 无 PG 时的内存降级存储（测试或离线场景）
_MEM_LOCK = threading.Lock()
_MEM_SUBS: dict[tuple[int, str], dict[str, Any]] = {}
_MEM_ALERTS: set[tuple[int, str]] = set()
_MEM_SEQ = 0


def _get_pg_conn():
    """获取 PG 连接；PG_DSN 未配置或不可达时返回 None。"""
    global _pg_down
    if not PG_DSN:
        return None
    import psycopg2

    try:
        conn = psycopg2.connect(PG_DSN)
    except psycopg2.OperationalError as exc:
        if not _pg_down:
            log.warning("PG 不可达，chan_watch 降级为内存模式: %s", exc)
            _pg_down = True
        return None
    if _pg_down:
        log.info("PG 连接已恢复")
        _pg_down = False
    return conn


_DDL_SUB = """
CREATE TABLE IF NOT EXISTS chan_watch_subscription (
    id            SERIAL PRIMARY KEY,
    user_id       INTEGER NOT NULL,
    code          VARCHAR(16) NOT NULL,
    name          VARCHAR(64) NOT NULL DEFAULT '',
    target_type   VARCHAR(16) NOT NULL DEFAULT 'stock',
    periods       JSONB NOT NULL DEFAULT '["5m","15m","30m","60m"]',
    pct_threshold DOUBLE PRECISION NOT NULL DEFAULT 3.0,
    enabled       BOOLEAN NOT NULL DEFAULT TRUE,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (user_id, code)
);
CREATE INDEX IF NOT EXISTS idx_chan_watch_sub_user_enabled
    ON chan_watch_subscription (user_id, enabled);
"""

_DDL_ALERT = """
CREATE TABLE IF NOT EXISTS chan_watch_alert_log (
    id         SERIAL PRIMARY KEY,
    user_id    INTEGER NOT NULL,
    code       VARCHAR(16) NOT NULL,
    period     VARCHAR(16) NOT NULL,
    event_type VARCHAR(32) NOT NULL,
    event_key  VARCHAR(128) NOT NULL,
    bar_time   VARCHAR(32) NOT NULL DEFAULT '',
    summary    TEXT NOT NULL DEFAULT '',
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (user_id, event_key)
);
CREATE INDEX IF NOT EXISTS idx_chan_watch_alert_created
    ON chan_watch_alert_log (created_at DESC);
"""


_DDL_SUB_MIGRATE_60M = """
ALTER TABLE chan_watch_subscription
    ALTER COLUMN periods SET DEFAULT '["5m","15m","30m","60m"]'::jsonb;
UPDATE chan_watch_subscription
    SET periods = '["5m","15m","30m","60m"]'::jsonb,
        updated_at = NOW()
    WHERE periods = '["5m","15m","30m"]'::jsonb;
"""


def _ensure_tables() -> bool:
    conn = _get_pg_conn()
    if conn is None:
        return False
    try:
        with conn:
            with conn.cursor() as cur:
                cur.execute(_DDL_SUB)
                cur.execute(_DDL_ALERT)
                cur.execute(_DDL_SUB_MIGRATE_60M)
        return True
    except Exception as exc:  # noqa: BLE001
        log.warning("初始化 chan_watch 表失败: %s", exc)
        return False
    finally:
        conn.close()


def _ensure_tables_once() -> None:
    global _tables_ensured_key
    key = (_get_pg_conn, _ensure_tables, PG_DSN)
    if _tables_ensured_key == key:
        return
    with _tables_ensured_lock:
        if _tables_ensured_key == key:
            return
        if _ensure_tables():
            _tables_ensured_key = key


def _default_threshold(target_type: str) -> float:
    return _INDEX_THRESHOLD_PCT if target_type == "index" else _STOCK_THRESHOLD_PCT


def _normalize_periods(periods: Optional[list[str] | tuple[str, ...]]) -> list[str]:
    if not periods:
        return list(DEFAULT_PERIODS)
    valid = [p for p in periods if p in DEFAULT_PERIODS]
    return valid or list(DEFAULT_PERIODS)


def _row_to_sub(row) -> dict[str, Any]:
    raw_periods = row[5]
    if isinstance(raw_periods, str):
        try:
            raw_periods = json.loads(raw_periods)
        except ValueError:
            raw_periods = list(DEFAULT_PERIODS)
    return {
        "id": row[0],
        "user_id": int(row[1]),
        "code": row[2],
        "name": row[3] or row[2],
        "target_type": row[4],
        "periods": list(raw_periods or DEFAULT_PERIODS),
        "pct_threshold": float(row[6]),
        "enabled": bool(row[7]),
        "created_at": row[8].isoformat() if row[8] else None,
        "updated_at": row[9].isoformat() if row[9] else None,
    }


def upsert_subscription(
    user_id: int,
    code: str,
    name: str = "",
    target_type: str = "stock",
    periods: Optional[list[str] | tuple[str, ...]] = None,
    pct_threshold: Optional[float] = None,
    enabled: bool = True,
) -> dict[str, Any]:
    """新增或更新标的的缠论监测订阅。"""
    _ensure_tables_once()
    uid = int(user_id)
    ttype = "index" if target_type == "index" else "stock"
    norm_periods = _normalize_periods(periods)
    threshold = float(pct_threshold) if pct_threshold is not None else _default_threshold(ttype)
    disp_name = (name or code).strip()

    conn = _get_pg_conn()
    if conn is None:
        with _MEM_LOCK:
            global _MEM_SEQ
            existing = _MEM_SUBS.get((uid, code))
            if existing is None:
                _MEM_SEQ += 1
                sub_id = _MEM_SEQ
                created = datetime.now(timezone.utc).isoformat()
            else:
                sub_id = existing["id"]
                created = existing["created_at"]
            item = {
                "id": sub_id,
                "user_id": uid,
                "code": code,
                "name": disp_name,
                "target_type": ttype,
                "periods": norm_periods,
                "pct_threshold": threshold,
                "enabled": bool(enabled),
                "created_at": created,
                "updated_at": datetime.now(timezone.utc).isoformat(),
            }
            _MEM_SUBS[(uid, code)] = item
            return dict(item)

    try:
        with conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO chan_watch_subscription
                        (user_id, code, name, target_type, periods, pct_threshold, enabled, updated_at)
                    VALUES (%s, %s, %s, %s, %s::jsonb, %s, %s, NOW())
                    ON CONFLICT (user_id, code) DO UPDATE SET
                        name = COALESCE(NULLIF(EXCLUDED.name, ''), chan_watch_subscription.name),
                        target_type = EXCLUDED.target_type,
                        periods = EXCLUDED.periods,
                        pct_threshold = EXCLUDED.pct_threshold,
                        enabled = EXCLUDED.enabled,
                        updated_at = NOW()
                    RETURNING id, user_id, code, name, target_type, periods, pct_threshold,
                              enabled, created_at, updated_at
                    """,
                    (uid, code, disp_name, ttype, json.dumps(norm_periods), threshold, bool(enabled)),
                )
                return _row_to_sub(cur.fetchone())
    finally:
        conn.close()


def disable_subscription(user_id: int, code: str) -> bool:
    """停用监测订阅；存在并变更或原本存在则返回 True。"""
    _ensure_tables_once()
    uid = int(user_id)
    conn = _get_pg_conn()
    if conn is None:
        with _MEM_LOCK:
            item = _MEM_SUBS.get((uid, code))
            if item is None:
                return False
            item["enabled"] = False
            item["updated_at"] = datetime.now(timezone.utc).isoformat()
            return True

    try:
        with conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE chan_watch_subscription
                    SET enabled = FALSE, updated_at = NOW()
                    WHERE user_id = %s AND code = %s
                    """,
                    (uid, code),
                )
                return cur.rowcount > 0
    finally:
        conn.close()


def list_subscriptions(
    user_id: Optional[int] = None,
    enabled_only: bool = True,
) -> list[dict[str, Any]]:
    """列出订阅记录；user_id 为 None 时返回全量活跃订阅供调度器使用。"""
    _ensure_tables_once()
    conn = _get_pg_conn()
    if conn is None:
        with _MEM_LOCK:
            rows = list(_MEM_SUBS.values())
        if user_id is not None:
            rows = [r for r in rows if r["user_id"] == int(user_id)]
        if enabled_only:
            rows = [r for r in rows if r["enabled"]]
        rows.sort(key=lambda r: (0 if r["target_type"] == "index" else 1, r["code"]))
        return [dict(r) for r in rows]

    conds: list[str] = []
    params: list[Any] = []
    if user_id is not None:
        conds.append("user_id = %s")
        params.append(int(user_id))
    if enabled_only:
        conds.append("enabled = TRUE")
    where = f"WHERE {' AND '.join(conds)}" if conds else ""

    try:
        with conn.cursor() as cur:
            cur.execute(
                f"""
                SELECT id, user_id, code, name, target_type, periods, pct_threshold,
                       enabled, created_at, updated_at
                FROM chan_watch_subscription
                {where}
                ORDER BY CASE WHEN target_type = 'index' THEN 0 ELSE 1 END, code
                """,
                params,
            )
            return [_row_to_sub(row) for row in cur.fetchall()]
    finally:
        conn.close()


def ensure_default_indices(user_id: int) -> list[dict[str, Any]]:
    """若该用户尚未配置任何指数监测，则初始化三大默认指数（上证/创业板/科创50）。"""
    existing = {
        s["code"]: s
        for s in list_subscriptions(user_id=int(user_id), enabled_only=False)
    }
    created: list[dict[str, Any]] = []
    for code, name, ttype in DEFAULT_INDICES:
        if code not in existing:
            created.append(
                upsert_subscription(
                    user_id=int(user_id),
                    code=code,
                    name=name,
                    target_type=ttype,
                    periods=list(DEFAULT_PERIODS),
                    pct_threshold=_INDEX_THRESHOLD_PCT,
                    enabled=True,
                )
            )
    return list_subscriptions(user_id=int(user_id), enabled_only=True)


def list_active_owner_ids() -> list[int]:
    """解析需要初始化默认指数监测的企微绑定用户 id 列表。"""
    ids: set[int] = set()
    try:
        from ..wecom import identity

        for row in identity.list_identities() or []:
            if not row.get("blocked") and row.get("user_id") is not None:
                ids.add(int(row["user_id"]))
    except Exception as exc:  # noqa: BLE001
        log.debug("读取企微身份列表失败: %s", exc)
    for sub in list_subscriptions(user_id=None, enabled_only=True):
        ids.add(int(sub["user_id"]))
    if not ids:
        ids.add(1)
    return sorted(ids)


def record_alert_if_new(
    user_id: int,
    code: str,
    period: str,
    event_type: str,
    event_key: str,
    bar_time: str = "",
    summary: str = "",
) -> bool:
    """幂等写入告警去重日志；首次出现返回 True，重复返回 False。"""
    _ensure_tables_once()
    uid = int(user_id)
    conn = _get_pg_conn()
    if conn is None:
        with _MEM_LOCK:
            k = (uid, event_key)
            if k in _MEM_ALERTS:
                return False
            _MEM_ALERTS.add(k)
            return True

    try:
        with conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO chan_watch_alert_log
                        (user_id, code, period, event_type, event_key, bar_time, summary)
                    VALUES (%s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (user_id, event_key) DO NOTHING
                    """,
                    (uid, code, period, event_type, event_key, bar_time, summary),
                )
                return cur.rowcount > 0
    finally:
        conn.close()


def clear_memory_store() -> None:
    """测试清理内存降级状态。"""
    with _MEM_LOCK:
        _MEM_SUBS.clear()
        _MEM_ALERTS.clear()
