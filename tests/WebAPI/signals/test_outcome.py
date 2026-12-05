"""信号 T+N 结果评估口径（Spec D5）。

夹具日期从 2026-12-01 起逐日递增，``open == close == c``、``high = c + 0.5``、
``low = c - 0.5``；信号 ``time_key`` 为 2026-12-01，因此入场根是 2026-12-02
（严格晚于信号日期的第一根），入场价 = 该根 ``open``。
"""

from __future__ import annotations

import os
from datetime import date, timedelta

import pytest

from tests.conftest import use_pg
from WebAPI.signals import kl_reader, outcome, signal_store

TEST_PG_DSN = os.environ.get("TEST_PG_DSN")
requires_pg = pytest.mark.skipif(not TEST_PG_DSN, reason="需要 TEST_PG_DSN")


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


def _event(**over) -> dict:
    event = {
        "id": 1,
        "kind": "bsp",
        "code": "sz.000001",
        "direction": "buy",
        "time_key": "2026-12-01 15:00",
        "payload": {},
    }
    event.update(over)
    return event


def test_buy_signal_enters_next_day_open_and_evals_closes():
    rows = outcome.evaluate_signal(
        _event(), _bars([10, 11, 12, 13, 14, 15]), _bars([100] * 6)
    )

    assert [r["horizon"] for r in rows] == [1, 3]  # 只有 6 根，评不出 5/10 期
    assert rows[0] == {
        "signal_event_id": 1,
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

    h3 = rows[1]
    assert h3["eval_date"] == "2026-12-05"
    assert h3["return_pct"] == pytest.approx(27.2727, rel=1e-3)
    assert h3["max_favorable_pct"] == pytest.approx(31.8181, rel=1e-3)
    assert h3["max_adverse_pct"] == pytest.approx(-4.5454, rel=1e-3)


def test_benchmark_uses_entry_open_and_eval_close():
    bars = _bars([10, 11, 12, 13, 14, 15])
    index_bars = _bars([100, 110, 120, 130, 140, 150])

    rows = outcome.evaluate_signal(_event(), bars, index_bars)

    # 入场日 12-02 的基准 open=110；T+1 评估日 12-03 的 close=120。
    assert rows[0]["benchmark_return_pct"] == pytest.approx(9.0909, rel=1e-3)
    assert rows[0]["excess_pct"] == pytest.approx(0.0, abs=1e-9)


def test_benchmark_missing_keeps_stock_return():
    rows = outcome.evaluate_signal(_event(), _bars([10, 11, 12, 13, 14, 15]), [])

    assert rows[0]["return_pct"] == pytest.approx(9.0909, rel=1e-3)
    assert rows[0]["benchmark_return_pct"] is None
    assert rows[0]["excess_pct"] is None


def test_sell_direction_and_swapped_excursions():
    rows = outcome.evaluate_signal(
        _event(direction="sell"), _bars([10, 11, 12, 13, 14, 15]), _bars([100] * 6)
    )

    assert rows[0]["direction_correct"] is False  # 卖点要求收益 < 0
    # 空头：有利 = 最低价，不利 = 最高价。
    assert rows[0]["max_favorable_pct"] == pytest.approx(-4.5454, rel=1e-3)
    assert rows[0]["max_adverse_pct"] == pytest.approx(13.6363, rel=1e-3)


def test_neutral_direction_is_not_scored():
    rows = outcome.evaluate_signal(
        _event(direction="neutral"), _bars([10, 11, 12, 13, 14, 15]), _bars([100] * 6)
    )

    assert rows[0]["direction_correct"] is None


def test_stop_hit_before_target():
    bars = [
        {"date": "2026-12-01", "open": 10.0, "high": 10.5, "low": 9.5, "close": 10.0},
        {"date": "2026-12-02", "open": 11.0, "high": 11.8, "low": 10.8, "close": 11.0},
        {"date": "2026-12-03", "open": 11.0, "high": 11.2, "low": 10.4, "close": 10.9},
        {"date": "2026-12-04", "open": 10.9, "high": 11.4, "low": 10.8, "close": 11.2},
        {"date": "2026-12-05", "open": 11.2, "high": 11.6, "low": 11.0, "close": 11.5},
        {"date": "2026-12-08", "open": 11.5, "high": 12.6, "low": 11.4, "close": 12.4},
        {"date": "2026-12-09", "open": 12.4, "high": 12.8, "low": 12.2, "close": 12.6},
        {"date": "2026-12-10", "open": 12.6, "high": 13.0, "low": 12.4, "close": 12.8},
    ]
    rows = outcome.evaluate_signal(
        _event(payload={"stop": 10.5, "target": 12.5}),
        bars,
        _bars([100] * 8),
    )

    assert [r["horizon"] for r in rows] == [1, 3, 5]
    h1, _, h5 = rows
    # T+1 窗口仅含入场根与第 1 根：只跌破止损。
    assert h1["hit_stop"] is True
    assert h1["hit_target"] is False
    assert h1["first_hit"] == "stop"
    # T+5 窗口内第 2 根先破止损、第 4 根才破目标。
    assert h5["hit_stop"] is True
    assert h5["hit_target"] is True
    assert h5["first_hit"] == "stop"


def test_levels_absent_leave_hits_none():
    rows = outcome.evaluate_signal(
        _event(), _bars([10, 11, 12, 13, 14, 15]), _bars([100] * 6)
    )

    assert rows[0]["hit_stop"] is None
    assert rows[0]["hit_target"] is None
    assert rows[0]["first_hit"] is None


def test_limit_up_entry_is_unfillable():
    bars = [
        {"date": "2026-12-01", "open": 10.0, "high": 10.5, "low": 9.5, "close": 10.0},
        {"date": "2026-12-02", "open": 11.0, "high": 11.0, "low": 11.0, "close": 11.0},
        {"date": "2026-12-03", "open": 11.0, "high": 11.5, "low": 10.5, "close": 11.0},
        {"date": "2026-12-04", "open": 11.0, "high": 11.6, "low": 10.6, "close": 11.2},
        {"date": "2026-12-05", "open": 11.2, "high": 11.8, "low": 10.8, "close": 11.4},
        {"date": "2026-12-08", "open": 11.4, "high": 12.0, "low": 11.0, "close": 11.6},
    ]
    rows = outcome.evaluate_signal(_event(), bars, _bars([100] * 6))

    assert [r["horizon"] for r in rows] == [1, 3]
    for row in rows:
        assert row["status"] == "unfillable"
        assert row["entry_price"] == 11.0
        assert row["return_pct"] is None
        assert row["benchmark_return_pct"] is None
        assert row["excess_pct"] is None
        assert row["direction_correct"] is None
        assert row["max_favorable_pct"] is None
        assert row["max_adverse_pct"] is None
        assert row["hit_stop"] is None
        assert row["hit_target"] is None
        assert row["first_hit"] is None


def test_no_entry_bar_yields_no_rows():
    # 信号日期之后没有任何 K 线（停牌/未来信号）。
    assert outcome.evaluate_signal(_event(time_key="2026-12-09"), _bars([10, 11]), []) == []


# ---------------------------------------------------------------------------
# PG store：结果表写入 / 查询 / 到期筛选
# ---------------------------------------------------------------------------


def _signal_row(key: str, **over) -> dict:
    row = {
        "kind": "bsp",
        "market": "cn",
        "code": "sz.000001",
        "kl_type": "K_DAY",
        "type": "1",
        "direction": "buy",
        "time_key": "2026-12-01 15:00",
        "dedup_key": key,
        "grade_score": 88.0,
        "payload": {"stop": 10.5, "target": 12.5},
        "source_ref": "bsp_index",
    }
    row.update(over)
    return row


def _outcome_row(event_id: int, horizon: int, **over) -> dict:
    row = {
        "signal_event_id": event_id,
        "horizon": horizon,
        "entry_date": "2026-12-02",
        "entry_price": 11.0,
        "eval_date": "2026-12-03",
        "return_pct": 9.09,
        "benchmark_code": "sh.000001",
        "benchmark_return_pct": 0.0,
        "excess_pct": 9.09,
        "direction_correct": True,
        "max_favorable_pct": 13.63,
        "max_adverse_pct": -4.54,
        "hit_stop": False,
        "hit_target": False,
        "first_hit": None,
        "status": "ok",
    }
    row.update(over)
    return row


@requires_pg
def test_upsert_and_list_outcomes_unique_by_event_horizon(pg_conn, monkeypatch):
    use_pg(monkeypatch, signal_store, pg_conn)
    event = signal_store.upsert_many([_signal_row("k1")], backfilled=False)["added"][0]

    assert signal_store.upsert_outcomes([_outcome_row(event["id"], 1)]) == 1
    assert signal_store.upsert_outcomes(
        [_outcome_row(event["id"], 1, return_pct=12.5, status="ok")]
    ) == 1

    rows = signal_store.list_outcomes(event["id"])
    assert len(rows) == 1
    assert rows[0]["horizon"] == 1
    assert rows[0]["return_pct"] == pytest.approx(12.5)
    assert rows[0]["direction_correct"] is True


@requires_pg
def test_events_due_for_eval_only_missing_horizons(pg_conn, monkeypatch):
    use_pg(monkeypatch, signal_store, pg_conn)
    event = signal_store.upsert_many([_signal_row("k1")], backfilled=False)["added"][0]
    signal_store.upsert_outcomes(
        [_outcome_row(event["id"], h) for h in (1, 3, 5)]
    )

    assert [e["id"] for e in signal_store.events_due_for_eval()] == [event["id"]]
    assert [e["id"] for e in signal_store.events_due_for_eval(kind="pattern")] == []

    signal_store.upsert_outcomes([_outcome_row(event["id"], 10)])

    assert signal_store.events_due_for_eval() == []


@requires_pg
def test_events_due_for_eval_ignores_inactive(pg_conn, monkeypatch):
    use_pg(monkeypatch, signal_store, pg_conn)
    event = signal_store.upsert_many([_signal_row("k1")], backfilled=False)["added"][0]
    signal_store.close_event(event["id"])

    assert signal_store.events_due_for_eval() == []


@requires_pg
def test_evaluate_due_skips_stock_without_bars(pg_conn, monkeypatch):
    use_pg(monkeypatch, signal_store, pg_conn)
    good = signal_store.upsert_many(
        [_signal_row("good", code="sz.000001")], backfilled=False
    )["added"][0]
    missing = signal_store.upsert_many(
        [_signal_row("missing", code="sz.000002")], backfilled=False
    )["added"][0]

    bars = {
        "sz.000001": _bars([10, 11, 12, 13, 14, 15]),
        "sh.000001": _bars([100] * 6),
    }

    def fake_daily_bars(code, autype="QFQ", start="", end=""):
        return bars.get(code, [])

    monkeypatch.setattr(kl_reader, "daily_bars", fake_daily_bars)

    result = outcome.evaluate_due("2026-12-10")

    assert result["failed"] == [missing["id"]]
    assert result["evaluated"] == 1
    assert result["pending"] == 0
    assert [r["horizon"] for r in signal_store.list_outcomes(good["id"])] == [1, 3]
    assert signal_store.list_outcomes(missing["id"]) == []


@requires_pg
def test_evaluate_due_reads_benchmark_once_per_batch(pg_conn, monkeypatch):
    use_pg(monkeypatch, signal_store, pg_conn)
    signal_store.upsert_many(
        [
            _signal_row("a", code="sz.000001"),
            _signal_row("b", code="sz.000002"),
        ],
        backfilled=False,
    )
    calls: list[str] = []

    def fake_daily_bars(code, autype="QFQ", start="", end=""):
        calls.append(code)
        if code == outcome.DEFAULT_BENCHMARK:
            return _bars([100] * 6)
        return _bars([10, 11, 12, 13, 14, 15])

    monkeypatch.setattr(kl_reader, "daily_bars", fake_daily_bars)

    result = outcome.evaluate_due("2026-12-10")

    assert result["evaluated"] == 2
    assert calls.count(outcome.DEFAULT_BENCHMARK) == 1


@requires_pg
def test_evaluate_due_reads_from_signal_date_for_old_signal(pg_conn, monkeypatch):
    """信号早于 60 日窗口时从信号日附近读起，避免把窗口首根误当入场根。"""
    use_pg(monkeypatch, signal_store, pg_conn)
    signal_store.upsert_many(
        [_signal_row("old", time_key="2026-01-05 15:00")], backfilled=False
    )
    calls: list[tuple[str, str, str]] = []

    def fake_daily_bars(code, autype="QFQ", start="", end=""):
        calls.append((code, start, end))
        return [] if code != outcome.DEFAULT_BENCHMARK else _bars([100] * 6)

    monkeypatch.setattr(kl_reader, "daily_bars", fake_daily_bars)

    outcome.evaluate_due("2026-12-10")

    stock = [call for call in calls if call[0] == "sz.000001"]
    assert stock and stock[0][1] == "2025-12-26"  # 信号日前 10 天
    assert stock[0][2] == "2026-12-10"


def _due_event(event_id: int, time_key: str = "2026-12-01 15:00") -> dict:
    return {
        "id": event_id,
        "kind": "bsp",
        "code": "sz.000001",
        "direction": "buy",
        "time_key": time_key,
        "payload": {},
    }


def _fake_due_store(events: list[dict], calls: list[tuple]):
    """按 events_due_for_eval 的新契约模拟 DB：近期优先 / 历史 keyset。"""

    def fake_due(kind="", before_date=None, after_id=0, limit=2000):
        calls.append((before_date, int(after_id or 0), limit))
        rows = [e for e in events if int(e["id"]) > int(after_id or 0)]
        if before_date:
            rows = [
                e
                for e in rows
                if str(e.get("time_key") or "")[:10] < before_date
            ]
            rows.sort(key=lambda e: int(e["id"]))
        else:
            rows.sort(
                key=lambda e: (str(e.get("time_key") or ""), int(e["id"])),
                reverse=True,
            )
        return rows[:limit]

    return fake_due


def _patch_eval_io(monkeypatch, saved: list[dict], reads: list | None = None):
    def fake_daily_bars(code, autype="QFQ", start="", end=""):
        if reads is not None:
            reads.append((code, start))
        if code == outcome.DEFAULT_BENCHMARK:
            return _bars([100] * 6)
        return _bars([10, 11, 12, 13, 14, 15])

    monkeypatch.setattr(
        outcome.signal_store, "upsert_outcomes", lambda rows: saved.extend(rows)
    )
    monkeypatch.setattr(kl_reader, "daily_bars", fake_daily_bars)


def test_evaluate_due_reaches_history_after_full_recent_page(monkeypatch):
    """2001 个近期部分完成事件不会饿死 5 个历史到期事件（Phase B）。"""
    recent = [_due_event(i) for i in range(1, 2002)]
    history = [
        _due_event(2002 + i, time_key="2026-01-05 15:00") for i in range(5)
    ]
    calls: list[tuple] = []
    saved: list[dict] = []
    reads: list[tuple[str, str]] = []
    monkeypatch.setattr(
        outcome.signal_store,
        "events_due_for_eval",
        _fake_due_store(recent + history, calls),
    )
    _patch_eval_io(monkeypatch, saved, reads)

    result = outcome.evaluate_due("2026-12-10")

    assert result["evaluated"] == 2005
    assert result["failed"] == []
    evaluated_ids = {row["signal_event_id"] for row in saved}
    assert {event["id"] for event in history} <= evaluated_ids
    # 历史阶段确实以 before_date + keyset 发起。
    assert any(before_date for before_date, _, _ in calls)


def test_evaluate_due_history_keyset_pages_without_duplicates(monkeypatch):
    """>2000 条历史事件按 id ASC keyset 推进，两批无重复。"""
    events = [
        _due_event(i, time_key="2026-01-05 15:00") for i in range(1, 2501)
    ]
    calls: list[tuple] = []
    saved: list[dict] = []
    monkeypatch.setattr(
        outcome.signal_store,
        "events_due_for_eval",
        _fake_due_store(events, calls),
    )
    _patch_eval_io(monkeypatch, saved)

    result = outcome.evaluate_due("2026-12-10")

    assert result["evaluated"] == 2500
    evaluated_ids = [row["signal_event_id"] for row in saved]
    assert len(evaluated_ids) == 7500  # 每事件 T+1/T+3/T+5 三期
    assert len(set(evaluated_ids)) == 2500  # 无重复事件
    paged_calls = [
        after_id for before_date, after_id, _ in calls if before_date
    ]
    assert paged_calls[:2] == [0, 2000]
    assert paged_calls == [0, 2000, 2500]


def test_evaluate_due_stops_cleanly_when_budget_exhausted(monkeypatch):
    """近期批评估后预算耗尽：不再发起历史 keyset，已评估结果保留。"""
    recent = [_due_event(i) for i in (1, 2)]
    history = [
        _due_event(3 + i, time_key="2026-01-05 15:00") for i in range(2)
    ]
    calls: list[tuple] = []
    saved: list[dict] = []
    monkeypatch.setattr(
        outcome.signal_store,
        "events_due_for_eval",
        _fake_due_store(recent + history, calls),
    )
    _patch_eval_io(monkeypatch, saved)
    monkeypatch.setattr(outcome, "OUTCOME_EVAL_BUDGET_SECONDS", 900)
    # started=0 → Phase A 检查=0 → Phase B 检查=1000（超预算）。
    ticks = iter([0, 0, 1000])
    monkeypatch.setattr(outcome.time, "monotonic", lambda: next(ticks))

    result = outcome.evaluate_due("2026-12-10")

    assert result["evaluated"] == 2
    assert all(before_date is None for before_date, _, _ in calls)
    assert {row["signal_event_id"] for row in saved} == {1, 2}


@requires_pg
def test_events_due_for_eval_before_date_and_keyset(pg_conn, monkeypatch):
    """before_date 过滤历史；after_id 按 id ASC 推进（不重不漏）。"""
    use_pg(monkeypatch, signal_store, pg_conn)
    old1 = signal_store.upsert_many(
        [_signal_row("old1", time_key="2026-01-05 15:00")], backfilled=False
    )["added"][0]
    old2 = signal_store.upsert_many(
        [_signal_row("old2", time_key="2026-01-06 15:00")], backfilled=False
    )["added"][0]
    recent = signal_store.upsert_many(
        [_signal_row("recent", time_key="2026-12-05 15:00")], backfilled=False
    )["added"][0]

    assert [
        event["id"] for event in signal_store.events_due_for_eval()
    ] == [recent["id"], old2["id"], old1["id"]]

    first = signal_store.events_due_for_eval(
        before_date="2026-11-10", after_id=0, limit=1
    )
    assert [event["id"] for event in first] == [old1["id"]]
    second = signal_store.events_due_for_eval(
        before_date="2026-11-10", after_id=old1["id"], limit=1
    )
    assert [event["id"] for event in second] == [old2["id"]]
    assert signal_store.events_due_for_eval(
        before_date="2026-11-10", after_id=old2["id"], limit=1
    ) == []


@requires_pg
def test_events_due_for_eval_tolerates_blank_time_key(pg_conn, monkeypatch):
    """空 time_key 不得触发 ::date 解析错误；正常历史事件仍返回。"""
    use_pg(monkeypatch, signal_store, pg_conn)
    blank = signal_store.upsert_many(
        [_signal_row("blank", time_key="")], backfilled=False
    )["added"][0]
    normal = signal_store.upsert_many(
        [_signal_row("old", time_key="2026-01-05 15:00")], backfilled=False
    )["added"][0]

    rows = signal_store.events_due_for_eval(before_date="2026-11-10")

    ids = {event["id"] for event in rows}
    assert normal["id"] in ids
    assert blank["id"] in ids  # 空串按 left(...,10) 比较仍 < cutoff
