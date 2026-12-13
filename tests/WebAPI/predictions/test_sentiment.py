# -*- coding: utf-8 -*-
"""市场情绪周期判定契约（Phase 3 Task 3.3）。

全部用显式窗口序列驱动纯函数，不触网；PG 用例只依赖 ``pg_conn`` 夹具
（无 ``TEST_PG_DSN`` 时跳过）。
"""

from __future__ import annotations

import re
from datetime import date, timedelta
from pathlib import Path

from tests.conftest import use_pg
from WebAPI.predictions import prediction_store, sentiment


def _dates(n: int) -> list[str]:
    start = date(2026, 1, 1)
    return [(start + timedelta(days=i)).isoformat() for i in range(n)]


def _series(**columns) -> list[dict]:
    """按列值列表构造 ``market_daily`` 序列（所有列等长）。"""
    n = len(next(iter(columns.values())))
    dates = _dates(n)
    return [
        {"trade_date": dates[i], **{key: values[i] for key, values in columns.items()}}
        for i in range(n)
    ]


def _compute(rows: list[dict]) -> dict:
    today = rows[-1]
    return sentiment.compute_sentiment(today["trade_date"], today, rows[:-1])


def _base(n: int = 25, **overrides) -> list[dict]:
    """中性基线：各指标都在窗口中段，任何规则都不命中（除非 override）。

    用「升降交替」序列避免全相等：全相等会让当日值的分位恒为 1.0，误命中
    高潮/退潮这类「高分位」规则。
    """
    columns = {
        "limit_up_count": [40, 44, 48, 52, 56] * 4 + [40, 44, 48, 52, 48],
        "limit_down_count": [5] * n,
        "max_streak": [1, 2, 3, 4, 5] * 4 + [1, 2, 3, 4, 3],
        "broken_rate": [0.1, 0.2, 0.3, 0.4, 0.5] * 4 + [0.1, 0.2, 0.3, 0.4, 0.3],
        "seal_ratio_mean": [10.0, 12.0, 14.0, 16.0, 18.0] * 4
        + [10.0, 12.0, 14.0, 16.0, 14.0],
        "turnover_total": [1.0e12] * n,
    }
    columns.update(overrides)
    return _series(**columns)


# ---------------------------------------------------------------------------
# 判定规则
# ---------------------------------------------------------------------------


def test_insufficient_samples_yields_sample_insufficient():
    rows = _series(
        limit_up_count=[40, 44, 48, 52, 48],
        limit_down_count=[5] * 5,
        max_streak=[1, 2, 3, 4, 3],
        broken_rate=[0.1, 0.2, 0.3, 0.4, 0.3],
        seal_ratio_mean=[10.0, 12.0, 14.0, 16.0, 14.0],
        turnover_total=[1.0e12] * 5,
    )

    out = _compute(rows)

    assert out["verdict"] == sentiment.VERDICT_INSUFFICIENT
    assert out["score"] is None
    assert out["qual"] is None
    assert out["axes_json"]["samples"] == 5
    assert out["axes_json"]["percentiles"]["max_streak"] is None
    # 样本不足也必须记录当日指标，便于事后核对
    assert out["axes_json"]["indicators"]["limit_up_count"] == 48
    assert out["evidence_json"]["window"]["samples"] == 5


def test_climax_requires_streak_and_seal_ratio():
    rows = _base(
        max_streak=[1, 2, 3, 4, 5] * 5,
        seal_ratio_mean=[10.0, 11.0, 12.0, 13.0, 14.0] * 5,
    )

    out = _compute(rows)

    assert out["verdict"] == sentiment.VERDICT_CLIMAX
    assert out["axes_json"]["rule"] == "climax"
    assert out["score"] == 100
    assert out["qual"] == "很强"


def test_ebb_on_broken_rate_and_falling_streak():
    rows = _base(
        max_streak=[5, 4, 3, 2, 1] * 5,
        broken_rate=[0.1, 0.2, 0.3, 0.4, 0.5] * 5,
    )

    out = _compute(rows)

    assert out["verdict"] == sentiment.VERDICT_EBB
    axes = out["axes_json"]
    assert axes["rule"] == "ebb_broken_streak"
    # 炸板率分位高（1.0）、连板高度分位低（0.2）→ 一致性高
    assert axes["percentiles"]["broken_rate"] == 1.0
    assert axes["percentiles"]["max_streak"] == 0.2
    assert out["score"] == 90


