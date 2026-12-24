# -*- coding: utf-8 -*-
"""代码改动提案 / 任务 / 结果 outbox 的 PG 持久化（惰性 DDL）。

边界：
- PG 未配置或不可达：读返回空/None，写返回 None/False，不向调用方抛异常；
- 只有 ``confirm_job`` / ``claim_next_job`` 这类带原状态条件的 UPDATE 才能推进状态，
  重复确认/并发 worker 不会重复执行；
- 时间字段对外统一为毫秒 epoch（与 ``alert_trigger`` 等一致）。
"""

from __future__ import annotations

import json
import logging
from datetime import datetime

import psycopg2

from ..config import PG_DSN

log = logging.getLogger("dev_agent.job_store")

_JOB_COLS = (
    "id, kind, status, stage, user_id, wecom_userid, session_id, channel, title, "
    "request_text, plan, validation, remote, base_branch, base_sha, branch, "
    "worktree, commit_sha, result_summary, error, restart_status, heartbeat_at, "
    "created_at, confirmed_at, started_at, finished_at, updated_at"
)

_OUTBOX_COLS = (
    "id, job_id, user_id, event, title, body, status, attempts, error, "
    "created_at, sent_at"
)

_PG_DOWN_LOGGED = False


def _get_pg_conn():
    """获取 PG 连接；未配置/不可达返回 None（降级）。"""
    global _PG_DOWN_LOGGED
    if not PG_DSN:
        return None
    try:
        conn = psycopg2.connect(PG_DSN, connect_timeout=2)
    except psycopg2.OperationalError as e:
        if not _PG_DOWN_LOGGED:
            log.warning("PG 不可达，代码任务存储降级: %s", e)
            _PG_DOWN_LOGGED = True
        return None
    if _PG_DOWN_LOGGED:
        log.info("PG 连接已恢复（代码任务存储）")
        _PG_DOWN_LOGGED = False
    return conn


def _ensure_tables() -> None:
    conn = _get_pg_conn()
    if conn is None:
        return
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS dev_job (
                    id               SERIAL PRIMARY KEY,
                    kind             VARCHAR(16) NOT NULL DEFAULT 'code_change',
                    status           VARCHAR(16) NOT NULL DEFAULT 'proposed',
                    stage            VARCHAR(24) NOT NULL DEFAULT '',
                    user_id          INTEGER NOT NULL,
                    wecom_userid     VARCHAR NOT NULL DEFAULT '',
                    session_id       INTEGER,
                    channel          VARCHAR(16) NOT NULL DEFAULT 'wecom',
                    title            VARCHAR NOT NULL DEFAULT '',
                    request_text     TEXT NOT NULL DEFAULT '',
                    plan             TEXT NOT NULL DEFAULT '',
                    validation       TEXT NOT NULL DEFAULT '',
                    remote           VARCHAR(64) NOT NULL DEFAULT '',
                    base_branch      VARCHAR NOT NULL DEFAULT '',
                    base_sha         VARCHAR NOT NULL DEFAULT '',
                    branch           VARCHAR NOT NULL DEFAULT '',
                    worktree         VARCHAR NOT NULL DEFAULT '',
                    commit_sha       VARCHAR NOT NULL DEFAULT '',
                    result_summary   TEXT NOT NULL DEFAULT '',
                    error            TEXT NOT NULL DEFAULT '',
                    restart_status   VARCHAR(24) NOT NULL DEFAULT '',
                    heartbeat_at     TIMESTAMPTZ,
                    created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    confirmed_at     TIMESTAMPTZ,
                    started_at       TIMESTAMPTZ,
                    finished_at      TIMESTAMPTZ,
                    updated_at       TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
                """
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_dev_job_status "
                "ON dev_job (status, id)"
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_dev_job_user "
                "ON dev_job (user_id, channel, status, created_at DESC)"
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS dev_outbox (
                    id         SERIAL PRIMARY KEY,
                    job_id     INTEGER NOT NULL,
                    user_id    INTEGER NOT NULL,
                    event      VARCHAR(32) NOT NULL DEFAULT 'status',
                    title      VARCHAR NOT NULL DEFAULT '',
                    body       TEXT NOT NULL DEFAULT '',
                    status     VARCHAR(16) NOT NULL DEFAULT 'pending',
                    attempts   INTEGER NOT NULL DEFAULT 0,
                    error      TEXT NOT NULL DEFAULT '',
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    sent_at    TIMESTAMPTZ
                )
                """
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_dev_outbox_pending "
                "ON dev_outbox (status, id)"
            )
        conn.commit()
    finally:
        conn.close()


