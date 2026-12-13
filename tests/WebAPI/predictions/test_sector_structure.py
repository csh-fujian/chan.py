# -*- coding: utf-8 -*-
"""板块结构轴只读消费（Phase 4 Task 4.4）单元测试。

全部用例 monkeypatch ``sector_structure_store``，不连 PG；最后一条是源码
护栏：本模块不得 import/调用缠论计算。
"""

from __future__ import annotations

import inspect

import WebAPI.predictions.sector_structure as ss

DATE = "2026-12-11"


def _row(**overrides) -> dict:
    row = {
        "sector_code": "BK0995",
        "kl_type": "K_DAY",
        "trade_date": DATE,
        "has_bsp": False,
        "bsp_types": None,
        "bsp_is_buy": None,
        "bsp_date": None,
        "bsp_is_sure": None,
        "last_zs_high": 1100.0,
        "last_zs_low": 1000.0,
        "price": 1050.0,
        "structure_json": {"bi": 3, "seg": 1},
    }
    row.update(overrides)
    return row


def test_returns_none_when_table_absent(monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("relation sector_structure does not exist")

    monkeypatch.setattr(ss.store, "get_sector_structure", boom)

    assert ss.load_sector_structure("BK0995", DATE) is None


def test_returns_none_when_sector_missing(monkeypatch):
    monkeypatch.setattr(ss.store, "get_sector_structure", lambda *args: None)

    assert ss.load_sector_structure("BK9999", DATE) is None


def test_kl_type_fallback(monkeypatch):
    calls: list[str] = []

    def fake_get(code, kl_type, day):
        calls.append(kl_type)
        return _row(kl_type=kl_type) if kl_type == "K_60M" else None

    monkeypatch.setattr(ss.store, "get_sector_structure", fake_get)

    row = ss.load_sector_structure("BK0995", DATE)

    assert row["kl_type"] == "K_60M"
    assert calls == ["K_DAY", "K_60M"]


def test_bsp_buy_scores_higher_than_sell():
    buy = _row(
        has_bsp=True,
        bsp_is_buy=True,
        bsp_date=DATE,
        bsp_is_sure=True,
        price=1080.0,
    )
    sell = _row(has_bsp=True, bsp_is_buy=False, price=980.0)

    assert ss.structure_score(buy, DATE) == ss.SCORE_BUY_SURE
    assert ss.structure_score(sell, DATE) == ss.SCORE_BREAK
    assert ss.structure_score(buy, DATE) > ss.structure_score(sell, DATE)


def test_unconfirmed_or_stale_buy_scores_lower():
    unsure = _row(has_bsp=True, bsp_is_buy=True, bsp_date=DATE, bsp_is_sure=False)
    stale = _row(has_bsp=True, bsp_is_buy=True, bsp_date="2026-11-01", bsp_is_sure=True)

    assert ss.structure_score(unsure, DATE) == ss.SCORE_BUY_UNSURE
    assert ss.structure_score(stale, DATE) == ss.SCORE_STALE_BUY


def test_below_zs_marks_structure_break():
    row = _row(price=990.0, last_zs_low=1000.0)

    assert ss.is_break(row) is True
    assert ss.structure_score(row, DATE) == ss.SCORE_BREAK
    assert ss.is_break(_row(price=1150.0)) is False
    assert ss.is_break(None) is None


def test_structure_json_passed_through_for_evidence(monkeypatch):
    row = _row(structure_json={"bi": [1, 2, 3], "zs": [{"low": 1000}]})
    monkeypatch.setattr(ss.store, "get_sector_structure", lambda *args: row)

    loaded = ss.load_sector_structure("BK0995", DATE)

    assert loaded["structure_json"] == {"bi": [1, 2, 3], "zs": [{"low": 1000}]}


def test_structure_scores_batch_skips_missing(monkeypatch):
    rows = [
        _row(sector_code="BK1", price=1080.0),
        _row(sector_code="BK3", has_bsp=True, bsp_is_buy=True, bsp_date=DATE),
    ]
    monkeypatch.setattr(
        ss.store, "list_structures", lambda codes, start, end: rows
    )

    scores = ss.structure_scores(DATE, ["BK1", "BK2", "BK3"])

    assert set(scores) == {"BK1", "BK3"}
    assert scores["BK3"] == ss.SCORE_BUY_SURE


def test_batch_read_uses_one_query(monkeypatch):
    """批量读只调一次 list_structures（逐码循环会开 4288 个 PG 连接）。"""
    calls: list[tuple] = []

    def fake_list(codes, start, end):
        calls.append((tuple(codes), start, end))
        return []

    monkeypatch.setattr(ss.store, "list_structures", fake_list)

    assert ss.load_structure_rows(DATE, [f"BK{i:04d}" for i in range(1, 51)]) == {}
    assert len(calls) == 1
    assert len(calls[0][0]) == 50


def test_batch_read_prefers_k_day_over_k_60m(monkeypatch):
    rows = [
        _row(sector_code="BK1", kl_type="K_60M", price=900.0),
        _row(sector_code="BK1", kl_type="K_DAY", price=1080.0),
    ]
    monkeypatch.setattr(ss.store, "list_structures", lambda *args: rows)

    loaded = ss.load_structure_rows(DATE, ["BK1"])

    assert loaded["BK1"]["kl_type"] == "K_DAY"
    assert loaded["BK1"]["price"] == 1080.0


def test_batch_read_falls_back_to_k_60m(monkeypatch):
    rows = [_row(sector_code="BK1", kl_type="K_60M", price=900.0)]
    monkeypatch.setattr(ss.store, "list_structures", lambda *args: rows)

    loaded = ss.load_structure_rows(DATE, ["BK1"])

    assert loaded["BK1"]["kl_type"] == "K_60M"


def test_batch_read_failure_is_open(monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("PG down")

    monkeypatch.setattr(ss.store, "list_structures", boom)

    assert ss.load_structure_rows(DATE, ["BK1"]) == {}


def test_no_chan_computation_in_module():
    """源码护栏：不 import 任何缠论计算/数据访问模块（文档字符串可提及）。"""
    import ast

    tree = ast.parse(inspect.getsource(ss))
    imported: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.append(node.module or "")

    forbidden = ("ChanAnalyse", "CChan", "DuckDBAPI")
    assert not any(
        token in name for name in imported for token in forbidden
    )
