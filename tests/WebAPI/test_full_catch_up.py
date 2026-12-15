# -*- coding: utf-8 -*-
"""全市场并行补算任务分组/依赖顺序与失败隔离测试。"""

from __future__ import annotations

from WebAPI import full_catch_up


def test_group_keys_orders_children_before_parents():
    keys = [
        ("sz.000001", "D", "QFQ"),
        ("sz.000001", "M", "QFQ"),
        ("sh.600000", "D", "QFQ"),
        ("sz.000001", "5m", "NONE"),
        ("sz.000001", "W", "QFQ"),
        ("sz.000001", "30m", "NONE"),
        ("sz.000001", "60m", "NONE"),
        ("sz.000001", "15m", "NONE"),
    ]

    tasks = full_catch_up.group_keys(keys)

    assert [code for code, _ in tasks] == ["sh.600000", "sz.000001"]
    assert tasks[1][1] == [
        ("5m", "NONE"),
        ("15m", "NONE"),
        ("30m", "NONE"),
        ("60m", "NONE"),
        ("D", "QFQ"),
        ("W", "QFQ"),
        ("M", "QFQ"),
    ]


def test_process_code_isolates_key_failure(monkeypatch):
    calls = []

    def fake_recompute(code, period, autype, force_full=False):
        calls.append((code, period, autype, force_full))
        if period == "W":
            raise RuntimeError("boom")
        return {"bsp_rows": 2}

    monkeypatch.setattr(full_catch_up, "recompute_stock", fake_recompute)
    result = full_catch_up._process_code(
        ("sz.000001", [("5m", "NONE"), ("W", "QFQ"), ("D", "QFQ")])
    )

    assert calls == [
        ("sz.000001", "5m", "NONE", False),
        ("sz.000001", "W", "QFQ", False),
        ("sz.000001", "D", "QFQ", False),
    ]
    assert result["updated"] == 2
    assert result["bsp_rows"] == 4
    assert len(result["failed"]) == 1
    assert result["failed"][0]["kl_type"] == "W"


def test_process_code_forwards_force_full(monkeypatch):
    seen = []

    def fake_recompute(code, period, autype, force_full=False):
        seen.append(force_full)
        return {"bsp_rows": 0}

    monkeypatch.setattr(full_catch_up, "recompute_stock", fake_recompute)
    full_catch_up._process_code(
        ("sz.000001", [("5m", "NONE")]), force_full=True
    )
    assert seen == [True]
