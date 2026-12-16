# -*- coding: utf-8 -*-
"""
企微问答会话/消息 DAO — qa_session / qa_message 的 PG 持久化（design §9.2）。

与 qa_store 一致：强依赖 PG——连接失败直接 503、不做内存回退；惰性建表 +
原生 SQL（psycopg2）。会话与消息按 app_user(id) 归属（非遗留 chan_user）。

序列化约定：
    - created_at / last_active_at 均为毫秒 epoch 数字（与前端 QaRecord 一致）
    - entities / tool_calls 以 JSONB 原样读出（dict / list）

职责边界：本模块只做存储，不编排对话流程。用户消息由调用方（handler/API）
在跑 agent 之前落库；企微回调重发依赖 uq_qa_message_wecom_msg 去重。
"""

import logging
from typing import Any, Optional

from fastapi import HTTPException

from ..config import PG_DSN

log = logging.getLogger("wecom.session_store")

_SESSION_COLS = (
    "id, user_id, channel, status, last_code, last_period, created_at, last_active_at"
)
_MESSAGE_COLS = (
    "id, session_id, user_id, role, channel, msg_type, content, agent, intent, "
    "confidence, entities, tool_calls, tokens_in, tokens_out, latency_ms, status, "
    "error, wecom_msg_id, req_id, created_at"
)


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


# ---- 表确保 ----

def _ensure_tables():
    """惰性建表/建索引（与 update-win.sql 的幂等 DDL 一致）。"""
    conn = _get_pg_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS qa_session (
                    id            SERIAL PRIMARY KEY,
                    user_id       INTEGER NOT NULL REFERENCES app_user(id),
                    channel       VARCHAR NOT NULL,
                    status        VARCHAR NOT NULL DEFAULT 'open',
                    last_code     VARCHAR,
                    last_period   VARCHAR,
                    created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    last_active_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
                """
            )
            cur.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_qa_session_user_open
                    ON qa_session (user_id, channel, status)
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS qa_message (
                    id            SERIAL PRIMARY KEY,
                    session_id    INTEGER NOT NULL REFERENCES qa_session(id),
                    user_id       INTEGER NOT NULL REFERENCES app_user(id),
                    role          VARCHAR NOT NULL,
                    channel       VARCHAR NOT NULL,
                    msg_type      VARCHAR NOT NULL DEFAULT 'text',
                    content       TEXT NOT NULL,
                    agent         VARCHAR,
                    intent        VARCHAR,
                    confidence    REAL,
                    entities      JSONB,
                    tool_calls    JSONB,
                    tokens_in     INTEGER,
                    tokens_out    INTEGER,
                    latency_ms    INTEGER,
                    status        VARCHAR NOT NULL DEFAULT 'ok',
                    error         TEXT,
                    wecom_msg_id  VARCHAR,
                    req_id        VARCHAR,
                    created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
                """
            )
            cur.execute(
                """
                CREATE UNIQUE INDEX IF NOT EXISTS uq_qa_message_wecom_msg
                    ON qa_message (wecom_msg_id) WHERE wecom_msg_id IS NOT NULL
                """
            )
            cur.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_qa_message_user_created
                    ON qa_message (user_id, created_at DESC)
                """
            )
            cur.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_qa_message_session
                    ON qa_message (session_id)
                """
            )
        conn.commit()
    finally:
        conn.close()


# ---- 行转换 ----

def _ms_epoch(dt) -> Optional[int]:
    """TIMESTAMPTZ → 毫秒 epoch 数字。"""
    if dt is None:
        return None
    return int(dt.timestamp() * 1000)


def _row_to_session(row: tuple) -> dict[str, Any]:
    """qa_session 行 → 会话字典（时间字段毫秒 epoch）。"""
    (
        session_id,
        user_id,
        channel,
        status,
        last_code,
        last_period,
        created_at,
        last_active_at,
    ) = row
    return {
        "id": session_id,
        "user_id": user_id,
        "channel": channel,
        "status": status,
        "last_code": last_code,
        "last_period": last_period,
        "created_at": _ms_epoch(created_at),
        "last_active_at": _ms_epoch(last_active_at),
    }


def _row_to_message(row: tuple) -> dict[str, Any]:
    """qa_message 行 → 消息字典（JSONB 原样，created_at 毫秒 epoch）。"""
    (
        msg_id,
        session_id,
        user_id,
        role,
        channel,
        msg_type,
        content,
        agent,
        intent,
        confidence,
        entities,
        tool_calls,
        tokens_in,
        tokens_out,
        latency_ms,
        status,
        error,
        wecom_msg_id,
        req_id,
        created_at,
    ) = row
    return {
        "id": msg_id,
        "session_id": session_id,
        "user_id": user_id,
        "role": role,
        "channel": channel,
        "msg_type": msg_type,
        "content": content,
        "agent": agent,
        "intent": intent,
        "confidence": confidence,
        "entities": entities,
        "tool_calls": tool_calls,
        "tokens_in": tokens_in,
        "tokens_out": tokens_out,
        "latency_ms": latency_ms,
        "status": status,
        "error": error,
        "wecom_msg_id": wecom_msg_id,
        "req_id": req_id,
        "created_at": _ms_epoch(created_at),
    }


