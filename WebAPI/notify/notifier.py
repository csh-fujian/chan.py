# ruff: noqa: BLE001
"""通知分发（design D4）。

一个事件 → 一条路由（``notify_route``）→ 若干渠道 → 逐条写投递日志
（``notify_delivery``）。约束：

- **永不抛出**：路由/接收者/渠道/落库任一环节失败都只记日志；
- **渠道隔离**：单渠道失败不影响其余渠道（各自 try）；
- 接收者：``owner_user_id`` 非空只投给该用户；否则按路由 ``min_role``
  广播（``system_store.list_user_ids_with_min_role``）；
- 站内（``in_app``）与企微私聊（``wecom_bot``）逐个接收者投递，群 Webhook、
  飞书、钉钉、邮件每事件只投一次（``target=""``，渠道读环境变量）；
- 未绑定/未配置（``unbound`` / ``not configured``）记为 ``skipped``，
  真正的发送错误记为 ``failed``。
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field

from .. import system_store
from . import route_store
from .channels import CHANNELS
from .channels.base import Channel, DeliveryResult

EVENT_TYPES = route_store.EVENT_TYPES

log = logging.getLogger("notify")

# 按接收者逐个投递的渠道；其余渠道每条事件只投一次
PER_RECIPIENT = ("in_app", "wecom_bot")

# 「没配好」而非「发失败」的错误 → skipped
SKIP_ERRORS = ("unbound", "not configured")


@dataclass
class Message:
    """一条待投递通知。``context`` 可带 ``event_key``/``task_id``/``format``。"""

    event_type: str
    title: str
    body: str
    ref_type: str | None = None
    ref_id: int | str | None = None
    owner_user_id: int | None = None
    context: dict = field(default_factory=dict)


def _meta(msg: Message) -> tuple[str | None, int | None]:
    """从 context 取投递日志的关联键（event_key / task_id）。"""
    context = msg.context or {}
    event_key = context.get("event_key") or context.get("dedup_key")
    task_id = context.get("task_id")
    try:
        task_id = int(task_id) if task_id is not None else None
    except (TypeError, ValueError):
        task_id = None
    return (str(event_key) if event_key is not None else None), task_id


def _resolve_recipients(msg: Message, route: dict) -> list[int]:
    """单播（owner）或按 min_role 广播；解析失败返回空列表。"""
    if msg.owner_user_id is not None:
        try:
            return [int(msg.owner_user_id)]
        except (TypeError, ValueError):
            return []
    min_role = str(route.get("min_role") or "viewer")
    try:
        return [int(user_id) for user_id in system_store.list_user_ids_with_min_role(min_role)]
    except Exception as e:
        log.warning("解析广播接收者失败 min_role=%s: %s", min_role, type(e).__name__)
        return []


def _status(result: DeliveryResult) -> str:
    if result.ok:
        return "ok"
    if (result.error or "").strip() in SKIP_ERRORS:
        return "skipped"
    return "failed"


def _record(
    msg: Message,
    channel: str,
    target: str,
    status: str,
    error: str | None,
    latency_ms: int,
    event_key: str | None,
    task_id: int | None,
) -> dict:
    """写投递日志；写库失败退回内存字典（不影响返回结构）。"""
    fields = {
        "id": None,
        "event_type": msg.event_type,
        "event_key": event_key,
        "task_id": task_id,
        "channel": channel,
        "target": target,
        "status": status,
        "attempts": 1,
        "error": error,
        "latency_ms": int(latency_ms or 0),
        "created_at": None,
    }
    try:
        record = route_store.record_delivery(
            event_type=msg.event_type,
            event_key=event_key,
            task_id=task_id,
            channel=channel,
            target=target,
            status=status,
            attempts=1,
            error=error,
            latency_ms=int(latency_ms or 0),
        )
    except Exception as e:
        log.warning("记录投递结果失败: %s", type(e).__name__)
        return fields
    return {**fields, **record}


def _deliver(
    channel: Channel,
    name: str,
    target: str,
    msg: Message,
    fmt: str,
    event_key: str | None,
    task_id: int | None,
) -> dict:
    """调用单渠道并记录结果；任何异常都转成 failed。"""
    started = time.perf_counter()
    try:
        extra: dict = (
            {"ref_type": msg.ref_type, "ref_id": msg.ref_id}
            if getattr(channel, "accepts_meta", False)
            else {}
        )
        images = (msg.context or {}).get("images")
        if images and getattr(channel, "accepts_images", False):
            extra["images"] = images
        result = channel.send(target, msg.title, msg.body, fmt, **extra)
        # 结果解析也放进 try：渠道返回非 DeliveryResult 时只记 failed，
        # 不中断后续渠道。
        status = _status(result)
        error = result.error
    except Exception as e:
        # 只记异常类型：渠道异常文本可能含 Webhook URL 等敏感信息。
        log.warning("渠道 %s 异常: %s", name, type(e).__name__)
        status = "failed"
        error = f"channel error: {type(e).__name__}"
    latency = int((time.perf_counter() - started) * 1000)
    return _record(
        msg,
        name,
        target,
        status,
        error,
        latency,
        event_key,
        task_id,
    )


def notify(msg: Message) -> list[dict]:
    """按路由投递一条通知，返回投递记录列表（永不抛出）。"""
    records: list[dict] = []
    try:
        route = route_store.get_route(msg.event_type)
    except Exception as e:
        log.warning("读取通知路由失败 event=%s: %s", msg.event_type, type(e).__name__)
        return records

    try:
        if not route or not route.get("enabled", True):
            return records
        names = [str(name) for name in (route.get("channels") or [])]
        if not names:
            return records

        fmt = str((msg.context or {}).get("format") or "markdown")
        needs_recipients = any(name in PER_RECIPIENT for name in names)
        recipients = _resolve_recipients(msg, route) if needs_recipients else []
        event_key, task_id = _meta(msg)

        for name in names:
            channel = CHANNELS.get(name)
            if channel is None:
                records.append(
                    _record(
                        msg, name, "", "failed", "unknown channel", 0,
                        event_key, task_id,
                    )
                )
                continue
            if name in PER_RECIPIENT:
                for user_id in recipients:
                    records.append(
                        _deliver(
                            channel, name, str(user_id), msg, fmt,
                            event_key, task_id,
                        )
                    )
            else:
                records.append(
                    _deliver(channel, name, "", msg, fmt, event_key, task_id)
                )
    except Exception as e:  # 最终兜底：notify 契约不允许抛出
        log.warning("通知分发异常 event=%s: %s", msg.event_type, type(e).__name__)
    return records
