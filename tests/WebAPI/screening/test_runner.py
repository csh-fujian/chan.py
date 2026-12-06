"""选股运行器契约：无日线跳过、失败落库、硬过滤与落库条数。"""

from __future__ import annotations

import pytest

from WebAPI import pattern_store, stock_store
from WebAPI.screening import factors, runner, screener_store
from WebAPI.signals import signal_store


def _bars(base: float = 10.0, step: float = 1.0, count: int = 12) -> list[dict]:
    out: list[dict] = []
    for i in range(count):
        close = base + step * i
        out.append(
            {
                "date": f"2026-11-{i + 1:02d}",
                "open": close,
                "high": close + 0.5,
                "low": close - 0.5,
                "close": close,
                "volume": 1000.0 + i,
                "turnover": 20_000_000.0,
                "turnover_rate": 1.0,
            }
        )
    return out


def _run(strategy_key: str = "ma_trend", params: dict | None = None) -> dict:
    return {
        "id": 11,
        "strategy_key": strategy_key,
        "params": params if params is not None else {"fast": 2, "mid": 3, "slow": 5},
        "universe": "computed",
        "as_of": "2026-12-05",
        "status": "queued",
        "task_run_id": None,
        "item_count": 0,
        "error": None,
        "created_at": 1,
        "finished_at": None,
    }


def _capture_store(monkeypatch, run: dict):
    written: dict = {}
    finished: dict = {}

    monkeypatch.setattr(screener_store, "get_run", lambda run_id: dict(run))
    # 运行器会先标记 running、再做一次显式 ST 差集；单测默认视为「无 ST」。
    monkeypatch.setattr(screener_store, "set_running", lambda run_id: True)
    monkeypatch.setattr(stock_store, "exclude_st_codes", lambda codes: list(codes))

    def fake_replace(run_id, items):
        written["run_id"] = run_id
        written["items"] = items
        return len(items)

    def fake_finish(run_id, status, item_count, error=None):
        finished.update(
            run_id=run_id,
            status=status,
            item_count=item_count,
            error=error,
        )
        return True

    monkeypatch.setattr(screener_store, "replace_items", fake_replace)
    monkeypatch.setattr(screener_store, "finish_run", fake_finish)
    return written, finished


def test_run_skips_codes_without_bars(monkeypatch):
    monkeypatch.setattr(
        stock_store,
        "list_pool_codes",
        lambda **kwargs: ["sh.600000", "sz.000001", "sh.600002"],
    )
    monkeypatch.setattr(
        factors,
        "load_bars",
        lambda codes, days=60: {
            "sh.600000": _bars(),
            "sz.000001": _bars(step=0.0),
        },
    )
    monkeypatch.setattr(runner, "_load_stock_meta", lambda codes: {})
    monkeypatch.setattr(runner, "_load_industries", lambda codes: {})
    written, finished = _capture_store(monkeypatch, _run())

    result = runner.run_run(11)

    assert written["run_id"] == 11
    assert [item["code"] for item in written["items"]] == ["sh.600000"]
    item = written["items"][0]
    assert item["price"] == pytest.approx(21.0)
    assert item["change_pct"] == pytest.approx(5.0)
    assert item["score"] > 50
    assert finished == {
        "run_id": 11,
        "status": "succeeded",
        "item_count": 1,
        "error": None,
    }
    assert result["status"] == "succeeded"
    assert result["item_count"] == 1
    assert result["skipped"] == 1


def test_run_unknown_strategy_marks_failed_and_raises(monkeypatch):
    written, finished = _capture_store(monkeypatch, _run(strategy_key="nope", params={}))

    with pytest.raises(ValueError, match="未知选股策略"):
        runner.run_run(11)

    assert written == {}
    assert finished["status"] == "failed"
    assert "未知选股策略" in finished["error"]


def test_run_applies_price_filter_from_params(monkeypatch):
    monkeypatch.setattr(
        stock_store,
        "list_pool_codes",
        lambda **kwargs: ["sh.600000"],
    )
    monkeypatch.setattr(factors, "load_bars", lambda codes, days=60: {"sh.600000": _bars()})
    monkeypatch.setattr(runner, "_load_stock_meta", lambda codes: {})
    monkeypatch.setattr(runner, "_load_industries", lambda codes: {})
    written, finished = _capture_store(
        monkeypatch, _run(params={"fast": 2, "mid": 3, "slow": 5, "min_price": 100})
    )

    result = runner.run_run(11)

    assert written["items"] == []
    assert finished["status"] == "succeeded"
    assert finished["item_count"] == 0
    assert result["item_count"] == 0


def test_run_treats_zero_hard_filters_as_unset(monkeypatch):
    """UI 空输入/历史参数里的 0 不应过滤掉全部候选。"""
    monkeypatch.setattr(
        stock_store, "list_pool_codes", lambda **kwargs: ["sh.600000"]
    )
    monkeypatch.setattr(
        factors, "load_bars", lambda codes, days=60: {"sh.600000": _bars()}
    )
    monkeypatch.setattr(runner, "_load_stock_meta", lambda codes: {})
    monkeypatch.setattr(runner, "_load_industries", lambda codes: {})
    written, finished = _capture_store(
        monkeypatch,
        _run(
            params={
                "fast": 2,
                "mid": 3,
                "slow": 5,
                "min_price": 0,
                "max_price": 0,
                "min_mv": 0,
                "min_amount": 0,
            }
        ),
    )

    result = runner.run_run(11)

    assert [item["code"] for item in written["items"]] == ["sh.600000"]
    assert result["item_count"] == 1
    assert finished["status"] == "succeeded"


