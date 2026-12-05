# -*- coding: utf-8 -*-
"""
企微消息管线冒烟测试 — 去重 / 限流 / 命令 / 非文本 / 排队 / 日志。

运行（worktree 根目录）：
    PYTHONPATH=. .venv/Scripts/python.exe Debug/test_wecom_handler.py

依赖本机 PG（PG_DSN 可覆盖）。真实建临时用户与 qa 行；pipeline / search_stock /
watchlist 工具全部用赋值 stub，不触真 LLM、不连企微。结束按外键顺序清理
qa_message → qa_session → wecom_identity → app_user，并删除临时日志目录；
断言失败也清理。
"""

import os

os.environ.setdefault(
    "PG_DSN",
    "host=127.0.0.1 port=5432 dbname=chan user=postgres password=postgres",
)

import asyncio
import json
import logging
import shutil
import tempfile
import time
import uuid

import psycopg2

from WebAPI import auth, system_store
from WebAPI.agents import pipeline
from WebAPI.wecom import handler, identity, session_store

SUFFIX = "%s%s" % (int(time.time()), uuid.uuid4().hex[:6])

# 正文标记：绝不能出现在交互日志里
SECRET_TEXT = "私密正文标记XYZ"

CREATED_USER_IDS: list[int] = []
LOG_DIR: str = ""

_Q_NEXT_CODE = [0]


# ---------------------------------------------------------------------------
# 基础设施
# ---------------------------------------------------------------------------

def _conn():
    """测试自用的原始 PG 连接（清理/直查用，不走 DAO）。"""
    return psycopg2.connect(os.environ["PG_DSN"])


def _scalar(sql: str, params: tuple = ()):
    """直查单个标量（表不存在 → None）。"""
    conn = _conn()
    try:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            row = cur.fetchone()
            return row[0] if row else None
    finally:
        conn.close()


def _make_user(role: str) -> tuple[int, str]:
    """建临时用户并按企微 userid 绑定（trader/admin 不能走自动建档）。"""
    _Q_NEXT_CODE[0] += 1
    user = system_store.create_user(
        username="smk7_%s_%s_%s" % (role, SUFFIX, _Q_NEXT_CODE[0]),
        nickname="冒烟%s" % role,
        password_hash=auth.hash_password("x" * 12),
        role_code=role,
    )
    CREATED_USER_IDS.append(user["id"])
    wecom_userid = "smk7_%s_%s_%s" % (role, SUFFIX, _Q_NEXT_CODE[0])
    identity.bind_identity(user["id"], wecom_userid, "冒烟%s" % role)
    return user["id"], wecom_userid


def _frame(
    userid: str,
    *,
    text: str = "",
    msg_type: str = "text",
    msg_id: str | None = None,
    req_id: str | None = None,
    display_name: str = "冒烟",
    chat_id: str = "chat_smoke_%s" % SUFFIX,
) -> handler.Frame:
    return handler.Frame(
        userid=userid,
        display_name=display_name,
        msg_type=msg_type,
        text=text,
        msg_id=msg_id or uuid.uuid4().hex,
        req_id=req_id or uuid.uuid4().hex,
        chat_id=chat_id,
    )


class ReplyRecorder:
    """记录 handler 的全部回复片段。"""

    def __init__(self):
        self.chunks: list[tuple[str, bool, str]] = []

    async def __call__(self, text: str, is_stream_chunk: bool, req_id: str) -> None:
        self.chunks.append((text, is_stream_chunk, req_id))

    @property
    def texts(self) -> list[str]:
        return [t for t, _, _ in self.chunks]

    def joined(self) -> str:
        return "".join(self.texts)

    def stream_ended(self) -> bool:
        return bool(self.chunks) and self.chunks[-1] == ("", False, self.chunks[-1][2])


