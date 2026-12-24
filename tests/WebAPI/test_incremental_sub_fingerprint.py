# -*- coding: utf-8 -*-
"""Regression tests for sub-level snapshot fingerprint validation and bottom-up period ordering.

1. ``list_stale_keys`` orders periods within the same stock strictly bottom-up
   (``5m -> 15m -> 30m -> 60m -> D -> W -> M``) while keeping codes sorted.
2. ``_compute_sub_for_l1`` skips stale/missing-fingerprint snapshots and falls
   back to ``_compute_full`` with current config.
3. ``_compute_sub_for_l1`` reuses the snapshot via ``_compute_incremental`` when
   the snapshot fingerprint matches ``fp``.
4. ``recompute_stock`` passes its computed ``fp`` into ``_compute_sub_for_l1``.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from ChanAnalyse.Common.CEnum import KL_TYPE
from WebAPI import incremental_engine as ie


class _FakeDuckStore:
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


def test_list_stale_keys_sorts_periods_bottom_up(fake_duck):
    fake_duck.rows = [
        ("sh.603078", "K_MON", "QFQ", "2026-12-22 00:00:00"),
        ("sh.603078", "K_WEEK", "QFQ", "2026-12-22 00:00:00"),
        ("sh.603078", "K_DAY", "QFQ", "2026-12-22 00:00:00"),
        ("sh.603078", "K_60M", "NONE", "2026-12-22 15:00:00"),
        ("sh.603078", "K_30M", "NONE", "2026-12-22 15:00:00"),
        ("sh.603078", "K_15M", "NONE", "2026-12-22 15:00:00"),
        ("sh.603078", "K_5M", "NONE", "2026-12-22 15:00:00"),
        ("sh.600001", "K_30M", "NONE", "2026-12-22 15:00:00"),
        ("sh.600001", "K_5M", "NONE", "2026-12-22 15:00:00"),
    ]

    keys = ie.list_stale_keys(force=True)

    assert keys == [
        ("sh.600001", "5m", "NONE"),
        ("sh.600001", "30m", "NONE"),
        ("sh.603078", "5m", "NONE"),
        ("sh.603078", "15m", "NONE"),
        ("sh.603078", "30m", "NONE"),
        ("sh.603078", "60m", "NONE"),
        ("sh.603078", "D", "QFQ"),
        ("sh.603078", "W", "QFQ"),
        ("sh.603078", "M", "QFQ"),
    ]


def _make_fake_chan(kl_type):
    bsp_lst = SimpleNamespace(getSortedBspList=lambda: [])
    sub_kl = SimpleNamespace(bs_point_lst=bsp_lst)
    return {kl_type: sub_kl}


@pytest.mark.parametrize("stored_fp", ["old_fp_1234", None])
def test_compute_sub_for_l1_falls_back_full_on_fp_mismatch(monkeypatch, stored_fp):
    calls = []

    monkeypatch.setattr(ie, "BSP_L1_PERSIST", True)
    monkeypatch.setattr(ie, "source_watermark", lambda *a, **k: "2026-12-22 15:00:00")
    monkeypatch.setattr(ie, "_get_cursor", lambda *a, **k: "2026-12-21 15:00:00")
    monkeypatch.setattr(ie, "get_snapshot_fingerprint", lambda *a, **k: stored_fp)
    monkeypatch.setattr(
        ie, "get_snapshot", lambda *a, **k: calls.append(("get_snapshot", a)) or b"snap"
    )
    monkeypatch.setattr(
        ie,
        "_compute_incremental",
        lambda *a, **k: calls.append(("incremental", a)) or _make_fake_chan(KL_TYPE.K_5M),
    )
    monkeypatch.setattr(
        ie,
        "_compute_full",
        lambda *a, **k: calls.append(("full", a)) or _make_fake_chan(KL_TYPE.K_5M),
    )

    result = ie._compute_sub_for_l1("sh.603078", KL_TYPE.K_30M, "NONE", "30m", fp="new_fp")

    assert result is not None
    assert [c[0] for c in calls] == ["full"]


def test_compute_sub_for_l1_uses_incremental_when_fp_matches(monkeypatch):
    calls = []

    monkeypatch.setattr(ie, "BSP_L1_PERSIST", True)
    monkeypatch.setattr(ie, "source_watermark", lambda *a, **k: "2026-12-22 15:00:00")
    monkeypatch.setattr(ie, "_get_cursor", lambda *a, **k: "2026-12-21 15:00:00")
    monkeypatch.setattr(ie, "get_snapshot_fingerprint", lambda *a, **k: "new_fp")
    monkeypatch.setattr(
        ie, "get_snapshot", lambda *a, **k: calls.append(("get_snapshot", a)) or b"snap"
    )
    monkeypatch.setattr(
        ie,
        "_compute_incremental",
        lambda *a, **k: calls.append(("incremental", a)) or _make_fake_chan(KL_TYPE.K_5M),
    )
    monkeypatch.setattr(
        ie,
        "_compute_full",
        lambda *a, **k: calls.append(("full", a)) or _make_fake_chan(KL_TYPE.K_5M),
    )

    result = ie._compute_sub_for_l1("sh.603078", KL_TYPE.K_30M, "NONE", "30m", fp="new_fp")

    assert result is not None
    assert [c[0] for c in calls] == ["get_snapshot", "incremental"]


def test_compute_sub_for_l1_computes_fp_when_omitted(monkeypatch):
    monkeypatch.setattr(ie, "BSP_L1_PERSIST", True)
    monkeypatch.setattr(ie, "source_watermark", lambda *a, **k: "2026-12-22 15:00:00")
    monkeypatch.setattr(ie, "_get_cursor", lambda *a, **k: "2026-12-21 15:00:00")
    monkeypatch.setattr(ie, "_make_chan_config", lambda: object())
    monkeypatch.setattr(ie, "config_fingerprint", lambda _cfg: "computed_fp")
    monkeypatch.setattr(ie, "get_snapshot_fingerprint", lambda *a, **k: "computed_fp")
    monkeypatch.setattr(ie, "get_snapshot", lambda *a, **k: b"snap")
    monkeypatch.setattr(
        ie, "_compute_incremental", lambda *a, **k: _make_fake_chan(KL_TYPE.K_5M)
    )
    monkeypatch.setattr(
        ie, "_compute_full", lambda *a, **k: (_ for _ in ()).throw(AssertionError("unexpected full"))
    )

    result = ie._compute_sub_for_l1("sh.603078", KL_TYPE.K_30M, "NONE", "30m")
    assert result is not None


def test_recompute_stock_passes_fp_to_sub_compute(monkeypatch):
    captured = {}

    class _FakeConn:
        def commit(self):
            pass

        def rollback(self):
            pass

        def close(self):
            pass

    monkeypatch.setattr(ie, "PG_DSN", "postgresql://fake/db")
    monkeypatch.setattr("WebAPI.stock_store.get_stock_name", lambda code: "江化微")
    monkeypatch.setattr("WebAPI.stock_store.is_st_name", lambda name: False)
    monkeypatch.setattr(ie, "source_watermark", lambda *a, **k: "2026-12-22 15:00:00")
    monkeypatch.setattr(ie, "_get_cursor", lambda *a, **k: "2026-12-21 15:00:00")
    monkeypatch.setattr(ie, "_make_chan_config", lambda: object())
    monkeypatch.setattr(ie, "config_fingerprint", lambda _cfg: "expected_fp_xyz")
    monkeypatch.setattr(ie, "get_snapshot_fingerprint", lambda *a, **k: "expected_fp_xyz")
    monkeypatch.setattr(ie, "get_snapshot", lambda *a, **k: None)
    monkeypatch.setattr(ie, "_compute_full", lambda *a, **k: _make_fake_chan(KL_TYPE.K_30M))
    monkeypatch.setattr(ie, "_extract_bsp_rows", lambda *a, **k: [])
    monkeypatch.setattr(ie, "_extract_structure", lambda *a, **k: {})
    monkeypatch.setattr(ie, "_dump_pickle_bytes", lambda *a, **k: b"pkl")
    monkeypatch.setattr(ie, "persist_full_set", lambda *a, **k: 0)
    monkeypatch.setattr(ie.psycopg2, "connect", lambda _dsn: _FakeConn())
    monkeypatch.setattr("WebAPI.pattern_detector.run_pattern_detection", lambda *a, **k: [])
    monkeypatch.setattr("WebAPI.pattern_store.upsert_pattern_rows", lambda *a, **k: None)

    def _fake_sub(code, kl_type, autype, canonical, fp=None):
        captured["args"] = (code, kl_type, autype, canonical)
        captured["fp"] = fp
        return None

    monkeypatch.setattr(ie, "_compute_sub_for_l1", _fake_sub)

    summary = ie.recompute_stock("sh.603078", "30m", autype="NONE")

    assert summary is not None
    assert captured["args"] == ("sh.603078", KL_TYPE.K_30M, "NONE", "30m")
    assert captured["fp"] == "expected_fp_xyz"