def ensure_tables() -> None:
    _ensure_tables()


def _ms(value) -> int | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return int(value.timestamp() * 1000)
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _json(value) -> str:
    return json.dumps(value if value is not None else {}, ensure_ascii=False)


def _row_to_job(row) -> dict:
    return {
        "id": row[0],
        "kind": row[1],
        "status": row[2],
        "stage": row[3],
        "user_id": row[4],
        "wecom_userid": row[5],
        "session_id": row[6],
        "channel": row[7],
        "title": row[8],
        "request_text": row[9],
        "plan": row[10],
        "validation": row[11],
        "remote": row[12],
        "base_branch": row[13],
        "base_sha": row[14],
        "branch": row[15],
        "worktree": row[16],
        "commit_sha": row[17],
        "result_summary": row[18],
        "error": row[19],
        "restart_status": row[20],
        "heartbeat_at": _ms(row[21]),
        "created_at": _ms(row[22]),
        "confirmed_at": _ms(row[23]),
        "started_at": _ms(row[24]),
        "finished_at": _ms(row[25]),
        "updated_at": _ms(row[26]),
    }


def _row_to_outbox(row) -> dict:
    return {
        "id": row[0],
        "job_id": row[1],
        "user_id": row[2],
        "event": row[3],
        "title": row[4],
        "body": row[5],
        "status": row[6],
        "attempts": row[7],
        "error": row[8],
        "created_at": _ms(row[9]),
        "sent_at": _ms(row[10]),
    }


# ---- 提案 ----

def create_proposal(
    *,
    kind: str,
    user_id: int,
    wecom_userid: str,
    session_id: int | None,
    channel: str,
    title: str,
    request_text: str,
    plan: str = "",
    validation: str = "",
    remote: str = "",
    base_branch: str = "",
) -> dict | None:
    """登记新提案；同一用户/渠道的旧待确认提案自动置 expired（新提案取代旧提案）。"""
    _ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        return None
    try:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE dev_job SET status = 'expired', updated_at = NOW() "
                "WHERE user_id = %s AND channel = %s AND status = 'proposed'",
                (int(user_id), channel),
            )
            cur.execute(
                f"""
                INSERT INTO dev_job
                    (kind, status, user_id, wecom_userid, session_id, channel,
                     title, request_text, plan, validation, remote, base_branch)
                VALUES (%s, 'proposed', %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                RETURNING {_JOB_COLS}
                """,
                (
                    kind,
                    int(user_id),
                    wecom_userid or "",
                    session_id,
                    channel,
                    title or "",
                    request_text or "",
                    plan or "",
                    validation or "",
                    remote or "",
                    base_branch or "",
                ),
            )
            row = cur.fetchone()
        conn.commit()
        return _row_to_job(row) if row else None
    except Exception as e:  # noqa: BLE001
        conn.rollback()
        log.warning("创建代码任务提案失败: %s", e)
        return None
    finally:
        conn.close()


def get_job(job_id: int) -> dict | None:
    _ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        return None
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT {_JOB_COLS} FROM dev_job WHERE id = %s", (int(job_id),)
            )
            row = cur.fetchone()
        return _row_to_job(row) if row else None
    finally:
        conn.close()


