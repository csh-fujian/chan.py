# ruff: noqa: BLE001
"""站内通知渠道（design D4）：``target`` 为用户 id 字符串。

写入走 ``WebAPI/alerts/alert_store.create_notification``：表 DDL、未读语义
与站内通知列表接口共用同一份存储实现。PG 不可用或写入失败时渠道返回
``ok=False``，由 notifier 记为 failed。
"""

from __future__ import annotations

import logging

from ...alerts import alert_store
from ...config import PG_DSN
from .base import Channel, DeliveryResult

log = logging.getLogger("notify.in_app")


class InAppChannel(Channel):
    """写 ``notification`` 表；用户离线、下次登录可见。"""

    name = "in_app"
    accepts_meta = True

    def send(
        self,
        target: str,
        title: str,
        body: str,
        fmt: str,
        *,
        ref_type=None,
        ref_id=None,
    ) -> DeliveryResult:
        try:
            user_id = int(target)
        except (TypeError, ValueError):
            return DeliveryResult(ok=False, error="invalid target")
        try:
            alert_store.create_notification(
                user_id, title, body, ref_type, ref_id
            )
        except Exception as e:
            log.warning("站内通知写入失败 user=%s: %s", user_id, type(e).__name__)
            return DeliveryResult(
                ok=False, error=f"insert failed: {type(e).__name__}"
            )
        return DeliveryResult(ok=True)

    def is_configured(self) -> bool:
        return bool(PG_DSN)