def _install_pipeline_stub(before_return=None):
    """替换 pipeline.run；返回 (原函数, 调用记录)。"""
    orig = pipeline.run
    calls: list[dict] = []

    async def fake_run(user, session, text, on_delta):
        calls.append(
            {
                "user_id": user.get("id"),
                "session_id": session.get("id"),
                "text": text,
            }
        )
        if before_return is not None:
            await before_return()
        if on_delta is not None:
            await on_delta("片段一")
        return {
            "message": {
                "content": "片段一",
                "agent": "structure",
                "intent": "structure",
                "confidence": 0.91,
                "entities": {"code": "sz.000001", "period": "1d"},
                "tool_calls": [{"name": "get_chan_structure", "ok": True, "ms": 12}],
                "tokens_in": 1830,
                "tokens_out": 412,
                "latency_ms": 5320,
                "status": "ok",
            },
            "route": None,
        }

    pipeline.run = fake_run
    return orig, calls


def _install_silent_pipeline(content: str, status: str = "ok"):
    """替换 pipeline.run：不产生任何增量，只返回落库正文（模拟固定文案分支）。"""
    orig = pipeline.run

    async def fake_run(user, session, text, on_delta):
        return {
            "message": {
                "content": content,
                "agent": "fallback",
                "intent": "clarify",
                "status": status,
            },
            "route": None,
        }

    pipeline.run = fake_run
    return orig


def _install_watchlist_stubs():
    """替换 add/remove_watchlist；返回 (原函数对, 调用记录)。"""
    orig_add, orig_remove = handler.add_watchlist, handler.remove_watchlist
    calls: list[tuple[str, str, str]] = []

    def fake_add(code, user_role):
        calls.append(("add", code, user_role))
        return "已从自选加入：%s" % code

    def fake_remove(code, user_role):
        calls.append(("remove", code, user_role))
        return "已从自选移出：%s" % code

    handler.add_watchlist = fake_add
    handler.remove_watchlist = fake_remove
    return (orig_add, orig_remove), calls


def _install_search_stock_stub(result_map: dict[str, str]):
    """替换 search_stock；返回 (原函数, 调用记录)。"""
    orig = handler.search_stock
    calls: list[str] = []

    def fake_search(query):
        calls.append(query)
        return result_map.get(query, "未找到与「%s」匹配的股票，请确认代码或名称。" % query)

    handler.search_stock = fake_search
    return orig, calls


def _messages_of(user_id: int) -> list[dict]:
    """该用户全部 qa_message（按会话读出）。"""
    session = session_store.get_open_session(user_id, "wecom")
    if session is None:
        return []
    return session_store.list_messages(session["id"])


def _saved_texts() -> tuple[str, list[dict]]:
    """读取交互日志：返回 (原始文本, 解析后的 JSON 行列表)。"""
    path = os.path.join(LOG_DIR, "interaction.log")
    if not os.path.exists(path):
        return "", []
    with open(path, "r", encoding="utf-8") as f:
        raw = f.read()
    rows = [json.loads(line) for line in raw.splitlines() if line.strip()]
    return raw, rows


def _events(rows: list[dict], name: str) -> list[dict]:
    return [r for r in rows if r.get("event") == name]


# ---------------------------------------------------------------------------
# 各测试段
# ---------------------------------------------------------------------------

async def _check_duplicate() -> None:
    """重复 MsgId：pipeline 只跑一次，第二次静默。"""
    user_id, userid = _make_user("viewer")
    orig, calls = _install_pipeline_stub()
    try:
        msg_id = uuid.uuid4().hex
        req_id = uuid.uuid4().hex
        frame = _frame(userid, text="%s 看看平安银行" % SECRET_TEXT, msg_id=msg_id, req_id=req_id)

        first = ReplyRecorder()
        await handler.handle_message(frame, first)
        assert len(calls) == 1, calls
        assert first.chunks[0][0] == "片段一" and first.chunks[0][1] is True, first.chunks
        assert first.stream_ended(), first.chunks
        assert first.chunks[-1][2] == req_id, first.chunks

        second = ReplyRecorder()
        await handler.handle_message(frame, second)
        assert len(calls) == 1, ("重复消息不应再跑 pipeline", calls)
        assert second.chunks == [], ("重复消息应静默", second.chunks)
    finally:
        pipeline.run = orig
    print("[1] 重复 MsgId 去重 ok（user=%s）" % user_id)