def test_ice_point_on_shrinking_limit_ups():
    """涨停缩到窗口低位且环比不再下降（否则会先命中退潮）。"""
    rows = _base(
        limit_up_count=[60] * 23 + [39, 40],
        max_streak=[5] * 23 + [1, 2],
        broken_rate=[0.5] * 23 + [0.4, 0.1],
    )

    out = _compute(rows)

    axes = out["axes_json"]
    assert out["verdict"] == sentiment.VERDICT_ICE
    assert axes["rule"] == "ice_point"
    assert axes["percentiles"]["limit_up_count"] <= sentiment.ICE_LIMIT_PCT
    assert axes["percentiles"]["max_streak"] <= sentiment.ICE_STREAK_PCT


def test_warming_requires_rising_streak_and_low_broken_rate():
    rows = _base(
        max_streak=[5] * 23 + [1, 2],
        broken_rate=[0.5] * 24 + [0.1],
        limit_up_count=[40] * 24 + [45],
    )

    out = _compute(rows)

    deltas = out["axes_json"]["deltas"]
    assert deltas["limit_up_count"] == 5
    assert deltas["streak_pct_prev"] < out["axes_json"]["percentiles"]["max_streak"]
    # score 的环比项用真实幅度分位（不是常数 1.0）
    assert deltas["limit_up_count_pct"] is not None
    assert out["verdict"] == sentiment.VERDICT_WARM
    assert out["axes_json"]["rule"] == "warming"


def test_conflicting_hits_recorded_but_priority_applied():
    """退潮与冰点可同时成立：优先级取退潮，但两条命中都留在 hits 里。"""
    rows = _base(
        limit_up_count=[60, 55, 50, 45, 40] * 5,
        max_streak=[5, 4, 3, 2, 1] * 5,
        broken_rate=[0.1, 0.2, 0.3, 0.4, 0.5] * 5,
    )

    out = _compute(rows)

    # 两条退潮子规则与冰点同时成立：三条都留在 hits 里，判定取优先级最高的退潮。
    rules = [hit["rule"] for hit in out["axes_json"]["hits"]]
    assert rules == ["ebb_broken_streak", "ebb_limit_up_drop", "ice_point"]
    assert out["verdict"] == sentiment.VERDICT_EBB


def test_missing_indicator_is_skipped_not_zero():
    """封成比缺失时不能当 0 参与分位：高潮判不出来，其余规则照常。"""
    rows = _base(
        max_streak=[1, 2, 3, 4, 5] * 5,
        seal_ratio_mean=[None] * 25,
    )

    out = _compute(rows)

    axes = out["axes_json"]
    assert axes["percentiles"]["seal_ratio_mean"] is None
    assert axes["indicator_samples"]["seal_ratio_mean"] == 0
    assert out["verdict"] != sentiment.VERDICT_CLIMAX
    assert out["verdict"] == sentiment.VERDICT_UNCLEAR
    assert "seal_ratio_mean" in out["evidence_json"]["indicators_missing"]


def test_single_sample_indicator_percentile_is_none():
    """🔴 review M2：窗口行数够、但某指标只有 1 个有效值时，分位必须 None。

    否则 ``<=`` 计数口径下分位恒 1.0，高潮会被单个封成比样本触发。
    """
    rows = _base(
        max_streak=[1, 2, 3, 4, 5] * 5,
        seal_ratio_mean=[None] * 24 + [10.0],
    )

    out = _compute(rows)

    axes = out["axes_json"]
    assert axes["indicator_samples"]["seal_ratio_mean"] == 1
    assert axes["percentiles"]["seal_ratio_mean"] is None
    assert out["verdict"] != sentiment.VERDICT_CLIMAX


def test_flat_streak_is_not_warming():
    """🔴 review M1：连板高度持平不能判「分位上升」（此前分母不一致导致误判）。"""
    rows = _base(
        max_streak=[5] * 25,  # 今日与昨日都是 5
        broken_rate=[0.5] * 24 + [0.1],
        limit_up_count=[40] * 24 + [45],
    )

    out = _compute(rows)

    axes = out["axes_json"]
    assert axes["deltas"]["limit_up_count"] == 5
    assert axes["percentiles"]["max_streak"] == axes["deltas"]["streak_pct_prev"]
    assert out["verdict"] != sentiment.VERDICT_WARM


