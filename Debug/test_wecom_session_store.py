# -*- coding: utf-8 -*-
"""
企微问答会话/消息存储冒烟测试 — WebAPI/wecom/session_store。

运行（worktree 根目录）：
    PYTHONPATH=. .venv/Scripts/python.exe Debug/test_wecom_session_store.py

依赖本机 PG（PG_DSN 可覆盖）。会创建临时用户 wecom_smoke_user，
结束时按 FK 顺序清理 qa_message → qa_session → app_user（断言失败也清理）。
"""

import os

os.environ.setdefault(
    "PG_DSN",
    "host=127.0.0.1 port=5432 dbname=chan user=postgres password=postgres",
)

import time

import psycopg2
from psycopg2 import errors as pg_errors
from psycopg2 import sql

from WebAPI import auth, system_store
from WebAPI.wecom import session_store

USERNAME = "wecom_smoke_user"
GUARD_INDEX = "tmp_uq_qa_message_guard_smoke"


def _conn():
    """测试自用的原始 PG 连接（清理/回拨时间用，不走 DAO）。"""
    return psycopg2.connect(os.environ["PG_DSN"])


def _ensure_user_id_sequence() -> None:
    """临时用户前置：app_user 序列只升不降，落后时告警（不静默修复环境）。

    本机 app_user 附着的序列可能落后于存量 id（历史导入未校正），新建用户会撞
    主键。这里仅在 nextval 会落在 MAX(id) 以内时上调到 MAX(id) 并打印 WARN，
    保留"目标环境 create_user 是否可用"的真实信号。
    """
    conn = _conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT pg_get_serial_sequence('app_user', 'id')")
            seq = cur.fetchone()[0]
            assert seq, "app_user 缺少自增序列"
            seq_ref = sql.SQL(".").join(
                sql.Identifier(part) for part in seq.split(".")
            )
            cur.execute(
                sql.SQL("SELECT last_value, is_called FROM {}").format(seq_ref)
            )
            last_value, is_called = cur.fetchone()
            next_id = last_value + 1 if is_called else last_value
            cur.execute("SELECT COALESCE(MAX(id), 0) FROM app_user")
            max_id = cur.fetchone()[0]
            if next_id <= max_id:
                # 单语句内取 GREATEST(序列当前值, MAX(id))，并发 nextval 也不会回退。
                cur.execute(
                    sql.SQL(
                        "SELECT setval(%s::regclass, "
                        "GREATEST((SELECT last_value FROM {}), %s), true)"
                    ).format(seq_ref),
                    (seq, max_id),
                )
                print(
                    "[setup][WARN] app_user 序列落后: nextval=%s <= MAX(id)=%s，"
                    "已上调到 %s（仅冒烟测试；生产环境需单独修复）"
                    % (next_id, max_id, max_id)
                )
        conn.commit()
    finally:
        conn.close()


def _purge_leftover() -> None:
    """清掉上次失败运行可能残留的同名用户及其会话/消息。"""
    conn = _conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT id FROM app_user WHERE username = %s", (USERNAME,))
            row = cur.fetchone()
            if not row:
                return
            uid = row[0]
            cur.execute("SELECT to_regclass('qa_message')")
            if cur.fetchone()[0]:
                cur.execute("DELETE FROM qa_message WHERE user_id = %s", (uid,))
            cur.execute("SELECT to_regclass('qa_session')")
            if cur.fetchone()[0]:
                cur.execute("DELETE FROM qa_session WHERE user_id = %s", (uid,))
            cur.execute("DELETE FROM app_user WHERE id = %s", (uid,))
        conn.commit()
    finally:
        conn.close()


def _cleanup_user(user_id: int) -> None:
    """按 FK 顺序删除 qa_message → qa_session → app_user。"""
    conn = _conn()
    try:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM qa_message WHERE user_id = %s", (user_id,))
            cur.execute("DELETE FROM qa_session WHERE user_id = %s", (user_id,))
        conn.commit()
    finally:
        conn.close()
    system_store.delete_user(user_id)


def _session_status(session_id: int) -> str:
    """读取会话状态（验证超时被置 closed）。"""
    conn = _conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT status FROM qa_session WHERE id = %s", (session_id,))
            return cur.fetchone()[0]
    finally:
        conn.close()


