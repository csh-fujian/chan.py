# ruff: noqa: BLE001
"""企微机器人私聊渠道（design D4）：``target`` 为用户 id。

解析链（全部惰性导入，WebAPI 未运行时不构造任何东西）：
1. ``WebAPI.app.app.state.wecom_bot`` — 由 ``app.py::_lifespan`` 放入的
   ``WeComBot`` 实例（未启用/启动失败为 None）；
2. ``WebAPI/wecom/identity.py::list_identities`` — 用户 → ``chat_id``
   （未发过消息时回退 ``wecom_userid``，与 ``WeComBot.notify_admins`` 一致）。

无机器人、未绑定或用户被封禁 → ``DeliveryResult(ok=False, error="unbound")``，
由 notifier 记为 ``skipped``（不是失败）。主动消息为 markdown，沿用企微
4096 字节截断。
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import logging
import time

from ...wecom.pushers.webhook import _truncate_markdown
from .base import Channel, DeliveryResult

log = logging.getLogger("notify.wecom_bot")


def _get_bot():
    """惰性取 ``app.state.wecom_bot``；WebAPI 未启动/未导入时返回 None。"""
    try:
        from ... import app as app_module
    except Exception:
        return None
    state = getattr(getattr(app_module, "app", None), "state", None)
    return getattr(state, "wecom_bot", None)


def _find_chat_id(user_id: int) -> str:
    """按用户 id 查企微会话地址；未绑定/封禁返回空串。"""
    from ...wecom import identity

    for row in identity.list_identities() or []:
        if int(row.get("user_id") or 0) != user_id:
            continue
        if row.get("blocked"):
            return ""
        return str(row.get("chat_id") or row.get("wecom_userid") or "").strip()
    return ""


def _run_coroutine(coro, timeout: float = 15.0):
    """同步上下文里执行 bot 的协程。

    当前线程已有事件循环（FastAPI async 处理器直接调用 notify）时不能
    ``asyncio.run``，改到独立线程执行，避免死锁；bot 客户端跨 loop 使用失败
    时由调用方记为 failed，不影响其余渠道。
    """
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coro).result(timeout=timeout)


class WeComBotChannel(Channel):
    """给已绑定企微的用户发单聊主动消息。"""

    name = "wecom_bot"

    def send(self, target: str, title: str, body: str, fmt: str) -> DeliveryResult:
        try:
            user_id = int(target)
        except (TypeError, ValueError):
            return DeliveryResult(ok=False, error="invalid target")

        try:
            bot = _get_bot()
        except Exception as e:
            log.warning("读取企微机器人失败: %s", type(e).__name__)
            return DeliveryResult(ok=False, error="unbound")
        if bot is None:
            return DeliveryResult(ok=False, error="unbound")

        try:
            status = bot.get_status() if hasattr(bot, "get_status") else {}
        except Exception:
            status = {}
        if (status or {}).get("state") == "unconfigured":
            return DeliveryResult(ok=False, error="unbound")
        client = getattr(bot, "_client", None)
        if client is None:
            return DeliveryResult(ok=False, error="unbound")

        try:
            chat_id = _find_chat_id(user_id)
        except Exception as e:
            log.warning("企微身份查询失败 user=%s: %s", user_id, type(e).__name__)
            return DeliveryResult(ok=False, error="identity lookup failed")
        if not chat_id:
            return DeliveryResult(ok=False, error="unbound")

        content = _truncate_markdown(f"### {title}\n\n{body}" if title else body)
        payload = {"msgtype": "markdown", "markdown": {"content": content}}
        started = time.perf_counter()
        try:
            _run_coroutine(client.send_message(chat_id, payload))
        except Exception as e:
            log.warning("企微私聊发送失败 user=%s: %s", user_id, type(e).__name__)
            latency = int((time.perf_counter() - started) * 1000)
            return DeliveryResult(
                ok=False, error=f"send failed: {type(e).__name__}",
                latency_ms=latency,
            )
        latency = int((time.perf_counter() - started) * 1000)
        return DeliveryResult(ok=True, latency_ms=latency)

    def is_configured(self) -> bool:
        try:
            return _get_bot() is not None
        except Exception:
            return False
