# ruff: noqa: BLE001, S110
"""邮件渠道（design D4）：走 ``smtplib``，密钥只来自环境变量。

参考/移植自 daily_stock_analysis（上游修订 43857c4；MIT, Copyright (c) 2026
ZhuLinsen，见 THIRD_PARTY_NOTICES.md）。

环境变量：``SMTP_HOST``、``SMTP_PORT``（默认 465）、``SMTP_USER``、
``SMTP_PASSWORD``、``SMTP_TO``（逗号分隔）、``SMTP_FROM``、``SMTP_SSL``
（``1``/``0`` 显式指定；默认端口 465 走 SSL、其余走 STARTTLS）。

``target`` 非空时作为收件人（逗号分隔），否则读 ``SMTP_TO``；``fmt="html"``
时正文按 HTML 发送，其余按纯文本。未配置返回 ``ok=False, error="not configured"``。
"""

from __future__ import annotations

import logging
import os
import smtplib
import time
from email.header import Header
from email.mime.text import MIMEText
from email.utils import formataddr

from .base import Channel, DeliveryResult

log = logging.getLogger("notify.email")

ENV_HOST = "SMTP_HOST"
ENV_PORT = "SMTP_PORT"
ENV_USER = "SMTP_USER"
ENV_PASSWORD = "SMTP_PASSWORD"
ENV_TO = "SMTP_TO"
ENV_FROM = "SMTP_FROM"
ENV_SSL = "SMTP_SSL"
DEFAULT_PORT = 465
SENDER_NAME = "chan.py 通知"


def _recipients(raw: str) -> list[str]:
    return [item.strip() for item in (raw or "").split(",") if item.strip()]


def _use_ssl(port: int) -> bool:
    flag = (os.environ.get(ENV_SSL) or "").strip().lower()
    if flag in ("1", "true", "yes"):
        return True
    if flag in ("0", "false", "no"):
        return False
    return port == DEFAULT_PORT


class EmailChannel(Channel):
    """SMTP 邮件；一个事件只发一封（收件人由环境变量决定）。"""

    name = "email"

    def send(self, target: str, title: str, body: str, fmt: str) -> DeliveryResult:
        host = (os.environ.get(ENV_HOST) or "").strip()
        to_raw = (target or os.environ.get(ENV_TO) or "").strip()
        recipients = _recipients(to_raw)
        if not host or not recipients:
            return DeliveryResult(ok=False, error="not configured")

        port_raw = (os.environ.get(ENV_PORT) or "").strip()
        try:
            port = int(port_raw) if port_raw else DEFAULT_PORT
        except ValueError:
            return DeliveryResult(ok=False, error="invalid SMTP_PORT")
        user = (os.environ.get(ENV_USER) or "").strip()
        password = os.environ.get(ENV_PASSWORD) or ""
        sender = (os.environ.get(ENV_FROM) or user or "noreply@localhost").strip()

        message = MIMEText(body or "", "html" if fmt == "html" else "plain", "utf-8")
        message["Subject"] = Header(title or "通知", "utf-8")
        message["From"] = formataddr((str(Header(SENDER_NAME, "utf-8")), sender))
        message["To"] = ", ".join(recipients)

        started = time.perf_counter()
        server = None
        try:
            if _use_ssl(port):
                server = smtplib.SMTP_SSL(host, port, timeout=30)
            else:
                server = smtplib.SMTP(host, port, timeout=30)
                server.starttls()
            if user:
                server.login(user, password)
            server.send_message(message)
        except smtplib.SMTPAuthenticationError:
            log.warning("邮件认证失败")
            return DeliveryResult(ok=False, error="authentication failed")
        except Exception as e:
            log.warning("邮件发送失败: %s", type(e).__name__)
            return DeliveryResult(ok=False, error=f"smtp failed: {type(e).__name__}")
        finally:
            if server is not None:
                try:
                    server.quit()
                except Exception:
                    pass
        latency = int((time.perf_counter() - started) * 1000)
        return DeliveryResult(ok=True, latency_ms=latency)

    def is_configured(self) -> bool:
        return bool(
            (os.environ.get(ENV_HOST) or "").strip()
            and (os.environ.get(ENV_TO) or "").strip()
        )
