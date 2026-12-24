# -*- coding: utf-8 -*-
"""bsp_index 近 1 年窗口增量差异同步与过期数据清理单元测试（离线）。"""

from __future__ import annotations

from datetime import date, datetime
from types import SimpleNamespace

import pytest

from WebAPI import bsp_store, incremental_engine


def _row(
    bd: str,
    bt: str = "1",
    ib: bool = True,
    pr: float = 10.0,
    tk: str | None = None,
    su: bool = True,
    ld: str | None = "L4",
    ep: bool = False,
    em: str | None = None,
    el: int | None = None,
    gs: int | None = 70,
    gq: str | None = "较强",
    cs: int | None = None,
    cj=None,
) -> tuple:
    return (bd, bt, ib, pr, tk or f"{bd} 15:00:00", su, ld, ep, em, el, gs, gq, cs, cj)


class _FakeSyncCursor:
    """模拟 _sync_bsp_rows / persist_full_set 的 cursor，记录全部执行 SQL。"""

    def __init__(self, existing_rows: list[tuple]):
        self.existing_rows = existing_rows
        self.executed: list[tuple[str, object]] = []
        self.rowcount = 0

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql: str, params=None):
        s = " ".join(sql.split())
        self.executed.append((s, params))
        if s.startswith("SELECT bsp_date"):
            self._rows = list(self.existing_rows)
        else:
            self._rows = []
            self.rowcount = 1

    def executemany(self, sql: str, seq_params):
        s = " ".join(sql.split())
        items = list(seq_params)
        self.executed.append((s, items))
        self.rowcount = len(items)

    def fetchall(self):
        return list(self._rows)


class _FakeSyncConn:
    def __init__(self, cur: _FakeSyncCursor):
        self._cur = cur

    def cursor(self):
        return self._cur


class _FakePruneCursor:
    def __init__(self, batch_counts: list[int]):
        self._counts = list(batch_counts)
        self.calls: list[tuple[str, object]] = []
        self.rowcount = 0

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql: str, params=None):
        self.calls.append((" ".join(sql.split()), params))
        self.rowcount = self._counts.pop(0) if self._counts else 0


class _FakePruneConn:
    def __init__(self, batch_counts: list[int]):
        self.cur = _FakePruneCursor(batch_counts)
        self.commits = 0
        self.closed = False

    def cursor(self):
        return self.cur

    def commit(self):
        self.commits += 1

    def close(self):
        self.closed = True


def test_bsp_retention_cutoff_variants():
    assert bsp_store.bsp_retention_cutoff(date(2026, 12, 22)) == date(2025, 12, 22)
    assert bsp_store.bsp_retention_cutoff(datetime(2026, 12, 22, 23, 0)) == date(2025, 12, 22)
    assert bsp_store.bsp_retention_cutoff("2026-12-22 15:00:00") == date(2025, 12, 22)
    assert bsp_store.bsp_retention_cutoff("2026-12-22", days=30) == date(2026, 11, 22)
    with pytest.raises(ValueError):
        bsp_store.bsp_retention_cutoff("2026-12-22", days=0)


def test_sync_bsp_rows_zero_writes_when_unchanged():
    existing = [
        (date(2026, 6, 1), "1", True, "2026-06-01 15:00:00", 10.0, True, "L4", False, None, None, 70, "较强", 15, {"a": 1}),
    ]
    cur = _FakeSyncCursor(existing)
    desired = [
        _row("2026-06-01", "1", True, 10.0, "2026-06-01 15:00:00", True, "L4", False, None, None, 70, "较强", 15, {"a": 1}),
        # 早于 cutoff 的旧行应被忽略（既不插入也不删除）
        _row("2024-01-01", "2", True, 8.0, "2024-01-01 15:00:00"),
    ]
    stats = bsp_store._sync_bsp_rows(cur, "sz.000001", "D", "QFQ", desired, cutoff_date="2025-12-22")

    assert stats == {"total": 1, "inserted": 0, "updated": 0, "deleted": 0, "unchanged": 1}
    assert len(cur.executed) == 1
    assert cur.executed[0][0].startswith("SELECT bsp_date")
    assert cur.executed[0][1] == ("sz.000001", "D", "QFQ", "2025-12-22")


def test_sync_bsp_rows_minimal_diff_insert_update_delete():
    existing = [
        # 未变化
        (date(2026, 5, 1), "1", True, "2026-05-01 15:00:00", 10.0, True, "L4", False, None, None, 70, "较强", None, None),
        # 属性变更（is_sure False->True, grade_score 60->75）
        (date(2026, 12, 1), "2", True, "2026-12-01 15:00:00", 11.0, False, "L2", True, "qjt", 1, 60, "一般", None, None),
        # 窗口内已位移/失效的旧尾点 → 精确按唯一键 DELETE
        (date(2026, 12, 18), "3a", True, "2026-12-18 15:00:00", 12.0, False, "L2", False, None, None, 55, "偏弱", None, None),
    ]
    desired = [
        _row("2025-01-01", "1", True, 5.0),  # 过期行，应被过滤
        _row("2026-05-01", "1", True, 10.0),  # 未变化
        _row("2026-12-01", "2", True, 11.0, su=True, ld="L4", ep=False, em=None, el=None, gs=75, gq="较强"),  # UPDATE
        _row("2026-12-22", "3b", True, 12.5, su=False, ld="L2", gs=65, gq="一般"),  # INSERT
    ]
    cur = _FakeSyncCursor(existing)
    conn = _FakeSyncConn(cur)

    total = bsp_store.persist_full_set(
        conn,
        code="sz.000001",
        kl_type="D",
        autype="QFQ",
        bsp_rows=desired,
        structure={"bi": [], "seg": [], "zs": [], "seg_zs": []},
        pickle_bytes=b"abc",
        last_processed_time="2026-12-22 15:00:00",
        kl_type_db="K_DAY",
        autype_db="QFQ",
        config_fingerprint="fp1",
        cutoff_date="2025-12-22",
    )

    assert total == 3
    sqls = [s for s, _ in cur.executed]
    # 绝不允许出现全键 DELETE
    assert not any(s == "DELETE FROM bsp_index WHERE code=%s AND kl_type=%s AND autype=%s" for s in sqls)

    del_stmt = next((p for s, p in cur.executed if s.startswith("DELETE FROM bsp_index")), None)
    upd_stmt = next((p for s, p in cur.executed if s.startswith("UPDATE bsp_index")), None)
    ins_stmt = next((p for s, p in cur.executed if s.startswith("INSERT INTO bsp_index")), None)

    assert del_stmt == [("sz.000001", "D", "QFQ", "2026-12-18", "3a", True, "2026-12-18 15:00:00")]
    assert len(upd_stmt) == 1
    assert upd_stmt[0][-4:] == ("2026-12-01", "2", True, "2026-12-01 15:00:00")
    assert len(ins_stmt) == 1
    assert ins_stmt[0][3] == "2026-12-22"


