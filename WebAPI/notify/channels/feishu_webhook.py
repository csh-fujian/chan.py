# ruff: noqa: BLE001
"""飞书群机器人 Webhook 渠道（design D4）。

参考/移植自 daily_stock_analysis（上游修订 43857c4；MIT, Copyright (c) 2026
ZhuLinsen，见 THIRD_PARTY_NOTICES.md）。

协议要点（用 ``requests`` 重写，不引入 lark SDK）：
- ``POST {"msg_type": "text", "content": {"text": ...}}``，内容上限约 20000 字节；
- 配置了 ``FEISHU_SECRET`` 时附加 ``timestamp`` + ``sign``：
  ``sign = base64(HMAC-SHA256(key=f"{timestamp}\\n{secret}", msg=""))``；
- ``FEISHU_KEYWORD`` 非空时作为正文前缀（飞书自定义机器人关键词校验）；
- ``target`` 为空时读 ``FEISHU_WEBHOOK_URL``，未配置返回 ``not configured``。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import os
import time

import requests

from .base import Channel, DeliveryResult, truncate_utf8

log = logging.getLogger("notify.feishu")

ENV_WEBHOOK = "FEISHU_WEBHOOK_URL"
ENV_SECRET = "FEISHU_SECRET"
ENV_KEYWORD = "FEISHU_KEYWORD"
MAX_BYTES = 20000


def _sign(secret: str) -> dict[str, str]:
    """飞书签名：key 为 ``timestamp\\nsecret``、消息体为空的 HMAC-SHA256。"""
    timestamp = str(int(time.time()))
    string_to_sign = f"{timestamp}\n{secret}"
    digest = hmac.new(
        string_to_sign.encode("utf-8"), digestmod=hashlib.sha256
    ).digest()
    return {
        "timestamp": timestamp,
        "sign": base64.b64encode(digest).decode("utf-8"),
    }


class FeishuWebhookChannel(Channel):
    """飞书群 Webhook：全局配置，一条路由全员可见。"""

    name = "feishu_webhook"

    def send(self, target: str, title: str, body: str, fmt: str) -> DeliveryResult:
        url = (target or os.environ.get(ENV_WEBHOOK, "")).strip()
        if not url:
            return DeliveryResult(ok=False, error="not configured")

        keyword = (os.environ.get(ENV_KEYWORD) or "").strip()
        secret = (os.environ.get(ENV_SECRET) or "").strip()
        text = f"{title}\n\n{body}" if title else body
        if keyword:
            text = f"{keyword}\n{text}"
        payload: dict = {
            "msg_type": "text",
            "content": {"text": truncate_utf8(text, MAX_BYTES)},
        }
        if secret:
            payload.update(_sign(secret))

        started = time.perf_counter()
        try:
            resp = requests.post(url, json=payload, timeout=(5, 15))
        except Exception as e:  # 不把 URL/异常文本写进投递日志
            log.warning("飞书请求失败: %s", type(e).__name__)
            return DeliveryResult(ok=False, error="request failed")
        latency = int((time.perf_counter() - started) * 1000)
        if resp.status_code != 200:
            return DeliveryResult(ok=False, error=f"HTTP {resp.status_code}")
        try:
            data = resp.json()
        except Exception:
            return DeliveryResult(ok=False, error="invalid response")
        code = data.get("code", data.get("StatusCode", 0))
        if code not in (0, None):
            return DeliveryResult(ok=False, error=f"feishu code={code}")
        return DeliveryResult(ok=True, latency_ms=latency)

    def is_configured(self) -> bool:
        return bool((os.environ.get(ENV_WEBHOOK) or "").strip())
