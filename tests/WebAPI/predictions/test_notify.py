# -*- coding: utf-8 -*-
"""Phase 4 通知接入（Task 4.5）单元测试。

除 ``test_seed_sql_is_idempotent``（需 ``TEST_PG_DSN``）外都不连 PG：
``prediction_store`` / ``route_store`` / ``notifier`` 全部 monkeypatch。
"""

from __future__ import annotations

import json
import os

import pytest

from tests.conftest import use_pg
from WebAPI.disclaimer import DISCLAIMER, assert_no_forbidden
from WebAPI.notify import route_store
from WebAPI.predictions import notify as pn

DATE = "2026-12-11"
TEST_PG_DSN = os.environ.get("TEST_PG_DSN")

NEW_EVENT_TYPES = (
    "prediction.market_sentiment",
    "prediction.sector_flow",
    "prediction.sector_mainline",
    "prediction.sector_ebb",
    "prediction.sector_divergence",
)


def _event(
    kind: str = "sector_mainline",
    *,
    code: str = "BK0995",
    event_id: int = 1,
    verdict: str | None = None,
):
    verdict = verdict or {
        "sector_mainline": "主线",
        "sector_ebb": "退潮预警",
        "sector_divergence": "进入分歧",
    }[kind]
    axes = {
        "sector_mainline": {
            "raw": {"net_inflow": 1.2e8, "change_pct": 3.2, "cluster_limit_up": 2},
            "structure_missing": True,
        },
        "sector_ebb": {"hits": ["capital_outflow"], "structure_missing": True},
        "sector_divergence": {
            "verdict_basis": "炸板率升 + 封成比降",
            "auction_missing": True,
        },
    }[kind]
    return {
        "id": event_id,
        "kind": kind,
        "target_key": code,
        "trade_date": DATE,
        "verdict": verdict,
        "score": 70,
        "qual": "较强",
        "backfilled": False,
        "axes_json": axes,
        "evidence_json": {"sector_row": {"sector_name": "华为昇腾"}},
    }


def _list_returns(events):
    def fake_list(kind="", **kwargs):
        return {"items": [item for item in events if item["kind"] == kind]}

    return fake_list


def test_new_event_types_registered_in_default_routes():
    for event_type in NEW_EVENT_TYPES:
        assert event_type in route_store.DEFAULT_ROUTES
        assert event_type in route_store.EVENT_TYPES
        channels, min_role = route_store.DEFAULT_ROUTES[event_type]
        assert channels == ["in_app", "wecom_webhook"]
        assert min_role == "viewer"


def test_unregistered_event_type_returns_422_path(monkeypatch):
    monkeypatch.setattr(route_store, "_get_pg_conn", lambda: None)

    route = route_store.get_route("prediction.unknown")

    assert route["enabled"] is False
    assert route["channels"] == []


def test_notify_skips_when_already_delivered_today(monkeypatch):
    monkeypatch.setattr(pn, "_events", lambda day: [_event()])
    monkeypatch.setattr(
        pn.route_store, "has_ok_delivery", lambda key, today_only=True: True
    )

    def boom(msg):
        raise AssertionError("已投递的事件不得再次发送")

    monkeypatch.setattr(pn.notifier, "notify", boom)

    assert pn.notify_predictions(DATE) == {"sent": 0, "skipped": 1}


def test_dedup_checks_all_history_not_only_today(monkeypatch):
    """m1：event_key 已含 trade_date，去重必须查全部历史。

    ``today_only=True`` 会让跨零点重跑（如 00:30 补跑前一交易日）把同一事件再推
    一遍；这里钉住调用参数。
    """
    seen: list = []

    def fake_has_ok(key, today_only=True):
        seen.append((key, today_only))
        return True

    def boom(msg):
        raise AssertionError("已投递的事件不得再次发送")

    monkeypatch.setattr(pn, "_events", lambda day: [_event()])
    monkeypatch.setattr(pn.route_store, "has_ok_delivery", fake_has_ok)
    monkeypatch.setattr(pn.notifier, "notify", boom)

    assert pn.notify_predictions(DATE) == {"sent": 0, "skipped": 1}
    assert seen == [("prediction.sector_mainline:BK0995:2026-12-11", False)]


def test_ebb_takes_priority_over_mainline(monkeypatch):
    events = [
        _event("sector_mainline", code="BK0995", event_id=1),
        _event("sector_ebb", code="BK0995", event_id=2),
    ]
    sent: list = []
    monkeypatch.setattr(pn, "_events", lambda day: events)
    monkeypatch.setattr(
        pn.route_store, "has_ok_delivery", lambda key, today_only=True: False
    )

    def fake_notify(msg):
        sent.append(msg)
        return [{"status": "ok"}]

    monkeypatch.setattr(pn.notifier, "notify", fake_notify)

    result = pn.notify_predictions(DATE)

    assert result == {"sent": 1, "skipped": 1}
    assert [msg.event_type for msg in sent] == ["prediction.sector_ebb"]


