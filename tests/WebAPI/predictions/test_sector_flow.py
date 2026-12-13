# -*- coding: utf-8 -*-
"""板块资金方向与持续性判定契约（Phase 3 Task 3.4）。

纯函数用显式行/序列驱动，不触网、不连 PG；PG 落账用例走 ``pg_conn`` 夹具
（无 ``TEST_PG_DSN`` 时跳过）。
"""

from __future__ import annotations

from tests.conftest import use_pg
from WebAPI.predictions import prediction_store, sector_flow


def _row(**over) -> dict:
    row = {
        "trade_date": "2026-12-11",
        "sector_type": "concept",
        "sector_code": "BK0001",
        "sector_name": "测试概念",
        "change_pct": 1.2,
        "net_inflow": 1.0e8,
        "net_inflow_rate": 1.5,
    }
    row.update(over)
    return row


def _history(*rows: dict) -> list[dict]:
    return list(rows)


# ---------------------------------------------------------------------------
# 方向 / 连续天数 / 集中度 / 背离
# ---------------------------------------------------------------------------


def test_direction_from_net_inflow_sign():
    assert sector_flow.direction_of(_row(net_inflow=1.0)) == sector_flow.VERDICT_INFLOW
    assert sector_flow.direction_of(_row(net_inflow=-1.0)) == sector_flow.VERDICT_OUTFLOW
    assert sector_flow.direction_of(_row(net_inflow=0)) is None
    assert sector_flow.direction_of(_row(net_inflow=None)) is None
    assert sector_flow.direction_of(_row()) == sector_flow.VERDICT_INFLOW


def test_direction_missing_makes_verdict_unclear():
    prediction = sector_flow.compute_sector_flow(
        "2026-12-11", _row(net_inflow=None), _history(_row(net_inflow=None))
    )

    assert prediction["verdict"] == sector_flow.VERDICT_UNCLEAR
    assert prediction["axes_json"]["direction"] is None


def test_streak_none_when_history_insufficient():
    today = _row()
    prediction = sector_flow.compute_sector_flow("2026-12-11", today, [today])

    assert prediction["axes_json"]["streak_days"] is None
    assert prediction["axes_json"]["streak_capped"] is False


def test_streak_counts_consecutive_inflow_days():
    history = _history(
        _row(trade_date="2026-12-08", net_inflow=1.0),
        _row(trade_date="2026-12-09", net_inflow=2.0),
        _row(trade_date="2026-12-10", net_inflow=3.0),
    )
    today = _row(net_inflow=4.0)
    prediction = sector_flow.compute_sector_flow(
        "2026-12-11", today, history + [today]
    )

    axes = prediction["axes_json"]
    assert axes["streak_days"] == 4
    # 一直正到窗口起点：真实天数可能更长，如实标 capped
    assert axes["streak_capped"] is True


def test_streak_zero_when_today_outflow():
    history = _history(
        _row(trade_date="2026-12-09", net_inflow=1.0),
        _row(trade_date="2026-12-10", net_inflow=2.0),
    )
    today = _row(net_inflow=-1.0)
    prediction = sector_flow.compute_sector_flow(
        "2026-12-11", today, history + [today]
    )

    assert prediction["axes_json"]["streak_days"] == 0


def test_streak_stops_at_outflow_day():
    history = _history(
        _row(trade_date="2026-12-08", net_inflow=1.0),
        _row(trade_date="2026-12-09", net_inflow=-1.0),
        _row(trade_date="2026-12-10", net_inflow=2.0),
    )
    today = _row(net_inflow=3.0)
    prediction = sector_flow.compute_sector_flow(
        "2026-12-11", today, history + [today]
    )

    assert prediction["axes_json"]["streak_days"] == 2
    assert prediction["axes_json"]["streak_capped"] is False


def test_concentration_ratio_and_zero_denominator():
    rows = [_row(net_inflow=10.0), _row(sector_code="BK0002", net_inflow=-5.0)]

    assert sector_flow.concentration(rows, top_n=1) == 10.0 / 15.0
    assert sector_flow.concentration(
        [_row(net_inflow=0.0), _row(net_inflow=0.0)], top_n=1
    ) is None
    assert sector_flow.concentration(
        [_row(net_inflow=None), _row(net_inflow=None)], top_n=1
    ) is None


def test_divergence_none_without_constituents():
    assert sector_flow.main_retail_divergence(None) is None
    assert sector_flow.main_retail_divergence([]) is None
    assert sector_flow.main_retail_divergence(
        [{"main_net_inflow": None, "retail_net_inflow": 1.0}]
    ) is None