def test_unclear_when_no_rule_matches():
    out = _compute(_base())

    assert out["verdict"] == sentiment.VERDICT_UNCLEAR
    assert out["score"] is None
    assert out["axes_json"]["hits"] == []


def test_delta_percentile_excludes_today_own_delta():
    """🔴 r2：今日环比自身不能进历史样本，否则分位被系统性抬高。

    历史环比全为 0、今日环比 -5（低于全部历史环比）：排除自身 → 0.0；
    含自身会算成 1/24 ≈ 0.0417（偏置 ``(n-k)/(n(n+1))`` 在今日环比处于窗口
    底部时最大）。
    """
    rows = _base(limit_up_count=[40] * 24 + [35])

    out = _compute(rows)

    deltas = out["axes_json"]["deltas"]
    assert deltas["limit_up_count"] == -5
    assert deltas["limit_up_count_pct"] == 0.0


def test_delta_percentile_needs_enough_history():
    """历史环比样本不足门槛 → None（该幅度项不参与 score，但不影响规则命中）。"""
    short = [{"limit_up_count": 10}, {"limit_up_count": 11}]  # 只有 1 个历史环比
    assert sentiment._delta_percentile(short, "limit_up_count", 1.0) is None

    enough = [{"limit_up_count": 10 + i} for i in range(6)]  # 5 个历史环比
    assert sentiment._delta_percentile(enough, "limit_up_count", 1.0) == 1.0
    assert sentiment._delta_percentile(enough, "limit_up_count", None) is None


def test_env_int_falls_back_on_invalid_value(monkeypatch):
    """🔴 r2：整数门槛的 env 写错不能崩 import，回退默认并夹到 ≥1。"""
    monkeypatch.setenv("SENTIMENT_TEST_INT", "abc")
    assert sentiment._env_int("SENTIMENT_TEST_INT", 7) == 7

    monkeypatch.setenv("SENTIMENT_TEST_INT", "12")
    assert sentiment._env_int("SENTIMENT_TEST_INT", 7) == 12

    # 0/负值会让窗口切片静默变成错误口径（``[-0:]`` = 整段序列），夹到 1。
    monkeypatch.setenv("SENTIMENT_TEST_INT", "0")
    assert sentiment._env_int("SENTIMENT_TEST_INT", 7) == 1
    monkeypatch.setenv("SENTIMENT_TEST_INT", "-3")
    assert sentiment._env_int("SENTIMENT_TEST_INT", 7) == 1


def test_evidence_json_contains_window_and_raw_row():
    rows = _base(
        max_streak=[1, 2, 3, 4, 5] * 5,
        seal_ratio_mean=[10.0, 11.0, 12.0, 13.0, 14.0] * 5,
    )

    out = _compute(rows)

    evidence = out["evidence_json"]
    assert evidence["scope"] == "market"
    assert evidence["raw"] == rows[-1]
    assert evidence["window"]["start"] == rows[0]["trade_date"]
    assert evidence["window"]["end"] == rows[-1]["trade_date"]
    assert evidence["window"]["samples"] == 25
    assert evidence["window"]["min_samples"] == sentiment.SENTIMENT_MIN_SAMPLES
    # 窗口内各日参与列可离线复现分位（review m9）
    assert len(evidence["window_rows"]) == 25
    assert evidence["window_rows"][-1]["trade_date"] == rows[-1]["trade_date"]
    assert evidence["window_rows"][-1]["limit_up_count"] == rows[-1]["limit_up_count"]
    # dedup_key 与 kinds 注释同构
    assert out["dedup_key"] == (
        f"market_sentiment:market:cn:{rows[-1]['trade_date']}"
    )
    assert out["axes_json"]["scope"] == "market"


def test_axes_expose_flat_keys_for_screening():
    """选股侧（Phase 5.1）按扁平键消费 axes_json；缺值时不写键。"""
    rows = _base(
        max_streak=[1, 2, 3, 4, 5] * 5,
        seal_ratio_mean=[10.0, 11.0, 12.0, 13.0, 14.0] * 5,
    )

    axes = _compute(rows)["axes_json"]

    assert axes["cycle"] == sentiment.VERDICT_CLIMAX
    assert axes["broken_rate"] == axes["indicators"]["broken_rate"]
    assert axes["limit_up_count"] == axes["indicators"]["limit_up_count"]

    missing = _base(broken_rate=[None] * 25)
    missing_axes = _compute(missing)["axes_json"]
    assert "broken_rate" not in missing_axes


