# -*- coding: utf-8 -*-
"""单元测试：盘后 60m 对账修复日线与监测标的尾根分钟线补缺。"""

from __future__ import annotations

import pandas as pd

from ChanAnalyse.DataAPI.KLineStore import KLineStore
from WebAPI.chan_watch import syncer


def _make_60m_bars(code: str, day: str, count: int = 4) -> list[dict]:
    slots = [
        ("10:30:00", 3620.39, 3627.82, 3615.94, 3616.38, 17567281800.0, 261080162357.6),
        ("11:30:00", 3615.56, 3619.47, 3604.30, 3607.20, 7387066300.0, 118421080675.5),
        ("14:00:00", 3604.45, 3610.16, 3595.26, 3604.45, 7150601200.0, 120727162491.5),
        ("15:00:00", 3604.60, 3608.51, 3595.80, 3603.06, 8834519600.0, 143958999786.9),
    ]
    rows = []
    for hhmm, o, h, lo, c, v, t in slots[:count]:
        rows.append(
            {
                "code": code,
                "kl_type": "K_60M",
                "autype": "NONE",
                "time_key": f"{day} {hhmm}",
                "open": o,
                "high": h,
                "low": lo,
                "close": c,
                "volume": v,
                "turnover": t,
                "turnover_rate": None,
                "source": "mairui",
            }
        )
    return rows


def test_reconcile_daily_from_60m_repairs_corrupted_and_missing(tmp_path, monkeypatch) -> None:
    db_file = str(tmp_path / "test_reconcile.duckdb")
    day = "2026-12-22"

    rows: list[dict] = []
    # A: 模拟 2026-12-22 上证指数 — 日线冻结在盘中快照
    rows.extend(_make_60m_bars("sh.000001", day, count=4))
    rows.append(
        {
            "code": "sh.000001",
            "kl_type": "K_DAY",
            "autype": "QFQ",
            "time_key": f"{day} 00:00:00",
            "open": 3620.39,
            "high": 3627.82,
            "low": 3615.94,
            "close": 3626.62,
            "volume": 11823807800.0,
            "turnover": 175103856231.5,
            "turnover_rate": 1.23,
            "source": "mairui",
        }
    )
    # B: 模拟 sh.000300 — 缺失当日日线
    rows.extend(_make_60m_bars("sh.000300", day, count=4))
    # C: 正常日线与 60m 完全一致 — 不得覆盖
    rows.extend(_make_60m_bars("sh.600000", day, count=4))
    rows.append(
        {
            "code": "sh.600000",
            "kl_type": "K_DAY",
            "autype": "QFQ",
            "time_key": f"{day} 00:00:00",
            "open": 3620.39,
            "high": 3627.82,
            "low": 3595.26,
            "close": 3603.06,
            "volume": 40939468900.0,
            "turnover": 644187405311.5,
            "turnover_rate": 0.88,
            "source": "mairui",
        }
    )
    # D: 60m 不足 4 根 — 不得合成日线
    rows.extend(_make_60m_bars("sz.000001", day, count=3))

    with KLineStore(db_file) as store:
        store.upsert(pd.DataFrame(rows))

    invalidated: list[tuple[list, str]] = []
    monkeypatch.setattr(
        syncer,
        "_invalidate_recompute_cursors",
        lambda keys, d: invalidated.append((list(keys), d)) or len(keys),
    )

    res = syncer.reconcile_daily_from_60m(day, db_path=db_file, invalidate_cursors=True)
    assert res["checked"] == 3
    assert res["repaired"] == 2
    assert res["missing_filled"] == 1
    assert res["corrupted_fixed"] == 1
    assert res["cursors_invalidated"] == 2
    assert set(invalidated[0][0]) == {
        ("sh.000001", "K_DAY", "QFQ"),
        ("sh.000300", "K_DAY", "QFQ"),
    }

    with KLineStore(db_file, read_only=True) as store:
        a_row = store.execute(
            "SELECT open, high, low, close, volume, turnover, turnover_rate, source FROM kline WHERE code='sh.000001' AND kl_type='K_DAY'"
        )[0]
        assert a_row == (3620.39, 3627.82, 3595.26, 3603.06, 40939468900.0, 644187405311.5, 1.23, "mairui_60m_agg")

        b_row = store.execute(
            "SELECT close, volume, source FROM kline WHERE code='sh.000300' AND kl_type='K_DAY'"
        )[0]
        assert b_row == (3603.06, 40939468900.0, "mairui_60m_agg")

        c_row = store.execute(
            "SELECT source FROM kline WHERE code='sh.600000' AND kl_type='K_DAY'"
        )[0]
        assert c_row == ("mairui",)

        d_rows = store.execute(
            "SELECT * FROM kline WHERE code='sz.000001' AND kl_type='K_DAY'"
        )
        assert d_rows == []

    # 幂等性：再次执行应 0 修复
    res2 = syncer.reconcile_daily_from_60m(day, db_path=db_file, invalidate_cursors=True)
    assert res2["repaired"] == 0


def test_backfill_incomplete_monitored_minutes(tmp_path, monkeypatch) -> None:
    db_file = str(tmp_path / "test_backfill.duckdb")
    day = "2026-12-22"

    rows: list[dict] = []
    # K_5M 只有 47 根（缺 15:00:00）
    for i in range(47):
        if i < 24:
            mins = 30 + (i + 1) * 5
        else:
            mins = 13 * 60 + (i - 23) * 5 - 9 * 60
        total_m = 9 * 60 + mins
        hh, mm = divmod(total_m, 60)
        rows.append(
            {
                "code": "sh.000001",
                "kl_type": "K_5M",
                "autype": "NONE",
                "time_key": f"{day} {hh:02d}:{mm:02d}:00",
                "open": 1.0,
                "high": 1.0,
                "low": 1.0,
                "close": 1.0,
                "volume": 100.0,
                "turnover": 100.0,
                "turnover_rate": None,
                "source": "mairui",
            }
        )
    # K_15M / K_30M / K_60M 均完整
    for kl_name, count in (("K_15M", 16), ("K_30M", 8), ("K_60M", 4)):
        for i in range(count):
            tk = f"{day} 15:00:00" if i == count - 1 else f"{day} {10 + (i % 5):02d}:{i % 50:02d}:00"
            rows.append(
                {
                    "code": "sh.000001",
                    "kl_type": kl_name,
                    "autype": "NONE",
                    "time_key": tk,
                    "open": 1.0,
                    "high": 1.0,
                    "low": 1.0,
                    "close": 1.0,
                    "volume": 100.0,
                    "turnover": 100.0,
                    "turnover_rate": None,
                    "source": "mairui",
                }
            )

    with KLineStore(db_file) as store:
        store.upsert(pd.DataFrame(rows))

    synced: list[tuple[str, str]] = []
    monkeypatch.setattr(
        syncer,
        "sync_target_period",
        lambda code, period, db_path=None: synced.append((code, period))
        or {"ok": True, "synced_rows": 48, "latest_time": f"{day} 15:00:00"},
    )
    invalidated: list[list] = []
    monkeypatch.setattr(
        syncer,
        "_invalidate_recompute_cursors",
        lambda keys, d: invalidated.append(list(keys)) or len(keys),
    )

    res = syncer.backfill_incomplete_monitored_minutes(
        {"sh.000001"}, day, db_path=db_file, invalidate_cursors=True
    )
    assert synced == [("sh.000001", "5m")]
    assert res["incomplete"] == 1
    assert len(res["backfilled"]) == 1
    assert res["cursors_invalidated"] == 1
    assert invalidated == [[("sh.000001", "K_5M", "NONE")]]
