"""买卖点独立上下文轴（Phase 5 Task 5.5）测试。

覆盖面：
- 纯函数：三轴 0~30、缺失记 ``None`` 不写 0、单轴上限之和 = 30；
- 🔴 护栏：同批样本加轴前后 ``score/grade/advice/blocked_by`` 逐字一致；
- 🔴 护栏：``config_fingerprint.LADDER_SCHEMA_VERSION`` 未 bump；
- 落库：``_ensure_tables`` 幂等补两列、14 元组写入、``query_bsp`` 透传、
  存量行保持 NULL；
- 接线：``_context_inputs`` 当前为桩（三轴 None），异常只影响 context 两列。

PG 用例需要 ``TEST_PG_DSN``，未设置时跳过（预期行为）。
"""

from __future__ import annotations

import os

import pytest

from tests.conftest import use_pg
from WebAPI import bsp_store, incremental_engine
from WebAPI.bsp_context import (
    CONTEXT_MAX,
    MONEY_AXIS_MAX,
    SECTOR_AXIS_MAX,
    SENTIMENT_AXIS_MAX,
    compute_context_score,
    score_money_axis,
    score_sector_axis,
    score_sentiment_axis,
)
from WebAPI.bsp_grade import grade_from_feature
from WebAPI.config_fingerprint import LADDER_SCHEMA_VERSION

TEST_PG_DSN = os.environ.get("TEST_PG_DSN")
_pg_only = pytest.mark.skipif(not TEST_PG_DSN, reason="需要 TEST_PG_DSN")

CODE = "sz.000001"


def _ideal_buy_inputs():
    return {
        "money_flow": {
            "main_net": 10_000_000.0,
            "main_net_ratio": 0.06,
            "consecutive_days": 3,
            "retail_net": -3_000_000.0,
        },
        "sector": {"is_mainline": True, "trend_aligned": True, "rank_pct": 0.05},
        "sentiment": {"cycle": "修复", "broken_ratio": 0.15},
    }


def _ideal_sell_inputs():
    return {
        "money_flow": {
            "main_net": -10_000_000.0,
            "main_net_ratio": -0.06,
            "consecutive_days": -3,
            "retail_net": 3_000_000.0,
        },
        "sector": {"is_mainline": True, "trend_aligned": True, "rank_pct": 0.05},
        "sentiment": {"cycle": "退潮", "broken_ratio": 0.15},
    }


# ----------------------------------------------------------------------
# 纯函数
# ----------------------------------------------------------------------

def test_context_score_range_0_to_30():
    score, ctx = compute_context_score(CODE, "2026-12-01", True, **_ideal_buy_inputs())
    assert score == CONTEXT_MAX == 30
    assert ctx["score"] == 30 and ctx["max"] == 30
    assert ctx["missing"] == []

    score_sell, _ = compute_context_score(
        CODE, "2026-12-01", False, **_ideal_sell_inputs()
    )
    assert score_sell == 30

    # 反向资金（买点遇净流出）不应拿到资金分；总分为 0~30 的整数
    weak, ctx_weak = compute_context_score(
        CODE, "2026-12-01", True,
        money_flow={"main_net": -1.0, "main_net_ratio": -0.1,
                    "consecutive_days": -2, "retail_net": 1.0},
        sector={"is_mainline": False, "trend_aligned": False, "rank_pct": 0.9},
        sentiment={"cycle": "高潮", "broken_ratio": 0.9},
    )
    assert isinstance(weak, int) and 0 <= weak <= 30
    assert ctx_weak["score"] == weak


def test_three_axes_sum_to_30():
    assert MONEY_AXIS_MAX == 15
    assert SECTOR_AXIS_MAX == 10
    assert SENTIMENT_AXIS_MAX == 5
    assert CONTEXT_MAX == 30

    money, _, _ = score_money_axis(_ideal_buy_inputs()["money_flow"], True)
    sector, _, _ = score_sector_axis(_ideal_buy_inputs()["sector"], True)
    sentiment, _, _ = score_sentiment_axis(_ideal_buy_inputs()["sentiment"], True)
    assert (money, sector, sentiment) == (15, 10, 5)
    assert money + sector + sentiment == CONTEXT_MAX


