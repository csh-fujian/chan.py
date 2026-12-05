# ruff: noqa: N999
"""通知渠道注册表（design D4）。

键固定为六个渠道名，供路由校验与管理接口展示（``is_configured`` 只看环境
变量是否齐备，不发网络请求）。
"""

from __future__ import annotations

from .base import Channel, DeliveryResult
from .dingtalk_webhook import DingTalkWebhookChannel
from .email import EmailChannel
from .feishu_webhook import FeishuWebhookChannel
from .in_app import InAppChannel
from .wecom_bot import WeComBotChannel
from .wecom_webhook import WeComWebhookChannel

CHANNELS: dict[str, Channel] = {
    "in_app": InAppChannel(),
    "wecom_webhook": WeComWebhookChannel(),
    "wecom_bot": WeComBotChannel(),
    "feishu_webhook": FeishuWebhookChannel(),
    "dingtalk_webhook": DingTalkWebhookChannel(),
    "email": EmailChannel(),
}

__all__ = [
    "CHANNELS",
    "Channel",
    "DeliveryResult",
    "DingTalkWebhookChannel",
    "EmailChannel",
    "FeishuWebhookChannel",
    "InAppChannel",
    "WeComBotChannel",
    "WeComWebhookChannel",
]
