# ruff: noqa: BLE001
"""钉钉群机器人 Webhook 渠道（design D4）。

参考/移植自 daily_stock_analysis（上游修订 43857c4；MIT, Copyright (c) 2026
ZhuLinsen，见 THIRD_PARTY_NOTICES.md）。

协议要点（用 ``requests`` 重写）：
- 配置 ``DINGTALK_SECRET`` 时，URL 追加 ``timestamp``（毫秒）与 ``sign``：
  ``sign = urlencode(base64(HMAC-SHA256(key=secret,
  msg=f"{timestamp}\\n{secret}")))``；
- 消息体 ``{"msgtype": "markdown", "markdown": {"title", "text"}}``，标题
  截到 100 字符，正文按 19000 字节截断（钉钉上限约 20000 字节，预留结构开销）；
- ``target`` 为空时读 ``DINGTALK_WEBHOOK_URL``，未配置返回 ``not configured``。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import os
import time
import urllib.parse

import requests

from .base import Channel, DeliveryResult, truncate_utf8

log = logging.getLogger("notify.dingtalk")

ENV_WEBHOOK = "DINGTALK_WEBHOOK_URL"
ENV_SECRET = "DINGTALK_SECRET"
MAX_TITLE = 100
MAX_BYTES = 19000


def _signed_url(url: str, secret: str) -> str:
    """按钉钉加签规则在 URL 上追加 timestamp/sign；无密钥原样返回。"""
    if not secret:
        return url
    timestamp = str(round(time.time() * 1000))
    digest = hmac.new(
        secret.encode("utf-8"),
        f"{timestamp}\n{secret}".encode(),
        digestmod=hashlib.sha256,
    ).digest()
    sign = urllib.parse.quote_plus(base64.b64encode(digest))
    sep = "&" if "?" in url else "?"
    return f"{url}{sep}timestamp={timestamp}&sign={sign}"


class DingTalkWebhookChannel(Channel):
    """钉钉群 Webhook：全局配置，一条路由全员可见。"""

    name = "dingtalk_webhook"

    def send(self, target: str, title: str, body: str, fmt: str) -> DeliveryResult:
        url = (target or os.environ.get(ENV_WEBHOOK, "")).strip()
        if not url:
            return DeliveryResult(ok=False, error="not configured")

        secret = (os.environ.get(ENV_SECRET) or "").strip()
        safe_title = title or ""
        if len(safe_title) > MAX_TITLE:
            safe_title = safe_title[:MAX_TITLE] + "..."
        text = f"### {safe_title}\n\n{body}" if safe_title else body
        payload = {
            "msgtype": "markdown",
            "markdown": {
                "title": safe_title or "通知",
                "text": truncate_utf8(text, MAX_BYTES),
            },
        }

        started = time.perf_counter()
        try:
            resp = requests.post(
                _signed_url(url, secret),
                json=payload,
                headers={"Content-Type": "application/json"},
                timeout=10,
            )
        except Exception as e:  # 不把加签 URL/异常文本写进投递日志
            log.warning("钉钉请求失败: %s", type(e).__name__)
            return DeliveryResult(ok=False, error="request failed")
        latency = int((time.perf_counter() - started) * 1000)
        if resp.status_code != 200:
            return DeliveryResult(ok=False, error=f"HTTP {resp.status_code}")
        try:
            data = resp.json()
        except Exception:
            return DeliveryResult(ok=False, error="invalid response")
        errcode = data.get("errcode", 0)
        if errcode != 0:
            return DeliveryResult(ok=False, error=f"dingtalk errcode={errcode}")
        return DeliveryResult(ok=True, latency_ms=latency)

    def is_configured(self) -> bool:
        return bool((os.environ.get(ENV_WEBHOOK) or "").strip())
