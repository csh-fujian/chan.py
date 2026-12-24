# -*- coding: utf-8 -*-
"""提案确认的确定性解析与执行（不经过大模型）。

只处理企微渠道的明确短语：
- ``确认修改 [编号]``
- ``取消 [编号]``
只有一条有效待确认提案时允许省略编号；其余模糊回复一律不触发。
"""

from __future__ import annotations

import logging
import os
import re
import time
from typing import Any, Optional

from ..wecom import interaction_log
from . import git_ops, job_store, policy

log = logging.getLogger("dev_agent.flow")

_CONFIRM_RE = re.compile(r"^\s*(确认修改|取消)\s*#?(\d+)?\s*[。.!！]?\s*$")


def proposal_ttl_minutes() -> int:
    try:
        value = int(os.environ.get("DEV_PROPOSAL_TTL_MINUTES", "30"))
    except (TypeError, ValueError):
        value = 30
    return max(1, value)


def _now_ms() -> int:
    return int(time.time() * 1000)


def _result(content: str, intent: str = "dev_confirm") -> dict:
    return {"content": content, "agent": "dev", "intent": intent, "status": "ok"}


def _status_text(job: dict) -> str:
    status = str(job.get("status") or "")
    mapping = {
        "proposed": "待确认",
        "confirmed": "已确认（等待执行）",
        "queued": "排队中",
        "running": "执行中",
        "done": "已完成",
        "failed": "已失败",
        "cancelled": "已取消",
        "expired": "已过期",
    }
    return mapping.get(status, status or "未知")


def _audit(event: str, **fields: Any) -> None:
    try:
        interaction_log.log_event(event, **fields)
    except Exception:  # noqa: BLE001 - 审计失败不应阻断确认
        log.warning("写入交互日志失败 event=%s", event, exc_info=True)


def _spawn_worker(job_id: int) -> None:
    """延迟导入 worker，避免 worker ↔ flow 循环。"""
    from . import worker as worker_module

    worker_module.ensure_worker(job_id, backend_pid=os.getpid())


def maybe_handle_confirmation(user: dict, session: dict, text: str) -> Optional[dict]:
    """命中确认/取消短语则处理并返回 assistant 结果，否则返回 None。"""
    channel = str((session or {}).get("channel") or "")
    if channel != "wecom":
        return None
    match = _CONFIRM_RE.match(str(text or "").strip())
    if match is None:
        return None

    action = match.group(1)
    raw_id = match.group(2)
    target_id: Optional[int] = int(raw_id) if raw_id else None
    user = user or {}
    user_id = user.get("id")
    wecom_userid = str(user.get("wecom_userid") or "")
    is_super = policy.is_super_admin(user, channel)

    if not is_super:
        if target_id is not None:
            return _result("只有指定超级管理员（企业微信 csh）可以确认或取消代码任务。")
        return None
    if user_id is None:
        return _result("无法识别当前用户，未执行操作。")

    ttl = proposal_ttl_minutes()
    session_id = (session or {}).get("id")
    if target_id is None:
        active = job_store.list_active_proposals(
            user_id=int(user_id),
            channel=channel,
            session_id=session_id,
            ttl_minutes=ttl,
        )
        if not active:
            return None
        if len(active) > 1:
            return _result(
                "当前有多个待确认提案，请带编号回复：确认修改 <编号> 或 取消 <编号>。"
            )
        job = active[0]
    else:
        job = job_store.get_job(target_id)
        if not job:
            return _result(f"未找到提案 #{target_id}。")
        if (
            int(job.get("user_id") or 0) != int(user_id)
            or str(job.get("wecom_userid") or "") != wecom_userid
            or str(job.get("channel") or "") != channel
            or (
                job.get("session_id") is not None
                and session_id is not None
                and int(job["session_id"]) != int(session_id)
            )
        ):
            return _result(f"未找到有效的待确认提案 #{target_id}。")

    job_id = int(job["id"])
    created = job.get("created_at")
    if created is not None and _now_ms() - int(created) > ttl * 60_000:
        job_store.expire_proposal(job_id)
        _audit("dev_proposal_expired", job_id=job_id, user_id=user_id)
        return _result(f"提案 #{job_id} 已过期，请重新提出。")

    if action == "取消":
        if job.get("status") != "proposed":
            return _result(f"提案 #{job_id} 当前为「{_status_text(job)}」，无法取消。")
        cancelled = job_store.cancel_job(
            job_id,
            user_id=int(user_id),
            wecom_userid=wecom_userid,
            channel=channel,
        )
        if cancelled is None:
            latest = job_store.get_job(job_id) or {}
            return _result(
                f"取消提案 #{job_id} 失败，当前状态：{_status_text(latest)}。"
            )
        _audit("dev_proposal_cancelled", job_id=job_id, user_id=user_id)
        return _result(f"已取消提案 #{job_id}，未修改代码、未执行任何 git 操作。")

    # ---- 确认 ----
    if job.get("status") != "proposed":
        return _result(
            f"提案 #{job_id} 当前为「{_status_text(job)}」，不会重复执行。"
        )

    try:
        current_branch, current_sha = git_ops.base_state(git_ops.module_root())
    except Exception as e:  # noqa: BLE001
        log.warning("确认时读取仓库状态失败 job=%s: %s", job_id, e)
        return _result(f"无法读取仓库当前状态，提案 #{job_id} 未执行：{e}")

    kind = str(job.get("kind") or "code_change")
    if kind == "git_push":
        target_branch = str(job.get("base_branch") or "").strip() or current_branch
        confirm_branch = target_branch
        branch = target_branch
        remote = str(job.get("remote") or "").strip() or "origin"
    else:
        base_branch = current_branch
        confirm_branch = base_branch
        branch = git_ops.job_branch(job_id)
        remote = str(job.get("remote") or "").strip()

    confirmed = job_store.confirm_job(
        job_id,
        user_id=int(user_id),
        wecom_userid=wecom_userid,
        channel=channel,
        ttl_minutes=ttl,
        base_branch=confirm_branch,
        base_sha=current_sha,
        branch=branch,
        remote=remote,
    )
    if confirmed is None:
        latest = job_store.get_job(job_id) or {}
        return _result(
            f"确认提案 #{job_id} 失败，当前状态：{_status_text(latest)}。"
        )

    try:
        _spawn_worker(job_id)
    except Exception as e:  # noqa: BLE001
        log.exception("拉起代码任务 worker 失败 job=%s", job_id)
        job_store.finish_job(
            job_id,
            status="failed",
            result_summary="后台任务启动失败，未执行",
            error=f"worker 启动失败：{e}",
        )
        return _result(f"提案 #{job_id} 已确认，但后台任务启动失败：{e}")

    _audit("dev_proposal_confirmed", job_id=job_id, user_id=user_id, kind=kind)
    if kind == "git_push":
        return _result(
            f"已受理推送任务 #{job_id}。将在后台检查工作区并执行非强制推送，"
            "结果会通过企微通知你。"
        )
    return _result(
        f"已受理代码改动任务 #{job_id}。将先在隔离工作树中实现并运行测试，"
        "通过后才合并与重启；完成后会通过企微通知你结果。"
    )


__all__ = ["maybe_handle_confirmation"]