async def _check_rate_limit() -> None:
    """viewer per_minute=1：第二条 → 限流句 + status=rate_limited 行。"""
    from WebAPI.wecom import settings as wecom_settings

    user_id, userid = _make_user("viewer")
    orig_limit = wecom_settings.role_limit
    orig_run, calls = _install_pipeline_stub()

    def fake_limit(role_code, is_admin):
        return {"per_minute": 1, "per_day": None, "llm_timeout": 90}

    wecom_settings.role_limit = fake_limit
    try:
        first = ReplyRecorder()
        await handler.handle_message(_frame(userid, text="第一问"), first)
        assert len(calls) == 1, calls

        second = ReplyRecorder()
        await handler.handle_message(_frame(userid, text="第二问太快了"), second)
        assert len(calls) == 1, ("超限不应跑 pipeline", calls)
        assert "问得太快了" in second.joined(), second.texts

        rows = _messages_of(user_id)
        limited = [r for r in rows if r["status"] == "rate_limited"]
        assert len(limited) == 1, rows
        assert limited[0]["intent"] == "rate_limited", limited[0]
        assert limited[0]["role"] == "assistant", limited[0]
        assert "问得太快了" in limited[0]["content"], limited[0]
        # 用户消息只有第一条
        user_rows = [r for r in rows if r["role"] == "user"]
        assert len(user_rows) == 1, user_rows
    finally:
        wecom_settings.role_limit = orig_limit
        pipeline.run = orig_run
    print("[2] viewer 限流 / rate_limited 行 ok")


async def _check_admin_unlimited() -> None:
    """admin（role_limit 全 None）：连续多条全部放行。"""
    from WebAPI.wecom import settings as wecom_settings

    user_id, userid = _make_user("admin")
    orig_limit = wecom_settings.role_limit
    orig_run, calls = _install_pipeline_stub()

    def fake_limit(role_code, is_admin):
        return {"per_minute": None, "per_day": None, "llm_timeout": 180}

    wecom_settings.role_limit = fake_limit
    try:
        for i in range(5):
            rec = ReplyRecorder()
            await handler.handle_message(_frame(userid, text="管理员第 %d 问" % i), rec)
            assert rec.stream_ended(), rec.chunks
        assert len(calls) == 5, calls
        rows = _messages_of(user_id)
        assert not [r for r in rows if r["status"] == "rate_limited"], rows
    finally:
        wecom_settings.role_limit = orig_limit
        pipeline.run = orig_run
    print("[3] admin 不限流 ok（user=%s）" % user_id)


