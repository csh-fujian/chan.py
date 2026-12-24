"""dev_job / dev_outbox 的 PG 持久化与原子状态迁移。"""

from __future__ import annotations

import os

import pytest

from tests.conftest import use_pg
from WebAPI.dev_agent import job_store

pytestmark = pytest.mark.skipif(
    not os.environ.get("TEST_PG_DSN"), reason="需要 TEST_PG_DSN"
)


def _proposal(**over):
    data = {
        "kind": "code_change",
        "user_id": 7,
        "wecom_userid": "csh",
        "session_id": 11,
        "channel": "wecom",
        "title": "加个功能",
        "request_text": "给系统加个功能",
        "plan": "改 WebAPI",
        "validation": "跑测试",
    }
    data.update(over)
    return job_store.create_proposal(**data)


def test_proposal_confirm_is_atomic_and_idempotent(pg_conn, monkeypatch):
    use_pg(monkeypatch, job_store, pg_conn)

    job = _proposal()
    assert job and job["status"] == "proposed"
    assert job["title"] == "加个功能"
    assert job_store.get_job(job["id"])["status"] == "proposed"

    # 新提案取代同一用户/渠道的旧待确认提案
    newer = _proposal(title="第二个")
    assert job_store.get_job(job["id"])["status"] == "expired"
    assert [j["id"] for j in job_store.list_active_proposals(
        user_id=7, channel="wecom", session_id=11
    )] == [newer["id"]]

    # 错误身份/渠道不能确认，状态不变
    assert job_store.confirm_job(
        newer["id"], user_id=8, wecom_userid="csh", channel="wecom"
    ) is None
    assert job_store.confirm_job(
        newer["id"], user_id=7, wecom_userid="csh", channel="web"
    ) is None
    assert job_store.get_job(newer["id"])["status"] == "proposed"

    first = job_store.confirm_job(
        newer["id"],
        user_id=7,
        wecom_userid="csh",
        channel="wecom",
        base_branch="main",
        base_sha="abc123",
        branch="dev/wecom-1",
    )
    assert first is not None
    assert first["status"] == "confirmed"
    assert first["base_branch"] == "main"
    assert first["base_sha"] == "abc123"
    assert first["branch"] == "dev/wecom-1"

    # 第二次确认不改变状态（幂等）
    second = job_store.confirm_job(
        newer["id"], user_id=7, wecom_userid="csh", channel="wecom"
    )
    assert second is None
    assert job_store.get_job(newer["id"])["status"] == "confirmed"

    # 取消只对 proposed 生效
    assert job_store.cancel_job(
        newer["id"], user_id=7, wecom_userid="csh", channel="wecom"
    ) is None
    cancelled = _proposal(title="要取消")
    got = job_store.cancel_job(
        cancelled["id"], user_id=7, wecom_userid="csh", channel="wecom"
    )
    assert got and got["status"] == "cancelled"


def test_claim_queue_heartbeat_and_finish(pg_conn, monkeypatch):
    use_pg(monkeypatch, job_store, pg_conn)

    jobs = []
    for i in range(3):
        job = _proposal(title=f"任务{i}")
        job_store.confirm_job(
            job["id"],
            user_id=7,
            wecom_userid="csh",
            channel="wecom",
            base_branch="main",
            base_sha="abc",
            branch=f"dev/wecom-{job['id']}",
        )
        jobs.append(job)

    claimed = job_store.claim_next_job()
    assert claimed["id"] == jobs[0]["id"]
    assert claimed["status"] == "running"
    claimed2 = job_store.claim_next_job()
    assert claimed2["id"] == jobs[1]["id"]

    updated = job_store.update_job(
        claimed["id"], stage="testing", commit_sha="deadbeef", heartbeat_at=None
    )
    assert updated["stage"] == "testing"
    assert updated["commit_sha"] == "deadbeef"
    assert updated["heartbeat_at"] is not None

    finished = job_store.finish_job(
        claimed["id"],
        status="done",
        result_summary="ok",
        commit_sha="deadbeef",
        restart_status="ok",
    )
    assert finished["status"] == "done"
    assert finished["restart_status"] == "ok"
    assert finished["finished_at"] is not None
    # 已结束的任务再次 finish 不生效
    assert job_store.finish_job(claimed["id"], status="failed") is None

    # 心跳超时的 running 任务被清理
    with pg_conn.cursor() as cur:
        cur.execute(
            "UPDATE dev_job SET heartbeat_at = NOW() - INTERVAL '1 hour' WHERE id = %s",
            (claimed2["id"],),
        )
    pg_conn.commit()
    assert job_store.mark_stale_running_failed(10) == 1
    assert job_store.get_job(claimed2["id"])["status"] == "failed"

    assert job_store.has_pending_jobs() is True  # 第三个还 confirmed
    other = job_store.claim_next_job()
    assert other["id"] == jobs[2]["id"]
    assert job_store.has_pending_jobs() is False


def test_outbox_roundtrip(pg_conn, monkeypatch):
    use_pg(monkeypatch, job_store, pg_conn)
    job = _proposal()
    row = job_store.enqueue_outbox(job["id"], 7, "dev.job", "标题", "正文")
    assert row["status"] == "pending"
    pending = job_store.list_pending_outbox()
    assert [r["id"] for r in pending] == [row["id"]]

    assert job_store.mark_outbox_failed(row["id"], "send failed") is True
    rows = job_store.list_pending_outbox()
    assert rows[0]["status"] == "failed"
    assert rows[0]["attempts"] == 1
    assert "send failed" in rows[0]["error"]

    assert job_store.mark_outbox_sent(row["id"]) is True
    assert job_store.list_pending_outbox() == []

    # 达到重试上限后不再进入待发列表
    row2 = job_store.enqueue_outbox(job["id"], 7, "dev.job", "t", "b")
    for _ in range(5):
        assert job_store.mark_outbox_failed(row2["id"], "x") is True
    assert job_store.list_pending_outbox() == []


def test_store_degrades_without_pg(monkeypatch):
    monkeypatch.setattr(job_store, "_get_pg_conn", lambda: None)
    assert job_store.create_proposal(
        kind="code_change",
        user_id=1,
        wecom_userid="csh",
        session_id=1,
        channel="wecom",
        title="x",
        request_text="y",
    ) is None
    assert job_store.get_job(1) is None
    assert job_store.list_active_proposals(user_id=1, channel="wecom") == []
    assert job_store.confirm_job(
        1, user_id=1, wecom_userid="csh", channel="wecom"
    ) is None
    assert job_store.claim_next_job() is None
    assert job_store.finish_job(1, status="failed") is None
    assert job_store.list_pending_outbox() == []
    assert job_store.enqueue_outbox(1, 1, "dev.job", "t", "b") is None
    assert job_store.mark_stale_running_failed() == 0
    assert job_store.has_pending_jobs() is False