def _json_or_none(value):
    """Python 对象 → JSONB 适配值（None 保持 SQL NULL）。"""
    if value is None:
        return None
    from psycopg2.extras import Json

    return Json(value)


def _is_wecom_msg_conflict(exc: Exception) -> bool:
    """是否仅因 uq_qa_message_wecom_msg 冲突（企微回调重发）。

    只认该唯一索引；主键序列漂移或后续新增唯一索引造成的冲突必须上抛，
    避免把真实写入失败静默当成"重复消息"丢弃。
    """
    from psycopg2 import errors

    if not isinstance(exc, errors.UniqueViolation):
        return False
    diag = getattr(exc, "diag", None)
    return diag is not None and diag.constraint_name == "uq_qa_message_wecom_msg"


# ---- 会话 ----

def get_open_session(user_id: int, channel: str) -> Optional[dict[str, Any]]:
    """取该用户在该渠道最近的 open 会话；跨自然日（Asia/Shanghai 24点）的先置 closed。"""
    _ensure_tables()
    conn = _get_pg_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE qa_session SET status = 'closed'
                WHERE user_id = %s AND channel = %s AND status = 'open'
                  AND (last_active_at AT TIME ZONE 'Asia/Shanghai')::date
                      < (NOW() AT TIME ZONE 'Asia/Shanghai')::date
                """,
                (user_id, channel),
            )
            cur.execute(
                f"""
                SELECT {_SESSION_COLS}
                FROM qa_session
                WHERE user_id = %s AND channel = %s AND status = 'open'
                ORDER BY last_active_at DESC, id DESC
                LIMIT 1
                """,
                (user_id, channel),
            )
            row = cur.fetchone()
        conn.commit()
        return _row_to_session(row) if row else None
    finally:
        conn.close()


def create_session(user_id: int, channel: str) -> dict[str, Any]:
    """新建 open 会话并返回。"""
    _ensure_tables()
    conn = _get_pg_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"""INSERT INTO qa_session (user_id, channel)
                    VALUES (%s, %s)
                    RETURNING {_SESSION_COLS}""",
                (user_id, channel),
            )
            row = cur.fetchone()
        conn.commit()
        return _row_to_session(row)
    finally:
        conn.close()


def close_session(session_id: int) -> None:
    """关闭会话（幂等：不存在或已关闭均无副作用）。"""
    _ensure_tables()
    conn = _get_pg_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE qa_session SET status = 'closed' WHERE id = %s",
                (session_id,),
            )
        conn.commit()
    finally:
        conn.close()


def get_session(session_id: int) -> Optional[dict[str, Any]]:
    """按 id 取会话（不存在返回 None；权限判断由调用方负责）。"""
    _ensure_tables()
    conn = _get_pg_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT {_SESSION_COLS} FROM qa_session WHERE id = %s",
                (session_id,),
            )
            row = cur.fetchone()
        return _row_to_session(row) if row else None
    finally:
        conn.close()


def list_sessions(
    user_id: Optional[int] = None, limit: int = 100
) -> list[dict[str, Any]]:
    """会话列表（最近活跃优先）；user_id=None 时返回全部（管理页用）。

    limit 由调用方钳制（管理接口上限 500）；这里只做最终 LIMIT。
    """
    _ensure_tables()
    conn = _get_pg_conn()
    try:
        with conn.cursor() as cur:
            if user_id is None:
                cur.execute(
                    f"""SELECT {_SESSION_COLS} FROM qa_session
                        ORDER BY last_active_at DESC, id DESC
                        LIMIT %s""",
                    (int(limit),),
                )
            else:
                cur.execute(
                    f"""SELECT {_SESSION_COLS} FROM qa_session
                        WHERE user_id = %s
                        ORDER BY last_active_at DESC, id DESC
                        LIMIT %s""",
                    (int(user_id), int(limit)),
                )
            rows = cur.fetchall()
        return [_row_to_session(r) for r in rows]
    finally:
        conn.close()


def migrate_user(old_user_id: int, new_user_id: int) -> dict[str, int]:
    """把旧用户名下的会话与消息整体迁移到新用户（企微绑定已有账号时用）。

    顺序按 FK 语义：先 qa_session.user_id，再 qa_message.user_id；目标用户必须
    已存在（FK 约束兜底）。返回受影响行数 {sessions, messages}，便于审计日志。
    """
    _ensure_tables()
    conn = _get_pg_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE qa_session SET user_id = %s WHERE user_id = %s",
                (new_user_id, old_user_id),
            )
            sessions = cur.rowcount
            cur.execute(
                "UPDATE qa_message SET user_id = %s WHERE user_id = %s",
                (new_user_id, old_user_id),
            )
            messages = cur.rowcount
        conn.commit()
        return {"sessions": sessions, "messages": messages}
    finally:
        conn.close()


def touch_session(
    session_id: int,
    last_code: Optional[str] = None,
    last_period: Optional[str] = None,
) -> None:
    """刷新 last_active_at；last_code/last_period 仅非 None 时覆盖。"""
    _ensure_tables()
    sets = ["last_active_at = NOW()"]
    params: list[Any] = []
    if last_code is not None:
        sets.append("last_code = %s")
        params.append(last_code)
    if last_period is not None:
        sets.append("last_period = %s")
        params.append(last_period)
    params.append(session_id)

    conn = _get_pg_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"UPDATE qa_session SET {', '.join(sets)} WHERE id = %s",
                params,
            )
        conn.commit()
    finally:
        conn.close()


# ---- 消息 ----

def list_messages(session_id: int) -> list[dict[str, Any]]:
    """会话内消息，created_at 正序。"""
    _ensure_tables()
    conn = _get_pg_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"""SELECT {_MESSAGE_COLS}
                    FROM qa_message
                    WHERE session_id = %s
                    ORDER BY created_at ASC, id ASC""",
                (session_id,),
            )
            return [_row_to_message(r) for r in cur.fetchall()]
    finally:
        conn.close()


def append_user_message(
    session_id: int,
    user_id: int,
    channel: str,
    content: str,
    msg_type: str,
    wecom_msg_id: Optional[str],
    req_id: Optional[str],
) -> Optional[dict[str, Any]]:
    """落一条用户消息；wecom_msg_id 撞唯一索引（回调重发）→ 返回 None 去重。"""
    _ensure_tables()
    conn = _get_pg_conn()
    try:
        with conn.cursor() as cur:
            try:
                cur.execute(
                    f"""INSERT INTO qa_message
                            (session_id, user_id, role, channel, msg_type, content,
                             wecom_msg_id, req_id)
                        VALUES (%s, %s, 'user', %s, %s, %s, %s, %s)
                        RETURNING {_MESSAGE_COLS}""",
                    (
                        session_id,
                        user_id,
                        channel,
                        msg_type,
                        content,
                        wecom_msg_id,
                        req_id,
                    ),
                )
                row = cur.fetchone()
            except Exception as e:  # 唯一冲突 → 事务已中止，回滚后按去重返回
                conn.rollback()
                if _is_wecom_msg_conflict(e):
                    log.info("企微消息去重: wecom_msg_id=%s", wecom_msg_id)
                    return None
                raise
        conn.commit()
        return _row_to_message(row)
    finally:
        conn.close()


def append_assistant_message(
    session_id: int,
    user_id: int,
    channel: str,
    content: str,
    agent: Optional[str],
    intent: Optional[str],
    confidence: Optional[float],
    entities: Optional[dict],
    tool_calls: Optional[list],
    tokens_in: Optional[int],
    tokens_out: Optional[int],
    latency_ms: Optional[int],
    status: str,
    error: Optional[str],
    req_id: Optional[str],
) -> dict[str, Any]:
    """落一条 assistant 消息（最终回答/失败说明），返回消息字典。"""
    _ensure_tables()
    conn = _get_pg_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"""INSERT INTO qa_message
                        (session_id, user_id, role, channel, content, agent, intent,
                         confidence, entities, tool_calls, tokens_in, tokens_out,
                         latency_ms, status, error, req_id)
                    VALUES (%s, %s, 'assistant', %s, %s, %s, %s, %s, %s, %s, %s,
                            %s, %s, %s, %s, %s)
                    RETURNING {_MESSAGE_COLS}""",
                (
                    session_id,
                    user_id,
                    channel,
                    content,
                    agent,
                    intent,
                    confidence,
                    _json_or_none(entities),
                    _json_or_none(tool_calls),
                    tokens_in,
                    tokens_out,
                    latency_ms,
                    status,
                    error,
                    req_id,
                ),
            )
            row = cur.fetchone()
        conn.commit()
        return _row_to_message(row)
    finally:
        conn.close()


# ---- 限流计数（按 role='user'） ----

def count_recent(user_id: int, seconds: int) -> int:
    """近 N 秒内该用户的提问数。"""
    _ensure_tables()
    conn = _get_pg_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """SELECT COUNT(*) FROM qa_message
                   WHERE user_id = %s AND role = 'user'
                     AND created_at >= NOW() - make_interval(secs => %s)""",
                (user_id, seconds),
            )
            return int(cur.fetchone()[0])
    finally:
        conn.close()


def count_today(user_id: int) -> int:
    """当天该用户的提问数（以数据库会话时区的零点为界）。"""
    _ensure_tables()
    conn = _get_pg_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """SELECT COUNT(*) FROM qa_message
                   WHERE user_id = %s AND role = 'user'
                     AND created_at >= CURRENT_DATE""",
                (user_id,),
            )
            return int(cur.fetchone()[0])
    finally:
        conn.close()