async def _check_commands() -> None:
    """帮助 / 新话题 / 自选 加：代码、名称、未找到、viewer 拒绝。"""
    trader_id, trader_userid = _make_user("trader")
    viewer_id, viewer_userid = _make_user("viewer")
    orig_run, calls = _install_pipeline_stub()
    (orig_add, orig_remove), wl_calls = _install_watchlist_stubs()
    orig_search, search_calls = _install_search_stock_stub(
        {"平安银行": "sz.000001 平安银行"}
    )
    try:
        # --- 帮助 ---
        rec = ReplyRecorder()
        await handler.handle_message(_frame(trader_userid, text=" 帮助 "), rec)
        help_text = rec.joined()
        assert "新话题" in help_text and "自选" in help_text, rec.texts
        assert calls == [], ("命令不走 pipeline", calls)
        rows = _messages_of(trader_id)
        cmd_rows = [r for r in rows if r["agent"] == "command"]
        assert len(cmd_rows) == 1 and cmd_rows[0]["intent"] == "command", rows
        assert cmd_rows[0]["role"] == "assistant", cmd_rows[0]

        # 另一种写法 help
        rec = ReplyRecorder()
        await handler.handle_message(_frame(trader_userid, text="HELP"), rec)
        assert "新话题" in rec.joined(), rec.texts

        # --- 新话题：旧会话关闭，开新会话 ---
        old_session = session_store.get_open_session(trader_id, "wecom")
        assert old_session is not None, old_session
        rec = ReplyRecorder()
        await handler.handle_message(_frame(trader_userid, text="新话题"), rec)
        assert "好的，我们重新开始" in rec.joined(), rec.texts
        old_status = _scalar("SELECT status FROM qa_session WHERE id = %s", (old_session["id"],))
        assert old_status == "closed", old_status
        new_session = session_store.get_open_session(trader_id, "wecom")
        assert new_session is not None and new_session["id"] != old_session["id"], (
            old_session,
            new_session,
        )

        # --- 自选 加 000001（trader）---
        wl_calls.clear()
        rec = ReplyRecorder()
        await handler.handle_message(_frame(trader_userid, text="自选 加 000001"), rec)
        assert wl_calls == [("add", "sz.000001", "trader")], wl_calls
        assert "已从自选加入：sz.000001" in rec.joined(), rec.texts

        # --- 自选 加 平安银行（名称 → search_stock 解析）---
        wl_calls.clear()
        search_calls.clear()
        rec = ReplyRecorder()
        await handler.handle_message(_frame(trader_userid, text="自选 加 平安银行"), rec)
        assert search_calls == ["平安银行"], search_calls
        assert wl_calls == [("add", "sz.000001", "trader")], wl_calls

        # --- 自选 加 平安（搜索命中多个不同代码 → 不写，回候选列表）---
        wl_calls.clear()
        orig_search_amb, amb_calls = _install_search_stock_stub(
            {
                "平安": "找到多个匹配（2 个），请明确具体标的：\n"
                "- sz.000001 平安银行\n"
                "- sz.000002 平安证券"
            }
        )
        try:
            rec = ReplyRecorder()
            await handler.handle_message(_frame(trader_userid, text="自选 加 平安"), rec)
        finally:
            handler.search_stock = orig_search_amb
        assert amb_calls == ["平安"], amb_calls
        assert wl_calls == [], ("重名歧义不应写自选", wl_calls)
        assert "sz.000001" in rec.joined() and "sz.000002" in rec.joined(), rec.texts

        # --- 自选 加 平安银行（搜索未找到 → 要代码，不写）---
        wl_calls.clear()
        orig_search2, search_calls2 = _install_search_stock_stub({})
        try:
            rec = ReplyRecorder()
            await handler.handle_message(_frame(trader_userid, text="自选 加 平安银行"), rec)
        finally:
            handler.search_stock = orig_search2
        assert wl_calls == [], ("未找到代码不应写自选", wl_calls)
        assert "6 位" in rec.joined(), rec.texts

        # --- viewer 自选 加 → 权限句，不写 ---
        wl_calls.clear()
        rec = ReplyRecorder()
        await handler.handle_message(_frame(viewer_userid, text="自选 加 000001"), rec)
        assert wl_calls == [], ("viewer 不应写自选", wl_calls)
        assert "交易员权限" in rec.joined(), rec.texts

        # --- 自选 删 000001 ---
        wl_calls.clear()
        rec = ReplyRecorder()
        await handler.handle_message(_frame(trader_userid, text="自选 删 000001"), rec)
        assert wl_calls == [("remove", "sz.000001", "trader")], wl_calls

        # 命令全程未跑 pipeline
        assert calls == [], calls
        # viewer 命令行也落库（agent=command）
        viewer_rows = [r for r in _messages_of(viewer_id) if r["agent"] == "command"]
        assert len(viewer_rows) == 1 and viewer_rows[0]["intent"] == "command", viewer_rows
    finally:
        handler.search_stock = orig_search
        handler.add_watchlist, handler.remove_watchlist = orig_add, orig_remove
        pipeline.run = orig_run
    print("[4] 命令 帮助 / 新话题 / 自选 加删 / 权限 / 重名歧义 ok")