def list_active_proposals(
    *,
    user_id: int,
    channel: str,
    session_id: int | None = None,
    ttl_minutes: int = 30,
) -> list[dict]:
    """当前用户/渠道尚未过期的待确认提案（按 id 倒序）。"""
    _ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        return []
    try:
        with conn.cursor() as cur:
            if session_id is not None:
                cur.execute(
                    f"SELECT {_JOB_COLS} FROM dev_job "
                    "WHERE user_id = %s AND channel = %s AND status = 'proposed' "
                    "AND created_at >= NOW() - make_interval(mins => %s) "
                    "AND (session_id = %s OR session_id IS NULL) ORDER BY id DESC",
                    (int(user_id), channel, int(ttl_minutes), int(session_id)),
                )
            else:
                cur.execute(
                    f"SELECT {_JOB_COLS} FROM dev_job "
                    "WHERE user_id = %s AND channel = %s AND status = 'proposed' "
                    "AND created_at >= NOW() - make_interval(mins => %s) "
                    "ORDER BY id DESC",
                    (int(user_id), channel, int(ttl_minutes)),
                )
            rows = cur.fetchall()
        return [_row_to_job(r) for r in rows]
    except Exception as e:  # noqa: BLE001
        log.warning("读取待确认提案失败: %s", e)
        return []
    finally:
        conn.close()


def expire_proposal(job_id: int) -> bool:
    """把一条 proposed 置为 expired（过期清理）。"""
    _ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        return False
    try:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE dev_job SET status = 'expired', updated_at = NOW() "
                "WHERE id = %s AND status = 'proposed'",
                (int(job_id),),
            )
            changed = cur.rowcount > 0
        conn.commit()
        return changed
    except Exception as e:  # noqa: BLE001
        conn.rollback()
        log.warning("过期提案失败 job=%s: %s", job_id, e)
        return False
    finally:
        conn.close()


def confirm_job(
    job_id: int,
    *,
    user_id: int,
    wecom_userid: str,
    channel: str,
    ttl_minutes: int = 30,
    base_branch: str = "",
    base_sha: str = "",
    branch: str = "",
    remote: str = "",
) -> dict | None:
    """原子迁移 proposed→confirmed；成功返回更新后的任务，否则 None。"""
    _ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        return None
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"""
                UPDATE dev_job
                   SET status = 'confirmed',
                       confirmed_at = NOW(),
                       updated_at = NOW(),
                       base_branch = COALESCE(NULLIF(%s, ''), base_branch),
                       base_sha = COALESCE(NULLIF(%s, ''), base_sha),
                       branch = COALESCE(NULLIF(%s, ''), branch),
                       remote = COALESCE(NULLIF(%s, ''), remote)
                 WHERE id = %s
                   AND status = 'proposed'
                   AND user_id = %s
                   AND wecom_userid = %s
                   AND channel = %s
                   AND created_at >= NOW() - make_interval(mins => %s)
                RETURNING {_JOB_COLS}
                """,
                (
                    base_branch or "",
                    base_sha or "",
                    branch or "",
                    remote or "",
                    int(job_id),
                    int(user_id),
                    wecom_userid or "",
                    channel,
                    int(ttl_minutes),
                ),
            )
            row = cur.fetchone()
        conn.commit()
        return _row_to_job(row) if row else None
    except Exception as e:  # noqa: BLE001
        conn.rollback()
        log.warning("确认提案失败 job=%s: %s", job_id, e)
        return None
    finally:
        conn.close()


def cancel_job(
    job_id: int, *, user_id: int, wecom_userid: str, channel: str
) -> dict | None:
    """原子迁移 proposed→cancelled；他人/非待确认返回 None。"""
    _ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        return None
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"""
                UPDATE dev_job
                   SET status = 'cancelled', updated_at = NOW()
                 WHERE id = %s AND status = 'proposed' AND user_id = %s
                   AND wecom_userid = %s AND channel = %s
                RETURNING {_JOB_COLS}
                """,
                (int(job_id), int(user_id), wecom_userid or "", channel),
            )
            row = cur.fetchone()
        conn.commit()
        return _row_to_job(row) if row else None
    except Exception as e:  # noqa: BLE001
        conn.rollback()
        log.warning("取消提案失败 job=%s: %s", job_id, e)
        return None
    finally:
        conn.close()


