# -*- coding: utf-8 -*-
"""主线板块识别（Phase 4 Task 4.1）单元测试。

全部用例用显式 dict 构造的 ``sector_daily`` / ``limit_pool_daily`` 行，
**不触网、不连 PG**；写库一律 monkeypatch ``prediction_store.upsert_kind``。
"""

from __future__ import annotations

import math

import pytest

import WebAPI.predictions.mainline as ml

DATE = "2026-12-11"


def _sector(
    code: str,
    name: str,
    *,
    sector_type: str = "concept",
    net: float | None = 1.0,
    change: float | None = 1.0,
    rate: float | None = None,
    ac3: float | None = None,
    ac5: float | None = None,
    ac10: float | None = None,
) -> dict:
    return {
        "trade_date": DATE,
        "sector_type": sector_type,
        "sector_code": code,
        "sector_name": name,
        "net_inflow": net,
        "net_inflow_rate": rate,
        "change_pct": change,
        "ac3": ac3,
        "ac5": ac5,
        "ac10": ac10,
    }


def _pool(
    code: str,
    *,
    pool: str = "limit_up",
    industry: str | None = None,
    seal_ratio: float | None = None,
) -> dict:
    return {
        "trade_date": DATE,
        "code": code,
        "pool": pool,
        "industry": industry,
        "seal_ratio": seal_ratio,
    }


def _compute(rows, pool_rows=None, **kwargs):
    return ml._compute(DATE, rows, pool_rows or [], **kwargs)


# ---------------------------------------------------------------- 硬门槛
def test_same_direction_required_for_mainline():
    rows = [
        _sector("BK1", "资金进涨幅涨", net=10, change=5),
        _sector("BK2", "资金进涨幅跌", net=5, change=-1),
        _sector("BK3", "资金出涨幅涨", net=-3, change=4),
        _sector("BK4", "资金出涨幅跌", net=-2, change=-3),
    ]

    out, _ = _compute(rows)

    verdicts = {row["target_key"]: row["verdict"] for row in out}
    assert verdicts["BK1"] == ml.VERDICT_MAINLINE
    assert verdicts["BK2"] == ml.VERDICT_LATENT
    assert verdicts["BK3"] == ml.VERDICT_DISTRIBUTION
    assert verdicts["BK4"] == ml.VERDICT_NONE
    # 后三种也必须落库（不能丢）。
    assert len(out) == 4


def test_inflow_without_gain_is_latent():
    out, _ = _compute([_sector("BK1", "潜伏", net=10, change=-0.5)])
    assert out[0]["verdict"] == ml.VERDICT_LATENT


def test_gain_without_inflow_is_distribution():
    out, _ = _compute([_sector("BK1", "拉高出货", net=-10, change=3)])
    assert out[0]["verdict"] == ml.VERDICT_DISTRIBUTION


# ---------------------------------------------------------------- 缺轴归一
def test_missing_structure_axis_renormalizes_weights():
    rows = [
        _sector("BK1", "强", net=10, change=5),
        _sector("BK2", "弱", net=1, change=1),
    ]

    out, _ = _compute(rows)
    weak = next(row for row in out if row["target_key"] == "BK2")
    axes_json = weak["axes_json"]

    assert axes_json["structure_missing"] is True
    assert axes_json["cluster_missing"] is True
    assert axes_json["sentiment_missing"] is True
    assert set(axes_json["effective_weights"]) == {"capital", "gain"}
    assert math.isclose(
        sum(axes_json["effective_weights"].values()), 100.0, abs_tol=0.01
    )
    # 原始权重保持不变（便于回溯「缺了哪一轴」）。
    assert axes_json["weights"] == ml.WEIGHTS


def test_missing_structure_axis_is_not_zero_score():
    """结构轴缺席时不能当 0 分把真实主线压到 85 以下。"""
    rows = [
        _sector("BK1", "强", net=10, change=5),
        _sector("BK2", "弱", net=1, change=1),
    ]

    out, _ = _compute(rows)
    strong = next(row for row in out if row["target_key"] == "BK1")

    assert strong["score"] == 100
    assert strong["score"] > 85


def test_missing_limit_cluster_axis_does_not_block_mainline():
    out, _ = _compute([_sector("BK1", "主线", net=10, change=5)], pool_rows=[])

    assert out[0]["verdict"] == ml.VERDICT_MAINLINE
    assert out[0]["axes_json"]["cluster_missing"] is True