async def _check_duplicate_command() -> None:
    """重复「新话题」MsgId：会话只关/建一次，用户行与助手行各一条。"""
    user_id, userid = _make_user("trader")
    orig_run, calls = _install_pipeline_stub()
    try:
        msg_id = uuid.uuid4().hex
        req_id = uuid.uuid4().hex
        frame = _frame(userid, text="新话题", msg_id=msg_id, req_id=req_id)

        first = ReplyRecorder()
        await handler.handle_message(frame, first)
        assert "好的，我们重新开始" in first.joined(), first.texts
        assert calls == [], calls

        def session_counts() -> tuple:
            return (
                _scalar("SELECT count(*) FROM qa_session WHERE user_id = %s", (user_id,)),
                _scalar(
                    "SELECT count(*) FROM qa_session WHERE user_id = %s AND status = 'closed'",
                    (user_id,),
                ),
                _scalar(
                    "SELECT count(*) FROM qa_session WHERE user_id = %s AND status = 'open'",
                    (user_id,),
                ),
            )

        assert session_counts() == (2, 1, 1), session_counts()

        # 回调重发同一 MsgId：静默，不再关/建会话、不再回复
        second = ReplyRecorder()
        await handler.handle_message(frame, second)
        assert second.chunks == [], ("重复命令应静默", second.chunks)
        assert session_counts() == (2, 1, 1), ("重复命令不应再动会话", session_counts())

        user_rows = _scalar(
            "SELECT count(*) FROM qa_message WHERE user_id = %s AND role = 'user'",
            (user_id,),
        )
        asst_rows = _scalar(
            "SELECT count(*) FROM qa_message WHERE user_id = %s AND role = 'assistant'",
            (user_id,),
        )
        assert (user_rows, asst_rows) == (1, 1), (user_rows, asst_rows)
        # 命令本身作为普通用户消息入库
        assert (
            _scalar(
                "SELECT count(*) FROM qa_message WHERE user_id = %s "
                "AND role = 'user' AND content = %s",
                (user_id, "新话题"),
            )
            == 1
        )
        assert calls == [], calls
    finally:
        pipeline.run = orig_run
    print("[5] 重复命令 MsgId 去重 ok")


async def _check_non_text() -> None:
    """非文本：固定句 + 落库（msg_type 记录在 user 行），不跑 pipeline。"""
    user_id, userid = _make_user("viewer")
    orig_run, calls = _install_pipeline_stub()
    try:
        rec = ReplyRecorder()
        await handler.handle_message(
            _frame(userid, msg_type="image", text=""), rec
        )
        assert "只看得懂文字" in rec.joined(), rec.texts
        assert calls == [], ("非文本不跑 pipeline", calls)
        rows = _messages_of(user_id)
        user_rows = [r for r in rows if r["role"] == "user"]
        assert len(user_rows) == 1 and user_rows[0]["msg_type"] == "image", rows
        assistants = [r for r in rows if r["role"] == "assistant"]
        assert len(assistants) == 1, rows
        assert assistants[0]["intent"] == "non_text", assistants[0]
        assert assistants[0]["agent"] is None, assistants[0]
        assert assistants[0]["status"] == "ok", assistants[0]
    finally:
        pipeline.run = orig_run
    print("[6] 非文本固定回复 ok")


async def _check_blocked() -> None:
    """封禁用户：一句拒绝、无消息行、不跑 pipeline。"""
    user_id, userid = _make_user("viewer")
    identity.set_blocked(user_id, True)
    orig_run, calls = _install_pipeline_stub()
    try:
        rec = ReplyRecorder()
        await handler.handle_message(_frame(userid, text="我被封了吗"), rec)
        assert "停用" in rec.joined(), rec.texts
        assert calls == [], calls
        rows = _messages_of(user_id)
        assert rows == [], ("封禁用户不应落消息行", rows)
    finally:
        identity.set_blocked(user_id, False)
        pipeline.run = orig_run
    print("[7] 封禁用户拒绝 ok")