def test_ebb_relay_does_not_suppress_mainline(monkeypatch):
    """只有「退潮预警」才是退潮信号；上涨中继不得压掉同板块的主线推送。"""
    events = [
        _event("sector_mainline", code="BK0995", event_id=1),
        _event("sector_ebb", code="BK0995", event_id=2, verdict="上涨中继"),
    ]
    sent: list = []
    monkeypatch.setattr(pn, "_events", lambda day: events)
    monkeypatch.setattr(
        pn.route_store, "has_ok_delivery", lambda key, today_only=True: False
    )

    def fake_notify(msg):
        sent.append(msg)
        return [{"status": "ok"}]

    monkeypatch.setattr(pn.notifier, "notify", fake_notify)

    result = pn.notify_predictions(DATE)

    assert result == {"sent": 1, "skipped": 1}
    assert [msg.event_type for msg in sent] == ["prediction.sector_mainline"]


def test_non_actionable_verdicts_are_not_pushed(monkeypatch):
    """只写台账不群发：避免 4.1 预筛保留的八成板块把日终刷成数百条通知。"""
    events = [
        _event("sector_mainline", code="BK1", event_id=1, verdict="潜伏"),
        _event("sector_mainline", code="BK2", event_id=2, verdict="拉高出货"),
        _event("sector_mainline", code="BK3", event_id=3, verdict="非主线"),
        _event("sector_ebb", code="BK4", event_id=4, verdict="上涨中继"),
        _event("sector_ebb", code="BK5", event_id=5, verdict="无退潮信号"),
        _event("sector_divergence", code="BK6", event_id=6, verdict="一致"),
    ]
    sent: list = []
    monkeypatch.setattr(pn, "_events", lambda day: events)
    monkeypatch.setattr(
        pn.route_store, "has_ok_delivery", lambda key, today_only=True: False
    )

    def fake_notify(msg):
        sent.append(msg)
        return [{"status": "ok"}]

    monkeypatch.setattr(pn.notifier, "notify", fake_notify)

    assert pn.notify_predictions(DATE) == {"sent": 0, "skipped": 6}
    assert sent == []


def test_actionable_divergence_verdicts_are_pushed(monkeypatch):
    events = [
        _event("sector_divergence", code="BK1", event_id=1, verdict="进入分歧"),
        _event("sector_divergence", code="BK2", event_id=2, verdict="分歧转一致"),
        _event("sector_divergence", code="BK3", event_id=3, verdict="分歧转退潮"),
    ]
    sent: list = []
    monkeypatch.setattr(pn, "_events", lambda day: events)
    monkeypatch.setattr(
        pn.route_store, "has_ok_delivery", lambda key, today_only=True: False
    )

    def fake_notify(msg):
        sent.append(msg)
        return [{"status": "ok"}]

    monkeypatch.setattr(pn.notifier, "notify", fake_notify)

    assert pn.notify_predictions(DATE) == {"sent": 3, "skipped": 0}


def test_notify_verdicts_do_not_drift_from_registry():
    """推送白名单必须非空；已登记 verdict 枚举的 kind 必须是其子集。

    Phase 3 的 verdict 仍定义在各自模块内（见 ``kinds.py`` 的说明），不在
    ``VERDICTS`` 注册表里——对这类 kind 只断言非空，不做子集校验。
    """
    from WebAPI.predictions.kinds import VERDICTS

    assert set(pn.NOTIFY_VERDICTS) == set(pn.NOTIFY_KINDS)
    for kind, allowed in pn.NOTIFY_VERDICTS.items():
        assert allowed, f"{kind} 的推送白名单不能为空"
        if kind in VERDICTS:
            assert allowed <= set(VERDICTS[kind]), f"{kind} 的白名单超出注册表"


def test_message_body_has_disclaimer_and_no_advice_words(monkeypatch):
    sent: list = []
    monkeypatch.setattr(pn, "_events", lambda day: [_event("sector_ebb")])
    monkeypatch.setattr(
        pn.route_store, "has_ok_delivery", lambda key, today_only=True: False
    )

    def fake_notify(msg):
        sent.append(msg)
        return [{"status": "ok"}]

    monkeypatch.setattr(pn.notifier, "notify", fake_notify)

    pn.notify_predictions(DATE)

    body = sent[0].body
    assert DISCLAIMER in body
    assert "状态判定" in body
    assert "不构成投资建议" in body
    assert_no_forbidden(body)


def test_channel_failure_does_not_break_others(monkeypatch):
    monkeypatch.setattr(pn, "_events", lambda day: [_event()])
    monkeypatch.setattr(
        pn.route_store, "has_ok_delivery", lambda key, today_only=True: False
    )
    monkeypatch.setattr(
        pn.notifier,
        "notify",
        lambda msg: [{"status": "failed"}, {"status": "ok"}],
    )

    assert pn.notify_predictions(DATE) == {"sent": 1, "skipped": 0}


