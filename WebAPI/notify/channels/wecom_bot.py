# ruff: noqa: BLE001
"""企微机器人私聊渠道（design D4）：``target`` 为用户 id。

解析链（全部惰性导入，WebAPI 未运行时不构造任何东西）：
1. ``WebAPI.app.app.state.wecom_bot`` — 由 ``app.py::_lifespan`` 放入的
   ``WeComBot`` 实例（未启用/启动失败为 None）；
2. ``WebAPI/wecom/identity.py::list_identities`` — 用户 → ``chat_id``
   （未发过消息时回退 ``wecom_userid``，与 ``WeComBot.notify_admins`` 一致）。

无机器人、未绑定或用户被封禁 → ``DeliveryResult(ok=False, error="unbound")``，
由 notifier 记为 ``skipped``（不是失败）。主动消息为纯文本，沿用企微 4096
字节截断；发送走 ``WeComBot.send_text``（loop 亲和：投递回 bot 自己的事件
循环），本渠道不自建 loop。
"""

from __future__ import annotations

import asyncio
import logging
import time

from ...wecom.pushers.webhook import _truncate_markdown
from .base import Channel, DeliveryResult

log = logging.getLogger("notify.wecom_bot")


def _cancelling() -> bool:
    """当前 asyncio 任务是否正在被取消（无运行中 loop 时为 False）。"""
    try:
        task = asyncio.current_task()
    except RuntimeError:
        return False
    return bool(task is not None and task.cancelling())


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


class WeComBotChannel(Channel):
    """给已绑定企微的用户发单聊主动消息（含可选高清 PNG 附图）。"""

    name = "wecom_bot"
    accepts_images = True

    def send(
        self,
        target: str,
        title: str,
        body: str,
        fmt: str,
        *,
        images: list[dict] | None = None,
    ) -> DeliveryResult:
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

        try:
            chat_id = _find_chat_id(user_id)
        except Exception as e:
            log.warning("企微身份查询失败 user=%s: %s", user_id, type(e).__name__)
            return DeliveryResult(ok=False, error="identity lookup failed")
        if not chat_id:
            return DeliveryResult(ok=False, error="unbound")

        content = _truncate_markdown(f"{title}\n\n{body}" if title else body)
        started = time.perf_counter()
        try:
            bot.send_text(chat_id, content)
        except BaseException as e:
            # 取消信号（BaseException/CancelledError）必须继续向上传播；
            # 其余异常（含 KeyboardInterrupt 之外的 BaseException）按发送失败
            # 处理，避免渠道把整个通知链路一起带走。
            if _cancelling():
                raise
            log.warning("企微私聊发送失败 user=%s: %s", user_id, type(e).__name__)
            latency = int((time.perf_counter() - started) * 1000)
            return DeliveryResult(
                ok=False, error=f"send failed: {type(e).__name__}",
                latency_ms=latency,
            )
        if images and hasattr(bot, "send_image"):
            for img in images:
                img_bytes = (img or {}).get("bytes")
                if not img_bytes:
                    continue
                fname = str((img or {}).get("filename") or "chart.png")
                try:
                    bot.send_image(chat_id, img_bytes, filename=fname)
                except BaseException as e:
                    if _cancelling():
                        raise
                    log.warning(
                        "企微私聊附图发送失败 user=%s file=%s: %s",
                        user_id,
                        fname,
                        type(e).__name__,
                    )
        latency = int((time.perf_counter() - started) * 1000)
        return DeliveryResult(ok=True, latency_ms=latency)

    def is_configured(self) -> bool:
        """企业微信机器人存在且其事件循环在运行（R28）。"""
        try:
            bot = _get_bot()
        except Exception:
            return False
        if bot is None:
            return False
        loop = getattr(bot, "_loop", None)
        return bool(loop is not None and loop.is_running())