async def _check_blocked_before_rate_limit() -> None:
    """封禁检查先于限流：超限的封禁用户也应收到「账号已停用」而非「问得太快」。"""
    from WebAPI.wecom import settings as wecom_settings

    user_id, userid = _make_user("viewer")
    identity.set_blocked(user_id, True)
    orig_limit = wecom_settings.role_limit
    orig_run, calls = _install_pipeline_stub()

    def fake_limit(role_code, is_admin):
        return {"per_minute": 0, "per_day": 0, "llm_timeout": 90}

    wecom_settings.role_limit = fake_limit
    try:
        rec = ReplyRecorder()
        await handler.handle_message(_frame(userid, text="我被封了吗"), rec)
        assert "停用" in rec.joined(), rec.texts
        assert "问得太快" not in rec.joined(), rec.texts
        assert calls == [], calls
        assert _messages_of(user_id) == [], "封禁用户不应落消息行"
    finally:
        wecom_settings.role_limit = orig_limit
        identity.set_blocked(user_id, False)
        pipeline.run = orig_run
    print("[7b] 封禁检查先于限流 ok")


async def _check_final_text_fallback() -> None:
    """pipeline 未产生增量时，handler 用落库正文兜底（澄清/禁用/超时）。"""
    _user_id, userid = _make_user("viewer")
    cases = [
        ("您想问哪只股票？", "ok"),
        ("这个能力暂时关闭了", "ok"),
        ("这个问题我没想完，稍后再试", "timeout"),
    ]
    for index, (content, status) in enumerate(cases):
        orig = _install_silent_pipeline(content, status)
        try:
            rec = ReplyRecorder()
            await handler.handle_message(
                _frame(userid, text="兜底分支 %d" % index), rec
            )
        finally:
            pipeline.run = orig
        assert content in rec.joined(), (content, rec.texts)
        assert rec.stream_ended(), rec.chunks
        finishes = [c for c in rec.chunks if c[1] is False]
        # 兜底正文（stream=True）+ 恰好一次结束信号
        assert len(finishes) == 1 and finishes[0][0] == "", rec.chunks
    print("[7c] 固定收尾文案 handler 兜底 ok")


async def _check_new_user() -> None:
    """新用户自动建档 + 通知管理员 + identity_created 日志。"""
    userid = "smk7_new_%s" % SUFFIX
    notified: list[str] = []

    async def fake_notify(text):
        notified.append(text)

    orig_run, calls = _install_pipeline_stub()
    try:
        rec = ReplyRecorder()
        await handler.handle_message(_frame(userid, text="你好"), rec, fake_notify)
        assert len(calls) == 1, calls
        found = identity.find_user_by_wecom_userid(userid)
        assert found is not None, found
        CREATED_USER_IDS.append(found["id"])
        assert found["role"] == "viewer", found
        assert notified and "已开通问答" in notified[0], notified
        assert rec.stream_ended(), rec.chunks
        assert rec.chunks[-1][2] == rec.chunks[0][2], rec.chunks

        # 通知失败不阻断（第二次发消息，通知只在实际建档时调用）
        async def boom(text):
            raise RuntimeError("管理员发送失败")

        rec2 = ReplyRecorder()
        await handler.handle_message(_frame(userid, text="再问一次"), rec2, boom)
        assert rec2.stream_ended(), rec2.chunks
        assert len(calls) == 2, calls

        # identity_created 只出现一次（第二次不再建档）
        _, rows = _saved_texts()
        created = _events(rows, "identity_created")
        assert len(created) == 1, created
        assert created[0]["wecom_userid"] == userid, created[0]
    finally:
        pipeline.run = orig_run
    print("[8] 新用户 auto_provision / notify_admins ok")


async def _check_touch_identity() -> None:
    """每条消息刷新 last_seen_at / chat_id。"""
    user_id, userid = _make_user("viewer")
    orig_run, _calls = _install_pipeline_stub()
    try:
        await handler.handle_message(
            _frame(userid, text="刷新活跃", chat_id="chat_%s" % SUFFIX),
            ReplyRecorder(),
        )
    finally:
        pipeline.run = orig_run
    row = next(
        r for r in identity.list_identities() if r["wecom_userid"] == userid
    )
    assert row["chat_id"] == "chat_%s" % SUFFIX, row
    assert isinstance(row["last_seen_at"], int), row
    print("[9] touch_identity 刷新 chat_id / last_seen_at ok")