def _backdate_session(session_id: int, hours: int) -> None:
    """把会话 last_active_at 回拨指定小时数（模拟超 24h 未活跃）。"""
    conn = _conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE qa_session SET last_active_at = NOW() - make_interval(hours => %s) "
                "WHERE id = %s",
                (hours, session_id),
            )
        conn.commit()
    finally:
        conn.close()


def _create_guard_index() -> None:
    """建一个临时部分唯一索引，用于验证"非 MsgId 唯一冲突必须上抛"。

    WHERE msg_type='guard-smoke' 排除既有行，测完在 finally 中 DROP。
    """
    conn = _conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                sql.SQL("DROP INDEX IF EXISTS {}").format(sql.Identifier(GUARD_INDEX))
            )
            cur.execute(
                sql.SQL(
                    "CREATE UNIQUE INDEX {} ON qa_message (session_id, msg_type) "
                    "WHERE msg_type = 'guard-smoke'"
                ).format(sql.Identifier(GUARD_INDEX))
            )
        conn.commit()
    finally:
        conn.close()


def _drop_guard_index() -> None:
    """删除临时唯一索引（断言失败也执行）。"""
    conn = _conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                sql.SQL("DROP INDEX IF EXISTS {}").format(sql.Identifier(GUARD_INDEX))
            )
        conn.commit()
    finally:
        conn.close()


