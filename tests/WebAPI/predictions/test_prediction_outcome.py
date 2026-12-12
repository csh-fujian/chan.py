"""预测 T+N 评估契约（Phase 3 Task 3.2）。

T+N 口径完全继承 ``signals/outcome.py`` 的纯函数（入场次日 ``open``、一字板
``unfillable``、超额对 ``sh.000001``、周期 ``(1, 3, 5, 10)``），本模块只负责
「prediction_event 行 → evaluate_signal 入参」的适配与落库调度。

PG 用例在无 ``TEST_PG_DSN`` 时跳过；其余用例不依赖 PG，必须在本机直接可跑。
"""

from __future__ import annotations

from datetime import date, timedelta

import pytest

from tests.conftest import use_pg
from WebAPI.predictions import outcome as prediction_outcome
from WebAPI.predictions import prediction_store
from WebAPI.signals import outcome as signal_outcome

DEDUP_KEY = "stock_pick:stock:sz.000001:2026-12-01"


def _bars(closes, start: str = "2026-12-01") -> list[dict]:
    """连续交易日日线：open=close=c，high=c+0.5，low=c-0.5。"""
    d0 = date.fromisoformat(start)
    return [
        {
            "date": (d0 + timedelta(days=i)).isoformat(),
            "open": float(c),
            "high": float(c) + 0.5,
            "low": float(c) - 0.5,
            "close": float(c),
        }
        for i, c in enumerate(closes)
    ]


def _limit_up_bars() -> list[dict]:
    """6 根日线，入场根（2026-12-02）为 10% 一字板。"""
    bars = _bars([10, 11, 12, 13, 14, 15])
    bars[1].update(open=11.0, high=11.0, low=11.0, close=11.0)
    return bars


def _pred(**over) -> dict:
    """一条 ``prediction_event`` 行（``_row_to_event`` 的形态）。"""
    pred = {
        "id": 7,
        "kind": "stock_pick",
        "market": "cn",
        "target_type": "stock",
        "target_key": "sz.000001",
        "trade_date": "2026-12-01",
        "verdict": "入选",
        "score": 80,
        "qual": "较强",
        "axes_json": {},
        "evidence_json": {},
        "dedup_key": DEDUP_KEY,
        "status": "active",
        "backfilled": False,
        "payload": {"stop": 9.5, "target": 15.0, "direction": "buy"},
    }
    pred.update(over)
    return pred


def _run_single(monkeypatch, pred: dict, bars: list[dict], index_bars: list[dict]):
    """让 ``evaluate_due`` 只处理这一条预测，返回实际写入的 outcome 行。"""
    calls = {"n": 0}

    def fake_due(**kwargs):
        calls["n"] += 1
        # 近期阶段一次；历史 keyset 阶段返回空页即退出。
        return [pred] if calls["n"] == 1 and "before_date" not in kwargs else []

    def fake_bars(code, start="", end="", **kwargs):
        return index_bars if code == prediction_outcome.DEFAULT_BENCHMARK else bars

    captured: list[dict] = []
    monkeypatch.setattr(prediction_store, "events_due_for_eval", fake_due)
    monkeypatch.setattr(
        prediction_store,
        "upsert_outcomes",
        lambda rows: captured.extend(rows) or len(rows),
    )
    monkeypatch.setattr(prediction_outcome.kl_reader, "daily_bars", fake_bars)
    result = prediction_outcome.evaluate_due("2026-12-06")
    return result, captured


# ---------------------------------------------------------------------------
# 适配：只对个股级、且 target_key 是个股代码的预测做评估
# ---------------------------------------------------------------------------


def test_to_outcome_event_returns_none_for_market_kind():
    pred = _pred(
        kind="market_sentiment", target_type="market", target_key="cn"
    )

    assert prediction_outcome.to_outcome_event(pred) is None


def test_to_outcome_event_returns_none_for_sector_target():
    assert (
        prediction_outcome.to_outcome_event(
            _pred(kind="sector_flow", target_type="sector", target_key="BK0475")
        )
        is None
    )
    # kind 可评估但 target_key 不是个股代码（如指数/板块）同样跳过。
    assert prediction_outcome.to_outcome_event(_pred(target_key="cn")) is None


def test_to_outcome_event_maps_id_and_payload():
    event = prediction_outcome.to_outcome_event(_pred())

    assert event == {
        "id": 7,
        "time_key": "2026-12-01",
        "code": "sz.000001",
        "direction": "buy",
        "payload": {"stop": 9.5, "target": 15.0, "direction": "buy"},
    }


# ---------------------------------------------------------------------------
# 评估口径：与 signals/outcome.py 一致
# ---------------------------------------------------------------------------