async def _check_queue_depth() -> None:
    """同一用户 4 条并发：第 4 条回「前面的还在算，稍等」，不落库。"""
    user_id, userid = _make_user("viewer")
    release = asyncio.Event()

    async def hold():
        await release.wait()

    orig_run, calls = _install_pipeline_stub(before_return=hold)
    try:
        recorders = [ReplyRecorder() for _ in range(4)]
        frames = [_frame(userid, text="并发问题 %d" % i) for i in range(4)]
        tasks = [
            asyncio.create_task(handler.handle_message(frames[i], recorders[i]))
            for i in range(4)
        ]

        # 等 3 条进入 pipeline 阻塞 + 第 4 条被拒
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            busy = sum(1 for r in recorders if "前面的还在算" in r.joined())
            if len(calls) == 3 and busy == 1:
                break
            await asyncio.sleep(0.02)

        release.set()
        await asyncio.gather(*tasks)

        busy = [r for r in recorders if "前面的还在算" in r.joined()]
        assert len(busy) == 1, [r.texts for r in recorders]
        assert len(calls) == 3, calls
        assert handler._PENDING == {}, handler._PENDING
        assert handler._USER_LOCKS == {}, handler._USER_LOCKS
        # 被拒的那条没有落用户消息（3 条受理 → 3 条 user 行）
        user_rows = [r for r in _messages_of(user_id) if r["role"] == "user"]
        assert len(user_rows) == 3, user_rows
    finally:
        pipeline.run = orig_run
    print("[10] 每用户串行 / 排队深度 3 ok")


async def _check_frame_from_sdk() -> None:
    """SDK frame 适配：容忍 from/userid、msg_id/msgid、text.content/content。"""
    f1 = handler.frame_from_sdk(
        {
            "from": {"userid": "u1", "name": "张三"},
            "msgid": "m1",
            "req_id": "r1",
            "msg_type": "text",
            "text": {"content": "你好"},
            "chat_id": "c1",
        }
    )
    assert (f1.userid, f1.display_name, f1.msg_type, f1.text, f1.msg_id, f1.req_id) == (
        "u1",
        "张三",
        "text",
        "你好",
        "m1",
        "r1",
    ), f1
    assert f1.chat_id == "c1", f1

    class _Obj:
        pass

    sender = _Obj()
    sender.userid = "u2"
    sender.name = "李四"
    raw = _Obj()
    raw.sender = sender
    raw.userid = "u2"
    raw.msg_id = "m2"
    raw.req_id = "r2"
    raw.text = "直接文本"
    f2 = handler.frame_from_sdk(raw)
    assert (f2.userid, f2.display_name, f2.text, f2.msg_id) == (
        "u2",
        "李四",
        "直接文本",
        "m2",
    ), f2
    assert f2.msg_type == "text", f2

    # 非文本：text 为 dict 但无 content
    f3 = handler.frame_from_sdk(
        {"userid": "u3", "msg_type": "image", "text": {"url": "x"}}
    )
    assert f3.userid == "u3" and f3.msg_type == "image" and f3.text == "", f3
    assert f3.req_id == f3.msg_id, f3  # 缺 req_id 时回退 msg_id
    print("[11] frame_from_sdk 适配 ok")


async def _check_welcome() -> None:
    """enter_chat：静态欢迎语（5 秒内），不走 LLM。"""
    rec = ReplyRecorder()
    started = time.monotonic()
    await handler.handle_enter_chat(_frame("welcome_user_%s" % SUFFIX), rec)
    elapsed = time.monotonic() - started
    assert elapsed < 5, elapsed
    assert "帮助" in rec.joined(), rec.texts
    assert rec.chunks and rec.chunks[0][1] is False, rec.chunks
    print("[12] handle_enter_chat 静态欢迎 ok")