def test_axes_json_records_effective_weights():
    out, _ = _compute([_sector("BK1", "主线", net=10, change=5)])
    axes_json = out[0]["axes_json"]

    assert axes_json["scope"] == "sector"
    assert axes_json["same_direction"] is True
    assert "same_direction" in axes_json["hits"]
    assert set(axes_json["axes"]) == set(ml.WEIGHTS)
    assert math.isclose(
        sum(axes_json["effective_weights"].values()), 100.0, abs_tol=0.01
    )


def test_structure_axis_used_when_provided():
    rows = [_sector("BK1", "主线", net=10, change=5)]
    out, _ = _compute(rows, structure_scores={"BK1": 0.2})

    axes_json = out[0]["axes_json"]
    assert axes_json["structure_missing"] is False
    assert axes_json["axes"]["structure"] == 0.2
    assert "structure" in axes_json["effective_weights"]


# ---------------------------------------------------------------- 预筛
def test_low_turnover_sector_is_filtered_out(caplog):
    rows = [
        _sector(f"BK{i}", f"板块{i}", net=net, change=1)
        for i, net in enumerate([100, 90, 80, 70, 60, 1], 1)
    ]

    with caplog.at_level("INFO", logger="predictions.mainline"):
        out, stats = _compute(rows)

    assert len(out) == 5
    assert "BK6" not in {row["target_key"] for row in out}
    assert stats["filtered"] == 1
    assert any("主线预筛" in record.message for record in caplog.records)


def test_filtered_sectors_are_not_persisted(monkeypatch):
    rows = [
        _sector(f"BK{i}", f"板块{i}", net=net, change=1)
        for i, net in enumerate([100, 90, 80, 70, 60, 1], 1)
    ]
    captured: list[dict] = []

    monkeypatch.setattr(
        ml,
        "_load_inputs",
        lambda day: {
            "sector_rows": rows,
            "pool_rows": [],
            "memberships": {},
            "market_row": None,
            "context": {},
        },
    )

    def fake_upsert(events, kind):
        captured.extend(events)
        return {"persisted": True, "added": events, "updated": 0}

    monkeypatch.setattr(ml.prediction_store, "upsert_kind", fake_upsert)

    result = ml.judge_and_persist(DATE)

    assert result["persisted"] == 5
    assert result["skipped"] == 1
    assert "BK6" not in {row["target_key"] for row in captured}


def test_upstream_failure_writes_nothing(monkeypatch):
    monkeypatch.setattr(ml, "_load_inputs", lambda day: None)

    def boom(events, kind):
        raise AssertionError("上游失败时不得写台账")

    monkeypatch.setattr(ml.prediction_store, "upsert_kind", boom)

    result = ml.judge_and_persist(DATE)

    assert result["persisted"] == 0
    assert "上游" in result["reason"]


# ---------------------------------------------------------------- 成分/聚合
def test_cluster_axis_matches_concept_by_name():
    rows = [_sector("BK0995", "华为昇腾", net=10, change=5)]
    pool_rows = [
        _pool("sz.000001", seal_ratio=60.0),
        _pool("sz.000002", pool="broken"),
    ]
    memberships = {
        "sz.000001": [
            {
                "sector_type": "gn",
                "sector_code": "gn_huawei",
                "sector_name": "华为昇腾",
            }
        ],
        "sz.000002": [
            {
                "sector_type": "gn",
                "sector_code": "gn_huawei",
                "sector_name": "华为昇腾",
            }
        ],
    }

    out, _ = _compute(
        rows,
        pool_rows,
        memberships=memberships,
        market_row={"limit_up_count": 10},
    )

    raw = out[0]["axes_json"]["raw"]
    assert raw["cluster_limit_up"] == 1
    assert raw["cluster_ratio"] == 0.1
    assert raw["seal_ratio_mean"] == 60.0
    assert raw["broken_rate"] == 0.5
    assert out[0]["axes_json"]["cluster_missing"] is False


def test_cluster_falls_back_to_industry_name_without_pg():
    rows = [
        _sector(
            "BK0475",
            "银行",
            sector_type="csrc_industry",
            net=10,
            change=5,
        )
    ]
    pool_rows = [_pool("sh.600000", industry="银行", seal_ratio=30.0)]

    out, _ = _compute(rows, pool_rows, memberships={})

    raw = out[0]["axes_json"]["raw"]
    assert raw["cluster_limit_up"] == 1
    assert out[0]["axes_json"]["cluster_missing"] is False


