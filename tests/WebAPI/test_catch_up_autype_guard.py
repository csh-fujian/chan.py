# -*- coding: utf-8 -*-
"""整分支 review C-1：catch_up 不得把分钟级非不复权键写回 PG。

DuckDB 的分钟线若仍是迁移前的 ``QFQ``，``list_stale_keys`` 会把这些键原样交给
``catch_up`` → ``recompute_stock``，重新写出分钟级 QFQ 的买卖点/结构/快照/游标，
静默撤销 T12 的清理。守卫要求：

- ``list_stale_keys`` 过滤掉「分钟级 + autype != NONE」的键并打 error；
- ``recompute_stock`` 自身也拒绝（直接调用路径的兜底），返回 ``None``；
- ``catch_up`` 面对这类键时不调用 ``recompute_stock``。

不连 PG、不碰默认 DuckDB：KLineStore / 游标 / ST 过滤全部替身。
"""

from __future__ import annotations

import logging

import pytest

from WebAPI import incremental_engine as ie


class _FakeDuckStore:
    """``KLineStore`` 最小替身：``execute`` 返回预设行。"""

    rows: list[tuple] = []

    def __init__(self, *args, **kwargs):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, sql, params=None):
        return list(type(self).rows)


@pytest.fixture
def fake_duck(monkeypatch):
    monkeypatch.setattr(ie, "KLineStore", _FakeDuckStore)
    monkeypatch.setattr(ie, "_duckdb_path", lambda: "unused.duckdb")
    monkeypatch.setattr(ie, "_load_cursor_map", lambda: {})
    monkeypatch.setattr(ie, "_exclude_st_keys", lambda keys: keys)
    _FakeDuckStore.rows = []
    return _FakeDuckStore


def test_list_stale_keys_drops_minute_non_none_and_logs(fake_duck, caplog):
    """分钟级 QFQ 键被剔除（error 日志），分钟级 NONE / 日线 QFQ 保留。"""
    fake_duck.rows = [
        ("sz.000001", "K_5M", "QFQ", "2026-12-11 15:00:00"),
        ("sz.000001", "K_5M", "NONE", "2026-12-11 15:00:00"),
        ("sz.000001", "K_DAY", "QFQ", "2026-12-11 00:00:00"),
    ]

    with caplog.at_level(logging.ERROR, logger="incremental_engine"):
        keys = ie.list_stale_keys(force=True)

    assert keys == [
        ("sz.000001", "5m", "NONE"),
        ("sz.000001", "D", "QFQ"),
    ]
    messages = [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]
    assert any("分钟级" in m and "migrate_minute_autype" in m for m in messages), messages


def test_catch_up_does_not_recompute_minute_qfq(fake_duck, monkeypatch, caplog):
    """端到端：catch_up 扫描到分钟级 QFQ 时不调用 recompute_stock，且打 error。"""
    fake_duck.rows = [("sz.000001", "K_5M", "QFQ", "2026-12-11 15:00:00")]
    monkeypatch.setattr(ie, "PG_DSN", "postgresql://fake/db")

    called = []
    monkeypatch.setattr(
        ie, "recompute_stock", lambda *a, **k: called.append((a, k)) or {"code": "x"}
    )

    with caplog.at_level(logging.ERROR, logger="incremental_engine"):
        summary = ie.catch_up()

    assert called == []
    assert summary["scanned"] == 0
    assert summary["updated"] == 0
    assert any("分钟级" in r.getMessage() for r in caplog.records)


def test_recompute_stock_rejects_minute_qfq_directly(monkeypatch, caplog):
    """直接调用路径的兜底：recompute_stock(minute, QFQ) 返回 None 并打 error。"""
    monkeypatch.setattr(ie, "PG_DSN", "postgresql://fake/db")

    with caplog.at_level(logging.ERROR, logger="incremental_engine"):
        assert ie.recompute_stock("sz.000001", "5m", autype="QFQ") is None

    messages = [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]
    assert any("autype=QFQ" in m for m in messages), messages