# ---- worker 队列 ----

def claim_next_job() -> dict | None:
    """取最早一个 confirmed/queued 任务并原子置为 running。"""
    _ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        return None
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"""
                UPDATE dev_job
                   SET status = 'running',
                       started_at = COALESCE(started_at, NOW()),
                       heartbeat_at = NOW(),
                       updated_at = NOW()
                 WHERE id = (
                     SELECT id FROM dev_job
                      WHERE status IN ('confirmed', 'queued')
                      ORDER BY id
                      LIMIT 1
                      FOR UPDATE SKIP LOCKED
                 )
                RETURNING {_JOB_COLS}
                """
            )
            row = cur.fetchone()
        conn.commit()
        return _row_to_job(row) if row else None
    except Exception as e:  # noqa: BLE001
        conn.rollback()
        log.warning("领取代码任务失败: %s", e)
        return None
    finally:
        conn.close()


def update_job(job_id: int, **fields) -> dict | None:
    """更新任务的可写字段（白名单），带条件只允许 running。"""
    allowed = {
        "stage",
        "branch",
        "worktree",
        "commit_sha",
        "result_summary",
        "error",
        "restart_status",
        "base_branch",
        "base_sha",
        "heartbeat_at",
    }
    patch = {k: v for k, v in fields.items() if k in allowed}
    if not patch:
        return get_job(job_id)
    _ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        return None
    try:
        set_parts = []
        values: list = []
        for key, value in patch.items():
            if key == "heartbeat_at":
                set_parts.append("heartbeat_at = NOW()")
            else:
                set_parts.append(f"{key} = %s")
                values.append(value)
        set_parts.append("updated_at = NOW()")
        values.append(int(job_id))
        with conn.cursor() as cur:
            cur.execute(
                f"UPDATE dev_job SET {', '.join(set_parts)} WHERE id = %s "
                f"RETURNING {_JOB_COLS}",
                values,
            )
            row = cur.fetchone()
        conn.commit()
        return _row_to_job(row) if row else None
    except Exception as e:  # noqa: BLE001
        conn.rollback()
        log.warning("更新代码任务失败 job=%s: %s", job_id, e)
        return None
    finally:
        conn.close()


def finish_job(
    job_id: int,
    *,
    status: str,
    result_summary: str = "",
    error: str = "",
    commit_sha: str = "",
    restart_status: str = "",
) -> dict | None:
    """把 running/confirmed 任务置为 done/failed，写最终字段。"""
    _ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        return None
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"""
                UPDATE dev_job
                   SET status = %s,
                       result_summary = COALESCE(NULLIF(%s, ''), result_summary),
                       error = %s,
                       commit_sha = COALESCE(NULLIF(%s, ''), commit_sha),
                       restart_status = COALESCE(NULLIF(%s, ''), restart_status),
                       stage = '',
                       finished_at = NOW(),
                       updated_at = NOW()
                 WHERE id = %s AND status IN ('running', 'confirmed', 'queued')
                RETURNING {_JOB_COLS}
                """,
                (
                    status,
                    result_summary or "",
                    error or "",
                    commit_sha or "",
                    restart_status or "",
                    int(job_id),
                ),
            )
            row = cur.fetchone()
        conn.commit()
        return _row_to_job(row) if row else None
    except Exception as e:  # noqa: BLE001
        conn.rollback()
        log.warning("结束代码任务失败 job=%s: %s", job_id, e)
        return None
    finally:
        conn.close()


def mark_stale_running_failed(timeout_minutes: int = 10) -> int:
    """把心跳超过 timeout_minutes 的 running 任务标 failed（API 启动/巡检）。"""
    _ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        return 0
    try:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE dev_job SET status = 'failed', stage = '', "
                "error = COALESCE(NULLIF(error, ''), 'worker 心跳超时'), "
                "result_summary = COALESCE(NULLIF(result_summary, ''), '任务执行中断'), "
                "finished_at = NOW(), updated_at = NOW() "
                "WHERE status = 'running' "
                "AND (heartbeat_at IS NULL OR heartbeat_at < NOW() - make_interval(mins => %s))",
                (int(timeout_minutes),),
            )
            count = cur.rowcount
        conn.commit()
        return count
    except Exception as e:  # noqa: BLE001
        conn.rollback()
        log.warning("清理心跳超时任务失败: %s", e)
        return 0
    finally:
        conn.close()


