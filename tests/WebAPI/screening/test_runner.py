"""选股运行器契约：无日线跳过、失败落库、硬过滤与落库条数。"""

from __future__ import annotations

import pytest

from WebAPI import pattern_store, stock_store
from WebAPI.predictions import prediction_store
from WebAPI.screening import factors, runner, screener_store
from WebAPI.screening.strategies import StrategySpec
from WebAPI.signals import kl_reader, signal_store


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


# ---------------------------------------------------------------- Phase 5 Task 5.1


def _probe_spec(requires, evaluate=None, key="probe"):
    return StrategySpec(
        key=key,
        name="probe",
        description="probe",
        params_schema=[],
        evaluate=evaluate or (lambda ctx, params=None: []),
        requires=list(requires),
    )


def _stub_probe_run(monkeypatch, spec):
    monkeypatch.setitem(runner.STRATEGIES, spec.key, spec)
    monkeypatch.setattr(
        stock_store, "list_pool_codes", lambda **kwargs: ["sh.600000"]
    )
    monkeypatch.setattr(
        factors,
        "load_bars",
        lambda codes, days=60: {"sh.600000": _bars()},
    )
    monkeypatch.setattr(runner, "_load_stock_meta", lambda codes: {})
    monkeypatch.setattr(runner, "_load_industries", lambda codes: {})
    return _capture_store(monkeypatch, _run(strategy_key=spec.key))


def test_requires_drives_prefetch_into_context(monkeypatch):
    seen: dict = {}

    def evaluate(ctx, params=None):
        seen.update(
            {
                name: getattr(ctx, name)
                for name in ("money_flow", "sectors", "sentiment", "factors")
            }
        )
        return []

    spec = _probe_spec(["money_flow"], evaluate)
    monkeypatch.setattr(
        runner,
        "_prefetch_money_flow",
        lambda codes, as_of: {"sh.600000": {"main_net": 1.0}},
    )
    monkeypatch.setattr(
        runner, "_prefetch_sentiment", lambda as_of: {"cycle": "发酵"}
    )
    _stub_probe_run(monkeypatch, spec)

    runner.run_run(11)

    assert seen["money_flow"] == {"sh.600000": {"main_net": 1.0}}
    # 未声明的轴不预取，保持 None。
    assert seen["sectors"] is None
    assert seen["sentiment"] is None
    assert seen["factors"] is None


def test_undeclared_data_is_not_prefetched(monkeypatch):
    called: list[str] = []

    def boom(name):
        def _fetcher(*args, **kwargs):
            called.append(name)
            raise AssertionError(f"{name} 不应被预取")

        return _fetcher

    for name in ("money_flow", "sectors", "sentiment", "factors"):
        monkeypatch.setattr(runner, f"_prefetch_{name}", boom(name))
    _stub_probe_run(monkeypatch, _probe_spec([], key="probe-none"))

    runner.run_run(11)

    assert called == []


def test_prefetch_failure_leaves_none_and_run_succeeds(monkeypatch):
    seen: dict = {}

    def evaluate(ctx, params=None):
        seen["money_flow"] = ctx.money_flow
        seen["sectors"] = ctx.sectors
        return []

    def fail(*args, **kwargs):
        raise RuntimeError("数据库不可用")

    monkeypatch.setattr(runner, "_prefetch_money_flow", fail)
    monkeypatch.setattr(
        runner, "_prefetch_sectors", lambda codes, as_of: {"sh.600000": {}}
    )
    written, finished = _stub_probe_run(
        monkeypatch, _probe_spec(["money_flow", "sectors"], evaluate, key="probe-fail")
    )

    result = runner.run_run(11)

    assert seen["money_flow"] is None
    assert seen["sectors"] == {"sh.600000": {}}
    assert finished["status"] == "succeeded"
    assert result["status"] == "succeeded"


def test_load_signals_is_declarative_and_matches_legacy_keys(monkeypatch):
    monkeypatch.setattr(
        runner, "_load_bsp_signals", lambda params, as_of, code_set: [{"code": "a"}]
    )
    monkeypatch.setattr(
        runner, "_load_pattern_signals", lambda code_set: [{"code": "b"}]
    )
    monkeypatch.setattr(
        runner,
        "_load_strategy_signals",
        lambda params, code_set: [{"code": "c"}],
    )
    codes = ["sh.600000"]

    assert runner._load_signals("bsp_fresh", {}, "2026-12-05", codes) == {
        "bsp": [{"code": "a"}]
    }
    assert runner._load_signals("pattern_pending", {}, "2026-12-05", codes) == {
        "pattern": [{"code": "b"}]
    }
    assert runner._load_signals("strategy_active", {}, "2026-12-05", codes) == {
        "strategy": [{"code": "c"}]
    }
    assert runner._load_signals("ma_trend", {}, "2026-12-05", codes) == {}


