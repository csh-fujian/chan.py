# -*- coding: utf-8 -*-
"""代码任务结果 outbox 的补发/重试。

服务启动后由后台循环调用；每条 outbox 行按 owner_user_id 通过 ``dev.job``
路由投递（默认 wecom_bot + in_app）。失败保留记录并增加 attempts，达到上限
后不再自动重试但仍保留错误供审计。
"""

from __future__ import annotations

import logging

from ..notify import Message, notify
from . import job_store

log = logging.getLogger("dev_agent.outbox")

MAX_OUTBOX_ATTEMPTS = 5


def _error_text(records: list[dict]) -> str:
    parts = []
    for rec in records or []:
        channel = rec.get("channel") or "?"
        status = rec.get("status") or "?"
        error = rec.get("error") or ""
        parts.append(f"{channel}:{status}" + (f":{error}" if error else ""))
    return "; ".join(parts)[:1000] or "无可用投递结果"


def flush_outbox_once(
    *, limit: int = 20, max_attempts: int = MAX_OUTBOX_ATTEMPTS
) -> dict:
    """扫描并投递一批 outbox；返回 ``{scanned, sent, failed}``。"""
    rows = job_store.list_pending_outbox(limit=limit, max_attempts=max_attempts)
    result = {"scanned": len(rows), "sent": 0, "failed": 0}
    for row in rows:
        outbox_id = row.get("id")
        try:
            records = notify(
                Message(
                    event_type="dev.job",
                    title=str(row.get("title") or "代码任务通知"),
                    body=str(row.get("body") or ""),
                    ref_type="dev_job",
                    ref_id=row.get("job_id"),
                    owner_user_id=int(row.get("user_id") or 0),
                    context={
                        "event_key": f"dev-outbox-{outbox_id}",
                        "format": "markdown",
                    },
                )
            )
        except Exception as e:  # noqa: BLE001 - notifier 永不抛，这里兜底
            log.warning("outbox 投递异常 id=%s: %s", outbox_id, type(e).__name__)
            records = []
        wecom_failed = any(
            (rec or {}).get("channel") == "wecom_bot"
            and (rec or {}).get("status") == "failed"
            for rec in (records or [])
        )
        ok = (
            any((rec or {}).get("status") == "ok" for rec in (records or []))
            and not wecom_failed
        )
        if ok:
            job_store.mark_outbox_sent(int(outbox_id))
            result["sent"] += 1
        else:
            job_store.mark_outbox_failed(int(outbox_id), _error_text(records or []))
            result["failed"] += 1
    return result


__all__ = ["MAX_OUTBOX_ATTEMPTS", "flush_outbox_once"]