def _check_log_file() -> None:
    """交互日志：JSON 行可解析、事件齐全、不写正文、handler 幂等。"""
    from WebAPI.wecom import interaction_log

    logger = logging.getLogger(interaction_log.LOGGER_NAME)

    def flagged() -> list:
        return [
            h
            for h in logger.handlers
            if getattr(h, interaction_log._HANDLER_FLAG, False)
        ]

    assert len(flagged()) == 1, logger.handlers
    interaction_log.log_event("noop_check")
    interaction_log.log_event("noop_check")
    assert len(flagged()) == 1, ("重复 log_event 不应重复挂 handler", logger.handlers)

    raw, rows = _saved_texts()
    assert rows, "交互日志为空"
    names = {r.get("event") for r in rows}
    for expected in ("message", "identity_created", "rate_limited", "blocked"):
        assert expected in names, (expected, names)

    for row in rows:
        assert "ts" in row and "event" in row, row
        assert "content" not in row, row
        assert "text" not in row, row

    assert SECRET_TEXT not in raw, "消息正文泄漏进交互日志"
    assert "第二问太快了" not in raw, "消息正文泄漏进交互日志"

    # message 事件带元数据与状态
    messages = _events(rows, "message")
    assert any(
        m.get("agent") == "structure" and m.get("status") == "ok" for m in messages
    ), messages[:3]
    assert any(m.get("status") == "rate_limited" for m in messages), messages[:3]
    assert any(m.get("status") == "queue_full" for m in messages), messages[:3]
    print("[13] interaction.log JSON 行 / 无正文 ok（%d 行）" % len(rows))


# ---------------------------------------------------------------------------
# 清理与入口
# ---------------------------------------------------------------------------

def _cleanup() -> None:
    """按外键顺序删除测试数据；单个失败不阻断其余清理。"""
    ids = list(dict.fromkeys(CREATED_USER_IDS))
    # 自动建档逻辑可能还留下未登记的 id：按 userid 前缀兜底再查
    conn = _conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT user_id FROM wecom_identity WHERE wecom_userid LIKE %s",
                ("smk7_%%_%s" % SUFFIX,),
            )
            for (uid,) in cur.fetchall():
                if uid not in ids:
                    ids.append(uid)

            for table in ("qa_message", "qa_session", "wecom_identity"):
                cur.execute("SELECT to_regclass(%s)", (table,))
                if cur.fetchone()[0] is None:
                    continue
                cur.execute(
                    "DELETE FROM %s WHERE user_id = ANY(%%s)" % table, (ids,)
                )
            if ids:
                cur.execute("DELETE FROM app_user WHERE id = ANY(%s)", (ids,))
        conn.commit()
    finally:
        conn.close()


def _close_log_handler() -> None:
    """关闭交互日志 handler，Windows 下才能删除临时目录。"""
    logger = logging.getLogger("wecom.interaction")
    for h in list(logger.handlers):
        logger.removeHandler(h)
        try:
            h.close()
        except Exception:
            pass


async def _run() -> None:
    await _check_duplicate()
    await _check_rate_limit()
    await _check_admin_unlimited()
    await _check_commands()
    await _check_duplicate_command()
    await _check_non_text()
    await _check_blocked()
    await _check_blocked_before_rate_limit()
    await _check_final_text_fallback()
    await _check_new_user()
    await _check_touch_identity()
    await _check_queue_depth()
    await _check_frame_from_sdk()
    await _check_welcome()
    _check_log_file()


def main() -> None:
    global LOG_DIR
    LOG_DIR = tempfile.mkdtemp(prefix="wecom_handler_log_")
    os.environ["WECOM_LOG_DIR"] = LOG_DIR
    ok = False
    try:
        asyncio.run(_run())
        ok = True
    finally:
        _close_log_handler()
        try:
            _cleanup()
            print("[cleanup] 测试用户与 qa 行已清理")
        except Exception as e:
            print("[cleanup][WARN] 清理失败: %s" % e)
            ok = False
        try:
            shutil.rmtree(LOG_DIR, ignore_errors=True)
        except Exception as e:
            print("[cleanup][WARN] 删除日志目录失败: %s" % e)

    if not ok:
        raise SystemExit(1)
    print("ALL PASS")


if __name__ == "__main__":
    main()
