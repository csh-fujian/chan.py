# -*- coding: utf-8 -*-
"""
企微长连接通道冒烟测试 — SDK 封装 / 事件注册 / 流式节流 / 状态 / 通知 / 日志。

运行（worktree 根目录）：
    PYTHONPATH=. .venv/Scripts/python.exe Debug/test_wecom_bot.py

不连真网络、不碰 PG：SDK 客户端用 FakeClient 注入（记录调用、可手动 emit），
时钟用 FakeClock 注入；handler / identity 的入口按需打桩。全部断言通过后打印
ALL PASS，任一失败以非零码退出。
"""

import asyncio
import inspect
import json
import logging
import os
import sys
import time

# 本脚本先于 bot 导入设置环境：缺省值在用例里逐个覆盖
os.environ.setdefault("WECOM_ENABLED", "1")
os.environ.setdefault("WECOM_BOT_ID", "")
os.environ.setdefault("WECOM_BOT_SECRET", "")

from WebAPI.wecom import bot as bot_mod

SECRET_SENTINEL = "SECRET_MUST_NOT_LEAK_9f2c"


# ---------------------------------------------------------------------------
# 测试替身
# ---------------------------------------------------------------------------

class FakeClock:
    """可推进的单调时钟。"""

    def __init__(self, start: float = 1000.0):
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class FakeClient:
    """记录事件注册与发送调用的 SDK 替身。"""

    def __init__(self):
        self.events: dict[str, list] = {}
        self.connect_calls = 0
        self.disconnect_calls = 0
        self.reply_calls: list[dict] = []
        self.welcome_calls: list[tuple] = []
        self.sent: list[tuple[str, dict]] = []
        self.fail_send_for: set[str] = set()
        self._connected = False

    # -- 事件 --
    def on(self, event, callback):
        self.events.setdefault(event, []).append(callback)
        return self

    async def emit(self, event, *args):
        """依次执行已注册回调（协程会被 await），返回回调返回值列表。"""
        results = []
        for callback in list(self.events.get(event, [])):
            result = callback(*args)
            if inspect.isawaitable(result):
                result = await result
            results.append(result)
        return results

    # -- 连接 --
    async def connect(self):
        self.connect_calls += 1
        self._connected = True
        return self

    def disconnect(self):
        self.disconnect_calls += 1
        self._connected = False

    @property
    def is_connected(self):
        return self._connected

    # -- 发送 --
    async def reply_stream(self, frame, stream_id, content, finish=False, **kwargs):
        self.reply_calls.append(
            {
                "req_id": (frame or {}).get("headers", {}).get("req_id"),
                "stream_id": stream_id,
                "content": content,
                "finish": finish,
            }
        )
        return {"errcode": 0}

    async def reply_welcome(self, frame, body):
        self.welcome_calls.append((frame, body))
        return {"errcode": 0}

    async def send_message(self, chatid, body):
        self.sent.append((chatid, body))
        if chatid in self.fail_send_for:
            raise RuntimeError("sdk send failed: %s" % chatid)
        return {"errcode": 0}


class ListHandler(logging.Handler):
    """收集日志记录（断言 warning 文案用）。"""

    def __init__(self):
        super().__init__(level=logging.DEBUG)
        self.records: list[logging.LogRecord] = []

    def emit(self, record):
        self.records.append(record)

    def messages(self) -> str:
        return "\n".join(r.getMessage() for r in self.records)


# ---------------------------------------------------------------------------
# 用例
# ---------------------------------------------------------------------------

async def _settle(rounds: int = 5) -> None:
    """让 create_task 的连接协程跑起来（无 sleep，避免测试真等待）。"""
    for _ in range(rounds):
        await asyncio.sleep(0)


def _set_env(bot_id: str, secret: str, enabled: str = "1") -> None:
    os.environ["WECOM_ENABLED"] = enabled
    os.environ["WECOM_BOT_ID"] = bot_id
    os.environ["WECOM_BOT_SECRET"] = secret


