# -*- coding: utf-8 -*-
"""选股候选落 prediction_event 契约（Phase 5 Task 5.4）。

PG 用例在无 ``TEST_PG_DSN`` 时跳过；非 PG 用例验证止损/目标门槛与失败开放。
"""

from __future__ import annotations

from tests.conftest import use_pg
from WebAPI.predictions import outcome, prediction_store, stock_pick


def _item(**over):
    item = {
        "code": "sz.000001",
        "score": 88.4,
        "reasons": ["结构：一买（评级 100）", "资金 20/20", "五轴数据齐备"],
        "stop": 9.0,
        "target": 12.0,
        "direction": "buy",
        "time_key": "2026-12-11 15:00",
        "price": 10.0,
        "axes": {"structure": 40.0, "money_flow": 20.0},
    }
    item.update(over)
    return item


def test_persist_requires_stop_and_target(monkeypatch):
    called: list = []
    monkeypatch.setattr(
        prediction_store,
        "upsert_kind",
        lambda rows, kind: called.append((rows, kind))
        or {"persisted": True, "added": rows, "updated": 0},
    )

    missing = [
        _item(stop=None),
        _item(target=None),
        _item(stop=0),
        _item(target=-1),
    ]

    assert stock_pick.persist_stock_picks(missing, "2026-12-11") == 0
    assert called == []


def test_persist_returns_zero_when_pg_unavailable(monkeypatch):
    monkeypatch.setattr(
        prediction_store,
        "upsert_kind",
        lambda rows, kind: {"persisted": False},
    )

    assert stock_pick.persist_stock_picks([_item()], "2026-12-11") == 0


def test_persist_writes_expected_row_shape(monkeypatch):
    captured: dict = {}

    def fake_upsert(rows, kind):
        captured["rows"] = rows
        captured["kind"] = kind
        return {"persisted": True, "added": rows, "updated": 0}

    monkeypatch.setattr(prediction_store, "upsert_kind", fake_upsert)

    count = stock_pick.persist_stock_picks([_item()], "2026-12-11")

    assert count == 1
    assert captured["kind"] == "stock_pick"
    row = captured["rows"][0]
    assert row["target_key"] == "sz.000001"
    assert row["dedup_key"] == "stock_pick:stock:sz.000001:2026-12-11"
    assert row["score"] == 88
    assert row["evidence_json"]["payload"] == {
        "code": "sz.000001",
        "direction": "buy",
        "time_key": "2026-12-11 15:00",
        "stop": 9.0,
        "target": 12.0,
    }
    assert row["axes_json"] == {"structure": 40.0, "money_flow": 20.0}


def test_persist_writes_prediction_event_with_payload(pg_conn, monkeypatch):
    use_pg(monkeypatch, prediction_store, pg_conn)

    count = stock_pick.persist_stock_picks([_item()], "2026-12-11")

    assert count == 1
    event = prediction_store.get_event_by_key(
        "stock_pick:stock:sz.000001:2026-12-11"
    )
    assert event is not None
    assert event["kind"] == "stock_pick"
    payload = event["evidence_json"]["payload"]
    assert payload["stop"] == 9.0
    assert payload["target"] == 12.0

    # Phase 3.2 的评估入口必须能吃掉这条预测（方向/代码/payload 齐备）。
    adapted = outcome.to_outcome_event(event)
    assert adapted is not None
    assert adapted["code"] == "sz.000001"
    assert adapted["direction"] == "buy"
    assert adapted["payload"]["stop"] == 9.0
