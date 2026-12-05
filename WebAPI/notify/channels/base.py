"""通知渠道基类（design D4）。

契约：``send(target, title, body, fmt) -> DeliveryResult``。渠道**不抛异常**，
失败一律以 ``ok=False`` + 简短 ``error`` 返回；``error`` 不得包含 URL、密钥等
敏感信息（会被写入 ``notify_delivery`` 并经管理接口回显）。

``target`` 语义由渠道决定：站内/企微私聊为用户 id 字符串；群 Webhook、飞书、
钉钉、邮件为空字符串（读环境变量），非空时视为显式覆盖地址。
"""

from __future__ import annotations

from dataclasses import dataclass

TRUNCATE_MARKER = "\n…（已截断）"


@dataclass
class DeliveryResult:
    """一次渠道投递的结果。"""

    ok: bool
    error: str | None = None
    latency_ms: int = 0


class Channel:
    """渠道基类；子类实现 ``send`` 与 ``name``。"""

    name: str = ""
    # in_app 需要 ref_type/ref_id 落库；notifier 对声明者为 True 的渠道
    # 额外传两个关键字参数（不改变其余渠道的四参契约）。
    accepts_meta: bool = False

    def send(
        self, target: str, title: str, body: str, fmt: str
    ) -> DeliveryResult:
        raise NotImplementedError

    def is_configured(self) -> bool:
        """渠道密钥是否齐备（只看环境变量是否存在，不做网络探测）。"""
        return True


def truncate_utf8(text: str, max_bytes: int, marker: str = TRUNCATE_MARKER) -> str:
    """按字节安全截断（不切断多字节字符），超限追加截断标记。"""
    raw = text or ""
    if len(raw.encode("utf-8")) <= max_bytes:
        return raw
    budget = max_bytes - len(marker.encode("utf-8"))
    if budget <= 0:
        return marker.encode("utf-8")[:max_bytes].decode("utf-8", "ignore")
    return raw.encode("utf-8")[:budget].decode("utf-8", "ignore") + marker
