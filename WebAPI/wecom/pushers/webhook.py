# -*- coding: utf-8 -*-
"""
企微群机器人 Webhook 发送（design §10.3）。

- POST ``{"msgtype": "markdown", "markdown": {"content": ...}}``，超时 (5, 15)
- 企微 markdown 上限 4096 字节：按 ``\\n\\n`` 段落截断，追加 "\n…（已截断）"
- 未配置 webhook URL → ``{"ok": False, "detail": "webhook not configured"}``
- HTTP 失败 / 非 0 errcode → ``{"ok": False, "detail": ...}``，不抛异常
"""

from __future__ import annotations

import base64
import hashlib
import logging
from typing import Any

import requests

log = logging.getLogger("wecom.webhook")

MAX_BYTES = 4096
TRUNCATE_MARKER = "\n…（已截断）"


def _truncate_markdown(content: str, max_bytes: int = MAX_BYTES) -> str:
    """按段落截到 ≤ max_bytes（UTF-8），超限追加截断标记。

    优先整段保留；若第一段就超限，则按字节硬切到安全边界（避免切断多字节
    字符）。标记本身计入预算，最终长度恒 ≤ max_bytes。
    """
    raw = content or ""
    if len(raw.encode("utf-8")) <= max_bytes:
        return raw

    marker = TRUNCATE_MARKER
    budget = max_bytes - len(marker.encode("utf-8"))
    if budget <= 0:
        return marker.encode("utf-8")[:max_bytes].decode("utf-8", "ignore")

    out = ""
    for i, para in enumerate(raw.split("\n\n")):
        candidate = para if i == 0 else out + "\n\n" + para
        if len(candidate.encode("utf-8")) <= budget:
            out = candidate
        else:
            break

    if not out:
        # 单段即超限：按字节安全截断
        out = raw.encode("utf-8")[:budget].decode("utf-8", "ignore")

    return out + marker


def send_markdown(webhook_url: str, content: str) -> dict[str, Any]:
    """发送 markdown 到群机器人，返回 ``{"ok": bool, "detail": str}``。"""
    if not webhook_url:
        return {"ok": False, "detail": "webhook not configured"}

    payload = {
        "msgtype": "markdown",
        "markdown": {"content": _truncate_markdown(content)},
    }
    try:
        resp = requests.post(webhook_url, json=payload, timeout=(5, 15))
    except Exception as e:
        log.warning("webhook 请求失败: %s", e)
        return {"ok": False, "detail": "request failed: %s" % e}

    if resp.status_code != 200:
        return {"ok": False, "detail": "HTTP %s" % resp.status_code}

    try:
        body = resp.json()
    except Exception as e:
        return {"ok": False, "detail": "invalid response: %s" % e}

    errcode = body.get("errcode", 0)
    if errcode != 0:
        return {
            "ok": False,
            "detail": "errcode=%s %s" % (errcode, body.get("errmsg", "")),
        }
    return {"ok": True, "detail": "ok"}


def send_image(webhook_url: str, image_bytes: bytes) -> dict[str, Any]:
    """发送 PNG/JPG 图片到群机器人，返回 ``{"ok": bool, "detail": str}``。"""
    if not webhook_url:
        return {"ok": False, "detail": "webhook not configured"}
    if not image_bytes:
        return {"ok": False, "detail": "empty image"}

    payload = {
        "msgtype": "image",
        "image": {
            "base64": base64.b64encode(image_bytes).decode("ascii"),
            "md5": hashlib.md5(image_bytes).hexdigest(),
        },
    }
    try:
        resp = requests.post(webhook_url, json=payload, timeout=(5, 15))
    except Exception as e:
        log.warning("webhook 图片请求失败: %s", e)
        return {"ok": False, "detail": "request failed: %s" % e}

    if resp.status_code != 200:
        return {"ok": False, "detail": "HTTP %s" % resp.status_code}

    try:
        body = resp.json()
    except Exception as e:
        return {"ok": False, "detail": "invalid response: %s" % e}

    errcode = body.get("errcode", 0)
    if errcode != 0:
        return {
            "ok": False,
            "detail": "errcode=%s %s" % (errcode, body.get("errmsg", "")),
        }
    return {"ok": True, "detail": "ok"}
