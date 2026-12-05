# ruff: noqa: N999
"""通知层：路由、投递日志与渠道（design D4）。"""

from __future__ import annotations

from .channels import CHANNELS
from .notifier import EVENT_TYPES, Message, notify

__all__ = ["CHANNELS", "EVENT_TYPES", "Message", "notify"]
