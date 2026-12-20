# -*- coding: utf-8 -*-
"""
企微智能机器人长连接通道封装（design §6、§8.3）。

职责边界：
- **只在这一处**接触 SDK（`wecom-aibot-python-sdk`，导入名 `aibot`）；
  handler / pipeline / 路由都不感知 SDK。SDK 采用**惰性导入**，未安装时后端
  仍可启动，机器人状态为 `unconfigured` 并打 warning。
- 把 SDK 的 WebSocket 帧适配成 `handler.Frame`（复用 `frame_from_sdk`）；
- 把 handler 的 `ReplyFn` 适配成 SDK 的流式回复（80 字 / 1.5 秒节流）；
- 维护 `/api/wecom/status` 可读的连接状态；
- 给管理员发主动通知（失败只记日志）；
- 幂等配置 `wecom.*` / `agent(s).*` 日志。

实测 SDK 1.0.2 API 面（`aibot/` 包，2026-12 安装实测）：

    from aibot import WSClient, WSClientOptions
    client = WSClient(WSClientOptions(bot_id=..., secret=..., logger=...))
    await client.connect()          # 非阻塞：建连 + 发认证帧后即返回，收包在内部任务
    client.disconnect()             # 同步方法，内部异步关闭
    client.is_connected             # bool
    client.on("message.text", cb)   # pyee.AsyncIOEventEmitter；cb(frame) 可为协程
    client.on("event.enter_chat", cb)
    await client.reply_stream(frame, stream_id, content, finish=False)
    await client.reply_welcome(frame, {"msgtype": "text", "text": {"content": ...}})
    await client.send_message(chatid, {"msgtype": "text", "text": {"content": ...}})

    回调帧结构：{"cmd": ..., "headers": {"req_id": ...}, "body": {"msgtype": ...,
    "msgid": ..., "from": {"userid": ..., "name": ...}, "text": {"content": ...},
    "chatid": ...}}
    事件：connected / authenticated / disconnected(reason) / reconnecting(attempt)
    / error(exc) / message / message.{text,image,mixed,voice,file} / event /
    event.{enter_chat,template_card_event,feedback_event}

    `run()` 是阻塞入口（自建事件循环），**不能用**；lifespan 里用 `connect()`。

流式节流（ruling）：缓冲增量，新增长度 ≥80 字或距上次刷新 ≥1.5 秒即发送
（`finish=False`）；收到 `is_stream_chunk=False` 时把最终状态连同 `finish=True`
一次发出，且全程只用同一个 `req_id` / 同一个 `stream_id`。注意企微 `reply_stream`
协议采用**覆盖式渲染**，因此每次发送的 `content` 必须是截至当前的完整累计文本
（并在超过 20480 字节 UTF-8 上限时安全截断），而非仅发送本次增量切片。
结束信号只发一次（重复的结束调用被忽略）。时钟作为构造参数注入，测试可伪造。

状态字段（毫秒 epoch 或 None）：`state`（unconfigured|connecting|online|offline）、
`last_connected_at`、`last_ping_at`、`last_frame_at`、`reconnect_count`、
`last_error`。**永不包含 WECOM_BOT_SECRET**。
"""

import asyncio
import base64
import concurrent.futures
import dataclasses
import hashlib
import logging
import os
import threading
import time
import uuid
from dataclasses import dataclass
from typing import Any, Callable, Optional

from . import handler
from . import identity

log = logging.getLogger("wecom.bot")

_CMD_UPLOAD_MEDIA_INIT = "aibot_upload_media_init"
_CMD_UPLOAD_MEDIA_CHUNK = "aibot_upload_media_chunk"
_CMD_UPLOAD_MEDIA_FINISH = "aibot_upload_media_finish"
_MEDIA_CHUNK_SIZE = 512 * 1024

# 流式刷新阈值（ruling：80 字 / 1.5 秒）
STREAM_FLUSH_CHARS = 80
STREAM_FLUSH_SECONDS = 1.5

# 企业微信流式消息单条 content 上限（20480 字节 UTF-8）
_STREAM_MAX_BYTES = 20480
_STREAM_TRUNCATE_SUFFIX = "\n\n…（内容过长已截断）"


