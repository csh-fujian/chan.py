# -*- coding: utf-8 -*-
"""``Script/backfill_market_daily.py`` 回补两张表的单元测试。

Phase 4 review 修复：回补脚本原先只写 ``market_daily``（用的是兼容包装
``collect_market_daily``），历史日的 ``limit_pool_daily`` 恒空 → 4.1 的「涨停
聚集轴 / 情绪轴」与 4.3 的分歧判定在历史日全部退化为 ``None``。

这里只钉住「两张表都落库」，HTTP 细节由 ``test_limit_pool_daily.py`` 覆盖。
"""

from __future__ import annotations

import Script.backfill_market_daily as bf
from ChanAnalyse.DataAPI.DuckStore import DuckStore

DAY = "2026-12-11"


def _market_row(day: str) -> dict:
    return {
        "trade_date": day,
        "limit_up_count": 2,
        "limit_down_count": 0,
        "broken_count": 1,
        "max_streak": 3,
        "up_count": 2000,
        "down_count": 1500,
        "flat_count": 100,
        "source": "mairui",
        "collected_at": "2026-12-11T16:00:00+08:00",
    }


def _detail_rows(day: str) -> list[dict]:
    return [
        {
            "trade_date": day,
            "code": "sh.600000",
            "name": "浦发银行",
            "industry": "银行",
            "pool": "limit_up",
            "change_pct": 10.0,
            "turnover": 2.0e8,
            "streak": 1,
            "broken_count": 0,
            "seal_amount": 5.0e7,
            "seal_ratio": 60.0,
            "seal_flow_ratio": 3.0,
            "source": "mairui",
            "collected_at": "2026-12-11T16:00:00+08:00",
        },
        {
            "trade_date": day,
            "code": "sh.600001",
            "name": "邯郸银行",
            "industry": "银行",
            "pool": "broken",
            "change_pct": 4.0,
            "turnover": 1.0e8,
            "streak": None,
            "broken_count": 1,
            "seal_amount": None,
            "seal_ratio": None,
            "seal_flow_ratio": None,
            "source": "mairui",
            "collected_at": "2026-12-11T16:00:00+08:00",
        },
    ]


def test_backfill_writes_both_tables(monkeypatch, tmp_db_path):
    import Data.snapshot_market as sm

    def fake_snapshot(client, day, **kwargs):
        return _market_row(day), _detail_rows(day)

    monkeypatch.setattr(sm, "collect_market_snapshot", fake_snapshot)

    stats = bf.backfill([DAY], db_path=tmp_db_path, client=object())

    assert stats["rows"] == 1
    assert stats["written"] == 1
    assert stats["detail_rows"] == 2
    assert stats["detail_written"] == 2
    assert stats["failed"] == []

    with DuckStore(tmp_db_path, read_only=True) as store:
        market = store.query("market_daily")
        detail = store.query("limit_pool_daily")
    assert len(market) == 1
    assert len(detail) == 2
    assert set(detail["pool"]) == {"limit_up", "broken"}


def test_backfill_keeps_going_after_one_day_fails(monkeypatch, tmp_db_path):
    """单日采集失败不中断整轮，且失败日不写任何表。"""
    import Data.snapshot_market as sm

    def fake_snapshot(client, day, **kwargs):
        if day == "2026-12-10":
            raise RuntimeError("upstream down")
        return _market_row(day), _detail_rows(day)

    monkeypatch.setattr(sm, "collect_market_snapshot", fake_snapshot)

    stats = bf.backfill(
        ["2026-12-10", DAY], db_path=tmp_db_path, client=object()
    )

    assert stats["failed"] == ["2026-12-10"]
    assert stats["rows"] == 1
    assert stats["detail_written"] == 2

    with DuckStore(tmp_db_path, read_only=True) as store:
        detail = store.query("limit_pool_daily")
    assert set(detail["trade_date"]) == {DAY}


def test_backfill_writes_market_only_when_no_details(monkeypatch, tmp_db_path):
    """某日池明细为空（如早期字段缺失）时，market_daily 照常落库。"""
    import Data.snapshot_market as sm

    monkeypatch.setattr(
        sm, "collect_market_snapshot", lambda client, day, **kw: (_market_row(day), [])
    )

    stats = bf.backfill([DAY], db_path=tmp_db_path, client=object())

    assert stats["written"] == 1
    assert stats["detail_rows"] == 0
    assert stats["detail_written"] == 0