def has_pending_jobs() -> bool:
    """是否有 confirmed/queued 任务等待 worker（API 启动恢复用）。"""
    _ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        return False
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT 1 FROM dev_job WHERE status IN ('confirmed', 'queued') LIMIT 1"
            )
            return cur.fetchone() is not None
    except Exception as e:  # noqa: BLE001
        log.warning("查询待执行任务失败: %s", e)
        return False
    finally:
        conn.close()


def worker_alive() -> bool:
    """粗略判断是否已有 running 任务（用于 API 启动补清理，不替代 advisory lock）。"""
    _ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        return False
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT 1 FROM dev_job WHERE status = 'running' LIMIT 1"
            )
            return cur.fetchone() is not None
    finally:
        conn.close()


# ---- outbox ----

def enqueue_outbox(
    job_id: int, user_id: int, event: str, title: str, body: str
) -> dict | None:
    _ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        return None
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"""
                INSERT INTO dev_outbox (job_id, user_id, event, title, body)
                VALUES (%s, %s, %s, %s, %s)
                RETURNING {_OUTBOX_COLS}
                """,
                (int(job_id), int(user_id), event or "status", title or "", body or ""),
            )
            row = cur.fetchone()
        conn.commit()
        return _row_to_outbox(row) if row else None
    except Exception as e:  # noqa: BLE001
        conn.rollback()
        log.warning("写结果 outbox 失败 job=%s: %s", job_id, e)
        return None
    finally:
        conn.close()


def list_pending_outbox(limit: int = 20, max_attempts: int = 5) -> list[dict]:
    """待发/上次失败可重试的 outbox 行（按 id 升序）。"""
    _ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        return []
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT {_OUTBOX_COLS} FROM dev_outbox "
                "WHERE status IN ('pending', 'failed') AND attempts < %s "
                "ORDER BY id LIMIT %s",
                (int(max_attempts), int(limit)),
            )
            rows = cur.fetchall()
        return [_row_to_outbox(r) for r in rows]
    except Exception as e:  # noqa: BLE001
        log.warning("读取待发 outbox 失败: %s", e)
        return []
    finally:
        conn.close()


def mark_outbox_sent(outbox_id: int) -> bool:
    _ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        return False
    try:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE dev_outbox SET status = 'sent', sent_at = NOW(), "
                "error = '' WHERE id = %s",
                (int(outbox_id),),
            )
            changed = cur.rowcount > 0
        conn.commit()
        return changed
    except Exception as e:  # noqa: BLE001
        conn.rollback()
        log.warning("标记 outbox 已发送失败 id=%s: %s", outbox_id, e)
        return False
    finally:
        conn.close()


def mark_outbox_failed(outbox_id: int, error: str) -> bool:
    _ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        return False
    try:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE dev_outbox SET status = 'failed', attempts = attempts + 1, "
                "error = %s WHERE id = %s",
                (str(error or "")[:1000], int(outbox_id)),
            )
            changed = cur.rowcount > 0
        conn.commit()
        return changed
    except Exception as e:  # noqa: BLE001
        conn.rollback()
        log.warning("标记 outbox 失败失败 id=%s: %s", outbox_id, e)
        return False
    finally:
        conn.close()


__all__ = [
    "ensure_tables",
    "create_proposal",
    "get_job",
    "list_active_proposals",
    "expire_proposal",
    "confirm_job",
    "cancel_job",
    "claim_next_job",
    "update_job",
    "finish_job",
    "mark_stale_running_failed",
    "worker_alive",
    "has_pending_jobs",
    "enqueue_outbox",
    "list_pending_outbox",
    "mark_outbox_sent",
    "mark_outbox_failed",
]