def test_no_per_stock_http_calls(monkeypatch):
    """模块只读已落库表与 PG 成分映射，不导入/调用麦蕊 HTTP 客户端。"""
    import inspect

    source = inspect.getsource(ml)
    assert "mairui_client" not in source
    assert "MairuiClient" not in source

    rows = [_sector("BK1", "主线", net=10, change=5)]
    monkeypatch.setattr(ml.kl_reader, "sector_daily", lambda day: rows)
    monkeypatch.setattr(ml.kl_reader, "limit_pool_daily", lambda day: [])
    monkeypatch.setattr(ml.kl_reader, "market_daily", lambda day: None)
    monkeypatch.setattr(ml, "_phase3_context", lambda day: {})

    def explode(*args, **kwargs):
        raise AssertionError("无池数据时不应查成分映射")

    monkeypatch.setattr(ml.stock_store, "list_sector_memberships", explode)

    out = ml.compute_mainline(DATE)

    assert len(out) == 1


# ---------------------------------------------------------------- 层级别名折叠
def _alias_rows():
    """综合Ⅱ / 综合Ⅲ / 综合：三列数值逐字相同（实测 2026-12-11 的真实形态）。"""
    # 净额 5 亿 / 净流入率 2.5% → 反推成交额 200 亿（过 20 亿门槛）
    return [
        _sector("BK1217", "综合", sector_type="csrc_industry", net=5e8, change=1, rate=2.5),
        _sector("BK0539", "综合Ⅱ", sector_type="csrc_industry", net=5e8, change=1, rate=2.5),
        _sector("BK1627", "综合Ⅲ", sector_type="csrc_industry", net=5e8, change=1, rate=2.5),
    ]


def test_level_aliases_are_collapsed_to_one_candidate():
    out, stats = _compute(_alias_rows())

    assert [row["target_key"] for row in out] == ["BK0539"]  # 码最小者为代表
    assert stats["deduped"] == 2
    assert stats["kept"] == 1


def test_alias_pool_hits_merge_into_keeper():
    """命中别名（综合Ⅲ）的池内个股要归并到代表码，不能因为折叠而丢涨停聚集轴。"""
    out, _ = _compute(_alias_rows(), [_pool("sh.600000", industry="综合Ⅲ", seal_ratio=60.0)])

    raw = out[0]["axes_json"]["raw"]
    assert raw["cluster_limit_up"] == 1
    assert raw["seal_ratio_mean"] == 60.0
    assert out[0]["axes_json"]["cluster_missing"] is False


def test_alias_pool_hit_counted_once():
    """一只股同时归属代表码与别名时只计一次（_keys_of 返回 set）。"""
    memberships = {
        "sz.000001": [
            {"sector_type": "csrc", "sector_code": "x", "sector_name": "综合Ⅱ"},
            {"sector_type": "csrc", "sector_code": "y", "sector_name": "综合Ⅲ"},
        ]
    }

    out, _ = _compute(
        _alias_rows(),
        [_pool("sz.000001", seal_ratio=60.0)],
        memberships=memberships,
    )

    assert out[0]["axes_json"]["raw"]["cluster_limit_up"] == 1


def test_zero_value_sectors_with_different_names_are_not_merged():
    """数值同为 0 的伪概念不能因为「数值相同」被折叠（名称不同）。"""
    rows = [
        _sector("BK1768", "昨日龙虎榜", net=0.0, change=0.0, rate=0.0),
        _sector("BK1691", "近期复牌", net=0.0, change=0.0, rate=0.0),
    ]

    _out, stats = _compute(rows)

    assert stats["deduped"] == 0


def test_alias_folding_requires_identical_values():
    """名称同族但数值不同 → 不折叠（可能是真不同的层级）。"""
    rows = [
        _sector("BK1", "证券Ⅱ", sector_type="csrc_industry", net=5e8, change=1, rate=2.5),
        _sector("BK2", "证券Ⅲ", sector_type="csrc_industry", net=9e8, change=2, rate=4.0),
    ]

    out, stats = _compute(rows)

    assert stats["deduped"] == 0
    assert len(out) == 2