def test_run_missing_run_raises_without_finish(monkeypatch):
    monkeypatch.setattr(screener_store, "get_run", lambda run_id: None)
    called: list = []
    monkeypatch.setattr(
        screener_store,
        "finish_run",
        lambda *args, **kwargs: called.append(args) or True,
    )

    with pytest.raises(ValueError, match="选股运行不存在"):
        runner.run_run(999)

    assert called == []


def test_run_applies_st_filter_from_store(monkeypatch):
    monkeypatch.setattr(
        stock_store,
        "list_pool_codes",
        lambda **kwargs: ["sh.600000", "sz.000001"],
    )
    monkeypatch.setattr(
        factors,
        "load_bars",
        lambda codes, days=60: {
            "sh.600000": _bars(),
            "sz.000001": _bars(),
        },
    )
    monkeypatch.setattr(runner, "_load_stock_meta", lambda codes: {})
    monkeypatch.setattr(runner, "_load_industries", lambda codes: {})
    written, finished = _capture_store(monkeypatch, _run())
    # 覆盖默认的「无 ST」桩：模拟 600000 被标记为 ST。
    monkeypatch.setattr(
        stock_store, "exclude_st_codes", lambda codes: ["sz.000001"]
    )

    runner.run_run(11)

    assert [item["code"] for item in written["items"]] == ["sz.000001"]
    assert finished["status"] == "succeeded"


def test_run_loads_deeper_bars_for_long_slow(monkeypatch):
    monkeypatch.setattr(
        stock_store, "list_pool_codes", lambda **kwargs: ["sh.600000"]
    )
    seen: dict = {}

    def fake_load(codes, days=60):
        seen["days"] = days
        return {"sh.600000": _bars(count=110)}

    monkeypatch.setattr(factors, "load_bars", fake_load)
    monkeypatch.setattr(runner, "_load_stock_meta", lambda codes: {})
    monkeypatch.setattr(runner, "_load_industries", lambda codes: {})
    written, finished = _capture_store(
        monkeypatch,
        _run(params={"fast": 5, "mid": 20, "slow": 100}),
    )

    result = runner.run_run(11)

    # ma_trend 需要 slow+5 根；运行器应按 max(fast, mid, slow)+10 加深回看。
    assert seen["days"] == 110
    assert result["item_count"] == 1
    assert [item["code"] for item in written["items"]] == ["sh.600000"]
    assert finished["status"] == "succeeded"


def test_bars_days_also_covers_fast_and_mid():
    # fast 比 slow 大时也必须取够，否则 MA_fast 恒为 None。
    assert runner._bars_days(
        "ma_trend", {"fast": 120, "mid": 10, "slow": 20}
    ) == 130
    assert runner._bars_days("volume_breakout", {"lookback": 55}) == 65


def test_signal_strategies_intersect_with_universe(monkeypatch):
    """信号策略只返回股票池（ctx.codes）内的代码，池外交集由运行器完成。"""

    def fake_query(**kwargs):
        return {
            "items": [
                {
                    "code": "sh.600000",
                    "pattern_type": "w_bottom",
                    "score": 80,
                    "detail": {"predict": {"outcome": "pending"}},
                },
                {
                    "code": "sz.999999",
                    "pattern_type": "w_bottom",
                    "score": 80,
                    "detail": {"predict": {"outcome": "pending"}},
                },
            ],
            "total": 2,
        }

    monkeypatch.setattr(pattern_store, "query_patterns", fake_query)

    signals = runner._load_signals(
        "pattern_pending", {}, "2026-12-05", ["sh.600000"]
    )

    assert [row["code"] for row in signals["pattern"]] == ["sh.600000"]


def test_bsp_signals_convert_days_to_date_from(monkeypatch):
    """bsp_fresh.days 由运行器换算成 date_from（as_of - days）。"""
    captured: dict = {}

    def fake_list_events(**kwargs):
        captured.update(kwargs)
        return {"items": [], "total": 0}

    monkeypatch.setattr(signal_store, "list_events", fake_list_events)

    runner._load_bsp_signals({"days": 5}, "2026-12-05", {"sh.600000"})

    assert captured["kind"] == "bsp"
    assert captured["status"] == "active"
    assert captured["date_from"] == "2026-11-30"


def test_bsp_signals_clamp_days_to_60(monkeypatch):
    """超大 days 夹取到 60，避免 timedelta 溢出。"""
    captured: dict = {}
    monkeypatch.setattr(
        signal_store,
        "list_events",
        lambda **kwargs: captured.update(kwargs) or {"items": [], "total": 0},
    )

    runner._load_bsp_signals({"days": 10_000}, "2026-12-05", {"sh.600000"})

    assert captured["date_from"] == "2026-10-06"


def test_run_marks_running_before_reading_run(monkeypatch):
    events: list = []
    monkeypatch.setattr(
        screener_store,
        "set_running",
        lambda run_id: events.append(("running", run_id)) or True,
    )
    monkeypatch.setattr(
        screener_store,
        "get_run",
        lambda run_id: events.append(("get", run_id)) or dict(_run()),
    )
    monkeypatch.setattr(stock_store, "exclude_st_codes", lambda codes: list(codes))
    monkeypatch.setattr(
        stock_store, "list_pool_codes", lambda **kwargs: []
    )
    monkeypatch.setattr(screener_store, "replace_items", lambda *a: 0)
    monkeypatch.setattr(
        screener_store, "finish_run", lambda *a, **k: True
    )

    runner.run_run(11)

    assert events[:2] == [("running", 11), ("get", 11)]
