"""日终复盘步骤契约：位置在 alert_eod 之后、每交易日调用一次、失败不中断链路。"""

from __future__ import annotations

from WebAPI.tasks import eod


def test_market_review_step_after_alert_eod():
    assert [kind for kind, _fn in eod.POST_STEPS] == [
        "signal_sync",
        "outcome_eval",
        "alert_eod",
        "market_review",
    ]


def test_post_chain_invokes_market_review_once_with_today(monkeypatch):
    kinds: list = []
    reviews: list = []

    def fake_record(kind, fn, params=None):
        kinds.append(kind)
        return fn(0)

    monkeypatch.setattr(eod, "has_today_daily_bar", lambda today: True)
    monkeypatch.setattr(eod.task_manager, "record", fake_record)
    monkeypatch.setattr(eod.sync, "sync_once", lambda: {"new": []})
    monkeypatch.setattr(eod.sync, "dispatch_new_events", lambda events: events)
    monkeypatch.setattr(eod.outcome, "evaluate_due", lambda today: {})
    monkeypatch.setattr(eod.alert_engine, "run_eod", lambda: {})
    monkeypatch.setattr(
        eod.review_service,
        "generate",
        lambda trade_date=None, **kwargs: reviews.append((trade_date, kwargs)) or {},
    )

    eod.run_post_chain("2026-12-05")

    assert kinds == ["signal_sync", "outcome_eval", "alert_eod", "market_review"]
    assert reviews == [("2026-12-05", {})]


def test_market_review_failure_is_logged_and_isolated(monkeypatch):
    kinds: list = []
    notes: list = []

    def fake_record(kind, fn, params=None):
        kinds.append(kind)
        if kind == "market_review":
            raise RuntimeError("review down")
        return fn(0) if kind == "signal_sync" else {}

    monkeypatch.setattr(eod, "has_today_daily_bar", lambda today: True)
    monkeypatch.setattr(eod.task_manager, "record", fake_record)
    monkeypatch.setattr(eod.sync, "sync_once", lambda: {"new": []})
    monkeypatch.setattr(eod.sync, "dispatch_new_events", lambda events: events)
    monkeypatch.setattr(eod.outcome, "evaluate_due", lambda today: {})
    monkeypatch.setattr(eod.alert_engine, "run_eod", lambda: {})
    monkeypatch.setattr(
        eod.notifier, "notify", lambda message: notes.append(message)
    )

    # 最后一步失败不向外抛（与前序步骤同一隔离策略）。
    eod.run_post_chain("2026-12-05")

    assert kinds == ["signal_sync", "outcome_eval", "alert_eod", "market_review"]
    assert [note.context["kind"] for note in notes] == ["market_review"]
    assert notes[0].event_type == "task.failed"