def case_unconfigured() -> None:
    """缺 BOT_ID/SECRET：unconfigured + warning，不连、不注册事件。"""
    _set_env("", "")
    fake = FakeClient()
    clock = FakeClock()
    bot = bot_mod.WeComBot(client=fake, clock=clock)

    logger = logging.getLogger("wecom.bot")
    handler = ListHandler()
    logger.addHandler(handler)
    try:
        asyncio.run(bot.start())
        status = bot.get_status()
        assert status["state"] == "unconfigured", status
        assert status["last_connected_at"] is None
        assert status["last_error"] is None
        assert fake.connect_calls == 0, "unconfigured 不得连接"
        assert not fake.events, "unconfigured 不得注册事件"
        text = handler.messages()
        assert "未配置" in text or "unconfigured" in text, text
        asyncio.run(bot.stop())
    finally:
        logger.removeHandler(handler)


async def case_registration_and_status() -> None:
    """事件注册齐全；connecting → online → offline 状态流转。"""
    _set_env("bot-test", SECRET_SENTINEL)
    fake = FakeClient()
    clock = FakeClock()
    bot = bot_mod.WeComBot(client=fake, clock=clock)

    await bot.start()
    await _settle()

    required = {
        "authenticated",
        "connected",
        "disconnected",
        "reconnecting",
        "error",
        "message.text",
        "message.image",
        "message.mixed",
        "message.voice",
        "message.file",
        "message.video",
        "event.enter_chat",
    }
    missing = required - set(fake.events)
    assert not missing, "缺少事件注册: %s" % sorted(missing)
    assert fake.connect_calls == 1, fake.connect_calls

    assert bot.get_status()["state"] == "connecting", bot.get_status()

    await fake.emit("authenticated")
    status = bot.get_status()
    assert status["state"] == "online", status
    assert status["last_connected_at"] is not None, status
    assert status["last_ping_at"] is not None, status

    await fake.emit("reconnecting", 3)
    assert bot.get_status()["reconnect_count"] == 3, bot.get_status()

    await fake.emit("disconnected", "duplicate instance")
    status = bot.get_status()
    assert status["state"] == "offline", status
    assert status["last_error"] is not None, status

    # secret 绝不出现在状态里
    dumped = json.dumps(status, ensure_ascii=False)
    assert SECRET_SENTINEL not in dumped, dumped
    assert set(status) == {
        "state",
        "last_connected_at",
        "last_ping_at",
        "last_frame_at",
        "reconnect_count",
        "last_error",
    }, status

    await bot.stop()
    assert fake.disconnect_calls == 1, fake.disconnect_calls


async def case_message_routing() -> None:
    """真实 SDK 帧（headers.req_id + body）→ Frame；text/非文本都进 handle_message。"""
    _set_env("bot-route", SECRET_SENTINEL)
    fake = FakeClient()
    bot = bot_mod.WeComBot(client=fake, clock=FakeClock())
    await bot.start()
    await _settle()

    calls = []
    enters = []
    orig_message = bot_mod.handler.handle_message
    orig_enter = bot_mod.handler.handle_enter_chat

    async def stub_message(frame, reply, notify_admins=None):
        calls.append((frame, reply, notify_admins))

    async def stub_enter(frame, reply):
        enters.append((frame, reply))

    bot_mod.handler.handle_message = stub_message
    bot_mod.handler.handle_enter_chat = stub_enter
    try:
        text_raw = {
            "cmd": "aibot_msg_callback",
            "headers": {"req_id": "req-text-1"},
            "body": {
                "msgtype": "text",
                "msgid": "msg-1",
                "from": {"userid": "zhangsan", "name": "张三"},
                "text": {"content": "看看平安银行"},
                "chatid": "chat-1",
            },
        }
        await fake.emit("message.text", text_raw)
        assert len(calls) == 1, calls
        frame, _reply, notify = calls[0]
        assert frame.userid == "zhangsan", frame
        assert frame.display_name == "张三", frame
        assert frame.msg_type == "text", frame
        assert frame.text == "看看平安银行", frame
        assert frame.msg_id == "msg-1", frame
        assert frame.req_id == "req-text-1", frame
        assert frame.chat_id == "chat-1", frame
        assert notify == bot.notify_admins, notify

        image_raw = {
            "cmd": "aibot_msg_callback",
            "headers": {"req_id": "req-img-1"},
            "body": {
                "msgtype": "image",
                "msgid": "msg-2",
                "from": {"userid": "lisi"},
                "image": {"url": "https://example.invalid/x"},
            },
        }
        await fake.emit("message.image", image_raw)
        assert len(calls) == 2, calls
        assert calls[1][0].msg_type == "image", calls[1][0]
        assert calls[1][0].text == "", calls[1][0]

        # SDK 1.0.2 没有 video 事件；防御性注册也必须路由到 handle_message
        video_raw = {
            "headers": {"req_id": "req-v-1"},
            "body": {"msgtype": "video", "msgid": "msg-3", "from": {"userid": "wangwu"}},
        }
        await fake.emit("message.video", video_raw)
        assert len(calls) == 3, calls
        assert calls[2][0].msg_type == "video", calls[2][0]

        enter_raw = {
            "cmd": "aibot_event_callback",
            "headers": {"req_id": "req-enter-1"},
            "body": {"event": {"eventtype": "enter_chat"}, "from": {"userid": "zhangsan"}},
        }
        await fake.emit("event.enter_chat", enter_raw)
        assert len(enters) == 1, enters
        enter_frame, enter_reply = enters[0]
        assert enter_frame.req_id == "req-enter-1", enter_frame
        assert enter_frame.userid == "zhangsan", enter_frame

        # 欢迎语走 reply_welcome（不是 reply_stream）
        await enter_reply("你好，我是小缠", False, enter_frame.req_id)
        assert len(fake.welcome_calls) == 1, fake.welcome_calls
        welcome_frame, welcome_body = fake.welcome_calls[0]
        assert welcome_frame["headers"]["req_id"] == "req-enter-1", welcome_frame
        assert welcome_body == {"msgtype": "text", "text": {"content": "你好，我是小缠"}}, welcome_body
        assert fake.reply_calls == [], fake.reply_calls
    finally:
        bot_mod.handler.handle_message = orig_message
        bot_mod.handler.handle_enter_chat = orig_enter
        await bot.stop()