def test_evaluate_uses_next_day_open_and_benchmark(monkeypatch):
    result, rows = _run_single(
        monkeypatch,
        _pred(payload={}),
        _bars([10, 11, 12, 13, 14, 15]),
        _bars([100] * 6),
    )

    assert result == {"evaluated": 1, "pending": 0, "failed": []}
    # 只有 6 根，评不出 5/10 期。
    assert [row["horizon"] for row in rows] == [1, 3]
    assert "signal_event_id" not in rows[0]
    assert rows[0] == {
        "prediction_event_id": 7,
        "horizon": 1,
        "entry_date": "2026-12-02",
        "entry_price": 11.0,
        "eval_date": "2026-12-03",
        "return_pct": pytest.approx(9.0909, rel=1e-3),
        "benchmark_code": "sh.000001",
        "benchmark_return_pct": 0.0,
        "excess_pct": pytest.approx(9.0909, rel=1e-3),
        "direction_correct": True,
        "max_favorable_pct": pytest.approx(13.6363, rel=1e-3),
        "max_adverse_pct": pytest.approx(-4.5454, rel=1e-3),
        "hit_stop": None,
        "hit_target": None,
        "first_hit": None,
        "status": "ok",
    }
    assert rows[1]["eval_date"] == "2026-12-05"
    assert rows[1]["return_pct"] == pytest.approx(27.2727, rel=1e-3)


def test_missing_stop_target_keeps_hit_fields_none(monkeypatch):
    result, rows = _run_single(
        monkeypatch, _pred(payload={}), _bars([10, 11, 12, 13]), _bars([100] * 4)
    )

    assert result["evaluated"] == 1
    assert rows
    for row in rows:
        assert row["hit_stop"] is None
        assert row["hit_target"] is None
        assert row["first_hit"] is None
        assert row["return_pct"] is not None


def test_unfillable_limit_up_bar_marks_status(monkeypatch):
    result, rows = _run_single(
        monkeypatch, _pred(payload={}), _limit_up_bars(), _bars([100] * 6)
    )

    assert result["evaluated"] == 1
    assert [row["horizon"] for row in rows] == [1, 3]
    for row in rows:
        assert row["status"] == "unfillable"
        assert row["return_pct"] is None
        assert row["benchmark_return_pct"] is None
        assert row["hit_stop"] is None
        assert row["hit_target"] is None


# ---------------------------------------------------------------------------
# 调度：PG / 预算 / 降级
# ---------------------------------------------------------------------------


def test_evaluate_due_skips_already_evaluated_horizons(pg_conn, monkeypatch):
    use_pg(monkeypatch, prediction_store, pg_conn)
    prediction_store.ensure_tables()

    inserted = prediction_store.upsert_many([_pred()])
    assert inserted["persisted"] is True
    event_id = inserted["added"][0]["id"]

    def outcome_row(horizon: int, return_pct: float = 1.0) -> dict:
        return {
            "prediction_event_id": event_id,
            "horizon": horizon,
            "entry_date": "2026-12-02",
            "entry_price": 11.0,
            "eval_date": "2026-12-03",
            "return_pct": return_pct,
            "benchmark_code": "sh.000001",
            "benchmark_return_pct": 0.0,
            "excess_pct": return_pct,
            "direction_correct": True,
            "max_favorable_pct": 2.0,
            "max_adverse_pct": -1.0,
            "hit_stop": None,
            "hit_target": None,
            "first_hit": None,
            "status": "ok",
        }

    # 只写了 2 个周期 → 仍在到期集合里。
    assert prediction_store.upsert_outcomes(
        [outcome_row(1), outcome_row(3)]
    ) == 2
    due = prediction_store.events_due_for_eval(limit=100)
    assert [event["id"] for event in due] == [event_id]

    # 补齐 4 个周期 → 不再到期。
    assert prediction_store.upsert_outcomes(
        [outcome_row(5), outcome_row(10)]
    ) == 2
    assert prediction_store.events_due_for_eval(limit=100) == []

    # 同周期重复写入是更新而非新增（UNIQUE 幂等）。
    assert prediction_store.upsert_outcomes([outcome_row(1, return_pct=3.0)]) == 1
    stored = prediction_store.list_outcomes(event_id)
    assert [row["horizon"] for row in stored] == [1, 3, 5, 10]
    assert stored[0]["return_pct"] == pytest.approx(3.0)


def test_evaluate_due_respects_budget(monkeypatch):
    monkeypatch.setattr(signal_outcome, "OUTCOME_EVAL_BUDGET_SECONDS", 0)
    fetched: list[dict] = []
    monkeypatch.setattr(
        prediction_store,
        "events_due_for_eval",
        lambda **kwargs: fetched.append(kwargs) or [],
    )

    result = prediction_outcome.evaluate_due("2026-12-06")

    assert result == {"evaluated": 0, "pending": 0, "failed": []}
    assert fetched == []


def test_pg_down_returns_empty(monkeypatch):
    monkeypatch.setattr(prediction_store, "_get_pg_conn", lambda: None)

    assert prediction_store.events_due_for_eval(limit=10) == []
    assert prediction_store.upsert_outcomes(
        [
            {
                "prediction_event_id": 1,
                "horizon": 1,
                "entry_date": "2026-12-02",
                "status": "ok",
            }
        ]
    ) == 0
    assert prediction_outcome.evaluate_due("2026-12-06") == {
        "evaluated": 0,
        "pending": 0,
        "failed": [],
    }