# ---------------------------------------------------------------- Phase 5 Task 5.2


def _bars_with_turnover(code_turnover: dict[str, float | None]) -> dict:
    out = {}
    for code, turnover in code_turnover.items():
        bar = {
            "date": "2026-12-05",
            "open": 10.0,
            "high": 11.0,
            "low": 9.0,
            "close": 10.5,
            "volume": 1000.0,
            "turnover": turnover,
            "turnover_rate": 1.0,
        }
        out[code] = [bar]
    return out


def _patch_universe(monkeypatch, turnovers, mvs=None, codes=None):
    pool = list(codes or turnovers.keys())
    monkeypatch.setattr(
        stock_store, "list_pool_codes", lambda **kwargs: pool
    )
    monkeypatch.setattr(
        factors,
        "load_bars",
        lambda codes, days=60: _bars_with_turnover(
            {code: turnovers[code] for code in codes if code in turnovers}
        ),
    )
    monkeypatch.setattr(
        runner,
        "_load_stock_meta",
        lambda codes: {
            code: {"total_mv": (mvs or {}).get(code)} for code in codes
        },
    )


def test_liquidity_order_sorts_by_turnover_desc(monkeypatch):
    monkeypatch.delenv("SCREENING_UNIVERSE_ORDER", raising=False)
    _patch_universe(
        monkeypatch,
        {"sh.600001": 1e8, "sh.600002": 3e8, "sh.600003": 2e8},
        {"sh.600001": 100.0, "sh.600002": 50.0, "sh.600003": 80.0},
    )

    codes, bars, skipped = runner._universe(10)

    assert codes == ["sh.600002", "sh.600003", "sh.600001"]
    assert skipped == 0
    assert set(bars) == set(codes)


def test_liquidity_order_breaks_ties_by_total_mv_then_code(monkeypatch):
    monkeypatch.delenv("SCREENING_UNIVERSE_ORDER", raising=False)
    _patch_universe(
        monkeypatch,
        {"sh.600002": 1e8, "sh.600001": 1e8},
        {"sh.600001": 10.0, "sh.600002": 20.0},
    )

    codes, _, _ = runner._universe(10)

    assert codes == ["sh.600002", "sh.600001"]


def test_code_order_preserves_legacy_behavior(monkeypatch):
    monkeypatch.setenv("SCREENING_UNIVERSE_ORDER", "code")
    _patch_universe(
        monkeypatch,
        {"sh.600003": 9e8, "sh.600001": 1e8, "sh.600002": 5e8},
        codes=["sh.600001", "sh.600002", "sh.600003"],
    )

    codes, _, _ = runner._universe(10)

    assert codes == ["sh.600001", "sh.600002", "sh.600003"]


def test_missing_turnover_sorts_last(monkeypatch):
    monkeypatch.delenv("SCREENING_UNIVERSE_ORDER", raising=False)
    _patch_universe(
        monkeypatch,
        {"sh.600001": None, "sh.600002": 1e8},
        {"sh.600001": 999.0, "sh.600002": 1.0},
    )

    codes, _, _ = runner._universe(10)

    # turnover 缺失的票即使市值最大也排最后。
    assert codes == ["sh.600002", "sh.600001"]


def test_pg_down_falls_back_to_turnover_only(monkeypatch):
    monkeypatch.delenv("SCREENING_UNIVERSE_ORDER", raising=False)
    _patch_universe(
        monkeypatch,
        {"sh.600002": 1e8, "sh.600001": 3e8},
    )
    monkeypatch.setattr(runner, "_load_stock_meta", lambda codes: {})

    codes, _, _ = runner._universe(10)

    assert codes == ["sh.600001", "sh.600002"]


def test_limit_still_applies_after_sorting(monkeypatch):
    monkeypatch.delenv("SCREENING_UNIVERSE_ORDER", raising=False)
    _patch_universe(
        monkeypatch,
        {
            "sh.600001": 1e8,
            "sh.600002": 3e8,
            "sh.600003": 2e8,
        },
    )

    codes, bars, _ = runner._universe(2)

    assert codes == ["sh.600002", "sh.600003"]
    assert set(bars) == set(codes)


# ---------------------------------------------------------------- Phase 5 Task 5.4