# ---------------------------------------------------------------- 成交额门槛
def test_turnover_is_derived_from_inflow_and_rate():
    # 净额 5 亿 / 净流入率 2.5% → 成交额 200 亿
    assert ml._turnover_of({"net_inflow": 5e8, "net_inflow_rate": 2.5}) == pytest.approx(2e10)
    # 净额为负、率也为负时取绝对值
    assert ml._turnover_of({"net_inflow": -5e8, "net_inflow_rate": -2.5}) == pytest.approx(2e10)
    # 率缺失或为 0 → 无法反推（装修建材这类真实板块率也可能是 0）
    assert ml._turnover_of({"net_inflow": 5e8, "net_inflow_rate": None}) is None
    assert ml._turnover_of({"net_inflow": 5e8, "net_inflow_rate": 0.0}) is None
    assert ml._turnover_of({"net_inflow": None, "net_inflow_rate": 2.5}) is None


def test_turnover_gate_filters_small_sector_without_limit_ups():
    """净流入分位达标但反推成交额 < 20 亿 → 筛掉，理由可区分。"""
    rows = [
        _sector("BK1", "大", net=9e8, change=1, rate=1.0),   # 900 亿
        _sector("BK2", "中", net=5e8, change=1, rate=2.5),   # 200 亿
        _sector("BK3", "小", net=1e8, change=1, rate=5.0),   # 20 亿（边界，>= 门槛）
        _sector("BK4", "极小", net=5e7, change=1, rate=5.0),  # 10 亿 < 门槛
    ]

    out, stats = _compute(rows)

    kept = {row["target_key"] for row in out}
    assert kept == {"BK1", "BK2", "BK3"}
    reasons = {code: reason for _t, code, reason in stats["filtered_sectors"]}
    assert "成交额" in reasons["BK4"]


def test_turnover_gate_does_not_filter_sector_with_limit_ups():
    """计划 4.1 的预筛是「规模够 或 有涨停」：有涨停的板块不受成交额门槛约束。"""
    rows = [
        _sector("BK1", "大", sector_type="csrc_industry", net=9e8, change=1, rate=1.0),
        _sector("BK2", "小但有涨停", sector_type="csrc_industry", net=5e7, change=1, rate=5.0),
    ]
    pool_rows = [_pool("sh.600000", industry="小但有涨停", seal_ratio=60.0)]

    out, _stats = _compute(rows, pool_rows)

    kept = {row["target_key"]: row for row in out}
    assert "BK2" in kept
    assert kept["BK2"]["axes_json"]["prefilter"]["kept_by"] == "cluster"


def test_turnover_missing_does_not_filter():
    """净流入率缺失 → 无法反推成交额，不得因此筛掉（记 turnover_missing）。"""
    rows = [
        _sector("BK1", "有率", net=9e8, change=1, rate=1.0),
        _sector("BK2", "无率", net=5e8, change=1, rate=None),
    ]

    out, _stats = _compute(rows)

    kept = {row["target_key"]: row for row in out}
    assert "BK2" in kept
    assert kept["BK2"]["axes_json"]["prefilter"]["turnover_missing"] is True
    assert kept["BK2"]["axes_json"]["raw"]["turnover"] is None


def test_axes_available_count_reflects_missing_axes():
    """轴覆盖度显式暴露（review M1 的低成本缓解）：缺三轴时 count=2。"""
    out, _ = _compute([_sector("BK1", "主线", net=10, change=5)])
    axes_json = out[0]["axes_json"]

    assert axes_json["axes_available_count"] == 2
    assert axes_json["axes_total"] == 5


def test_zero_net_or_change_boundaries():
    """net/change 恰为 0 的边界：同向门槛按「不满足」处理，但状态仍落库。"""
    rows = [
        _sector("BK1", "资金进涨幅平", net=10, change=0),
        _sector("BK2", "资金平涨幅涨", net=0, change=5),
        _sector("BK3", "双零", net=0, change=0),
    ]

    out, _ = _compute(rows)

    verdicts = {row["target_key"]: row["verdict"] for row in out}
    assert verdicts["BK1"] == ml.VERDICT_LATENT  # 资金进 + 涨幅不涨
    assert verdicts["BK2"] == ml.VERDICT_DISTRIBUTION  # 涨幅涨 + 资金不出（0）
    assert verdicts["BK3"] == ml.VERDICT_NONE