def test_notify_never_raises_on_pg_down(monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("PG down")

    monkeypatch.setattr(pn.prediction_store, "list_events", boom)

    assert pn.notify_predictions(DATE) == {"sent": 0, "skipped": 0}


@pytest.mark.skipif(not TEST_PG_DSN, reason="需要 TEST_PG_DSN")
def test_seed_sql_is_idempotent(pg_conn, monkeypatch):
    use_pg(monkeypatch, route_store, pg_conn)
    route_store.ensure_tables()
    route_store.ensure_tables()  # 幂等：不重复插入

    with pg_conn.cursor() as cur:
        cur.execute(
            "SELECT event_type, channels, min_role FROM notify_route "
            "WHERE event_type = ANY(%s) ORDER BY event_type",
            (list(NEW_EVENT_TYPES),),
        )
        rows = cur.fetchall()

    assert len(rows) == len(NEW_EVENT_TYPES)
    for _event_type, channels, min_role in rows:
        if isinstance(channels, str):
            channels = json.loads(channels)
        assert sorted(channels) == ["in_app", "wecom_webhook"]
        assert min_role == "viewer"


# ---------------------------------------------------------------------------
# Phase 3：市场情绪自动推送 + sector_flow 手动推送
# ---------------------------------------------------------------------------


def _market_event(verdict: str = "升温") -> dict:
    return {
        "id": 9,
        "kind": "market_sentiment",
        "target_type": "market",
        "target_key": "cn",
        "trade_date": DATE,
        "verdict": verdict,
        "score": 72,
        "qual": "较强",
        "backfilled": False,
        "axes_json": {
            "indicators": {
                "limit_up_count": 57,
                "limit_down_count": 6,
                "max_streak": 5,
                "broken_rate": 0.208,
                "seal_ratio_mean": 28.1,
            },
            "samples": 44,
        },
        "evidence_json": {},
    }


def test_market_sentiment_is_auto_notified(monkeypatch):
    sent: list = []
    monkeypatch.setattr(pn, "_events", lambda day, kinds=pn.NOTIFY_KINDS: [_market_event()])
    monkeypatch.setattr(
        pn.route_store, "has_ok_delivery", lambda key, today_only=True: False
    )
    monkeypatch.setattr(
        pn.notifier, "notify", lambda msg: sent.append(msg) or [{"status": "ok"}]
    )

    assert pn.notify_predictions(DATE) == {"sent": 1, "skipped": 0}
    message = sent[0]
    assert "全市场" in message.title
    assert "情绪" in message.title
    assert "涨停 57" in message.body
    assert "窗口 44 个交易日" in message.body
    assert DISCLAIMER in message.body
    assert_no_forbidden(message.body)


def test_market_sentiment_unclear_verdict_not_pushed(monkeypatch):
    sent: list = []
    monkeypatch.setattr(pn, "_events", lambda day, kinds=pn.NOTIFY_KINDS: [_market_event("不明确")])
    monkeypatch.setattr(
        pn.notifier, "notify", lambda msg: sent.append(msg) or [{"status": "ok"}]
    )

    assert pn.notify_predictions(DATE) == {"sent": 0, "skipped": 1}
    assert sent == []


def _flow_event(code: str, inflow: float, verdict: str = "流入") -> dict:
    return {
        "id": 10,
        "kind": "sector_flow",
        "target_type": "sector",
        "target_key": code,
        "trade_date": DATE,
        "verdict": verdict,
        "score": None,
        "qual": None,
        "backfilled": False,
        "axes_json": {"net_inflow": inflow},
        "evidence_json": {"sector_row": {"sector_name": code}},
    }


def test_notify_kind_sector_flow_limits_top_n(monkeypatch):
    events = [
        _flow_event("BK1", 1e8),
        _flow_event("BK2", 3e8),
        _flow_event("BK3", 2e8),
        _flow_event("BK4", 9e8, verdict="不明确"),
    ]
    sent: list = []
    monkeypatch.setattr(
        pn, "_events", lambda day, kinds=pn.NOTIFY_KINDS: events
    )
    monkeypatch.setattr(
        pn.route_store, "has_ok_delivery", lambda key, today_only=True: False
    )
    monkeypatch.setattr(
        pn.notifier, "notify", lambda msg: sent.append(msg) or [{"status": "ok"}]
    )

    out = pn.notify_kind(DATE, "sector_flow", limit=2)

    # 先按 verdict 过滤再取 top-N：不可操作的那条不占名额、也不计 skipped
    assert out == {"sent": 2, "skipped": 0}
    assert [item.context["target_key"] for item in sent] == ["BK2", "BK3"]


def test_verdicts_registry_matches_phase3_modules():
    """``kinds.VERDICTS`` 与 Phase 3 模块常量必须一致（防注册表漂移）。"""
    from WebAPI.predictions import kinds, sector_flow, sentiment

    assert set(kinds.VERDICTS["market_sentiment"]) == {
        sentiment.VERDICT_CLIMAX,
        sentiment.VERDICT_EBB,
        sentiment.VERDICT_ICE,
        sentiment.VERDICT_WARM,
        sentiment.VERDICT_UNCLEAR,
        sentiment.VERDICT_INSUFFICIENT,
    }
    assert set(kinds.VERDICTS["sector_flow"]) == {
        sector_flow.VERDICT_INFLOW,
        sector_flow.VERDICT_OUTFLOW,
        sector_flow.VERDICT_UNCLEAR,
    }