def test_divergence_ratio_with_members():
    members = [
        {"main_net_inflow": 10.0, "retail_net_inflow": -5.0},
        {"main_net_inflow": 3.0, "retail_net_inflow": -1.0},
        {"main_net_inflow": -1.0, "retail_net_inflow": 2.0},
        {"main_net_inflow": 1.0, "retail_net_inflow": None},
    ]

    # 4 行里 3 行有效、2 行「主力流入+散户流出」→ 2/3
    assert sector_flow.main_retail_divergence(members) == 2 / 3


def test_divergence_none_with_too_few_members():
    """1~2 只成分股的「占比」没有板块含义 → None（B1 阈值）。"""
    two = [
        {"main_net_inflow": 10.0, "retail_net_inflow": -5.0},
        {"main_net_inflow": 3.0, "retail_net_inflow": -1.0},
    ]

    assert sector_flow.main_retail_divergence(two) is None
    assert sector_flow.main_retail_divergence(two, min_members=2) == 1.0


def test_row_keeps_none_divergence():
    prediction = sector_flow.compute_sector_flow(
        "2026-12-11", _row(), [_row()], concentration_value=0.4
    )

    assert prediction["axes_json"]["main_retail_divergence"] is None
    assert prediction["axes_json"]["concentration"] == 0.4
    assert prediction["axes_json"]["group_concentration"] == 0.4
    assert prediction["axes_json"]["concentration_scope"] == "sector_type"
    assert prediction["axes_json"]["rank_scope"] == "sector_type"
    assert prediction["dedup_key"] == "sector_flow:sector:BK0001:2026-12-11"
    assert prediction["target_type"] == "sector"
    assert prediction["evidence_json"]["members_available"] is False


def test_score_none_with_short_history_and_percentile_later():
    today = _row(net_inflow_rate=2.0)
    assert sector_flow.compute_sector_flow(
        "2026-12-11", today, [today]
    )["score"] is None

    history = [
        _row(trade_date=f"2026-12-{day:02d}", net_inflow_rate=float(day))
        for day in range(1, 11)
    ]
    prediction = sector_flow.compute_sector_flow(
        "2026-12-11",
        _row(net_inflow_rate=11.0),
        history + [_row(net_inflow_rate=11.0)],
    )
    assert prediction["score"] == 100


# ---------------------------------------------------------------------------
# 读取失败不写状态行 / 一板块一行 / 不逐股发请求
# ---------------------------------------------------------------------------


def _patch_reader(monkeypatch, today_rows: list[dict], history_rows=None):
    """当日走 ``sector_daily``，历史走**一次** ``sector_daily_range``（review m5）。"""
    history_rows = history_rows or {}
    calls: list = []

    def fake_sector_daily(day, sector_type=None):
        if day == "2026-12-11":
            return today_rows
        raise AssertionError("历史不应逐日调用 sector_daily（应走区间查询）")

    def fake_range(start, end, sector_type=None):
        calls.append((start, end))
        rows: list[dict] = []
        for items in history_rows.values():
            rows.extend(items)
        return rows

    monkeypatch.setattr(sector_flow.kl_reader, "sector_daily", fake_sector_daily)
    monkeypatch.setattr(sector_flow.kl_reader, "sector_daily_range", fake_range)
    # 成分股/资金流默认空：不让单测读生产 DuckDB 或 PG。
    monkeypatch.setattr(
        sector_flow.kl_reader, "money_flow_snapshot", lambda codes, day: {}
    )
    monkeypatch.setattr(
        "WebAPI.stock_store.get_codes_by_industry_names",
        lambda names, sector_type=None: {},
    )
    return calls


def test_upstream_failure_writes_nothing(monkeypatch):
    calls: list = []
    _patch_reader(monkeypatch, [])
    monkeypatch.setattr(
        sector_flow.prediction_store,
        "upsert_kind",
        lambda rows, kind: calls.append((rows, kind)),
    )

    out = sector_flow.judge_and_persist("2026-12-11")

    assert out["persisted"] == 0
    assert calls == []


def test_judge_writes_one_row_per_sector_even_without_divergence(monkeypatch):
    captured: list = []
    rows = [_row(net_inflow=10.0), _row(sector_code="BK0002", net_inflow=-5.0)]
    _patch_reader(monkeypatch, rows)
    monkeypatch.setattr(
        sector_flow.prediction_store,
        "upsert_kind",
        lambda predictions, kind: captured.append((predictions, kind))
        or {"added": [{}] * len(predictions), "updated": 0, "persisted": True},
    )

    out = sector_flow.judge_and_persist("2026-12-11")

    assert out["persisted"] == 2
    assert len(captured) == 1
    predictions, kind = captured[0]
    assert kind == sector_flow.KIND
    assert [item["target_key"] for item in predictions] == ["BK0001", "BK0002"]
    assert all(
        item["axes_json"]["main_retail_divergence"] is None for item in predictions
    )
    # 集中度按 sector_type 分组：同一组 10/(-5) → 10/15
    assert predictions[0]["axes_json"]["concentration"] == 10.0 / 15.0


