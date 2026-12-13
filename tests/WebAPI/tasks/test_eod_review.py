"""日终复盘步骤契约：位置在 alert_eod 之后、每交易日调用一次、失败不中断链路。"""

from __future__ import annotations

from WebAPI.tasks import eod

# Phase 2 起，复盘之前还有 4 个日频底座快照步骤；Phase 3 起快照之后各挂一个
# 状态判定步骤（sentiment_judge / sector_flow_judge），复盘读这些表。
_EXPECTED_KINDS = [
    "signal_sync",
    "outcome_eval",
    "prediction_eval",
    "alert_eod",
    "market_snapshot",
    "sentiment_judge",
    "sector_snapshot",
    "money_flow_snapshot",
    "sector_flow_judge",
    "mainline_judge",
    "style_judge",
    "ebb_judge",
    "divergence_judge",
    "prediction_notify",
    "factor_snapshot",
    "institution_snapshot",
    "institution_judge",
    "market_review",
]


def test_market_review_step_after_alert_eod():
    assert [kind for kind, _fn in eod.POST_STEPS] == _EXPECTED_KINDS


def test_snapshot_steps_precede_market_review():
    """快照步骤全部在 market_review 之前（复盘依赖 market_daily 等表）。"""
    kinds = [kind for kind, _fn in eod.POST_STEPS]
    review_at = kinds.index("market_review")
    snapshot_kinds = [k for k in kinds if k.endswith("_snapshot")]
    assert snapshot_kinds == [
        "market_snapshot",
        "sector_snapshot",
        "money_flow_snapshot",
        "factor_snapshot",
        "institution_snapshot",
    ]
    for kind in snapshot_kinds:
        assert kinds.index(kind) < review_at


def _fake_record(kinds: list, **hooks):
    """记录步骤名；快照与判定步骤不真跑（返回空 dict）。"""

    def fake_record(kind, fn, params=None):
        kinds.append(kind)
        hook = hooks.get(kind)
        if hook is not None:
            return hook(fn)
        if kind.endswith("_snapshot") or kind.endswith("_judge"):
            return {}
        return fn(0)

    return fake_record


def test_post_chain_invokes_market_review_once_with_today(monkeypatch):
    kinds: list = []
    reviews: list = []

    monkeypatch.setattr(eod, "has_today_daily_bar", lambda today: True)
    monkeypatch.setattr(eod.task_manager, "record", _fake_record(kinds))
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

    assert kinds == _EXPECTED_KINDS
    assert reviews == [("2026-12-05", {})]


def test_market_review_failure_is_logged_and_isolated(monkeypatch):
    kinds: list = []
    notes: list = []

    def boom(_fn):
        raise RuntimeError("review down")

    monkeypatch.setattr(eod, "has_today_daily_bar", lambda today: True)
    monkeypatch.setattr(
        eod.task_manager, "record", _fake_record(kinds, market_review=boom)
    )
    monkeypatch.setattr(eod.sync, "sync_once", lambda: {"new": []})
    monkeypatch.setattr(eod.sync, "dispatch_new_events", lambda events: events)
    monkeypatch.setattr(eod.outcome, "evaluate_due", lambda today: {})
    monkeypatch.setattr(eod.alert_engine, "run_eod", lambda: {})
    monkeypatch.setattr(
        eod.notifier, "notify", lambda message: notes.append(message)
    )

    # 最后一步失败不向外抛（与前序步骤同一隔离策略）。
    eod.run_post_chain("2026-12-05")

    assert kinds == _EXPECTED_KINDS
    assert [note.context["kind"] for note in notes] == ["market_review"]
    assert notes[0].event_type == "task.failed"