async def case_throttle() -> None:
    """≥80 字立即刷新；≥1.5 秒刷新；结束恰好 finish 一次。"""
    _set_env("bot-throttle", SECRET_SENTINEL)
    fake = FakeClient()
    clock = FakeClock()
    bot = bot_mod.WeComBot(client=fake, clock=clock)
    await bot.start()
    await _settle()

    # 1) 达到 80 字立即刷（finish=False）
    reply = bot._make_stream_reply()
    await reply("a" * 40, True, "req-th-1")
    assert fake.reply_calls == [], fake.reply_calls
    await reply("b" * 40, True, "req-th-1")
    assert len(fake.reply_calls) == 1, fake.reply_calls
    assert fake.reply_calls[0]["content"] == "a" * 40 + "b" * 40
    assert fake.reply_calls[0]["finish"] is False
    stream_id = fake.reply_calls[0]["stream_id"]

    # 2) 结束时刷剩余并 finish；同一 stream_id、同一 req_id
    await reply("尾巴", False, "req-th-1")
    assert len(fake.reply_calls) == 2, fake.reply_calls
    assert fake.reply_calls[1]["content"] == "尾巴"
    assert fake.reply_calls[1]["finish"] is True
    assert fake.reply_calls[1]["stream_id"] == stream_id
    assert all(c["req_id"] == "req-th-1" for c in fake.reply_calls), fake.reply_calls

    # 3) finish 之后再调不得重复结束
    await reply("不该发", False, "req-th-1")
    assert len(fake.reply_calls) == 2, fake.reply_calls

    # 4) 空内容结束也必须恰好 finish 一次
    empty_reply = bot._make_stream_reply()
    await empty_reply("", False, "req-th-empty")
    assert len(fake.reply_calls) == 3, fake.reply_calls
    assert fake.reply_calls[2]["content"] == ""
    assert fake.reply_calls[2]["finish"] is True
    assert fake.reply_calls[2]["stream_id"] != stream_id, "每条消息应使用独立 stream_id"

    # 5) 距上次刷新 ≥1.5 秒 → 下一个增量到达时刷新
    timed = bot._make_stream_reply()
    await timed("ab", True, "req-th-time")
    assert len(fake.reply_calls) == 3, fake.reply_calls
    clock.advance(1.6)
    await timed("cd", True, "req-th-time")
    assert len(fake.reply_calls) == 4, fake.reply_calls
    assert fake.reply_calls[3]["content"] == "abcd"
    assert fake.reply_calls[3]["finish"] is False

    await bot.stop()