def test_missing_data_yields_null_not_zero():
    score, ctx = compute_context_score(CODE, "2026-12-01", True)
    assert score is None
    assert ctx["score"] is None
    assert ctx["missing"] == ["money_flow", "sector", "sentiment"]
    # 各轴内部记 0 分（明细可读），但顶层分数必须是 None
    assert all(ctx["axes"][name]["score"] == 0 for name in ctx["missing"])


def test_partial_missing_axis_yields_none():
    """只取到部分轴时顶层分数必须 None（缺轴不能当 0 冒充中性）。"""
    score, ctx = compute_context_score(
        CODE, "2026-12-01", True,
        money_flow=_ideal_buy_inputs()["money_flow"],
    )
    assert score is None
    assert ctx["score"] is None
    # 已取到的轴仍保留明细分数
    assert ctx["axes"]["money_flow"]["score"] == MONEY_AXIS_MAX
    assert ctx["missing"] == ["sector", "sentiment"]
    assert ctx["axes"]["sector"]["score"] == 0
    assert ctx["axes"]["sentiment"]["score"] == 0


def test_axis_internal_none_fields_are_recorded():
    score, ctx = compute_context_score(
        CODE, "2026-12-01", True,
        money_flow={"main_net": 1.0, "main_net_ratio": None,
                    "consecutive_days": None, "retail_net": None},
        sector={"is_mainline": False},
        sentiment={"cycle": None, "broken_ratio": None},
    )
    assert ctx["axes"]["money_flow"]["missing"] == [
        "consecutive_days", "main_net_ratio", "retail_net"
    ]
    assert ctx["axes"]["sector"]["missing"] == ["rank_pct", "trend_aligned"]
    assert ctx["axes"]["sentiment"]["missing"] == ["broken_ratio", "cycle"]
    # sentiment 两个值都是 None → 整轴判缺失 → 顶层分数为 None（M1 语义）
    assert score is None
    assert "sentiment" in ctx["missing"]


def test_context_json_is_stable_and_serializable():
    import json

    _, ctx = compute_context_score(CODE, "2026-12-01", True)
    text = json.dumps(ctx, ensure_ascii=False, sort_keys=True)
    assert json.loads(text) == ctx
    # 不塞时间戳/随机量：两次调用结果完全一致
    assert compute_context_score(CODE, "2026-12-01", True) == (None, ctx)


# ----------------------------------------------------------------------
# 🔴 护栏：grade_score 与三道边界逐字不变
# ----------------------------------------------------------------------

_SAMPLES = [
    ({}, "L4", True, True),
    ({"bsp1_standard_reason": None}, "L2|L2-3|L3-3", True, False),
    ({"bsp2_reason": "no_bi"}, "P1|S3|C2|K3|T1", False, False),
    ({"bsp1_standard_reason": "fractal_weak"}, None, True, False),
    ({"bsp2_reason": None}, None, False, True),
]


def test_grade_score_and_boundaries_untouched():
    """对同批样本跑 grade_bsp：加轴前后四个关键字段逐字一致。"""
    keys = ("score", "grade", "advice", "blocked_by")
    baseline = [
        {k: grade_from_feature(feat, ladder, is_buy, is_sure)[k] for k in keys}
        for feat, ladder, is_buy, is_sure in _SAMPLES
    ]

    # 加轴（理想输入 + 缺失输入各跑一遍）
    for feat, ladder, is_buy, is_sure in _SAMPLES:
        compute_context_score(CODE, "2026-12-01", is_buy, **_ideal_buy_inputs())
        compute_context_score(CODE, "2026-12-01", is_buy)

    after = [
        {k: grade_from_feature(feat, ladder, is_buy, is_sure)[k] for k in keys}
        for feat, ladder, is_buy, is_sure in _SAMPLES
    ]
    assert after == baseline
    # 样本本身必须真的产出结论（否则护栏没有意义）
    assert any(item["score"] is not None for item in baseline)


