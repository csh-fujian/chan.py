# -*- coding: utf-8 -*-
"""超级管理员的代码改动 / git 推送提案工具（只登记，不改代码）。

授权与身份全部由 runner 服务端注入；LLM 传入的同名字段会被丢弃。
普通用户看不到这些工具 schema，调用也会被拒绝。
"""

from __future__ import annotations

import logging

from ...dev_agent import job_store
from ...wecom import interaction_log

log = logging.getLogger("agents.tools.dev")

_DENIED_TEXT = (
    "只有写死授权的超级管理员（企业微信 csh）可以发起代码改动或推送请求。"
)
_ERROR_TEXT = "提案登记失败：存储暂不可用，未创建任何任务。"


def _audit(event: str, **fields) -> None:
    try:
        interaction_log.log_event(event, **fields)
    except Exception:  # noqa: BLE001 - 审计失败不能阻断提案
        log.warning("写入交互日志失败 event=%s", event, exc_info=True)


def _guard(
    *,
    is_super_admin: bool,
    user_id: int | None,
    wecom_userid: str | None,
    channel: str | None,
) -> str | None:
    if not is_super_admin:
        return _DENIED_TEXT
    if str(channel or "").lower() != "wecom":
        return _DENIED_TEXT
    if user_id is None or not str(wecom_userid or "").strip():
        return "无法识别当前企业微信身份，未创建任务。"
    return None


def propose_code_change(
    summary: str,
    plan: str,
    validation: str,
    *,
    is_super_admin: bool = False,
    user_id: int | None = None,
    wecom_userid: str | None = None,
    session_id: int | None = None,
    channel: str | None = None,
    current_text: str = "",
) -> str:
    """登记一条待确认的代码改动提案；确认前不修改任何仓库文件。"""
    denied = _guard(
        is_super_admin=is_super_admin,
        user_id=user_id,
        wecom_userid=wecom_userid,
        channel=channel,
    )
    if denied:
        return denied
    summary = str(summary or "").strip()
    if not summary:
        return "请先说明要实现的能力或问题。"
    plan = str(plan or "").strip()
    validation = str(validation or "").strip()
    try:
        job = job_store.create_proposal(
            kind="code_change",
            user_id=int(user_id),
            wecom_userid=str(wecom_userid or ""),
            session_id=int(session_id) if session_id is not None else None,
            channel=str(channel or "wecom"),
            title=summary[:500],
            request_text=str(current_text or summary),
            plan=plan[:8000],
            validation=validation[:2000],
        )
    except Exception:  # noqa: BLE001
        log.exception("propose_code_change 登记失败")
        return _ERROR_TEXT
    if not job or not job.get("id"):
        return _ERROR_TEXT
    _audit(
        "dev_proposal_created",
        job_id=job["id"],
        user_id=user_id,
        kind="code_change",
    )
    return (
        f"已登记代码改动提案 #{job['id']}（尚未修改任何代码）。\n"
        f"请回复「确认修改 {job['id']}」开始实施，或回复「取消 {job['id']}」放弃。"
    )


def request_git_push(
    remote: str = "origin",
    branch: str = "",
    *,
    is_super_admin: bool = False,
    user_id: int | None = None,
    wecom_userid: str | None = None,
    session_id: int | None = None,
    channel: str | None = None,
    current_text: str = "",
) -> str:
    """登记一条待确认的 git 推送提案；确认后仅执行非强制推送。"""
    denied = _guard(
        is_super_admin=is_super_admin,
        user_id=user_id,
        wecom_userid=wecom_userid,
        channel=channel,
    )
    if denied:
        return denied
    remote_name = str(remote or "").strip() or "origin"
    target_branch = str(branch or "").strip()
    title = f"推送代码到 {remote_name}" + (f"/{target_branch}" if target_branch else "")
    try:
        job = job_store.create_proposal(
            kind="git_push",
            user_id=int(user_id),
            wecom_userid=str(wecom_userid or ""),
            session_id=int(session_id) if session_id is not None else None,
            channel=str(channel or "wecom"),
            title=title,
            request_text=str(current_text or title),
            plan="非强制推送当前分支；工作区不干净或落后远端时拒绝。",
            remote=remote_name[:64],
            base_branch=target_branch,
        )
    except Exception:  # noqa: BLE001
        log.exception("request_git_push 登记失败")
        return _ERROR_TEXT
    if not job or not job.get("id"):
        return _ERROR_TEXT
    _audit(
        "dev_push_proposal_created",
        job_id=job["id"],
        user_id=user_id,
        kind="git_push",
    )
    return (
        f"已登记推送提案 #{job['id']}（尚未执行推送）。\n"
        f"请回复「确认修改 {job['id']}」开始推送，或回复「取消 {job['id']}」放弃。"
    )