def test_prune_expired_bsp_index_batches_until_empty():
    conn = _FakePruneConn([50000, 12345, 0])
    res = bsp_store.prune_expired_bsp_index(
        as_of="2026-12-22", days=365, batch_size=50000, conn=conn
    )
    assert res == {"cutoff_date": "2025-12-22", "deleted": 62345, "batches": 2}
    assert len(conn.cur.calls) == 3
    assert conn.cur.calls[0][1] == ("2025-12-22", 50000)
    assert conn.closed is False  # 外部传入 conn 时不代为关闭


def test_extract_bsp_rows_filters_by_cutoff_date(monkeypatch):
    class _FakeTime:
        def __init__(self, d: str):
            self._d = d
            y, m, day = (int(x) for x in d.split("-"))
            self.year = y
            self.month = m
            self.day = day
            self.hour = 0
            self.minute = 0
            self.second = 0

        def toDateStr(self, sep="-"):
            return self._d.replace("-", sep)

    def _mk_bsp(d: str):
        klu = SimpleNamespace(time=_FakeTime(d), low=10.0, high=11.0, idx=1)
        return SimpleNamespace(
            klu=klu,
            is_buy=True,
            primary_type=SimpleNamespace(value="1"),
            features=SimpleNamespace(items=lambda: []),
        )

    fake_lst = SimpleNamespace(
        getSortedBspList=lambda: [_mk_bsp("2025-12-21"), _mk_bsp("2025-12-22"), _mk_bsp("2026-12-22")],
        config=SimpleNamespace(GetBSConfig=lambda is_buy: None),
    )
    fake_kl = SimpleNamespace(bi_list=[], bs_point_lst=fake_lst)
    fake_chan = {"D": fake_kl, "code": "sz.000001"}

    monkeypatch.setattr(incremental_engine, "build_prev_close_map", lambda kl, kt: {})
    monkeypatch.setattr(incremental_engine, "bsp_is_sure", lambda bsp, lst: True)
    monkeypatch.setattr(incremental_engine, "cal_ladder", lambda *a, **k: "L4")
    monkeypatch.setattr(
        "ChanAnalyse.BuySellPoint.BSPointList.entry_point_result",
        lambda *a, **k: (False, None, None),
    )
    monkeypatch.setattr(
        incremental_engine,
        "grade_from_feature",
        lambda *a, **k: {"score": 70, "grade": "较强"},
    )
    monkeypatch.setattr(incremental_engine, "is_bsp_at_limit", lambda *a, **k: False)
    monkeypatch.setattr(incremental_engine, "_context_columns_live", lambda *a, **k: (None, None))
    monkeypatch.setattr(incremental_engine, "resolve_sub_level", lambda kt: None)

    rows = incremental_engine._extract_bsp_rows(
        fake_chan, "D", sub_result=None, code="sz.000001", cutoff_date="2025-12-22"
    )
    assert [r[0] for r in rows] == ["2025-12-22", "2026-12-22"]


def test_upsert_bsp_index_ignores_expired_date(monkeypatch):
    called = {"ensure": 0}
    monkeypatch.setattr(bsp_store, "_ensure_tables", lambda: called.__setitem__("ensure", called["ensure"] + 1))
    bsp_store.upsert_bsp_index(
        "sz.000001", "D", "QFQ", "2020-01-01", "1", True, 10.0, "2020-01-01 15:00:00"
    )
    assert called["ensure"] == 0


def test_chan_cache_enables_autocommit_and_reconnects(monkeypatch):
    from WebAPI import cache as cache_mod

    conns = []

    class _FakePgConn:
        def __init__(self):
            self.autocommit = False
            self.closed = 0
            conns.append(self)

        def close(self):
            self.closed = 1

    monkeypatch.setattr("psycopg2.connect", lambda dsn: _FakePgConn())
    cc = cache_mod.ChanCache(pg_dsn=None)
    cc.pg_dsn = "postgresql://fake"
    assert cc._ensure_conn() is True
    assert len(conns) == 1
    assert conns[0].autocommit is True
    # 未关闭时复用
    assert cc._ensure_conn() is True
    assert len(conns) == 1
    # 断开后自动重连且仍启用 autocommit
    conns[0].closed = 1
    assert cc._ensure_conn() is True
    assert len(conns) == 2
    assert conns[1].autocommit is True