def test_no_fingerprint_bump():
    """🔴 本任务不 bump LADDER_SCHEMA_VERSION（不触发全量重算）。"""
    assert LADDER_SCHEMA_VERSION == "bsp3-4axis-v1"


# ----------------------------------------------------------------------
# 接线：三轴取数与异常隔离
# ----------------------------------------------------------------------

def _patch_context_sources(monkeypatch, **over):
    incremental_engine._reset_market_snapshot()
    from WebAPI import sector_structure_store, stock_store
    from WebAPI.predictions import prediction_store
    from WebAPI.signals import kl_reader

    money = over.get(
        "money",
        [
            {
                "trade_date": "2026-12-01",
                "main_net_inflow": 10_000_000.0,
                "main_net_inflow_rate": 6.0,
                "main_streak_days": 3,
                "retail_net_inflow": -3_000_000.0,
            }
        ],
    )
    sectors = over.get(
        "sectors",
        [
            {
                "trade_date": "2026-12-01",
                "sector_type": "concept",
                "sector_code": "BK1",
                "sector_name": "甲",
                "net_inflow": 10.0,
            },
            {
                "trade_date": "2026-12-01",
                "sector_type": "concept",
                "sector_code": "BK2",
                "sector_name": "乙",
                "net_inflow": 5.0,
            },
        ],
    )
    members = over.get(
        "members",
        {CODE: [{"sector_type": "gn", "sector_code": "BK1", "sector_name": "甲"}]},
    )
    structures = over.get(
        "structures",
        [
            {
                "sector_code": "BK1",
                "kl_type": "K_DAY",
                "trade_date": "2026-12-01",
                "has_bsp": True,
                "bsp_is_buy": True,
                "bsp_is_sure": True,
                "bsp_date": "2026-11-28",
            }
        ],
    )

    monkeypatch.setattr(
        kl_reader, "money_flow_range", lambda code, start, end: list(money)
    )
    monkeypatch.setattr(
        kl_reader, "sector_daily_range", lambda start, end: list(sectors)
    )
    monkeypatch.setattr(
        stock_store,
        "list_sector_memberships",
        lambda codes, limit=3: dict(members),
    )
    monkeypatch.setattr(
        sector_structure_store,
        "list_structures",
        lambda codes, start, end: list(structures),
    )

    def fake_events(kind="", **kwargs):
        if kind == "sector_mainline":
            return {
                "items": [
                    {
                        "target_key": "BK1",
                        "trade_date": "2026-12-01",
                        "verdict": "主线",
                    }
                ],
                "total": 1,
            }
        if kind == "market_sentiment":
            return {
                "items": [
                    {
                        "trade_date": "2026-12-01",
                        "verdict": "修复",
                        "axes_json": {"broken_rate": 0.15},
                    }
                ],
                "total": 1,
            }
        return {"items": [], "total": 0}

    monkeypatch.setattr(prediction_store, "list_events", fake_events)


def test_context_inputs_wires_three_axes(monkeypatch):
    _patch_context_sources(monkeypatch)

    money, sector, sentiment = incremental_engine._context_inputs(
        CODE, "2026-12-01", True
    )

    assert money == {
        "main_net": 10_000_000.0,
        "main_net_ratio": pytest.approx(0.06),
        "consecutive_days": 3,
        "retail_net": -3_000_000.0,
    }
    assert sector == {
        "is_mainline": True,
        "trend_aligned": True,
        "rank_pct": 0.0,
    }
    assert sentiment == {"cycle": "修复", "broken_ratio": 0.15}

    score, ctx = incremental_engine._context_columns(CODE, "2026-12-01", True)
    assert score is not None
    assert 0 <= score <= CONTEXT_MAX
    assert ctx["missing"] == []