def test_rank_change_from_previous_day(monkeypatch):
    captured: list = []
    today = [_row(net_inflow=1.0), _row(sector_code="BK0002", net_inflow=2.0)]
    yesterday = {"2026-12-10": [
        _row(trade_date="2026-12-10", net_inflow=3.0),
        _row(trade_date="2026-12-10", sector_code="BK0002", net_inflow=1.0),
    ]}
    _patch_reader(monkeypatch, today, yesterday)
    monkeypatch.setattr(
        sector_flow.prediction_store,
        "upsert_kind",
        lambda predictions, kind: captured.append(predictions)
        or {"added": [], "updated": len(predictions), "persisted": True},
    )

    sector_flow.judge_and_persist("2026-12-11")

    axes = {item["target_key"]: item["axes_json"] for item in captured[0]}
    # BK0002 昨日第 2、今日第 1 → 排名上升 1
    assert axes["BK0002"]["rank_today"] == 1
    assert axes["BK0002"]["rank_prev"] == 2
    assert axes["BK0002"]["rank_change"] == 1
    assert axes["BK0001"]["rank_change"] == -1


def test_history_loaded_with_single_range_query(monkeypatch):
    """历史序列用一次区间查询（review m5），不逐日新建连接。"""
    calls = _patch_reader(
        monkeypatch,
        [_row()],
        {"2026-12-10": [_row(trade_date="2026-12-10", net_inflow=1.0)]},
    )
    monkeypatch.setattr(
        sector_flow.prediction_store,
        "upsert_kind",
        lambda predictions, kind: {"added": [], "updated": 1, "persisted": True},
    )

    out = sector_flow.judge_and_persist("2026-12-11")

    assert out["persisted"] == 1
    assert len(calls) == 1


def test_rank_is_per_sector_type(monkeypatch):
    """排名与集中度同口径（review m4）：行业组内第 1 不等于全池第 1。"""
    captured: list = []
    today = [
        _row(net_inflow=10.0),
        _row(sector_code="BK0002", net_inflow=20.0),
        _row(sector_code="BK0100", sector_type="csrc_industry", net_inflow=0.5),
    ]
    _patch_reader(monkeypatch, today)
    monkeypatch.setattr(
        sector_flow.prediction_store,
        "upsert_kind",
        lambda predictions, kind: captured.append(predictions)
        or {"added": [], "updated": len(predictions), "persisted": True},
    )

    sector_flow.judge_and_persist("2026-12-11")

    axes = {item["target_key"]: item["axes_json"] for item in captured[0]}
    assert axes["BK0002"]["rank_today"] == 1  # concept 组内
    assert axes["BK0001"]["rank_today"] == 2
    # 行业组只有 1 个板块：全池排第 3，但组内第 1
    assert axes["BK0100"]["rank_today"] == 1


def test_same_day_rerun_reports_unchanged(monkeypatch):
    """同日重跑内容未变：upsert 成功但 added/updated 为 0，用 unchanged 表示。"""
    _patch_reader(monkeypatch, [_row()])
    monkeypatch.setattr(
        sector_flow.prediction_store,
        "upsert_kind",
        lambda predictions, kind: {"added": [], "updated": 0, "persisted": True},
    )

    out = sector_flow.judge_and_persist("2026-12-11")

    assert out == {"persisted": 0, "skipped": 0, "unchanged": 1, "backfilled": False}


def test_members_resolved_by_industry_name(monkeypatch):
    """B1：板块名能对上 ``stock_industry`` 时，实算主力散户背离并记覆盖度。"""
    captured: list = []
    _patch_reader(monkeypatch, [_row(sector_name="银行")])
    monkeypatch.setattr(
        "WebAPI.stock_store.get_codes_by_industry_names",
        lambda names, sector_type=None: {
            "银行": ["sh.600000", "sh.600036", "sh.600016"]
        },
    )
    monkeypatch.setattr(
        sector_flow.kl_reader,
        "money_flow_snapshot",
        lambda codes, day: {
            "sh.600000": {"main_net_inflow": 10.0, "retail_net_inflow": -5.0},
            "sh.600036": {"main_net_inflow": 3.0, "retail_net_inflow": -1.0},
            "sh.600016": {"main_net_inflow": -1.0, "retail_net_inflow": 2.0},
        },
    )
    monkeypatch.setattr(
        sector_flow.prediction_store,
        "upsert_kind",
        lambda predictions, kind: captured.append(predictions)
        or {"added": [], "updated": len(predictions), "persisted": True},
    )

    sector_flow.judge_and_persist("2026-12-11")

    axes = captured[0][0]["axes_json"]
    evidence = captured[0][0]["evidence_json"]
    assert axes["main_retail_divergence"] == 2 / 3
    assert evidence["members_available"] is True
    assert evidence["members_count"] == 3
    assert evidence["members_coverage"] == {
        "boards": 1,
        "covered": 1,
        "codes": 3,
        "flow_rows": 3,
    }


