# ruff: noqa: BLE001
"""企微群机器人 Webhook 渠道（design D4 / §10.3）。

复用企微分支的发送实现 ``WebAPI/wecom/pushers/webhook.py``：
- ``_truncate_markdown``：4096 字节上限，按 ``\\n\\n`` 段落截断；
- ``send_markdown``：POST ``{"msgtype": "markdown", ...}``，不抛异常。

``target`` 为空时读 ``WECOM_GROUP_WEBHOOK``（与 ``push_scheduler.execute_task``
取群 Webhook 地址的方式一致）；未配置返回 ``ok=False, error="not configured"``。
"""

from __future__ import annotations

import logging
import os
import time

from ...wecom.pushers.webhook import _truncate_markdown, send_image as send_webhook_image, send_markdown
from .base import Channel, DeliveryResult

log = logging.getLogger("notify.wecom_webhook")

ENV_WEBHOOK = "WECOM_GROUP_WEBHOOK"


def _sanitize_detail(detail) -> str:
    """``send_markdown`` 的 detail 可能含完整 URL（等价密钥），只保留安全摘要。"""
    text = str(detail or "")
    if not text or text == "webhook not configured":
        return "not configured"
    if text.startswith(("HTTP ", "errcode=")):
        return text
    return "request failed"


class WeComWebhookChannel(Channel):
    """群 Webhook：全局配置，一条路由全员可见。"""

    name = "wecom_webhook"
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
        url = (target or os.environ.get(ENV_WEBHOOK, "")).strip()
        if not url:
            return DeliveryResult(ok=False, error="not configured")
        content = f"### {title}\n\n{body}" if title else body
        started = time.perf_counter()
        try:
            result = send_markdown(url, _truncate_markdown(content))
        except Exception as e:  # send_markdown 契约不抛，这里兜底
            log.warning("企微群发送异常: %s", type(e).__name__)
            return DeliveryResult(ok=False, error="request failed")
        latency = int((time.perf_counter() - started) * 1000)
        if result.get("ok"):
            for img in images or []:
                img_bytes = (img or {}).get("bytes")
                if not img_bytes:
                    continue
                try:
                    img_res = send_webhook_image(url, img_bytes)
                    if not img_res.get("ok"):
                        log.warning("企微群附图发送失败: %s", _sanitize_detail(img_res.get("detail")))
                except Exception as e:
                    log.warning("企微群附图发送异常: %s", type(e).__name__)
            return DeliveryResult(ok=True, latency_ms=latency)
        error = _sanitize_detail(result.get("detail"))
        log.warning("企微群发送失败: %s", error)
        return DeliveryResult(ok=False, error=error, latency_ms=latency)

    def is_configured(self) -> bool:
        return bool((os.environ.get(ENV_WEBHOOK) or "").strip())
