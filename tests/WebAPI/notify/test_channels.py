"""渠道协议契约：截断、签名与环境变量（全部替换网络调用，绝不外发）。"""

from __future__ import annotations

import base64
import hashlib
import hmac
import urllib.parse
from typing import ClassVar

from WebAPI.notify.channels import (
    dingtalk_webhook,
    feishu_webhook,
    wecom_webhook,
)
from WebAPI.notify.channels import (
    email as email_channel,
)


class _Resp:
    status_code = 200

    def __init__(self, body=None):
        self._body = body or {"code": 0, "errcode": 0, "StatusCode": 0}

    def json(self):
        return self._body


def _capture_post(monkeypatch, module, body=None):
    posted: list[dict] = []

    def fake_post(url, json=None, headers=None, timeout=None):
        posted.append({"url": url, "json": json, "headers": headers})
        return _Resp(body)

    monkeypatch.setattr(module.requests, "post", fake_post)
    return posted


# ---- 企微群 Webhook ----


def test_wecom_webhook_truncates_to_4096_bytes(monkeypatch):
    sent = {}
    monkeypatch.setenv("WECOM_GROUP_WEBHOOK", "https://wecom.invalid/hook")

    def fake_send(url, content):
        sent["url"] = url
        sent["content"] = content
        return {"ok": True, "detail": "ok"}

    monkeypatch.setattr(wecom_webhook, "send_markdown", fake_send)

    result = wecom_webhook.WeComWebhookChannel().send(
        "", "标题", "a" * 5000, "markdown"
    )

    assert result.ok is True
    assert sent["url"] == "https://wecom.invalid/hook"
    assert len(sent["content"].encode("utf-8")) <= 4096
    assert "标题" in sent["content"]


def test_wecom_webhook_without_env_is_not_configured(monkeypatch):
    monkeypatch.delenv("WECOM_GROUP_WEBHOOK", raising=False)

    result = wecom_webhook.WeComWebhookChannel().send("", "t", "b", "markdown")

    assert result.ok is False
    assert result.error == "not configured"


def test_wecom_webhook_send_failure_is_sanitized(monkeypatch):
    monkeypatch.setenv("WECOM_GROUP_WEBHOOK", "https://wecom.invalid/hook?key=SECRET")
    monkeypatch.setattr(
        wecom_webhook,
        "send_markdown",
        lambda url, content: {"ok": False, "detail": "request failed: SECRET url"},
    )

    result = wecom_webhook.WeComWebhookChannel().send("", "t", "b", "markdown")

    assert result.ok is False
    assert result.error == "request failed"
    assert "SECRET" not in result.error


# ---- 飞书 ----


def test_feishu_signs_payload_with_secret(monkeypatch):
    posted = _capture_post(monkeypatch, feishu_webhook)
    monkeypatch.setenv("FEISHU_WEBHOOK_URL", "https://feishu.invalid/hook")
    monkeypatch.setenv("FEISHU_SECRET", "feishu-secret")
    monkeypatch.delenv("FEISHU_KEYWORD", raising=False)

    result = feishu_webhook.FeishuWebhookChannel().send("", "标题", "正文", "markdown")

    assert result.ok is True
    payload = posted[0]["json"]
    assert payload["msg_type"] == "text"
    assert "标题" in payload["content"]["text"]
    assert payload["timestamp"]
    timestamp = payload["timestamp"]
    expected = base64.b64encode(
        hmac.new(
            f"{timestamp}\nfeishu-secret".encode(),
            digestmod=hashlib.sha256,
        ).digest()
    ).decode("utf-8")
    assert payload["sign"] == expected


def test_feishu_without_secret_has_no_signature(monkeypatch):
    posted = _capture_post(monkeypatch, feishu_webhook)
    monkeypatch.setenv("FEISHU_WEBHOOK_URL", "https://feishu.invalid/hook")
    monkeypatch.delenv("FEISHU_SECRET", raising=False)

    assert feishu_webhook.FeishuWebhookChannel().send("", "t", "b", "markdown").ok

    assert "sign" not in posted[0]["json"]
    assert "timestamp" not in posted[0]["json"]


def test_feishu_without_env_is_not_configured(monkeypatch):
    monkeypatch.delenv("FEISHU_WEBHOOK_URL", raising=False)

    result = feishu_webhook.FeishuWebhookChannel().send("", "t", "b", "markdown")

    assert result.ok is False
    assert result.error == "not configured"


# ---- 钉钉 ----


def test_dingtalk_signs_query_with_hmac_sha256(monkeypatch):
    posted = _capture_post(monkeypatch, dingtalk_webhook)
    monkeypatch.setenv("DINGTALK_WEBHOOK_URL", "https://ding.invalid/hook")
    monkeypatch.setenv("DINGTALK_SECRET", "ding-secret")

    result = dingtalk_webhook.DingTalkWebhookChannel().send(
        "", "标题", "正文", "markdown"
    )

    assert result.ok is True
    url = posted[0]["url"]
    query = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
    timestamp = query["timestamp"][0]
    expected = base64.b64encode(
        hmac.new(
            b"ding-secret",
            f"{timestamp}\nding-secret".encode(),
            hashlib.sha256,
        ).digest()
    ).decode("utf-8")
    assert query["sign"][0] == expected
    assert posted[0]["json"]["msgtype"] == "markdown"
    assert "标题" in posted[0]["json"]["markdown"]["text"]