def test_members_unresolved_still_writes_row(monkeypatch):
    """B1：映射/资金流都拿不到时 divergence 为 None，但板块行照写。"""
    captured: list = []
    _patch_reader(monkeypatch, [_row(sector_name="无法匹配的板块")])
    monkeypatch.setattr(
        sector_flow.prediction_store,
        "upsert_kind",
        lambda predictions, kind: captured.append(predictions)
        or {"added": [], "updated": 1, "persisted": True},
    )

    out = sector_flow.judge_and_persist("2026-12-11")

    assert out["persisted"] == 1
    assert captured[0][0]["axes_json"]["main_retail_divergence"] is None
    assert captured[0][0]["evidence_json"]["members_available"] is False


def test_stock_store_codes_by_industry_names_prefers_typed(monkeypatch):
    """映射口径：同名时 ``sector_type`` 命中的行优先，别的类型不冒充回退。"""
    from unittest.mock import MagicMock

    from WebAPI import stock_store

    conn = MagicMock()
    cur = MagicMock()
    conn.cursor.return_value.__enter__.return_value = cur
    cur.fetchall.return_value = [
        ("银行", "sh.600000", None),
        ("银行", "sh.600036", "gn"),
        ("证券", "sh.600030", "sw1"),
        ("证券", "sh.601211", None),
    ]
    monkeypatch.setattr(stock_store, "_get_pg_conn", lambda: conn)

    out = stock_store.get_codes_by_industry_names(["银行", "证券"], "gn")

    # 类型化行在前、历史行补充（同名合并不覆盖）
    assert out == {"银行": ["sh.600036", "sh.600000"], "证券": ["sh.601211"]}


def test_stock_store_codes_by_industry_names_pg_down(monkeypatch):
    from WebAPI import stock_store

    monkeypatch.setattr(stock_store, "_get_pg_conn", lambda: None)

    assert stock_store.get_codes_by_industry_names(["银行"], "gn") == {}


def test_no_per_stock_http_calls(monkeypatch):
    """聚合只用已落库数据：一次都不能调用麦蕊客户端。"""
    from ChanAnalyse.DataAPI import mairui_client

    def _boom(self, *args, **kwargs):
        raise AssertionError("板块判定不得逐股发 HTTP 请求")

    monkeypatch.setattr(mairui_client.MairuiClient, "get", _boom)
    _patch_reader(monkeypatch, [_row()])
    monkeypatch.setattr(
        sector_flow.prediction_store,
        "upsert_kind",
        lambda predictions, kind: {"added": [], "updated": 1, "persisted": True},
    )

    out = sector_flow.judge_and_persist("2026-12-11")

    assert out["persisted"] == 1


def test_pg_writes_sector_rows(pg_conn, monkeypatch):
    use_pg(monkeypatch, prediction_store, pg_conn)
    _patch_reader(monkeypatch, [_row()])

    out = sector_flow.judge_and_persist("2026-12-11")

    assert out["persisted"] == 1
    assert out["backfilled"] is True
    with pg_conn.cursor() as cur:
        cur.execute(
            "SELECT kind, target_type, target_key, verdict, axes_json "
            "FROM prediction_event"
        )
        kind, target_type, target_key, verdict, axes = cur.fetchone()
    assert (kind, target_type, target_key) == ("sector_flow", "sector", "BK0001")
    assert verdict == sector_flow.VERDICT_INFLOW
    assert axes["streak_days"] is None


def test_stock_store_matches_mairui_full_path_leaf(monkeypatch):
    """mairui 的 industry_name 是完整路径：按最后一个 - 之后的叶子名匹配。"""
    from unittest.mock import MagicMock

    from WebAPI import stock_store

    conn = MagicMock()
    cur = MagicMock()
    conn.cursor.return_value.__enter__.return_value = cur
    cur.fetchall.return_value = [
        ("A股-概念板块-贬值受益", "sh.600000", "gn"),
        ("A股-概念板块-贬值受益", "sz.000001", "gn"),
        ("A股-概念板块-其他概念", "sh.600519", "gn"),
    ]
    monkeypatch.setattr(stock_store, "_get_pg_conn", lambda: conn)

    out = stock_store.get_codes_by_industry_names(["贬值受益"], "gn")

    assert out == {"贬值受益": ["sh.600000", "sz.000001"]}
