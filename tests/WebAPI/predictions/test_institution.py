# -*- coding: utf-8 -*-
"""机构行为代理的单元测试（Phase 6 Task 6.2）。

覆盖计划 B-1 的用例：落库主键、只统计机构席位、突增需要基线、历史不足判
「样本不足」、输出不含禁用词、输出只做客观描述；另加读取窗口、env 阈值与
``judge`` 落账语义。全部离线：``seats`` 直接注入，不触网、不连 PG。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from WebAPI.disclaimer import FORBIDDEN_WORDS, assert_no_forbidden
from WebAPI.predictions import institution
from WebAPI.predictions.institution import (
    KIND,
    VERDICT_INSUFFICIENT,
    VERDICT_NORMAL,
    VERDICT_SURGE,
    compute_institution_proxy,
    judge,
)
from WebAPI.predictions.kinds import PREDICTION_KINDS
from WebAPI.signals import kl_reader

TODAY = "2026-12-11"
BASELINE_DATES = ["2026-12-04", "2026-12-07", "2026-12-08", "2026-12-09", "2026-12-10"]

#: 输出 axes 允许出现的键（客观数字 + 口径），多一个都算「加了主观内容」。
_ALLOWED_AXES_KEYS = {
    "net_amount",
    "buy_amount",
    "sell_amount",
    "seat_rows",
    "baseline_days",
    "baseline_net_mean",
    "multiple",
    "threshold_multiple",
    "unit",
    "source",
    "proxy",
}


def _seat(code: str, day: str, net: float, seat_type: int = 0) -> dict:
    """构造一条已落库形态的机构席位明细（net 可正可负）。"""
    return {
        "trade_date": day,
        "code": code,
        "seat_type": seat_type,
        "buy_amount": net if net > 0 else 0.0,
        "sell_amount": -net if net < 0 else 0.0,
        "net_amount": net,
    }


def _series(code: str, baseline_net: float, today_net: float) -> list[dict]:
    return [_seat(code, day, baseline_net) for day in BASELINE_DATES] + [
        _seat(code, TODAY, today_net)
    ]


def test_kind_registered_as_stock_proxy_and_evaluable():
    """只落突增事件，因此可按 T+N 评估（计划 6.2 的验证口径）。"""
    meta = PREDICTION_KINDS[KIND]
    assert meta["target_type"] == "stock"
    assert meta["evaluable"] is True


def test_net_buy_surge_requires_baseline_and_gap():
    """基线 100 × 5 日、当日 250 → 突增（倍数 2.5）。"""
    (row,) = compute_institution_proxy(TODAY, seats=_series("sh.600000", 100.0, 250.0))
    assert row["verdict"] == VERDICT_SURGE
    assert row["axes_json"]["baseline_days"] == 5
    assert row["axes_json"]["baseline_net_mean"] == pytest.approx(100.0)
    assert row["axes_json"]["multiple"] == pytest.approx(2.5)
    assert row["evidence_json"]["baseline_dates"] == BASELINE_DATES


def test_below_multiple_is_normal():
    (row,) = compute_institution_proxy(TODAY, seats=_series("sh.600000", 100.0, 150.0))
    assert row["verdict"] == VERDICT_NORMAL
    assert row["axes_json"]["multiple"] == pytest.approx(1.5)


def test_insufficient_history_yields_sample_insufficient():
    """只有 2 个基线交易日（< 3）→ 样本不足，且不编造倍数。"""
    seats = [_seat("sh.600000", day, 100.0) for day in BASELINE_DATES[-2:]]
    seats.append(_seat("sh.600000", TODAY, 900.0))
    (row,) = compute_institution_proxy(TODAY, seats=seats)
    assert row["verdict"] == VERDICT_INSUFFICIENT
    assert row["axes_json"]["baseline_days"] == 2
    assert row["axes_json"]["multiple"] is None
    assert row["axes_json"]["baseline_net_mean"] is None


def test_non_positive_baseline_never_surges():
    """基线净买入 <= 0 时没有「突增」可言，multiple=None。"""
    (row,) = compute_institution_proxy(TODAY, seats=_series("sh.600000", 0.0, 900.0))
    assert row["verdict"] == VERDICT_NORMAL
    assert row["axes_json"]["multiple"] is None


def test_missing_today_yields_no_rows():
    seats = [_seat("sh.600000", day, 100.0) for day in BASELINE_DATES]
    assert compute_institution_proxy(TODAY, seats=seats) == []


def test_empty_seats_yields_no_rows():
    assert compute_institution_proxy(TODAY, seats=[]) == []


def test_reader_window_ends_at_trade_date(monkeypatch):
    calls: list[tuple[str, str]] = []

    def fake_reader(start, end):
        calls.append((start, end))
        return []

    monkeypatch.setattr(kl_reader, "institution_seats", fake_reader)
    compute_institution_proxy(TODAY)
    (start, end), = calls
    assert end == TODAY
    # 窗口 = (max(5,3)+1) × 3 个自然日 = 18 天；钉死，防止后续缩窗口
    assert start == "2026-11-23"


def test_identical_amounts_from_multiple_types_count_once():
    """同一笔成交的多个 type 标签（金额相同）不能把净额翻倍。"""
    seats = _series("sh.600000", 100.0, 250.0) + [
        _seat("sh.600000", TODAY, 250.0, seat_type=2),
    ]
    (row,) = compute_institution_proxy(TODAY, seats=seats)
    assert row["axes_json"]["net_amount"] == 250.0
    assert row["axes_json"]["seat_rows"] == 1
    assert len(row["evidence_json"]["today_rows"]) == 2


def test_rows_missing_buy_or_sell_are_skipped_not_zeroed():
    seats = (
        _series("sh.600000", 100.0, 250.0)
        + [_seat("sz.000001", day, 100.0) for day in BASELINE_DATES]
        + [
            {
                "trade_date": TODAY,
                "code": "sz.000001",
                "seat_type": 0,
                "buy_amount": None,
                "sell_amount": 0.0,
                "net_amount": -100.0,
            }
        ]
    )
    rows = compute_institution_proxy(TODAY, seats=seats)
    assert [row["target_key"] for row in rows] == ["sh.600000"]


def test_output_axes_are_objective_only():
    (row,) = compute_institution_proxy(TODAY, seats=_series("sh.600000", 100.0, 250.0))
    axes = row["axes_json"]
    assert set(axes) == _ALLOWED_AXES_KEYS
    assert axes["unit"] == "万元"
    assert axes["source"] == "mairui_xwmx"
    assert axes["proxy"] is True
    assert "seat_rows" in axes and axes["seat_rows"] == 1


def test_output_has_no_forbidden_words():
    rows = compute_institution_proxy(TODAY, seats=_series("sh.600000", 100.0, 250.0))
    for row in rows:
        assert_no_forbidden(json.dumps(row["axes_json"], ensure_ascii=False))
        assert_no_forbidden(json.dumps(row["evidence_json"], ensure_ascii=False))
        assert_no_forbidden(row["verdict"])


def test_module_source_has_no_forbidden_words():
    """护栏：产品代码不出现禁用词（词表只在 disclaimer.py 维护）。"""
    root = Path(__file__).resolve().parents[3]
    for relative in (
        "WebAPI/predictions/institution.py",
        "Data/snapshot_institution.py",
    ):
        source = (root / relative).read_text(encoding="utf-8")
        for word in FORBIDDEN_WORDS:
            assert word not in source, f"{relative} 含禁用词 {word}"


def test_judge_persists_rows_without_backfill_flag(monkeypatch):
    captured: dict = {}

    def fake_upsert(rows, backfilled=False):
        captured["rows"] = rows
        captured["backfilled"] = backfilled
        return {"added": [{"id": 1}], "updated": 0, "persisted": True}

    monkeypatch.setattr(
        institution.prediction_store, "upsert_many", fake_upsert
    )
    monkeypatch.setattr(
        institution,
        "compute_institution_proxy",
        lambda trade_date: compute_institution_proxy(
            trade_date, seats=_series("sh.600000", 100.0, 250.0)
        ),
    )
    result = judge(TODAY)
    assert captured["backfilled"] is False
    assert len(captured["rows"]) == 1
    assert result == {
        "rows": 1,
        "surges": 1,
        "verdicts": {VERDICT_SURGE: 1},
        "added": 1,
        "updated": 0,
        "persisted": True,
    }


def test_judge_persists_only_surge_rows(monkeypatch):
    """无异常/样本不足只进任务统计，不写 prediction_event（避免污染 T+N）。"""
    captured: dict = {}

    def fake_upsert(rows, backfilled=False):
        captured["rows"] = rows
        return {"added": [], "updated": 0, "persisted": True}

    monkeypatch.setattr(institution.prediction_store, "upsert_many", fake_upsert)
    seats = (
        _series("sh.600000", 100.0, 250.0)
        + _series("sz.000001", 100.0, 120.0)
        + [_seat("sh.600519", BASELINE_DATES[0], 100.0)]
        + [_seat("sh.600519", TODAY, 900.0)]
    )
    monkeypatch.setattr(
        institution,
        "compute_institution_proxy",
        lambda trade_date: compute_institution_proxy(trade_date, seats=seats),
    )
    result = judge(TODAY)
    assert [row["target_key"] for row in captured["rows"]] == ["sh.600000"]
    assert result["rows"] == 3
    assert result["surges"] == 1
    assert result["verdicts"] == {
        VERDICT_SURGE: 1,
        VERDICT_NORMAL: 1,
        VERDICT_INSUFFICIENT: 1,
    }


def test_judge_marks_skipped_when_no_surge(monkeypatch):
    monkeypatch.setattr(
        institution,
        "compute_institution_proxy",
        lambda trade_date: compute_institution_proxy(
            trade_date, seats=_series("sh.600000", 100.0, 120.0)
        ),
    )
    result = judge(TODAY)
    assert result["skipped"] == "当日无机构席位净买入突增"
    assert result["rows"] == 1
    assert result["verdicts"] == {VERDICT_NORMAL: 1}


def test_judge_skips_when_no_rows(monkeypatch):
    monkeypatch.setattr(
        institution, "compute_institution_proxy", lambda trade_date: []
    )
    assert judge(TODAY) == {"skipped": "无机构席位数据"}


def test_thresholds_are_env_overridable(monkeypatch):
    monkeypatch.setenv("INSTITUTION_BASELINE_DAYS", "7")
    monkeypatch.setenv("INSTITUTION_SURGE_MULTIPLE", "3.5")
    assert institution._env_int("INSTITUTION_BASELINE_DAYS", 5) == 7
    assert institution._env_float("INSTITUTION_SURGE_MULTIPLE", 2.0) == 3.5
    # 非法/非正数回退默认值（阈值不能变成 0 或负数）
    monkeypatch.setenv("INSTITUTION_BASELINE_DAYS", "0")
    monkeypatch.setenv("INSTITUTION_SURGE_MULTIPLE", "abc")
    assert institution._env_int("INSTITUTION_BASELINE_DAYS", 5) == 5
    assert institution._env_float("INSTITUTION_SURGE_MULTIPLE", 2.0) == 2.0


def test_module_constants_really_read_env_at_import(monkeypatch):
    """阈值不是硬编码：reload 后模块常量随 env 变化（防止只测私有函数）。"""
    import importlib

    monkeypatch.setenv("INSTITUTION_BASELINE_DAYS", "7")
    monkeypatch.setenv("INSTITUTION_MIN_BASELINE_DAYS", "4")
    monkeypatch.setenv("INSTITUTION_SURGE_MULTIPLE", "3.5")
    try:
        reloaded = importlib.reload(institution)
        assert reloaded.BASELINE_DAYS == 7
        assert reloaded.MIN_BASELINE_DAYS == 4
        assert reloaded.SURGE_MULTIPLE == 3.5
    finally:
        monkeypatch.delenv("INSTITUTION_BASELINE_DAYS", raising=False)
        monkeypatch.delenv("INSTITUTION_MIN_BASELINE_DAYS", raising=False)
        monkeypatch.delenv("INSTITUTION_SURGE_MULTIPLE", raising=False)
        importlib.reload(institution)


def test_verdicts_registry_matches_implementation():
    """`kinds.VERDICTS` 与实现三态一致（单一注册表，防漂移）。"""
    from WebAPI.predictions.kinds import VERDICTS

    assert set(VERDICTS[KIND]) == {
        VERDICT_SURGE,
        VERDICT_NORMAL,
        VERDICT_INSUFFICIENT,
    }