def _clamp_utf8_bytes(text: str, max_bytes: int = _STREAM_MAX_BYTES) -> str:
    """按 UTF-8 字节上限安全截断文本（不劈裂多字节字符）。"""
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text
    suffix_bytes = _STREAM_TRUNCATE_SUFFIX.encode("utf-8")
    budget = max(0, max_bytes - len(suffix_bytes))
    head = raw[:budget].decode("utf-8", errors="ignore")
    return f"{head}{_STREAM_TRUNCATE_SUFFIX}"

# 连接健康巡检间隔（秒）。SDK 心跳 ack 不对外抛事件，这里用连接状态刷新
# last_ping_at，作为对外可观测的「最近一次存活确认」。
STATUS_TICK_SECONDS = 30.0

# 需要映射到 handle_message 的消息事件（SDK 1.0.2 无 video，防御性注册）
_MESSAGE_EVENTS = (
    "message.text",
    "message.image",
    "message.mixed",
    "message.voice",
    "message.file",
    "message.video",
)

_LOGGING_CONFIGURED = False
_LOGGING_LOCK = threading.Lock()


# ---------------------------------------------------------------------------
# 状态
# ---------------------------------------------------------------------------

@dataclass
class BotStatus:
    """连接状态快照（/api/wecom/status 使用；不含任何密钥）。"""

    state: str = "unconfigured"
    last_connected_at: Optional[int] = None
    last_ping_at: Optional[int] = None
    last_frame_at: Optional[int] = None
    reconnect_count: int = 0
    last_error: Optional[int] = None


def _now_ms() -> int:
    """当前墙钟毫秒 epoch（状态时间戳统一用它）。"""
    return int(time.time() * 1000)


# ---------------------------------------------------------------------------
# 日志
# ---------------------------------------------------------------------------

def configure_logging() -> None:
    """给 wecom.* / agent(s).* 挂 StreamHandler（幂等，重复调用不重复挂）。

    真实模块 logger 名是 `agents.*`（复数），设计文档写作 `agent.*`；两者都挂，
    保证 agents.runner / agents.pipeline 的 INFO 也能进控制台。
    """
    global _LOGGING_CONFIGURED
    if _LOGGING_CONFIGURED:
        return
    with _LOGGING_LOCK:
        if _LOGGING_CONFIGURED:
            return
        formatter = logging.Formatter(
            "%(asctime)s %(name)s %(levelname)s %(message)s"
        )
        for name in ("wecom", "agent", "agents"):
            logger = logging.getLogger(name)
            if any(
                getattr(h, "_wecom_stream_handler", False) for h in logger.handlers
            ):
                continue
            stream = logging.StreamHandler()
            stream.setFormatter(formatter)
            setattr(stream, "_wecom_stream_handler", True)
            logger.addHandler(stream)
            if logger.level == logging.NOTSET or logger.level > logging.INFO:
                logger.setLevel(logging.INFO)
        _LOGGING_CONFIGURED = True


class _SdkLogger:
    """SDK Logger 协议适配：统一落到 `wecom.bot`（SDK 自身不会打印 secret）。"""

    def debug(self, message: str, *args: Any) -> None:
        log.debug(message, *args)

    def info(self, message: str, *args: Any) -> None:
        log.info(message, *args)

    def warn(self, message: str, *args: Any) -> None:
        log.warning(message, *args)

    def error(self, message: str, *args: Any) -> None:
        log.error(message, *args)


# ---------------------------------------------------------------------------
# 机器人
# ---------------------------------------------------------------------------

