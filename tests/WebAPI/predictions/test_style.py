# -*- coding: utf-8 -*-
"""市场风格判定（Phase 6 Task 6.1）单元测试。

全部用例用显式 dict 构造输入，**不触网、不连 PG**；写库一律 monkeypatch
``prediction_store.upsert_kind``。判定规则用例整体替换 ``_score_dims``，
让「阈值 + 与次高差距」的边界与数据取数解耦。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

import WebAPI.predictions.style as style
from WebAPI.disclaimer import assert_no_forbidden

DATE = "2026-12-11"


# ---------------------------------------------------------------- 构造
def _sector(
    code: str,
    name: str,
    *,
    sector_type: str = "concept",
    net: float | None = 1.0,
    change: float | None = 1.0,
) -> dict:
    return {
        "trade_date": DATE,
        "sector_type": sector_type,
        "sector_code": code,
        "sector_name": name,
        "net_inflow": net,
        "change_pct": change,
    }


def _pool(code: str, *, pool: str = "limit_up") -> dict:
    return {"trade_date": DATE, "code": code, "pool": pool}


def _sentiment_event(
    *,
    event_id: int = 42,
    verdict: str = "高潮",
    score: int | None = 90,
    percentiles: dict | None = None,
) -> dict:
    return {
        "id": event_id,
        "trade_date": DATE,
        "verdict": verdict,
        "score": score,
        "axes_json": {
            "scope": "market",
            "percentiles": percentiles
            if percentiles is not None
            else {
                "limit_up_count": 0.9,
                "max_streak": 0.95,
                "seal_ratio_mean": 0.8,
                "broken_rate": 0.1,
            },
        },
    }


def _stub_scores(monkeypatch, scores: dict, evidence: dict | None = None) -> None:
    """整体替换 ``_score_dims``：只测判定规则，不测取数。"""

    def fake(**_kwargs):
        return dict(scores), dict(evidence or {"scope": "market"})

    monkeypatch.setattr(style, "_score_dims", fake)


def _concept_inputs() -> dict:
    rows = [
        _sector("BK1", "题材A", net=9.0, change=5.0),
        _sector("BK2", "题材B", net=1.0, change=1.0),
        _sector("BK3", "银行", sector_type="csrc_industry", net=2.0, change=2.0),
    ]
    memberships = {
        "000001": [{"sector_type": "gn", "sector_name": "题材A"}],
        "000002": [{"sector_type": "gn", "sector_name": "题材A"}],
        "000003": [{"sector_type": "gn", "sector_name": "题材B"}],
    }
    return {
        "sentiment_event": _sentiment_event(),
        "sector_rows": rows,
        "pool_rows": [_pool("000001"), _pool("000002"), _pool("000003")],
        "memberships": memberships,
        "market_row": {"limit_up_count": 4, "limit_down_count": 2},
        "earnings": None,
    }


# ---------------------------------------------------------------- 判定规则
def test_dominant_style_requires_threshold_and_gap(monkeypatch):
    _stub_scores(
        monkeypatch,
        {"sentiment": 0.82, "theme": 0.55, "hedge": 0.40, "earnings": None},
    )

    row = style.compute_style(DATE)

    assert row is not None
    assert row["verdict"] == style.VERDICT_SPECULATION
    assert row["axes_json"]["rule"] == "dominant"
    assert row["axes_json"]["dominant_dim"] == style.DIM_SENTIMENT
    assert row["axes_json"]["lead"] == pytest.approx(0.27)
    assert row["score"] == 82
    assert row["qual"] == "很强"


def test_close_scores_yield_mixed(monkeypatch):
    _stub_scores(
        monkeypatch,
        {"sentiment": 0.80, "theme": 0.72, "hedge": 0.30, "earnings": None},
    )

    row = style.compute_style(DATE)

    assert row["verdict"] == style.VERDICT_MIXED
    assert row["axes_json"]["rule"] == "gap_too_small"
    assert row["axes_json"]["dominant_dim"] is None
    assert row["axes_json"]["top_dim"] == style.DIM_SENTIMENT
    assert row["score"] is None
    assert row["qual"] is None


def test_all_missing_yields_unclear(monkeypatch):
    _stub_scores(
        monkeypatch,
        {"sentiment": None, "theme": None, "hedge": None, "earnings": None},
    )

    row = style.compute_style(DATE)

    assert row["verdict"] == style.VERDICT_UNCLEAR
    assert row["axes_json"]["rule"] == "all_missing"
    assert row["axes_json"]["missing_dims"] == list(style.DIM_ORDER)
    assert row["score"] is None


def test_theme_and_hedge_marked_inferred(monkeypatch):
    _stub_scores(
        monkeypatch,
        {"sentiment": 0.70, "theme": 0.65, "hedge": 0.62, "earnings": None},
    )

    row = style.compute_style(DATE)

    inferred = row["axes_json"]["inferred_dims"]
    assert inferred["theme"] is True
    assert inferred["hedge"] is True
    assert inferred["sentiment"] is False
    assert inferred["earnings"] is False
    assert row["evidence_json"]["inferred"] == inferred


def test_missing_earnings_dim_is_none(monkeypatch):
    inputs = _concept_inputs()
    inputs["earnings"] = None

    scores, evidence = style._score_dims(**inputs)

    assert scores["earnings"] is None
    assert evidence["earnings"]["available"] is False
    # 其余的维度仍然可用（业绩缺失不能拖垮整行）。
    assert scores["sentiment"] is not None
    assert scores["theme"] is not None


def test_thresholds_not_hardcoded(monkeypatch):
    _stub_scores(
        monkeypatch,
        {"sentiment": 0.90, "theme": 0.40, "hedge": None, "earnings": None},
    )
    monkeypatch.setattr(style, "STYLE_DOMINANT_THRESHOLD", 0.95)
    monkeypatch.setattr(style, "STYLE_DOMINANT_GAP", 0.50)

    strict = style.compute_style(DATE)

    assert strict["axes_json"]["threshold"] == 0.95
    assert strict["axes_json"]["gap"] == 0.50
    assert strict["verdict"] == style.VERDICT_UNCLEAR
    assert strict["axes_json"]["rule"] == "all_below_threshold"

    monkeypatch.setattr(style, "STYLE_DOMINANT_THRESHOLD", 0.50)
    monkeypatch.setattr(style, "STYLE_DOMINANT_GAP", 0.01)

    loose = style.compute_style(DATE)

    assert loose["axes_json"]["threshold"] == 0.50
    assert loose["verdict"] == style.VERDICT_SPECULATION


# ---------------------------------------------------------------- 取数与证据
def test_evidence_links_upstream_sentiment():
    row = style.compute_style(DATE, **_concept_inputs())

    evidence = row["evidence_json"]
    assert evidence["scope"] == "market"
    assert evidence["trade_date"] == DATE
    assert evidence["sentiment"]["event_id"] == 42
    assert evidence["sentiment"]["verdict"] == "高潮"
    # 情绪强度 = 四个指标分位（炸板率反向）的均值。
    assert row["axes_json"]["scores"]["sentiment"] == pytest.approx(0.8875)


def test_theme_cluster_only_counts_concept_sectors():
    inputs = _concept_inputs()

    scores, evidence = style._score_dims(**inputs)

    theme = evidence["theme"]
    assert theme["concept_sectors"] == 2  # 行业行不参与题材维度
    assert theme["cluster_known"] is True
    assert theme["top_cluster"]["sector_code"] == "BK1"
    assert theme["top_cluster"]["limit_up"] == 2
    assert theme["top_cluster"]["share"] == pytest.approx(0.5)
    # 聚集 0.5（权重 60）+ 资金 0.9（权重 40）
    assert scores["theme"] == pytest.approx(0.66)


def test_theme_requires_concept_sectors():
    scores, evidence = style._score_dims(
        sentiment_event=None,
        sector_rows=[
            _sector("BK1", "银行", sector_type="csrc_industry", net=10.0, change=3.0)
        ],
        pool_rows=[_pool("000001")],
        memberships={},
        market_row={"limit_up_count": 10, "limit_down_count": 2},
        earnings=None,
    )

    assert scores["theme"] is None
    assert "无概念板块" in evidence["theme"]["reason"]


def test_hedge_marks_inferred_and_uses_mid_rank():
    scores, evidence = style._score_dims(
        sentiment_event=None,
        sector_rows=[
            _sector("BK1", "银行", sector_type="csrc_industry", change=2.0),
            _sector("BK2", "半导体", sector_type="csrc_industry", change=1.0),
            _sector("BK3", "题材A", change=1.0),
            _sector("BK4", "黄金概念", change=2.0),
        ],
        pool_rows=[],
        memberships={},
        market_row={"limit_up_count": 6, "limit_down_count": 2},
        earnings=None,
    )

    hedge = evidence["hedge"]
    assert hedge["inferred"] is True
    assert {item["sector_name"] for item in hedge["matched"]} == {"银行", "黄金概念"}
    # 防御性均值 2.0 在市场分布里处于高位，但中位排名不是 1.0。
    assert hedge["defensive_rank_pct"] == pytest.approx(0.75)
    assert hedge["limit_down_ratio"] == pytest.approx(0.25)
    assert scores["hedge"] == pytest.approx(0.75 * 0.6 + 0.25 * 0.4)


def test_no_forbidden_words_in_output():
    row = style.compute_style(DATE, **_concept_inputs())

    payload = json.dumps(
        {
            "verdict": row["verdict"],
            "qual": row["qual"],
            "axes": row["axes_json"],
            "evidence": row["evidence_json"],
        },
        ensure_ascii=False,
    )
    assert_no_forbidden(payload)

    source = Path(style.__file__).read_text(encoding="utf-8")
    assert_no_forbidden(source)


# ---------------------------------------------------------------- 落账
def test_row_identity_and_dedup_key():
    row = style.compute_style(DATE, **_concept_inputs())

    assert row["kind"] == "market_style"
    assert row["market"] == "cn"
    assert row["target_type"] == "market"
    assert row["target_key"] == "cn"
    assert row["trade_date"] == DATE
    assert row["dedup_key"] == f"market_style:market:cn:{DATE}"


def test_upstream_failure_writes_nothing(monkeypatch):
    monkeypatch.setattr(style, "_load_inputs", lambda day: None)

    def boom(*_args, **_kwargs):
        raise AssertionError("上游失败时不应写库")

    monkeypatch.setattr(style.prediction_store, "upsert_kind", boom)

    result = style.judge_and_persist(DATE)

    assert result["persisted"] is False
    assert result["reason"]


def test_judge_and_persist_writes_one_row(monkeypatch):
    monkeypatch.setattr(style, "_load_inputs", lambda day: _concept_inputs())
    captured: dict = {}

    def fake_upsert(rows, kind):
        captured["rows"] = rows
        captured["kind"] = kind
        return {
            "persisted": True,
            "added": rows,
            "updated": 0,
            "backfilled": False,
        }

    monkeypatch.setattr(style.prediction_store, "upsert_kind", fake_upsert)

    result = style.judge_and_persist(DATE)

    assert captured["kind"] == "market_style"
    assert len(captured["rows"]) == 1
    assert captured["rows"][0]["dedup_key"] == f"market_style:market:cn:{DATE}"
    assert result["persisted"] is True
    assert result["verdict"] in style.VERDICTS


def test_single_available_dim_cannot_be_dominant(monkeypatch):
    """只有单一维度可用时无法验证「与次高分差距」→ 不明确（不得判明确）。"""
    _stub_scores(
        monkeypatch,
        {"sentiment": 0.90, "theme": None, "hedge": None, "earnings": None},
    )

    row = style.compute_style(DATE)

    assert row["verdict"] == style.VERDICT_UNCLEAR
    assert row["axes_json"]["rule"] == "insufficient_dims"
    assert row["axes_json"]["dominant_dim"] is None
    assert row["score"] is None
    assert row["qual"] is None


def test_membership_limit_env_is_parsed_safely(monkeypatch):
    """STYLE_MEMBERSHIP_LIMIT 写错不应在 import 期崩溃。"""
    monkeypatch.setenv("STYLE_MEMBERSHIP_LIMIT", "abc")
    assert style._env_int("STYLE_MEMBERSHIP_LIMIT", 200) == 200
    monkeypatch.setenv("STYLE_MEMBERSHIP_LIMIT", "-5")
    assert style._env_int("STYLE_MEMBERSHIP_LIMIT", 200) == 200
    monkeypatch.setenv("STYLE_MEMBERSHIP_LIMIT", "50")
    assert style._env_int("STYLE_MEMBERSHIP_LIMIT", 200) == 50


def test_no_sector_rows_skips_persist_entirely(monkeypatch):
    """上游 sector_daily 当日为空：不写 prediction_event，也不写 sync_state。"""
    calls: list = []
    monkeypatch.setattr(style, "_load_inputs", lambda day: None)
    monkeypatch.setattr(
        style.prediction_store,
        "upsert_kind",
        lambda rows, kind: calls.append((rows, kind)) or {"persisted": True},
    )

    result = style.judge_and_persist(DATE)

    assert calls == []
    assert result == {
        "persisted": False,
        "verdict": None,
        "reason": "上游 sector_daily 无数据",
    }
