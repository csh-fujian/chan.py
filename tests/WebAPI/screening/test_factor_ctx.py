# -*- coding: utf-8 -*-
"""选股因子上下文契约（Phase 5 Task 5.3）：只读落库数据、股池内分位。"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

from WebAPI.screening import factor_ctx
from WebAPI.signals import kl_reader

_SCRIPT_PATH = (
    Path(__file__).resolve().parents[3]
    / "Script"
    / "check_factor_collinearity.py"
)


def _patch_reader(monkeypatch, ids, snapshot):
    monkeypatch.delenv(factor_ctx.COLLINEAR_IDS_ENV, raising=False)
    monkeypatch.delenv(factor_ctx.COLLINEAR_FILE_ENV, raising=False)
    monkeypatch.setattr(kl_reader, "factor_ids", lambda date: list(ids))
    monkeypatch.setattr(kl_reader, "factor_catalog", lambda date: {})
    monkeypatch.setattr(
        kl_reader,
        "factor_snapshot",
        lambda codes, factor_ids, date: {
            code: mapping
            for code, mapping in snapshot.items()
            if code in set(codes)
        },
    )


def _values(result, code, factor_id):
    return result["codes"][code][factor_id]


def test_builds_from_factor_daily(monkeypatch):
    _patch_reader(
        monkeypatch,
        ["mom20"],
        {"sz.000001": {"mom20": 1.0}, "sz.000002": {"mom20": 2.0}},
    )

    result = factor_ctx.build_factor_context(
        ["sz.000001", "sz.000002"], "2026-12-11"
    )

    assert result["scope"] == "pool"
    assert result["trade_date"] == "2026-12-11"
    assert result["factor_ids"] == ["mom20"]
    assert _values(result, "sz.000001", "mom20") == {"value": 1.0, "pct": 0.0}
    assert _values(result, "sz.000002", "mom20") == {"value": 2.0, "pct": 1.0}


def test_pct_computed_within_pool(monkeypatch):
    _patch_reader(
        monkeypatch,
        ["f"],
        {code: {"f": value} for code, value in (("a", 1), ("b", 2), ("c", 3))},
    )

    result = factor_ctx.build_factor_context(["a", "b", "c"], "2026-12-11")

    assert _values(result, "a", "f")["pct"] == pytest.approx(0.0)
    assert _values(result, "b", "f")["pct"] == pytest.approx(0.5)
    assert _values(result, "c", "f")["pct"] == pytest.approx(1.0)


def test_null_value_is_none_not_zero(monkeypatch):
    _patch_reader(
        monkeypatch,
        ["f"],
        {"a": {"f": None}, "b": {"f": 5.0}},
    )

    result = factor_ctx.build_factor_context(["a", "b"], "2026-12-11")

    assert _values(result, "a", "f") == {"value": None, "pct": None}
    assert _values(result, "b", "f")["value"] == 5.0


def test_north_fields_excluded(monkeypatch):
    _patch_reader(
        monkeypatch,
        ["north_net", "mom20"],
        {"a": {"north_net": 1.0, "mom20": 2.0}},
    )

    result = factor_ctx.build_factor_context(
        ["a"], "2026-12-11", factor_ids=["north_net", "mom20"]
    )

    assert result["factor_ids"] == ["mom20"]
    assert "north_net" not in result["codes"]["a"]


def test_missing_factor_daily_returns_none(monkeypatch):
    _patch_reader(monkeypatch, [], {})
    assert factor_ctx.build_factor_context(["a"], "2026-12-11") is None

    _patch_reader(monkeypatch, ["f"], {})
    assert factor_ctx.build_factor_context(["a"], "2026-12-11") is None


def test_no_http_calls(monkeypatch):
    from ChanAnalyse.DataAPI import mairui_client

    def boom(*args, **kwargs):
        raise AssertionError("选股因子上下文不得发 HTTP 请求")

    monkeypatch.setattr(mairui_client.MairuiClient, "get", boom)
    monkeypatch.setattr(mairui_client.MairuiClient, "post", boom)
    _patch_reader(monkeypatch, ["f"], {"a": {"f": 1.0}})

    assert factor_ctx.build_factor_context(["a"], "2026-12-11") is not None


def test_factor_ids_not_hardcoded(monkeypatch):
    _patch_reader(
        monkeypatch,
        ["f1", "f2"],
        {"a": {"f1": 1.0, "f2": 9.0}},
    )

    result = factor_ctx.build_factor_context(
        ["a"], "2026-12-11", factor_ids=["f1"]
    )

    assert result["factor_ids"] == ["f1"]
    assert set(result["codes"]["a"]) == {"f1"}


def _load_script():
    spec = importlib.util.spec_from_file_location(
        "check_factor_collinearity", _SCRIPT_PATH
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_collinearity_script_flags_high_corr():
    module = _load_script()
    structure = {"a": 1.0, "b": 2.0, "c": 3.0, "d": 4.0, "e": 5.0}
    factors = {
        "momentum": {"a": 2.0, "b": 4.0, "c": 6.0, "d": 8.0, "e": 10.0},
        "noise": {"a": 4.0, "b": 1.0, "c": 3.0, "d": 2.0, "e": 5.0},
    }

    rows = {
        row["factor_id"]: row
        for row in module.correlation_table(factors, structure)
    }

    assert rows["momentum"]["collinear"] is True
    assert rows["momentum"]["r"] == pytest.approx(1.0)
    assert rows["noise"]["collinear"] is False


def test_collinear_factors_excluded_by_env(monkeypatch):
    _patch_reader(
        monkeypatch,
        ["f1", "f2"],
        {"a": {"f1": 1.0, "f2": 2.0}},
    )
    monkeypatch.setenv(factor_ctx.COLLINEAR_IDS_ENV, "f2")

    result = factor_ctx.build_factor_context(["a"], "2026-12-11")

    assert result["factor_ids"] == ["f1"]
    assert "f2" not in result["codes"]["a"]


def test_collinear_factors_excluded_by_file(monkeypatch, tmp_path):
    _patch_reader(
        monkeypatch,
        ["f1", "f2"],
        {"a": {"f1": 1.0, "f2": 2.0}},
    )
    path = tmp_path / "collinear.json"
    path.write_text('{"collinear": ["f2"]}', encoding="utf-8")
    monkeypatch.setenv(factor_ctx.COLLINEAR_FILE_ENV, str(path))

    result = factor_ctx.build_factor_context(["a"], "2026-12-11")

    assert result["factor_ids"] == ["f1"]


def test_collinear_payload_lists_flagged_factors():
    module = _load_script()
    rows = [
        {"factor_id": "a", "collinear": True, "samples": 10},
        {"factor_id": "b", "collinear": False, "samples": 10},
    ]

    payload = module.collinear_payload(rows, "2026-12-11", 0.7)

    assert payload["collinear"] == ["a"]
    assert payload["threshold"] == 0.7


def test_category_filter_applies_to_default_factor_list(monkeypatch):
    _patch_reader(
        monkeypatch,
        ["mom", "pe", "sent"],
        {
            "a": {"mom": 1.0, "pe": 5.0, "sent": 2.0},
        },
    )
    monkeypatch.setattr(
        kl_reader,
        "factor_catalog",
        lambda date: {
            "mom": {"category": "momentum"},
            "pe": {"category": "valuation"},
            "sent": {"category": "sentiment"},
        },
    )

    result = factor_ctx.build_factor_context(["a"], "2026-12-11")

    assert result["factor_ids"] == ["mom", "sent"]
    assert set(result["codes"]["a"]) == {"mom", "sent"}


def test_explicit_factor_ids_skip_category_filter(monkeypatch):
    _patch_reader(
        monkeypatch,
        ["mom", "pe"],
        {"a": {"mom": 1.0, "pe": 5.0}},
    )
    monkeypatch.setattr(
        kl_reader,
        "factor_catalog",
        lambda date: {
            "mom": {"category": "momentum"},
            "pe": {"category": "valuation"},
        },
    )

    result = factor_ctx.build_factor_context(
        ["a"], "2026-12-11", factor_ids=["pe"]
    )

    assert result["factor_ids"] == ["pe"]


def test_small_sample_collinear_is_not_flagged():
    module = _load_script()
    structure = {"a": 1.0, "b": 2.0, "c": 3.0, "d": 4.0}
    factors = {"f": {"a": 2.0, "b": 4.0, "c": 6.0, "d": 8.0}}

    rows = module.correlation_table(factors, structure)

    assert rows[0]["samples"] == 4
    assert rows[0]["collinear"] is False
    assert module.collinear_payload(rows, "2026-12-11", 0.7)["collinear"] == []