class WeComBot:
    """企业微信智能机器人长连接（SDK 唯一封装点）。"""

    def __init__(
        self,
        client: Optional[Any] = None,
        *,
        clock: Optional[Callable[[], float]] = None,
    ) -> None:
        """
        :param client: 测试注入的 SDK 替身（实现 on/connect/disconnect/
            is_connected/reply_stream/reply_welcome/send_message）；缺省时
            `start()` 惰性导入真实 WSClient。
        :param clock: 单调时钟（默认 time.monotonic），供节流判断，测试可伪造。
        """
        self._client = client
        self._clock = clock or time.monotonic
        self._status = BotStatus()
        self._started = False
        self._handlers_registered = False
        self._task: Optional[asyncio.Task] = None
        # 拥有 SDK 客户端的事件循环（start() 时记录）；主动消息必须回到
        # 这个 loop 上执行，跨 loop 使用 WS 传输会失败。
        self._loop: Optional[asyncio.AbstractEventLoop] = None

    # ---- 生命周期 ----

    async def start(self) -> None:
        """启动长连接（非阻塞；建连循环在后台任务里跑）。

        缺 `WECOM_BOT_ID` / `WECOM_BOT_SECRET` 或 SDK 未安装 → `unconfigured`
        + warning，不影响后端其他服务。
        """
        if self._started:
            log.info("企微机器人已在运行，忽略重复 start")
            return

        configure_logging()

        if os.environ.get("WECOM_ENABLED", "1") == "0":
            self._status.state = "unconfigured"
            log.info("企微机器人未启用（WECOM_ENABLED=0）")
            return

        bot_id = (os.environ.get("WECOM_BOT_ID") or "").strip()
        secret = (os.environ.get("WECOM_BOT_SECRET") or "").strip()
        if not bot_id or not secret:
            self._status.state = "unconfigured"
            log.warning(
                "企微机器人未配置（WECOM_BOT_ID / WECOM_BOT_SECRET 为空），"
                "长连接未启动"
            )
            return

        if self._client is None:
            try:
                from aibot import WSClient, WSClientOptions
            except Exception:
                self._status.state = "unconfigured"
                self._status.last_error = _now_ms()
                log.warning(
                    "未安装 wecom-aibot-python-sdk，企微长连接未启动"
                    "（pip install 'wecom-aibot-python-sdk>=1.0.2'）",
                    exc_info=True,
                )
                return
            try:
                self._client = WSClient(
                    WSClientOptions(
                        bot_id=bot_id,
                        secret=secret,
                        logger=_SdkLogger(),
                    )
                )
            except Exception:
                self._status.state = "unconfigured"
                self._status.last_error = _now_ms()
                log.exception("创建企微 SDK 客户端失败，长连接未启动")
                return

        self._register_handlers()
        self._status.state = "connecting"
        self._started = True
        self._loop = asyncio.get_running_loop()
        self._task = asyncio.create_task(self._run(), name="wecom-bot")
        log.info("企微长连接启动中: bot_id=%s", bot_id)

    async def stop(self) -> None:
        """停止长连接：断开 SDK、取消并等待后台任务（可重复调用）。"""
        if not self._started:
            return
        client = self._client
        task = self._task
        self._task = None
        try:
            if client is not None:
                try:
                    client.disconnect()
                except Exception:
                    log.warning("企微 SDK 断开失败", exc_info=True)
        finally:
            if task is not None:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
                except Exception:
                    log.warning("企微后台任务退出异常", exc_info=True)
            self._started = False
            self._loop = None
            self._status.state = "offline"
            log.info("企微长连接已停止")

    # ---- 主动消息（同步、loop 亲和） ----

    def send_text(self, chat_id: str, content: str, timeout: float = 15.0) -> None:
        """同步发送单聊文本，投递回 bot 自己的事件循环执行。

        供通知层等同步调用方使用：``asyncio.run_coroutine_threadsafe`` 把
        ``client.send_message`` 调度到 ``start()`` 记录的 loop（SDK 的 WS
        传输不是跨 loop 安全的）。未启动/loop 已停止抛 ``RuntimeError``，
        ``chat_id`` 为空抛 ``ValueError``；超时取消 future 并抛 ``TimeoutError``。
        """
        loop = self._loop
        if loop is None or not loop.is_running():
            raise RuntimeError("wecom bot not started")
        chat_id = str(chat_id or "").strip()
        if not chat_id:
            raise ValueError("chat_id is empty")
        client = self._client
        if client is None:
            raise RuntimeError("wecom bot not started")
        future = asyncio.run_coroutine_threadsafe(
            client.send_message(
                chat_id, {"msgtype": "markdown", "markdown": {"content": content}}
            ),
            loop,
        )
        try:
            future.result(timeout)
        except concurrent.futures.TimeoutError:
            future.cancel()
            raise

    @staticmethod
    def _gen_req_id(prefix: str) -> str:
        try:
            from aibot.utils import generate_req_id

            return generate_req_id(prefix)
        except Exception:
            return f"{prefix}_{int(time.time() * 1000)}_{uuid.uuid4().hex[:8]}"

    async def _upload_media(
        self,
        data: bytes,
        filename: str = "chart.png",
        media_type: str = "image",
    ) -> str:
        """通过企微长连接三步分片协议上传临时素材，返回 ``media_id``。"""
        client = self._client
        if client is None:
            raise RuntimeError("wecom bot not started")
        if hasattr(client, "upload_media") and callable(client.upload_media):
            res = await client.upload_media(data, filename=filename, media_type=media_type)
            mid = getattr(res, "media_id", None) or (res.get("media_id") if isinstance(res, dict) else res)
            if mid:
                return str(mid)
            raise RuntimeError("upload_media returned empty media_id")

        ws_mgr = getattr(client, "_ws_manager", None)
        if ws_mgr is None or not hasattr(ws_mgr, "send_reply"):
            raise RuntimeError("wecom client does not support media upload")

        if not data:
            raise ValueError("media data is empty")
        total_size = len(data)
        chunks = [
            data[i : i + _MEDIA_CHUNK_SIZE]
            for i in range(0, total_size, _MEDIA_CHUNK_SIZE)
        ]
        total_chunks = len(chunks)
        md5_hex = hashlib.md5(data).hexdigest()

        init_ack = await ws_mgr.send_reply(
            self._gen_req_id(_CMD_UPLOAD_MEDIA_INIT),
            {
                "type": media_type,
                "filename": filename,
                "total_size": total_size,
                "total_chunks": total_chunks,
                "md5": md5_hex,
            },
            _CMD_UPLOAD_MEDIA_INIT,
        )
        init_body = (init_ack or {}).get("body") if isinstance(init_ack, dict) else None
        upload_id = (
            (init_body.get("upload_id") if isinstance(init_body, dict) else None)
            or (init_ack.get("upload_id") if isinstance(init_ack, dict) else None)
        )
        if not upload_id:
            raise RuntimeError(f"aibot_upload_media_init missing upload_id: {init_ack!r}")

        for idx, chunk in enumerate(chunks):
            await ws_mgr.send_reply(
                self._gen_req_id(_CMD_UPLOAD_MEDIA_CHUNK),
                {
                    "upload_id": upload_id,
                    "chunk_index": idx,
                    "base64_data": base64.b64encode(chunk).decode("ascii"),
                },
                _CMD_UPLOAD_MEDIA_CHUNK,
            )

        fin_ack = await ws_mgr.send_reply(
            self._gen_req_id(_CMD_UPLOAD_MEDIA_FINISH),
            {"upload_id": upload_id},
            _CMD_UPLOAD_MEDIA_FINISH,
        )
        fin_body = (fin_ack or {}).get("body") if isinstance(fin_ack, dict) else None
        media_id = (
            (fin_body.get("media_id") if isinstance(fin_body, dict) else None)
            or (fin_ack.get("media_id") if isinstance(fin_ack, dict) else None)
        )
        if not media_id:
            raise RuntimeError(f"aibot_upload_media_finish missing media_id: {fin_ack!r}")
        return str(media_id)

    def send_image(
        self,
        chat_id: str,
        image_bytes: bytes,
        filename: str = "chart.png",
        timeout: float = 30.0,
    ) -> None:
        """同步上传并发送单聊图片，投递回 bot 自己的事件循环执行。"""
        loop = self._loop
        if loop is None or not loop.is_running():
            raise RuntimeError("wecom bot not started")
        chat_id = str(chat_id or "").strip()
        if not chat_id:
            raise ValueError("chat_id is empty")
        client = self._client
        if client is None:
            raise RuntimeError("wecom bot not started")
        if not image_bytes:
            raise ValueError("image_bytes is empty")

        async def _upload_and_send() -> None:
            media_id = await self._upload_media(image_bytes, filename=filename, media_type="image")
            await client.send_message(
                chat_id,
                {"msgtype": "image", "image": {"media_id": media_id}},
            )

        future = asyncio.run_coroutine_threadsafe(_upload_and_send(), loop)
        try:
            future.result(timeout)
        except concurrent.futures.TimeoutError:
            future.cancel()
            raise

    # ---- 状态 ----

    def get_status(self) -> dict:
        """返回状态字典（绝不含 WECOM_BOT_SECRET）。"""
        return dataclasses.asdict(self._status)

    # ---- 后台连接循环 ----

    async def _run(self) -> None:
        """建连 + 存活巡检；连接失败/断开只更新状态，不抛出。"""
        client = self._client
        try:
            await client.connect()
        except asyncio.CancelledError:
            raise
        except Exception:
            self._status.state = "offline"
            self._status.last_error = _now_ms()
            log.exception("企微长连接建立失败")
            return

        log.info("企微长连接已建立，等待认证")
        if not bool(getattr(client, "is_connected", False)):
            # SDK 重连次数用尽时会静默返回，这里兜底置 offline
            self._status.state = "offline"
            self._status.last_error = _now_ms()
            log.warning("企微长连接未能建立（重连次数已用尽或连接失败）")
            return
        while True:
            await asyncio.sleep(STATUS_TICK_SECONDS)
            try:
                if bool(getattr(client, "is_connected", False)):
                    self._status.last_ping_at = _now_ms()
                elif self._status.state in ("connecting", "online"):
                    # 防御：SDK 未回调 disconnected 但连接确已断开
                    self._status.state = "offline"
                    self._status.last_error = _now_ms()
                    log.warning("企微长连接已断开（健康巡检发现）")
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("企微长连接健康巡检失败")

    # ---- SDK 事件注册与回调 ----

    def _register_handlers(self) -> None:
        """注册消息 / 事件 / 连接状态回调（同一 client 只注册一次）。"""
        if self._handlers_registered:
            return
        client = self._client
        client.on("connected", self._on_connected)
        client.on("authenticated", self._on_authenticated)
        client.on("disconnected", self._on_disconnected)
        client.on("reconnecting", self._on_reconnecting)
        client.on("error", self._on_error)
        for event in _MESSAGE_EVENTS:
            client.on(event, self._on_message)
        client.on("event.enter_chat", self._on_enter_chat)
        self._handlers_registered = True

    def _on_connected(self) -> None:
        self._status.last_connected_at = _now_ms()
        self._status.state = "connecting"
        log.info("企微长连接 TCP/WebSocket 已建立，等待认证")

    def _on_authenticated(self) -> None:
        now = _now_ms()
        self._status.state = "online"
        self._status.last_connected_at = now
        self._status.last_ping_at = now
        log.info("企微长连接认证成功，机器人已上线")

    def _on_disconnected(self, reason: Any = "") -> None:
        self._status.state = "offline"
        self._status.last_error = _now_ms()
        log.warning(
            "企微长连接断开: %s；若同一 Bot 启动了第二个实例，会互踢连接", reason
        )

    def _on_reconnecting(self, attempt: Any = 0) -> None:
        try:
            self._status.reconnect_count = int(attempt)
        except (TypeError, ValueError):
            self._status.reconnect_count += 1
        log.info("企微长连接重连中（第 %s 次）", self._status.reconnect_count)

    def _on_error(self, error: Any = None) -> None:
        self._status.last_error = _now_ms()
        log.error("企微 SDK 错误: %s", error)

    async def _on_message(self, raw: Any) -> None:
        """消息回调（所有类型统一进 handler.handle_message）。"""
        self._status.last_frame_at = _now_ms()
        frame = self._adapt_frame(raw)
        log.info(
            "企微消息: userid=%s type=%s msg_id=%s req_id=%s",
            frame.userid,
            frame.msg_type,
            frame.msg_id,
            frame.req_id,
        )
        try:
            await handler.handle_message(
                frame, self._make_stream_reply(), self.notify_admins
            )
        except Exception:
            log.exception("企微消息处理异常: userid=%s", frame.userid)

    async def _on_enter_chat(self, raw: Any) -> None:
        """进入会话事件：静态欢迎语（5 秒内，走 reply_welcome）。"""
        self._status.last_frame_at = _now_ms()
        frame = self._adapt_frame(raw)
        try:
            await handler.handle_enter_chat(frame, self._make_welcome_reply())
        except Exception:
            log.exception("企微欢迎语处理异常")

    def _adapt_frame(self, raw: Any) -> handler.Frame:
        """SDK 回调帧 → handler.Frame。

        SDK 的 `body` 承载业务字段、`headers.req_id` 承载回复 id；`frame_from_sdk`
        认的是顶层（或 `data`）字段，这里把 body 提升为顶层并补 `msg_type` /
        `req_id` 两个 SDK 与内部命名不同的键。
        """
        if isinstance(raw, dict):
            body = raw.get("body")
            if isinstance(body, dict):
                data = dict(body)
                if "msg_type" not in data and "msgtype" in data:
                    data["msg_type"] = data.get("msgtype")
                headers = raw.get("headers")
                if (
                    isinstance(headers, dict)
                    and headers.get("req_id")
                    and not data.get("req_id")
                ):
                    data["req_id"] = headers["req_id"]
                raw = data
        return handler.frame_from_sdk(raw)

    # ---- 回复适配 ----

    def _make_stream_reply(self) -> Callable[[str, bool, str], Any]:
        """每条入站消息一个回复闭包：全量累计（覆盖式协议）+ 节流 + 恰好一次 finish。"""
        client = self._client
        clock = self._clock
        stream_id = "stream_" + uuid.uuid4().hex
        accumulated: list[str] = []
        pending_chars = 0
        last_flush = clock()
        finished = False

        async def _send(req_id: str, content: str, finish: bool) -> None:
            nonlocal last_flush
            if client is None:
                log.warning("企微客户端未就绪，回复丢弃: req_id=%s", req_id)
                return
            try:
                await client.reply_stream(
                    {"headers": {"req_id": req_id}},
                    stream_id,
                    content,
                    finish=finish,
                )
            except Exception:
                # 发送失败不打断 handler；连接层会重连
                log.warning(
                    "企微流式回复发送失败: req_id=%s finish=%s",
                    req_id,
                    finish,
                    exc_info=True,
                )
            finally:
                last_flush = clock()

        async def reply(text: str, is_stream_chunk: bool, req_id: str) -> None:
            nonlocal pending_chars, finished
            if finished:
                return
            if text:
                accumulated.append(text)
                pending_chars += len(text)

            if is_stream_chunk:
                if pending_chars and (
                    pending_chars >= STREAM_FLUSH_CHARS
                    or clock() - last_flush >= STREAM_FLUSH_SECONDS
                ):
                    full_content = _clamp_utf8_bytes("".join(accumulated))
                    pending_chars = 0
                    await _send(req_id, full_content, False)
                return

            # 结束：发送截至当前的完整累计内容 + finish=True（即使为空也发，保证流闭合）
            full_content = _clamp_utf8_bytes("".join(accumulated))
            pending_chars = 0
            finished = True
            await _send(req_id, full_content, True)

        return reply

    def _make_welcome_reply(self) -> Callable[[str, bool, str], Any]:
        """enter_chat 专用回复闭包：走 reply_welcome，只发一次。"""
        client = self._client
        sent = False

        async def reply(text: str, is_stream_chunk: bool, req_id: str) -> None:
            nonlocal sent
            if sent:
                return
            sent = True
            if client is None:
                log.warning("企微客户端未就绪，欢迎语丢弃: req_id=%s", req_id)
                return
            try:
                await client.reply_welcome(
                    {"headers": {"req_id": req_id}},
                    {"msgtype": "text", "text": {"content": text}},
                )
            except Exception:
                log.warning("企微欢迎语发送失败: req_id=%s", req_id, exc_info=True)

        return reply

    # ---- 管理员通知 ----

    async def notify_admins(self, text: str) -> None:
        """给所有已绑定且未封禁的管理员发主动消息（失败只记日志）。"""
        try:
            rows = await asyncio.to_thread(identity.list_identities)
        except Exception:
            log.warning("查询企微管理员身份失败，通知跳过", exc_info=True)
            return

        client = self._client
        if client is None:
            log.warning("企微客户端未就绪，管理员通知跳过")
            return

        sent = 0
        for row in rows or []:
            role = str(row.get("role") or "").strip().lower()
            is_admin = role in ("admin", "is_admin") or bool(row.get("is_admin"))
            if not is_admin or row.get("blocked"):
                continue
            chat_id = str(row.get("chat_id") or "").strip()
            # 单聊主动消息的 chatid 就是 userid（SDK send_message 支持）；
            # 预绑定管理员尚未发过消息时 chat_id 为空，回退 wecom_userid，
            # 否则「新用户开通」通知永远发不出去。
            target = chat_id or str(row.get("wecom_userid") or "").strip()
            if not target:
                continue
            try:
                await client.send_message(
                    target,
                    {"msgtype": "markdown", "markdown": {"content": str(text)}},
                )
                sent += 1
            except Exception:
                log.warning(
                    "企微管理员通知发送失败: target=%s", target, exc_info=True
                )
        log.info("企微管理员通知完成: sent=%s", sent)