def test_context_inputs_stale_money_is_missing(monkeypatch):
    _patch_context_sources(
        monkeypatch,
        money=[
            {
                "trade_date": "2026-11-01",
                "main_net_inflow": 10_000_000.0,
                "main_streak_days": 3,
            }
        ],
    )

    money, _, _ = incremental_engine._context_inputs(CODE, "2026-12-01", True)

    assert money is None


def test_context_inputs_missing_data_yields_none(monkeypatch):
    _patch_context_sources(
        monkeypatch, money=[], sectors=[], members={}, structures=[]
    )
    from WebAPI.predictions import prediction_store

    monkeypatch.setattr(
        prediction_store, "list_events", lambda **kwargs: {"items": []}
    )

    assert incremental_engine._context_inputs(CODE, "2026-12-01", True) == (
        None,
        None,
        None,
    )
    score, ctx = incremental_engine._context_columns(CODE, "2026-12-01", True)
    assert score is None
    assert ctx["missing"] == ["money_flow", "sector", "sentiment"]


def test_context_inputs_without_code_is_none():
    assert incremental_engine._context_inputs(None, "2026-12-01", True) == (
        None,
        None,
        None,
    )


def test_context_columns_swallows_input_errors(monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("reader 暂不可用")

    monkeypatch.setattr(incremental_engine, "_context_inputs", boom)
    score, ctx = incremental_engine._context_columns(CODE, "2026-12-01", True)
    assert score is None
    assert ctx["error"] == "context_inputs_failed"
    assert ctx["code"] == CODE


def test_context_columns_swallows_scoring_errors(monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("评分失败")

    monkeypatch.setattr(incremental_engine, "compute_context_score", boom)
    score, ctx = incremental_engine._context_columns(CODE, "2026-12-01", False)
    assert score is None
    assert ctx["error"] == "context_score_failed"
    assert ctx["is_buy"] is False


# ----------------------------------------------------------------------
# PG 落库（无 TEST_PG_DSN 时跳过）
# ----------------------------------------------------------------------

def _bsp_row(context_score=18, context_json=None):
    return (
        "2026-12-01", "1", True, 10.0, "2026-12-01 15:00", True, "L4",
        False, None, None, 68, "较强", context_score, context_json,
    )


@_pg_only
def test_ensure_tables_adds_columns_idempotently(pg_conn, monkeypatch):
    use_pg(monkeypatch, bsp_store, pg_conn)
    bsp_store._ensure_tables()
    bsp_store._ensure_tables()  # 幂等
    with pg_conn.cursor() as cur:
        cur.execute(
            """
            SELECT column_name, data_type
              FROM information_schema.columns
             WHERE table_schema = current_schema()
               AND table_name = 'bsp_index'
               AND column_name IN ('context_score', 'context_json')
             ORDER BY column_name
            """
        )
        rows = cur.fetchall()
    assert rows == [("context_json", "jsonb"), ("context_score", "smallint")]


@_pg_only
def test_insert_rows_carries_context_columns(pg_conn, monkeypatch):
    use_pg(monkeypatch, bsp_store, pg_conn)
    bsp_store._ensure_tables()
    payload = {"score": 18, "missing": ["sentiment"]}
    with pg_conn.cursor() as cur:
        n = bsp_store._insert_bsp_rows(
            cur, CODE, "K_DAY", "QFQ", [_bsp_row(18, payload)]
        )
    pg_conn.commit()
    assert n == 1
    with pg_conn.cursor() as cur:
        cur.execute("SELECT context_score, context_json FROM bsp_index")
        row = cur.fetchone()
    assert row[0] == 18
    assert row[1] == payload


@_pg_only
def test_query_returns_context_columns(pg_conn, monkeypatch):
    use_pg(monkeypatch, bsp_store, pg_conn)
    bsp_store._ensure_tables()
    with pg_conn.cursor() as cur:
        cur.execute(
            "CREATE TABLE IF NOT EXISTS stock "
            "(code VARCHAR PRIMARY KEY, name VARCHAR, name_py VARCHAR)"
        )
        bsp_store._insert_bsp_rows(
            cur, CODE, "K_DAY", "QFQ", [_bsp_row(18, {"missing": []})]
        )
    pg_conn.commit()

    res = bsp_store.query_bsp(kl_type="K_DAY")
    assert res["total"] == 1
    item = res["items"][0]
    assert item["context_score"] == 18
    assert item["context_json"] == {"missing": []}
    # 旧列语义不变
    assert item["grade_score"] == 68
    assert item["grade_qual"] == "较强"


@_pg_only
def test_legacy_rows_stay_null(pg_conn, monkeypatch):
    use_pg(monkeypatch, bsp_store, pg_conn)
    bsp_store._ensure_tables()
    with pg_conn.cursor() as cur:
        cur.execute(
            "CREATE TABLE IF NOT EXISTS stock "
            "(code VARCHAR PRIMARY KEY, name VARCHAR, name_py VARCHAR)"
        )
        cur.execute(
            """
            INSERT INTO bsp_index
                (code, kl_type, autype, bsp_date, bsp_type, is_buy, price, time_key)
            VALUES (%s, 'K_DAY', 'QFQ', '2026-12-01', '1', TRUE, 10.0,
                    '2026-12-01 15:00')
            """,
            (CODE,),
        )
    pg_conn.commit()

    res = bsp_store.query_bsp(kl_type="K_DAY")
    item = res["items"][0]
    # 存量行 = 未评估（NULL），不是 0
    assert item["context_score"] is None
    assert item["context_json"] is None


def test_context_write_switch_defaults_off(monkeypatch):
    # 守门「无法判定」→ 计划默认不加轴/停写；需要积累时显式开。
    monkeypatch.delenv("BSP_CONTEXT_WRITE", raising=False)
    assert incremental_engine._context_write_enabled() is False


def test_context_write_switch_enables_live_column(monkeypatch):
    monkeypatch.setenv("BSP_CONTEXT_WRITE", "1")
    _patch_context_sources(monkeypatch)

    score, ctx = incremental_engine._context_columns_live(
        CODE, "2026-12-01", True
    )

    assert score is not None
    assert ctx["missing"] == []


def test_context_write_switch_defaults_to_disabled_column(monkeypatch):
    monkeypatch.delenv("BSP_CONTEXT_WRITE", raising=False)

    score, ctx = incremental_engine._context_columns_live(
        CODE, "2026-12-01", True
    )

    assert score is None
    assert ctx["disabled"] == "BSP_CONTEXT_WRITE!=1"


def test_context_inputs_does_not_use_future_money_row(monkeypatch):
    _patch_context_sources(
        monkeypatch,
        money=[
            {
                "trade_date": "2026-12-01",
                "main_net_inflow": 1_000_000.0,
                "main_streak_days": 1,
            },
            {
                "trade_date": "2026-12-02",
                "main_net_inflow": 99_000_000.0,
                "main_streak_days": 9,
            },
        ],
    )

    money, _, _ = incremental_engine._context_inputs(CODE, "2026-12-01", True)

    assert money["main_net"] == 1_000_000.0
    assert money["consecutive_days"] == 1


def test_context_inputs_does_not_use_future_sector_row(monkeypatch):
    _patch_context_sources(
        monkeypatch,
        sectors=[
            {
                "trade_date": "2026-12-02",
                "sector_type": "concept",
                "sector_code": "BK1",
                "sector_name": "甲",
                "net_inflow": 10.0,
            }
        ],
    )

    _, sector, _ = incremental_engine._context_inputs(CODE, "2026-12-01", True)

    assert sector is None


def test_grade_boundary_constants_are_pinned():
    """三道边界字面值不可动（Phase 5 只加独立 context 列）。"""
    from WebAPI import bsp_grade

    assert bsp_grade._CAP_BLOCKED == 59
    assert bsp_grade._FLOOR_JUDGED_PASSED == 60
    assert bsp_grade._CAP_PENDING_CONFIRM == 79
