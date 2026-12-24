"""确认/取消短语的确定性解析；不经过大模型。"""

from __future__ import annotations

import time
from pathlib import Path

from WebAPI.dev_agent import flow


def _user(**over):
    user = {
        "id": 7,
        "wecom_userid": "csh",
        "role": "admin",
        "is_admin": True,
        "enabled": True,
        "blocked": False,
    }
    user.update(over)
    return user


def _session(**over):
    data = {"id": 11, "channel": "wecom"}
    data.update(over)
    return data


def _job(**over):
    job = {
        "id": 5,
        "kind": "code_change",
        "status": "proposed",
        "user_id": 7,
        "wecom_userid": "csh",
        "session_id": 11,
        "channel": "wecom",
        "title": "加个功能",
        "base_branch": "",
        "base_sha": "",
        "branch": "",
        "remote": "",
        "created_at": int(time.time() * 1000),
    }
    job.update(over)
    return job


def _patch_confirm(monkeypatch, job=None, captured=None):
    job = job or _job()
    monkeypatch.setattr(flow.job_store, "get_job", lambda job_id: job)
    monkeypatch.setattr(
        flow.job_store,
        "list_active_proposals",
        lambda **kwargs: [job],
    )
    monkeypatch.setattr(flow.git_ops, "module_root", lambda: Path("."))
    monkeypatch.setattr(flow.git_ops, "base_state", lambda root: ("main", "base123"))
    monkeypatch.setattr(flow.git_ops, "job_branch", lambda job_id: f"dev/wecom-{job_id}")

    def _confirm(job_id, **kwargs):
        if captured is not None:
            captured.update({"job_id": job_id, **kwargs})
        return {**job, "status": "confirmed"}

    monkeypatch.setattr(flow.job_store, "confirm_job", _confirm)
    monkeypatch.setattr(flow, "_spawn_worker", lambda job_id: None)
    monkeypatch.setattr(flow, "_audit", lambda *a, **k: None)
    return job


def test_confirm_with_id_queues_job_and_spawns_worker(monkeypatch):
    captured: dict = {}
    job = _patch_confirm(monkeypatch, captured=captured)
    spawned: list[int] = []
    monkeypatch.setattr(flow, "_spawn_worker", lambda job_id: spawned.append(job_id))

    result = flow.maybe_handle_confirmation(
        _user(), _session(), "确认修改 5"
    )

    assert result and "已受理" in result["content"]
    assert captured["job_id"] == 5
    assert captured["base_branch"] == "main"
    assert captured["base_sha"] == "base123"
    assert captured["branch"] == "dev/wecom-5"
    assert spawned == [5]
    assert job["status"] == "proposed"  # 字典只是模拟，不应被本地改写


def test_confirm_without_id_when_only_one_pending(monkeypatch):
    captured: dict = {}
    _patch_confirm(monkeypatch, captured=captured)

    result = flow.maybe_handle_confirmation(_user(), _session(), "确认修改")

    assert result and "已受理" in result["content"]
    assert captured["job_id"] == 5


def test_multiple_pending_without_id_requires_id(monkeypatch):
    job = _patch_confirm(monkeypatch)
    monkeypatch.setattr(
        flow.job_store, "list_active_proposals", lambda **kwargs: [job, _job(id=6)]
    )

    result = flow.maybe_handle_confirmation(_user(), _session(), "确认修改")

    assert result and "带编号" in result["content"]


def test_cancel_marks_cancelled_without_spawning(monkeypatch):
    job = _patch_confirm(monkeypatch)
    calls: list = []
    monkeypatch.setattr(
        flow.job_store,
        "cancel_job",
        lambda job_id, **kwargs: calls.append((job_id, kwargs)) or {**job, "status": "cancelled"},
    )
    monkeypatch.setattr(
        flow,
        "_spawn_worker",
        lambda job_id: (_ for _ in ()).throw(AssertionError("不应拉起 worker")),
    )

    result = flow.maybe_handle_confirmation(_user(), _session(), "取消 5")

    assert result and "已取消" in result["content"]
    assert calls and calls[0][0] == 5


def test_fuzzy_reply_is_not_handled(monkeypatch):
    _patch_confirm(monkeypatch)
    assert flow.maybe_handle_confirmation(_user(), _session(), "好的") is None
    assert flow.maybe_handle_confirmation(_user(), _session(), "看看") is None


def test_expired_proposal_is_marked_and_not_executed(monkeypatch):
    _patch_confirm(monkeypatch, job=_job(created_at=int(time.time() * 1000) - 31 * 60 * 1000))
    expired: list = []
    monkeypatch.setattr(
        flow.job_store, "expire_proposal", lambda job_id: expired.append(job_id) or True
    )
    monkeypatch.setattr(
        flow,
        "_spawn_worker",
        lambda job_id: (_ for _ in ()).throw(AssertionError("不应拉起 worker")),
    )

    result = flow.maybe_handle_confirmation(_user(), _session(), "确认修改 5")

    assert result and "过期" in result["content"]
    assert expired == [5]


def test_other_user_with_same_id_is_rejected_without_state_change(monkeypatch):
    _patch_confirm(monkeypatch, job=_job(user_id=8, wecom_userid="other"))
    monkeypatch.setattr(
        flow,
        "_spawn_worker",
        lambda job_id: (_ for _ in ()).throw(AssertionError("不应拉起 worker")),
    )

    result = flow.maybe_handle_confirmation(_user(), _session(), "确认修改 5")

    assert result and "未找到" in result["content"]


def test_repeat_confirm_does_not_spawn_again(monkeypatch):
    _patch_confirm(monkeypatch, job=_job(status="confirmed"))
    monkeypatch.setattr(
        flow,
        "_spawn_worker",
        lambda job_id: (_ for _ in ()).throw(AssertionError("不应重复拉起 worker")),
    )

    result = flow.maybe_handle_confirmation(_user(), _session(), "确认修改 5")

    assert result and "不会重复执行" in result["content"]


def test_non_superadmin_with_id_is_rejected(monkeypatch):
    _patch_confirm(monkeypatch)
    monkeypatch.setattr(
        flow,
        "_spawn_worker",
        lambda job_id: (_ for _ in ()).throw(AssertionError("不应拉起 worker")),
    )

    result = flow.maybe_handle_confirmation(
        _user(wecom_userid="other"), _session(), "确认修改 5"
    )

    assert result and "超级管理员" in result["content"]


def test_web_channel_is_not_handled(monkeypatch):
    _patch_confirm(monkeypatch)
    assert flow.maybe_handle_confirmation(_user(), _session(channel="web"), "确认修改 5") is None
