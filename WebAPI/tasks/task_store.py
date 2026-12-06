"""task_run（任务运行台账）的 PG 持久化（design D13）。

连接约定与 monitor_store 一致：``PG_DSN`` 未配置或 PG 不可达时
``_get_pg_conn()`` 返回 None，写入静默降级（``create_run`` 返回 None），
读取返回空列表/None，不抛异常。

状态机：``queued`` → ``running`` → ``succeeded`` / ``failed``；仅 ``queued``
可被 ``cancel_run`` 置为 ``cancelled``。表结构由本模块惰性 DDL 维护，
``WebAPI/update-win.sql`` / ``update-mac.sql`` 只是变更记录。
"""

from __future__ import annotations

import logging
from typing import Any

from ..config import PG_DSN

log = logging.getLogger("tasks.store")

_COLS = "id, kind, status, progress, params, error, started_at, ended_at"

_DDL = (
    """
    CREATE TABLE IF NOT EXISTS task_run (
        id          SERIAL PRIMARY KEY,
        kind        VARCHAR,
        status      VARCHAR,
        progress    INT DEFAULT 0,
        params      JSONB DEFAULT '{}',
        error       TEXT,
        started_at  TIMESTAMPTZ,
        ended_at    TIMESTAMPTZ
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_task_run_kind_started
        ON task_run (kind, started_at DESC)
    """,
)

# PG 连接失败降级状态（仅状态翻转时记一次日志，防止每个请求刷屏）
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
            log.warning("PG 不可达，任务台账降级为无数据库模式: %s", e)
            _pg_down = True
        return None
    if _pg_down:
        log.info("PG 连接已恢复")
        _pg_down = False
    return conn


def ensure_tables() -> None:
    """惰性建表（幂等）。"""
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


# ---- 生命周期 ----

def create_run(kind: str, params: dict | None = None) -> int | None:
    """建立一条 queued 运行记录并返回 id；无 PG 返回 None。"""
    ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        return None
    from psycopg2.extras import Json

    try:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO task_run (kind, status, params) VALUES (%s, 'queued', %s) "
                "RETURNING id",
                (kind, Json(params or {})),
            )
            run_id = cur.fetchone()[0]
        conn.commit()
        return run_id
    finally:
        conn.close()


def start_run(run_id: int) -> bool | None:
    """queued → running 的原子认领（三态）。

    - True：认领成功，可以执行；
    - False：行存在但已不是 queued（典型是 cancelled），调用方应确认状态后再决定；
    - None：PG 不可达，无法判断（调用方应继续执行，只放弃本次台账写入）。
    """
    ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        return None
    try:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE task_run SET status = 'running', started_at = NOW() "
                "WHERE id = %s AND status = 'queued'",
                (run_id,),
            )
            claimed = cur.rowcount > 0
        conn.commit()
        return claimed
    finally:
        conn.close()


def set_progress(run_id: int, progress: int) -> None:
    """更新进度（0–100，由任务函数自行上报）。"""
    ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        return
    try:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE task_run SET progress = %s WHERE id = %s",
                (int(progress), run_id),
            )
        conn.commit()
    finally:
        conn.close()


def finish_run(run_id: int, status: str, error: str | None = None) -> None:
    """结束运行：写最终状态、错误与结束时间（succeeded / failed / skipped）。"""
    ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        return
    try:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE task_run SET status = %s, error = %s, ended_at = NOW() "
                "WHERE id = %s",
                (status, error, run_id),
            )
        conn.commit()
    finally:
        conn.close()


def mark_stale_running_failed() -> int:
    """把上次进程遗留的 running 行标记为 failed，返回处理行数。

    只处理 running：queued 行从未开始，保留给取消/重试语义。
    """
    ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        return 0
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE task_run
                SET status = 'failed',
                    error = COALESCE(error, '进程重启，任务中断'),
                    ended_at = NOW()
                WHERE status = 'running'
                """
            )
            count = cur.rowcount
        conn.commit()
        return count
    finally:
        conn.close()


def cancel_run(run_id: int) -> bool:
    """取消运行：仅 queued 可取消，返回是否成功。"""
    ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        return False
    try:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE task_run SET status = 'cancelled', ended_at = NOW() "
                "WHERE id = %s AND status = 'queued'",
                (run_id,),
            )
            cancelled = cur.rowcount > 0
        conn.commit()
        return cancelled
    finally:
        conn.close()


# ---- 查询 ----

def list_runs(kind: str = "", status: str = "", limit: int = 50) -> list[dict[str, Any]]:
    """按 kind/status 过滤的运行记录（新 id 在前，最多 limit 条）。"""
    ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        return []
    conditions: list[str] = []
    params: list[Any] = []
    if kind:
        conditions.append("kind = %s")
        params.append(kind)
    if status:
        conditions.append("status = %s")
        params.append(status)
    where = ("WHERE " + " AND ".join(conditions)) if conditions else ""
    params.append(int(limit))
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT {_COLS} FROM task_run {where} ORDER BY id DESC LIMIT %s",
                params,
            )
            rows = cur.fetchall()
    finally:
        conn.close()
    return [_row_to_run(row) for row in rows]


def get_run(run_id: int) -> dict[str, Any] | None:
    """按 id 取运行记录；不存在或无 PG 返回 None。"""
    ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        return None
    try:
        with conn.cursor() as cur:
            cur.execute(f"SELECT {_COLS} FROM task_run WHERE id = %s", (run_id,))
            row = cur.fetchone()
    finally:
        conn.close()
    return _row_to_run(row) if row else None


# ---- 辅助 ----

def _ms_epoch(dt) -> int | None:
    """TIMESTAMPTZ → 毫秒 epoch；None 原样返回。"""
    if dt is None:
        return None
    return int(dt.timestamp() * 1000)


def _row_to_run(row: tuple) -> dict[str, Any]:
    """DB 行 → 行字典（``{id, kind, status, progress, params, error, started_at, ended_at}``）。"""
    return {
        "id": row[0],
        "kind": row[1],
        "status": row[2],
        "progress": row[3] or 0,
        "params": row[4] or {},
        "error": row[5],
        "started_at": _ms_epoch(row[6]),
        "ended_at": _ms_epoch(row[7]),
    }
