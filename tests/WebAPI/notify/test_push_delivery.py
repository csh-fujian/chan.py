"""定时推送投递日志：push_log 之外同步写入统一投递台账（不连 PG/不发送）。"""

from __future__ import annotations

from datetime import date

from WebAPI.wecom import push_scheduler

DAY = date(2026, 12, 5)
TASK = {"id": 7, "key": "market_close", "target": "group_webhook"}


def test_write_push_log_records_delivery(monkeypatch):
    logged: list = []
    delivered: list = []

    monkeypatch.setattr(
        push_scheduler,
        "append_log",
        lambda *args, **kwargs: logged.append((args, kwargs)) or {},
    )
    monkeypatch.setattr(
        push_scheduler.route_store,
        "record_delivery",
        lambda **kwargs: delivered.append(kwargs) or {"id": 1},
    )

    push_scheduler._write_push_log(TASK, DAY, "content", "ok", None)

    assert len(logged) == 1
    assert delivered == [
        {
            "event_type": "push.market_close",
            "task_id": 7,
            "channel": "group_webhook",
            "target": "",
            "status": "ok",
            "error": None,
        }
    ]


def test_write_push_log_passes_error_detail(monkeypatch):
    delivered: list = []
    monkeypatch.setattr(push_scheduler, "append_log", lambda *a, **kw: {})
    monkeypatch.setattr(
        push_scheduler.route_store,
        "record_delivery",
        lambda **kwargs: delivered.append(kwargs) or {"id": 1},
    )

    push_scheduler._write_push_log(TASK, DAY, None, "error", "send failed")

    assert delivered[0]["status"] == "error"
    assert delivered[0]["error"] == "send failed"
    assert delivered[0]["event_type"] == "push.market_close"


def test_write_push_log_swallows_delivery_failure(monkeypatch):
    monkeypatch.setattr(push_scheduler, "append_log", lambda *a, **kw: {})
    monkeypatch.setattr(
        push_scheduler.route_store,
        "record_delivery",
        lambda **kwargs: (_ for _ in ()).throw(RuntimeError("PG down")),
    )

    # 投递日志失败不得影响推送结果
    push_scheduler._write_push_log(TASK, DAY, "content", "ok", None)


def test_write_push_log_without_task_id_does_nothing(monkeypatch):
    logged: list = []
    delivered: list = []
    monkeypatch.setattr(
        push_scheduler, "append_log", lambda *a, **kw: logged.append(a) or {}
    )
    monkeypatch.setattr(
        push_scheduler.route_store,
        "record_delivery",
        lambda **kwargs: delivered.append(kwargs) or {"id": 1},
    )

    push_scheduler._write_push_log({"key": "market_open"}, DAY, None, "skipped", "x")

    assert logged == []
    assert delivered == []