def test_multi_axis_run_persists_stock_picks(monkeypatch):
    captured: dict = {}

    def evaluate(ctx, params=None):
        return [
            {
                "code": "sh.600000",
                "score": 88.0,
                "reasons": ["结构：二买（评级 88）", "资金 12/20", "五轴数据齐备"],
                "signal_event_id": 9,
                "stop": 9.0,
                "target": 12.0,
                "time_key": "2026-12-05 15:00",
                "axes": {"structure": 40.0},
            }
        ]

    spec = _probe_spec([], evaluate, key="multi_axis")
    _stub_probe_run(monkeypatch, spec)

    from WebAPI.predictions import stock_pick

    monkeypatch.setattr(
        stock_pick,
        "persist_stock_picks",
        lambda items, as_of: captured.update(items=items, as_of=as_of) or len(items),
    )

    runner.run_run(11)

    assert captured["as_of"] == "2026-12-05"
    assert captured["items"][0]["code"] == "sh.600000"
    assert captured["items"][0]["stop"] == 9.0


# ---------------------------------------------------------------- Phase 5 Task 5.1（板块轴）


def test_prefetch_sectors_uses_sector_map_and_mainline(monkeypatch):
    monkeypatch.setattr(
        stock_store,
        "list_sector_memberships",
        lambda codes, limit=3: {
            "sh.600000": [
                {"sector_type": "gn", "sector_code": "BK1", "sector_name": "甲"}
            ]
        },
    )
    monkeypatch.setattr(
        kl_reader,
        "sector_daily",
        lambda as_of: [
            {"sector_code": "BK1", "sector_name": "甲", "net_inflow": 10.0},
            {"sector_code": "BK2", "sector_name": "乙", "net_inflow": 5.0},
        ],
    )
    monkeypatch.setattr(
        prediction_store,
        "list_events",
        lambda **kwargs: {
            "items": [{"target_key": "BK1", "verdict": "主线"}]
        },
    )

    result = runner._prefetch_sectors(["sh.600000"], "2026-12-11")

    assert result == {
        "sh.600000": {
            "is_mainline": True,
            "trend_aligned": None,
            "rank_pct": 0.0,
        }
    }


def test_prefetch_sectors_falls_back_to_industry_name(monkeypatch):
    monkeypatch.setattr(
        stock_store, "list_sector_memberships", lambda codes, limit=3: {}
    )
    monkeypatch.setattr(
        runner,
        "_load_industries",
        lambda codes: {},
    )
    monkeypatch.setattr(
        "WebAPI.bsp_store.get_industries_for_codes",
        lambda codes, limit=3: {"sh.600000": ["甲"]},
    )
    monkeypatch.setattr(
        kl_reader,
        "sector_daily",
        lambda as_of: [
            {"sector_code": "BK1", "sector_name": "甲", "net_inflow": 10.0}
        ],
    )
    monkeypatch.setattr(
        prediction_store, "list_events", lambda **kwargs: {"items": []}
    )

    result = runner._prefetch_sectors(["sh.600000"], "2026-12-11")

    assert result["sh.600000"]["is_mainline"] is None
    assert result["sh.600000"]["rank_pct"] == 0.0


def test_load_industries_filters_out_sector_map_rows(monkeypatch):
    """``_load_industries`` 必须只取 akshare 旧行（钉住 C2 漏项）。

    Phase 2 起 sector_map 写入 sw1/sw2/gn/csrc/region 多类型归属且 ``rank`` 同为
    0，不过滤时这些行在 ``ORDER BY code, rank`` 下排到 akshare 行之前，选股结果
    的前 3 个行业名被整批顶掉。
    """
    executed: list[str] = []

    class _Cursor:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def execute(self, sql, params=None):
            executed.append(sql)

        def fetchall(self):
            return [("sh.600000", "银行")]

    class _Conn:
        def cursor(self):
            return _Cursor()

        def close(self):
            pass

    monkeypatch.setattr(screener_store, "_get_pg_conn", lambda: _Conn())

    result = runner._load_industries(["sh.600000"])

    assert result == {"sh.600000": ["银行"]}
    assert len(executed) == 1
    assert "sector_type IS NULL" in executed[0], executed[0]


def test_multi_axis_min_score_is_not_pushed_as_bsp_grade(monkeypatch):
    """multi_axis 的 min_score 是总分门槛，不得当成 BSP 评级下推。"""
    captured: dict = {}
    monkeypatch.setattr(
        signal_store,
        "list_events",
        lambda **kwargs: captured.update(kwargs) or {"items": [], "total": 0},
    )

    runner._load_signals(
        runner.STRATEGIES["multi_axis"],
        {"min_score": 60, "bsp_days": 10},
        "2026-12-05",
        ["sh.600000"],
    )

    assert "min_score" not in captured
    assert captured["date_from"] == "2026-11-25"


def test_bsp_fresh_still_pushes_grade_min_score(monkeypatch):
    captured: dict = {}
    monkeypatch.setattr(
        signal_store,
        "list_events",
        lambda **kwargs: captured.update(kwargs) or {"items": [], "total": 0},
    )

    runner._load_signals(
        "bsp_fresh", {"min_score": 60}, "2026-12-05", ["sh.600000"]
    )

    assert captured["min_score"] == 60
