# ruff: noqa: BLE001
"""站内通知渠道（design D4）：``target`` 为用户 id 字符串。

TODO(Task 8): 本文件顶部的 ``_insert_notification`` 是临时实现。Task 8 的
``WebAPI/alerts/alert_store.py`` 建好 ``notification`` 表后，把它替换为
``alert_store.create_notification`` 调用（含表 DDL 与去重语义）。Task 5
**不建**任何 alerts 表，因此这里直接插入；表不存在时抛错 → 渠道记 failed。
"""

from __future__ import annotations

import logging

from ...config import PG_DSN
from .base import Channel, DeliveryResult

log = logging.getLogger("notify.in_app")


def _insert_notification(user_id, title, body, ref_type, ref_id):
    """TODO(Task 8): 替换为 ``alert_store.create_notification``。"""
    if not PG_DSN:
        raise RuntimeError("pg not configured")
    import psycopg2

    conn = psycopg2.connect(PG_DSN)
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO notification
                    (user_id, event_type, title, body, ref_type, ref_id)
                VALUES (%s, '', %s, %s, %s, %s)
                """,
                (int(user_id), title, body, ref_type, ref_id),
            )
        conn.commit()
    finally:
        conn.close()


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
            _insert_notification(user_id, title, body, ref_type, ref_id)
        except Exception as e:
            log.warning("站内通知写入失败 user=%s: %s", user_id, type(e).__name__)
            return DeliveryResult(
                ok=False, error=f"insert failed: {type(e).__name__}"
            )
        return DeliveryResult(ok=True)

    def is_configured(self) -> bool:
        return bool(PG_DSN)