async def case_notify_admins() -> None:
    """管理员逐个主动发送；预绑定（空 chat_id）回退 userid；blocked/非管理员跳过。"""
    _set_env("bot-notify", SECRET_SENTINEL)
    fake = FakeClient()
    fake.fail_send_for = {"chat-a"}  # 第一个管理员发送失败
    bot = bot_mod.WeComBot(client=fake, clock=FakeClock())
    await bot.start()
    await _settle()

    rows = [
        {"user_id": 1, "wecom_userid": "a", "chat_id": "chat-a", "role": "admin", "blocked": False},
        # 预绑定管理员尚未发过消息：chat_id 为空，单聊应回退 wecom_userid
        {"user_id": 2, "wecom_userid": "b", "chat_id": "", "role": "admin", "blocked": False},
        {"user_id": 3, "wecom_userid": "c", "chat_id": "chat-c", "role": "admin", "blocked": True},
        {"user_id": 4, "wecom_userid": "d", "chat_id": "chat-d", "role": "viewer", "blocked": False},
        {"user_id": 5, "wecom_userid": "e", "chat_id": "chat-e", "role": "viewer", "is_admin": True, "blocked": False},
    ]
    orig = bot_mod.identity.list_identities
    bot_mod.identity.list_identities = lambda: rows
    try:
        # 失败也不得抛出
        await bot.notify_admins("张三 已开通问答")
    finally:
        bot_mod.identity.list_identities = orig

    sent_chats = [chat for chat, _ in fake.sent]
    assert sent_chats == ["chat-a", "b", "chat-e"], sent_chats
    for chat, body in fake.sent:
        assert body == {"msgtype": "text", "text": {"content": "张三 已开通问答"}}, (chat, body)

    # 查询身份本身失败也只记日志
    def boom():
        raise RuntimeError("pg down")

    bot_mod.identity.list_identities = boom
    try:
        await bot.notify_admins("再试一次")
    finally:
        bot_mod.identity.list_identities = orig
    assert [chat for chat, _ in fake.sent] == ["chat-a", "b", "chat-e"], fake.sent

    await bot.stop()


def case_configure_logging_idempotent() -> None:
    """configure_logging 幂等，格式正确。"""
    bot_mod.configure_logging()
    wecom_logger = logging.getLogger("wecom")
    agent_logger = logging.getLogger("agent")
    agents_logger = logging.getLogger("agents")
    before = (
        len(wecom_logger.handlers),
        len(agent_logger.handlers),
        len(agents_logger.handlers),
    )
    bot_mod.configure_logging()
    after = (
        len(wecom_logger.handlers),
        len(agent_logger.handlers),
        len(agents_logger.handlers),
    )
    assert before == after, (before, after)
    assert before[0] >= 1 and before[1] >= 1, before
    expected = "%(asctime)s %(name)s %(levelname)s %(message)s"
    fmts = {
        h.formatter._fmt
        for h in wecom_logger.handlers
        if getattr(h, "_wecom_stream_handler", False)
    }
    assert expected in fmts, fmts


async def case_stop_is_safe() -> None:
    """stop 可重复调用；未 start 也能 stop。"""
    _set_env("", "")
    bot = bot_mod.WeComBot(client=FakeClient(), clock=FakeClock())
    await bot.stop()
    assert bot.get_status()["state"] == "unconfigured"
    await bot.start()
    await bot.stop()
    await bot.stop()
    assert bot.get_status()["state"] == "unconfigured"


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------

def main() -> int:
    cases = [
        ("unconfigured", lambda: case_unconfigured()),
        ("registration+status", lambda: asyncio.run(case_registration_and_status())),
        ("message routing", lambda: asyncio.run(case_message_routing())),
        ("throttle", lambda: asyncio.run(case_throttle())),
        ("notify_admins", lambda: asyncio.run(case_notify_admins())),
        ("logging", lambda: case_configure_logging_idempotent()),
        ("stop safe", lambda: asyncio.run(case_stop_is_safe())),
    ]
    failed = 0
    for name, func in cases:
        try:
            func()
            print("[PASS] %s" % name)
        except Exception:
            failed += 1
            import traceback

            print("[FAIL] %s" % name)
            traceback.print_exc()
    if failed:
        print("%d case(s) failed" % failed)
        return 1
    print("ALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