def test_no_absolute_thresholds_in_module():
    """🔴 护栏：判定只允许分位/环比比较，不允许把绝对阈值写死进源码。"""
    source = Path(sentiment.__file__).read_text(encoding="utf-8")
    pattern = re.compile(
        r"\b(limit_up_count|limit_down_count|max_streak|broken_rate|"
        r"seal_ratio_mean|turnover_total)\b\s*(>=|<=|==|>|<)\s*[0-9]"
    )
    assert pattern.search(source) is None


# ---------------------------------------------------------------------------
# 读取失败不写状态行 / PG 落账
# ---------------------------------------------------------------------------


def test_upstream_failure_writes_nothing(monkeypatch):
    calls: list = []
    monkeypatch.setattr(sentiment.kl_reader, "market_daily", lambda day: None)
    monkeypatch.setattr(
        sentiment.prediction_store,
        "upsert_kind",
        lambda rows, kind: calls.append((rows, kind)),
    )

    out = sentiment.judge_and_persist("2026-12-11")

    assert out["persisted"] is False
    assert calls == []


def test_empty_series_writes_nothing(monkeypatch):
    calls: list = []
    monkeypatch.setattr(
        sentiment.kl_reader, "market_daily", lambda day: {"trade_date": day}
    )
    monkeypatch.setattr(
        sentiment.kl_reader, "market_daily_series", lambda start, end: []
    )
    monkeypatch.setattr(
        sentiment.prediction_store,
        "upsert_kind",
        lambda rows, kind: calls.append((rows, kind)),
    )

    out = sentiment.judge_and_persist("2026-12-11")

    assert out["persisted"] is False
    assert calls == []


def test_pg_down_returns_not_persisted(monkeypatch):
    rows = _base()
    monkeypatch.setattr(sentiment.kl_reader, "market_daily", lambda day: rows[-1])
    monkeypatch.setattr(
        sentiment.kl_reader, "market_daily_series", lambda start, end: rows
    )
    monkeypatch.setattr(sentiment.prediction_store, "_ensure_tables", lambda: None)
    monkeypatch.setattr(sentiment.prediction_store, "_get_pg_conn", lambda: None)

    out = sentiment.judge_and_persist(rows[-1]["trade_date"])

    assert out["persisted"] is False
    assert out["verdict"] == sentiment.VERDICT_UNCLEAR


def test_upstream_failure_leaves_no_pg_rows(pg_conn, monkeypatch):
    use_pg(monkeypatch, prediction_store, pg_conn)
    # 先建表：本用例验证的是「失败路径不写行」，不是「表不存在」。
    prediction_store.ensure_tables()
    monkeypatch.setattr(sentiment.kl_reader, "market_daily", lambda day: None)

    out = sentiment.judge_and_persist("2026-12-11")

    assert out["persisted"] is False
    with pg_conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM prediction_event")
        events = cur.fetchone()[0]
        cur.execute("SELECT count(*) FROM prediction_sync_state")
        states = cur.fetchone()[0]
    assert events == 0
    assert states == 0


def test_judge_and_persist_writes_row(pg_conn, monkeypatch):
    use_pg(monkeypatch, prediction_store, pg_conn)
    rows = _base(
        max_streak=[1, 2, 3, 4, 5] * 5,
        seal_ratio_mean=[10.0, 11.0, 12.0, 13.0, 14.0] * 5,
    )
    monkeypatch.setattr(sentiment.kl_reader, "market_daily", lambda day: rows[-1])
    monkeypatch.setattr(
        sentiment.kl_reader, "market_daily_series", lambda start, end: rows
    )

    out = sentiment.judge_and_persist(rows[-1]["trade_date"])

    assert out["persisted"] is True
    assert out["verdict"] == sentiment.VERDICT_CLIMAX
    assert out["added"] == 1
    assert out["backfilled"] is True
    with pg_conn.cursor() as cur:
        cur.execute("SELECT verdict, score, axes_json, evidence_json FROM prediction_event")
        verdict, score, axes, evidence = cur.fetchone()
    assert verdict == sentiment.VERDICT_CLIMAX
    assert score == 100
    assert axes["scope"] == "market"
    assert evidence["window"]["samples"] == 25