def main() -> None:
    _purge_leftover()
    _ensure_user_id_sequence()
    user = None
    try:
        user = system_store.create_user(
            username=USERNAME,
            nickname="企微冒烟",
            password_hash=auth.hash_password("x" * 12),
            role_code="viewer",
        )
        uid = user["id"]
        now_ms = int(time.time() * 1000)

        # 1) 建会话
        session = session_store.create_session(uid, "wecom")
        assert session["user_id"] == uid, session
        assert session["channel"] == "wecom", session
        assert session["status"] == "open", session
        assert session["last_code"] is None, session
        assert session["last_period"] is None, session
        assert isinstance(session["created_at"], int), session
        assert abs(session["created_at"] - now_ms) < 120_000, session
        assert isinstance(session["last_active_at"], int), session
        sid = session["id"]
        print("[1] create_session ok, id=%s" % sid)

        opened = session_store.get_open_session(uid, "wecom")
        assert opened is not None and opened["id"] == sid, opened
        print("[2] get_open_session ok")

        # 2) 追加用户消息；同 MsgId 二次追加去重返回 None
        user_msg = session_store.append_user_message(
            sid, uid, "wecom", "贵州茅台怎么样", "text", "msg-001", "req-001"
        )
        assert user_msg is not None, "首次写入不应被去重"
        assert user_msg["role"] == "user", user_msg
        assert user_msg["session_id"] == sid, user_msg
        assert user_msg["content"] == "贵州茅台怎么样", user_msg
        assert user_msg["msg_type"] == "text", user_msg
        assert user_msg["wecom_msg_id"] == "msg-001", user_msg
        assert user_msg["req_id"] == "req-001", user_msg
        assert user_msg["status"] == "ok", user_msg
        assert isinstance(user_msg["created_at"], int), user_msg

        dup = session_store.append_user_message(
            sid, uid, "wecom", "贵州茅台怎么样", "text", "msg-001", "req-001"
        )
        assert dup is None, "同 MsgId 重复回调应返回 None（去重）"
        print("[3] append_user_message + MsgId 去重 ok")

        # 3) 追加 assistant 消息（JSONB entities/tool_calls 原样回读）
        assistant_msg = session_store.append_assistant_message(
            sid,
            uid,
            "wecom",
            "茅台当前处于上升结构。",
            "structure",
            "structure",
            0.92,
            {"code": "600519", "period": "day"},
            [{"name": "get_structure", "ok": True, "ms": 12}],
            120,
            45,
            800,
            "ok",
            None,
            "req-001",
        )
        assert assistant_msg["role"] == "assistant", assistant_msg
        assert assistant_msg["agent"] == "structure", assistant_msg
        assert assistant_msg["intent"] == "structure", assistant_msg
        assert abs(assistant_msg["confidence"] - 0.92) < 1e-6, assistant_msg
        assert assistant_msg["entities"] == {"code": "600519", "period": "day"}, assistant_msg
        assert assistant_msg["tool_calls"] == [
            {"name": "get_structure", "ok": True, "ms": 12}
        ], assistant_msg
        assert assistant_msg["tokens_in"] == 120, assistant_msg
        assert assistant_msg["tokens_out"] == 45, assistant_msg
        assert assistant_msg["latency_ms"] == 800, assistant_msg
        print("[4] append_assistant_message ok")

        # 4) list_messages：时间正序 + 字段完整
        msgs = session_store.list_messages(sid)
        assert len(msgs) == 2, msgs
        assert [m["role"] for m in msgs] == ["user", "assistant"], msgs
        assert msgs[0]["id"] == user_msg["id"], msgs
        assert msgs[1]["id"] == assistant_msg["id"], msgs
        assert msgs[0]["created_at"] <= msgs[1]["created_at"], msgs
        expected_keys = {
            "id",
            "session_id",
            "user_id",
            "role",
            "channel",
            "msg_type",
            "content",
            "agent",
            "intent",
            "confidence",
            "entities",
            "tool_calls",
            "tokens_in",
            "tokens_out",
            "latency_ms",
            "status",
            "error",
            "wecom_msg_id",
            "req_id",
            "created_at",
        }
        assert expected_keys <= set(msgs[0]), set(msgs[0])
        assert expected_keys <= set(msgs[1]), set(msgs[1])
        assert msgs[0]["entities"] is None, msgs[0]
        assert msgs[1]["wecom_msg_id"] is None, msgs[1]
        print("[5] list_messages 顺序/字段 ok")

        # 5) touch_session：更新 last_code/last_period，None 字段不覆盖
        session_store.touch_session(sid, last_code="600519", last_period="day")
        opened = session_store.get_open_session(uid, "wecom")
        assert opened["last_code"] == "600519", opened
        assert opened["last_period"] == "day", opened

        session_store.touch_session(sid, last_period="week")
        opened = session_store.get_open_session(uid, "wecom")
        assert opened["last_code"] == "600519", opened
        assert opened["last_period"] == "week", opened

        session_store.touch_session(sid)
        opened = session_store.get_open_session(uid, "wecom")
        assert opened["last_code"] == "600519", opened
        assert opened["last_period"] == "week", opened
        print("[6] touch_session ok")

        # 6) 限流计数（按 role='user'）
        assert session_store.count_recent(uid, 60) == 1, "近 60 秒用户消息应为 1"
        assert session_store.count_today(uid) == 1, "今日用户消息应为 1"
        print("[7] count_recent / count_today ok")

        # 7b) 非企微 MsgId 的唯一冲突必须上抛，不得被当作重发静默去重。
        #     用临时部分唯一索引 (session_id, msg_type) WHERE msg_type='guard-smoke'
        #     模拟"表上新增其它唯一约束"，测完 finally 删除，不留 schema 污染。
        _create_guard_index()
        try:
            guard_first = session_store.append_user_message(
                sid, uid, "wecom", "守卫消息一", "guard-smoke", "msg-guard-1", None
            )
            assert guard_first is not None, guard_first
            try:
                session_store.append_user_message(
                    sid, uid, "wecom", "守卫消息二", "guard-smoke", "msg-guard-2", None
                )
            except pg_errors.UniqueViolation as e:
                assert e.diag.constraint_name == GUARD_INDEX, e.diag.constraint_name
            else:
                raise AssertionError("非 MsgId 唯一冲突应上抛，不应返回 None")
        finally:
            _drop_guard_index()
        print("[7b] 非 MsgId 唯一冲突上抛 ok")

        # 7) 关闭后 get_open_session 返回 None
        assert session_store.close_session(sid) is None
        assert _session_status(sid) == "closed"
        assert session_store.get_open_session(uid, "wecom") is None
        print("[8] close_session ok")

        # 8) 超 24h 未活跃：get_open_session 返回前先置 closed
        stale = session_store.create_session(uid, "wecom")
        _backdate_session(stale["id"], 25)
        assert session_store.get_open_session(uid, "wecom") is None, "超 24h 会话应视为关闭"
        assert _session_status(stale["id"]) == "closed", "超 24h 会话应被置 closed"
        print("[9] 24h 超时关闭 ok")

    finally:
        if user is not None:
            _cleanup_user(user["id"])
            print("[cleanup] 临时用户与数据已删除")

    print("ALL PASS")


if __name__ == "__main__":
    main()