def test_dingtalk_without_secret_posts_plain_url(monkeypatch):
    posted = _capture_post(monkeypatch, dingtalk_webhook)
    monkeypatch.setenv("DINGTALK_WEBHOOK_URL", "https://ding.invalid/hook")
    monkeypatch.delenv("DINGTALK_SECRET", raising=False)

    assert dingtalk_webhook.DingTalkWebhookChannel().send("", "t", "b", "markdown").ok

    assert posted[0]["url"] == "https://ding.invalid/hook"


def test_dingtalk_without_env_is_not_configured(monkeypatch):
    monkeypatch.delenv("DINGTALK_WEBHOOK_URL", raising=False)

    result = dingtalk_webhook.DingTalkWebhookChannel().send("", "t", "b", "markdown")

    assert result.ok is False
    assert result.error == "not configured"


def test_feishu_and_dingtalk_report_api_error_codes(monkeypatch):
    _capture_post(monkeypatch, feishu_webhook, {"code": 19021, "msg": "sign error"})
    monkeypatch.setenv("FEISHU_WEBHOOK_URL", "https://feishu.invalid/hook")
    result = feishu_webhook.FeishuWebhookChannel().send("", "t", "b", "markdown")
    assert result.ok is False
    assert result.error == "feishu code=19021"

    _capture_post(monkeypatch, dingtalk_webhook, {"errcode": 310000})
    monkeypatch.setenv("DINGTALK_WEBHOOK_URL", "https://ding.invalid/hook")
    result = dingtalk_webhook.DingTalkWebhookChannel().send("", "t", "b", "markdown")
    assert result.ok is False
    assert result.error == "dingtalk errcode=310000"


# ---- 邮件 ----


class _FakeSMTP:
    events: ClassVar[dict] = {}

    def __init__(self, host, port, timeout=None):
        self.events["host"] = host
        self.events["port"] = port

    def starttls(self):
        self.events["tls"] = True

    def login(self, user, password):
        self.events["login"] = (user, password)

    def send_message(self, message):
        self.events["to"] = message["To"]
        self.events["subject"] = message["Subject"]

    def quit(self):
        self.events["quit"] = True


def test_email_uses_smtp_env(monkeypatch):
    _FakeSMTP.events = {}
    monkeypatch.setattr(email_channel.smtplib, "SMTP", _FakeSMTP)
    monkeypatch.delenv("SMTP_SSL", raising=False)
    monkeypatch.delenv("SMTP_FROM", raising=False)
    monkeypatch.setenv("SMTP_HOST", "smtp.invalid")
    monkeypatch.setenv("SMTP_PORT", "2525")
    monkeypatch.setenv("SMTP_USER", "bot@example.com")
    monkeypatch.setenv("SMTP_PASSWORD", "pw")
    monkeypatch.setenv("SMTP_TO", "a@example.com,b@example.com")

    result = email_channel.EmailChannel().send("", "标题", "正文", "text")

    assert result.ok is True
    assert (_FakeSMTP.events["host"], _FakeSMTP.events["port"]) == (
        "smtp.invalid",
        2525,
    )
    assert _FakeSMTP.events["to"] == "a@example.com, b@example.com"
    assert _FakeSMTP.events["login"] == ("bot@example.com", "pw")
    assert _FakeSMTP.events["quit"] is True
    assert "标题" in str(_FakeSMTP.events["subject"])


def test_email_without_env_is_not_configured(monkeypatch):
    for name in ("SMTP_HOST", "SMTP_TO", "SMTP_USER"):
        monkeypatch.delenv(name, raising=False)

    result = email_channel.EmailChannel().send("", "t", "b", "text")

    assert result.ok is False
    assert result.error == "not configured"


def test_email_send_failure_is_recorded(monkeypatch):
    class _BrokenSMTP(_FakeSMTP):
        def send_message(self, message):
            raise OSError("connection reset by peer")

    monkeypatch.setattr(email_channel.smtplib, "SMTP", _BrokenSMTP)
    monkeypatch.delenv("SMTP_SSL", raising=False)
    monkeypatch.setenv("SMTP_HOST", "smtp.invalid")
    monkeypatch.setenv("SMTP_PORT", "2525")
    monkeypatch.delenv("SMTP_USER", raising=False)
    monkeypatch.setenv("SMTP_TO", "a@example.com")

    result = email_channel.EmailChannel().send("", "t", "b", "text")

    assert result.ok is False
    assert result.error == "smtp failed: OSError"


def test_in_app_inserts_notification(pg_conn, monkeypatch):
    """in_app 渠道写入 ``notification`` 表（依赖 Task 8 的 alert_store）。"""
    from tests.conftest import use_pg
    from WebAPI.alerts import alert_store
    from WebAPI.notify.channels import in_app

    use_pg(monkeypatch, alert_store, pg_conn)

    result = in_app.InAppChannel().send(
        "5", "标题", "正文", "text", ref_type="alert", ref_id=7
    )

    assert result.ok is True
    items = alert_store.list_notifications(5, unread_only=True)
    assert len(items) == 1
    assert items[0]["title"] == "标题"
    assert items[0]["ref_id"] == "7"
