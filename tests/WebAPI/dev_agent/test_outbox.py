"""结果 outbox 补发、失败重试与 dev.job 路由种子。"""

from __future__ import annotations

import os

import pytest

from tests.conftest import use_pg
from WebAPI.dev_agent import outbox
from WebAPI.notify import route_store


def _row(**over):
    row = {
        "id": 1,
        "job_id": 5,
        "user_id": 7,
        "title": "代码任务 #5 完成",
        "body": "**任务 #5**\n\n- 状态：已完成\n- 分支：dev/wecom-5",
        "status": "pending",
        "attempts": 0,
    }
    row.update(over)
    return row


def test_flush_success_marks_sent(monkeypatch):
    sent: list = []
    failed: list = []
    monkeypatch.setattr(
        outbox.job_store, "list_pending_outbox", lambda **k: [_row()]
    )
    monkeypatch.setattr(
        outbox.job_store, "mark_outbox_sent", lambda i: sent.append(i) or True
    )
    monkeypatch.setattr(
        outbox.job_store, "mark_outbox_failed", lambda i, e: failed.append((i, e)) or True
    )
    captured: list = []

    def fake_notify(msg):
        captured.append(msg)
        return [{"channel": "wecom_bot", "status": "ok", "error": None}]

    monkeypatch.setattr(outbox, "notify", fake_notify)

    result = outbox.flush_outbox_once()

    assert result == {"scanned": 1, "sent": 1, "failed": 0}
    assert sent == [1] and failed == []
    msg = captured[0]
    assert msg.event_type == "dev.job"
    assert msg.owner_user_id == 7
    assert msg.context["event_key"] == "dev-outbox-1"


def test_flush_failure_records_error_and_retries_next_round(monkeypatch):
    calls: list = []
    failed: list = []
    sent: list = []
    monkeypatch.setattr(
        outbox.job_store, "list_pending_outbox", lambda **k: calls.append(1) or [_row()]
    )
    monkeypatch.setattr(
        outbox.job_store, "mark_outbox_sent", lambda i: sent.append(i) or True
    )
    monkeypatch.setattr(
        outbox.job_store, "mark_outbox_failed", lambda i, e: failed.append((i, e)) or True
    )
    monkeypatch.setattr(
        outbox,
        "notify",
        lambda msg: [{"channel": "wecom_bot", "status": "skipped", "error": "unbound"}],
    )

    first = outbox.flush_outbox_once()
    second = outbox.flush_outbox_once()

    assert first == {"scanned": 1, "sent": 0, "failed": 1}
    assert second == {"scanned": 1, "sent": 0, "failed": 1}
    assert sent == []
    assert failed and "wecom_bot:skipped:unbound" in failed[0][1]
    assert len(calls) == 2  # 下一次仍会被重试


def test_flush_retries_when_wecom_failed_even_if_in_app_ok(monkeypatch):
    failed: list = []
    sent: list = []
    monkeypatch.setattr(outbox.job_store, "list_pending_outbox", lambda **k: [_row()])
    monkeypatch.setattr(
        outbox.job_store, "mark_outbox_sent", lambda i: sent.append(i) or True
    )
    monkeypatch.setattr(
        outbox.job_store, "mark_outbox_failed", lambda i, e: failed.append((i, e)) or True
    )
    monkeypatch.setattr(
        outbox,
        "notify",
        lambda msg: [
            {"channel": "wecom_bot", "status": "failed", "error": "WebSocket not connected"},
            {"channel": "in_app", "status": "ok", "error": None},
        ],
    )

    result = outbox.flush_outbox_once()

    assert result == {"scanned": 1, "sent": 0, "failed": 1}
    assert sent == []
    assert failed and "wecom_bot:failed:WebSocket not connected" in failed[0][1]


def test_flush_without_rows_is_noop(monkeypatch):
    monkeypatch.setattr(outbox.job_store, "list_pending_outbox", lambda **k: [])
    assert outbox.flush_outbox_once() == {"scanned": 0, "sent": 0, "failed": 0}


def test_dev_job_route_default_and_seed():
    assert route_store.DEFAULT_ROUTES["dev.job"] == (["wecom_bot", "in_app"], "viewer")
    assert "dev.job" in route_store._seed_sql()


@pytest.mark.skipif(not os.environ.get("TEST_PG_DSN"), reason="需要 TEST_PG_DSN")
def test_dev_job_route_seed_is_idempotent(pg_conn, monkeypatch):
    use_pg(monkeypatch, route_store, pg_conn)
    route_store.ensure_tables()
    route_store.ensure_tables()
    route = route_store.get_route("dev.job")
    assert route["event_type"] == "dev.job"
    assert route["channels"] == ["wecom_bot", "in_app"]
    assert route["enabled"] is True
