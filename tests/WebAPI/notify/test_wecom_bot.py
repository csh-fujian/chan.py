"""WeComBot.send_text 的 loop 亲和契约，与 wecom_bot 渠道改走 send_text。

不连真实 WS：SDK 客户端用「断言 running loop」的替身；bot 在自己的后台线程
事件循环里 start()，send_text 从测试线程同步调用。
"""

from __future__ import annotations

import asyncio
import threading

import pytest

from WebAPI.notify.channels import wecom_bot as wecom_bot_channel
from WebAPI.notify.channels.wecom_bot import WeComBotChannel
from WebAPI.wecom.bot import WeComBot


class _FakeClient:
    """send_message 断言运行在 bot 自己的事件循环上。"""

    def __init__(self, expected_loop):
        self.expected_loop = expected_loop
        self.sent: list[tuple[str, dict]] = []
        self.loops: list[asyncio.AbstractEventLoop] = []
        self.slow_content = None

    def on(self, event, callback):
        return self

    async def connect(self):
        return self

    def disconnect(self):
        pass

    @property
    def is_connected(self):
        return True

    async def send_message(self, chatid, body):
        loop = asyncio.get_running_loop()
        assert loop is self.expected_loop, "send_message 必须运行在 bot 的 loop 上"
        if self.slow_content is not None and body["markdown"]["content"] == self.slow_content:
            await asyncio.sleep(5)
        self.loops.append(loop)
        self.sent.append((chatid, body))
        return {"errcode": 0}


@pytest.fixture
def running_bot(monkeypatch):
    """在后台线程跑 bot 自己的事件循环，start() 完成后让出控制。"""
    monkeypatch.setenv("WECOM_BOT_ID", "bot-test")
    monkeypatch.setenv("WECOM_BOT_SECRET", "secret-test")
    loop = asyncio.new_event_loop()
    ready = threading.Event()
    holder = {"loop": loop}

    def _run():
        asyncio.set_event_loop(loop)
        holder["client"] = _FakeClient(loop)
        holder["bot"] = WeComBot(client=holder["client"])
        try:
            loop.run_until_complete(holder["bot"].start())
            ready.set()
            loop.run_forever()
        finally:
            loop.close()

    thread = threading.Thread(target=_run, daemon=True)
    thread.start()
    assert ready.wait(5), "bot.start() 未在 5 秒内完成"
    yield holder
    asyncio.run_coroutine_threadsafe(holder["bot"].stop(), loop).result(5)
    loop.call_soon_threadsafe(loop.stop)
    thread.join(5)


def test_send_text_runs_on_bot_loop(running_bot):
    running_bot["bot"].send_text("chat-1", "hello")

    assert running_bot["client"].sent == [
        ("chat-1", {"msgtype": "markdown", "markdown": {"content": "hello"}})
    ]
    assert running_bot["client"].loops == [running_bot["loop"]]


def test_send_text_before_start_raises(monkeypatch):
    monkeypatch.setenv("WECOM_BOT_ID", "")
    monkeypatch.setenv("WECOM_BOT_SECRET", "")
    bot = WeComBot(client=_FakeClient(None))

    with pytest.raises(RuntimeError, match="not started"):
        bot.send_text("chat-1", "hello")


def test_send_text_rejects_empty_chat_id(running_bot):
    with pytest.raises(ValueError, match="chat_id"):
        running_bot["bot"].send_text("   ", "hello")


def test_send_text_timeout_cancels_future(running_bot):
    running_bot["client"].slow_content = "slow"

    with pytest.raises(TimeoutError):
        running_bot["bot"].send_text("chat-1", "slow", timeout=0.05)


class _BotStub:
    """渠道测试替身：只暴露 send_text/get_status。"""

    def __init__(self, error=None):
        self.calls: list[tuple[str, str]] = []
        self.error = error

    def get_status(self):
        return {"state": "online"}

    def send_text(self, chat_id, content, timeout=15.0):
        self.calls.append((chat_id, content))
        if self.error is not None:
            raise self.error


def test_channel_uses_bot_send_text(monkeypatch):
    bot = _BotStub()
    monkeypatch.setattr(wecom_bot_channel, "_get_bot", lambda: bot)
    monkeypatch.setattr(wecom_bot_channel, "_find_chat_id", lambda uid: "chat-9")

    result = WeComBotChannel().send("9", "标题", "正文", "markdown")

    assert result.ok is True
    assert bot.calls and bot.calls[0][0] == "chat-9"
    assert "标题" in bot.calls[0][1]


def test_channel_send_failure_is_failed(monkeypatch):
    bot = _BotStub(error=RuntimeError("boom"))
    monkeypatch.setattr(wecom_bot_channel, "_get_bot", lambda: bot)
    monkeypatch.setattr(wecom_bot_channel, "_find_chat_id", lambda uid: "chat-9")

    result = WeComBotChannel().send("9", "t", "b", "markdown")

    assert result.ok is False
    assert "RuntimeError" in (result.error or "")


def test_channel_base_exception_without_cancellation_is_failed(monkeypatch):
    """非取消场景下的 BaseException 按发送失败处理，不炸掉通知链路。"""
    bot = _BotStub(error=KeyboardInterrupt())
    monkeypatch.setattr(wecom_bot_channel, "_get_bot", lambda: bot)
    monkeypatch.setattr(wecom_bot_channel, "_find_chat_id", lambda uid: "chat-9")

    result = WeComBotChannel().send("9", "t", "b", "markdown")

    assert result.ok is False
    assert "KeyboardInterrupt" in (result.error or "")
    assert wecom_bot_channel._cancelling() is False
