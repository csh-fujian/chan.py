# -*- coding: utf-8 -*-
"""Tests for monitor BSP time normalization, context filling, and PnL enrichment."""

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import MagicMock

import pytest

from WebAPI import monitor_store


def _local_dt(y, m, d, hh=0, mm=0, ss=0) -> datetime:
    return datetime(y, m, d, hh, mm, ss).astimezone()


class TestNormalizeAndToMs:
    def test_normalize_time_str_variants(self):
        tz_p8 = timezone(timedelta(hours=8))
        dt_aware = datetime(2026, 12, 18, 23, 59, 0, tzinfo=tz_p8)
        expected_aware = dt_aware.astimezone().strftime("%Y-%m-%d %H:%M:%S")
        assert monitor_store._normalize_time_str(dt_aware) == expected_aware

        dt_naive = datetime(2026, 12, 18, 15, 0, 0)
        assert monitor_store._normalize_time_str(dt_naive) == "2026-12-18 15:00:00"

        d = date(2026, 12, 18)
        assert monitor_store._normalize_time_str(d) == "2026-12-18 00:00:00"

        iso_str = "2026-12-18T15:00:00+08:00"
        expected_iso = datetime.fromisoformat(iso_str).astimezone().strftime("%Y-%m-%d %H:%M:%S")
        assert monitor_store._normalize_time_str(iso_str) == expected_iso

        assert monitor_store._normalize_time_str("2026-12-18 00:00:00") == "2026-12-18 00:00:00"
        assert monitor_store._normalize_time_str("2026-12-18") == "2026-12-18"
        assert monitor_store._normalize_time_str("") == ""
        assert monitor_store._normalize_time_str(None) == ""

    def test_to_ms_variants(self):
        dt_naive = datetime(2026, 12, 18, 15, 0, 0)
        expected_ms = int(dt_naive.timestamp() * 1000)

        assert monitor_store._to_ms(dt_naive) == expected_ms
        assert monitor_store._to_ms("2026-12-18 15:00:00") == expected_ms
        assert monitor_store._to_ms("2026-12-18 15:00") == expected_ms

        d = date(2026, 12, 18)
        expected_d_ms = int(datetime(2026, 12, 18, 0, 0, 0).timestamp() * 1000)
        assert monitor_store._to_ms(d) == expected_d_ms
        assert monitor_store._to_ms("2026-12-18") == expected_d_ms

        tz_utc = timezone.utc
        dt_utc = datetime(2026, 12, 18, 7, 0, 0, tzinfo=tz_utc)
        assert monitor_store._to_ms("2026-12-18T07:00:00Z") == int(dt_utc.timestamp() * 1000)
        assert monitor_store._to_ms(expected_ms) == expected_ms
        assert monitor_store._to_ms("") == 0
        assert monitor_store._to_ms(None) == 0
        assert monitor_store._to_ms("not-a-date") == 0


class TestFillBspContext:
    def _mock_conn(self, fetchone_results):
        cur = MagicMock()
        cur.fetchone.side_effect = list(fetchone_results)
        cur.__enter__.return_value = cur
        cur.__exit__.return_value = False
        conn = MagicMock()
        conn.cursor.return_value = cur
        return conn, cur

    def test_chan_daily_preserves_monitor_start_time_over_stale_bsp_index(self, monkeypatch):
        conn, cur = self._mock_conn([
            ("2", True, "2025-04-29 00:00:00"),
            ("1", True, "2026-12-18 00:00:00"),
        ])
        monkeypatch.setattr(monitor_store, "_get_pg_conn", lambda: conn)
        monkeypatch.setattr("WebAPI.bsp_store.get_industries_for_codes", lambda codes: {})

        items = [
            {
                "code": "sz.000656",
                "kl_type": "D",
                "source_type": "chan",
                "entry_price": 1.23,
                "monitor_start_time": "2026-12-18 00:00:00",
            },
            {
                "code": "sh.600022",
                "kl_type": "D",
                "source_type": "chan",
                "entry_price": 1.16,
                "monitor_start_time": "2026-12-18 23:59:00",
            },
        ]
        monitor_store._fill_bsp_context(items)

        d1 = datetime.fromtimestamp(items[0]["bsp_date"] / 1000)
        assert (d1.year, d1.month, d1.day, d1.hour, d1.minute) == (2026, 12, 18, 0, 0)
        assert items[0]["bsp_type"] == "2"
        assert items[0]["direction"] == "buy"

        d2 = datetime.fromtimestamp(items[1]["bsp_date"] / 1000)
        assert (d2.year, d2.month, d2.day, d2.hour, d2.minute) == (2026, 12, 18, 23, 59)
        assert items[1]["bsp_type"] == "1"

        # Ensure SQL queries b.time_key <= string bound
        assert len(cur.execute.call_args_list) == 2
        for call in cur.execute.call_args_list:
            assert isinstance(call.args[1][2], str)

    def test_chan_intraday_preserves_hour_and_minute(self, monkeypatch):
        conn, _ = self._mock_conn([
            ("2s", True, "2026-12-18 10:30:00"),
        ])
        monkeypatch.setattr(monitor_store, "_get_pg_conn", lambda: conn)
        monkeypatch.setattr("WebAPI.bsp_store.get_industries_for_codes", lambda codes: {})

        items = [
            {
                "code": "sh.603528",
                "kl_type": "30m",
                "source_type": "chan",
                "entry_price": 10.5,
                "monitor_start_time": "2026-12-18 15:00:00",
            }
        ]
        monitor_store._fill_bsp_context(items)

        dt = datetime.fromtimestamp(items[0]["bsp_date"] / 1000)
        assert (dt.year, dt.month, dt.day, dt.hour, dt.minute) == (2026, 12, 18, 15, 0)
        assert items[0]["bsp_type"] == "2s"

    def test_watchlist_source_populates_bsp_date(self, monkeypatch):
        monkeypatch.setattr(monitor_store, "_get_pg_conn", lambda: None)
        monkeypatch.setattr("WebAPI.bsp_store.get_industries_for_codes", lambda codes: {})

        items = [
            {
                "code": "sz.000001",
                "kl_type": "D",
                "source_type": "watchlist",
                "entry_price": 11.2,
                "monitor_start_time": "2026-12-18 14:35:00",
            }
        ]
        monitor_store._fill_bsp_context(items)

        dt = datetime.fromtimestamp(items[0]["bsp_date"] / 1000)
        assert (dt.year, dt.month, dt.day, dt.hour, dt.minute) == (2026, 12, 18, 14, 35)
        assert items[0]["bsp_type"] == ""
        assert items[0]["direction"] == "buy"


class TestEnrichRealTimePnl:
    def test_includes_entry_day_even_with_2359_or_datetime(self, monkeypatch, tmp_path):
        fake_db = tmp_path / "kline.duckdb"
        fake_db.write_bytes(b"")
        monkeypatch.setattr("WebAPI.config.DUCKDB_PATH", str(fake_db))

        class FakeStore:
            def __init__(self, path, read_only=True):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def execute(self, sql):
                return [
                    ("sh.600000", "2026-12-18 00:00:00", 11.0),
                    ("sh.600000", "2026-12-17 00:00:00", 10.0),
                ]

        monkeypatch.setattr("ChanAnalyse.DataAPI.KLineStore.KLineStore", FakeStore)

        items = [
            {
                "code": "sh.600000",
                "entry_price": 10.0,
                "monitor_start_time": "2026-12-18 23:59:00",
            }
        ]
        monitor_store._enrich_with_real_time_pnl(items)
        assert items[0]["current_price"] == 11.0
        assert items[0]["current_pnl_pct"] == 10.0
        assert items[0]["change_pct"] == 10.0
        assert items[0]["max_profit"] == 10.0
        assert items[0]["max_drawdown"] == 10.0

    def test_handles_decimal_entry_price(self, monkeypatch, tmp_path):
        fake_db = tmp_path / "kline.duckdb"
        fake_db.write_bytes(b"")
        monkeypatch.setattr("WebAPI.config.DUCKDB_PATH", str(fake_db))

        class FakeStore:
            def __init__(self, path, read_only=True):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def execute(self, sql):
                return [
                    ("sh.600000", "2026-12-18 00:00:00", 11.0),
                    ("sh.600000", "2026-12-17 00:00:00", 10.0),
                ]

        monkeypatch.setattr("ChanAnalyse.DataAPI.KLineStore.KLineStore", FakeStore)

        items = [
            {
                "code": "sh.600000",
                "entry_price": Decimal("10.0000"),
                "monitor_start_time": "2026-12-18 00:00:00",
            }
        ]
        monitor_store._enrich_with_real_time_pnl(items)
        assert items[0]["current_price"] == 11.0
        assert items[0]["current_pnl_pct"] == 10.0
        assert items[0]["change_pct"] == 10.0

    def test_row_to_dict_converts_decimal_columns_to_float(self):
        row = (
            1,
            "sh.600000",
            "D",
            datetime(2026, 12, 18, 0, 0, 0),
            Decimal("10.5000"),
            "completed",
            Decimal("11.5500"),
            datetime(2026, 12, 19, 15, 0, 0),
            Decimal("10.0000"),
            datetime(2026, 12, 18, 16, 0, 0),
            "chan",
            None,
            None,
        )
        d = monitor_store._row_to_dict(row, stock_name="浦发银行")
        assert type(d["entry_price"]) is float and d["entry_price"] == 10.5
        assert type(d["sold_price"]) is float and d["sold_price"] == 11.55
        assert type(d["pnl_pct"]) is float and d["pnl_pct"] == 10.0


def test_live_pg_roundtrip_preserves_bsp_times():
    conn = monitor_store._get_pg_conn()
    if conn is None:
        pytest.skip("PG_DSN not configured or PostgreSQL unreachable")
    conn.close()

    group = monitor_store.create_group("__tmp_test_bsp_time_roundtrip__")
    assert group is not None
    gid = group["id"]
    try:
        m_daily = monitor_store.create_monitor(
            code="sh.600022",
            kl_type="D",
            entry_price=1.16,
            monitor_start_time="2026-12-18 00:00:00",
            group_id=gid,
        )
        m_30m = monitor_store.create_monitor(
            code="sh.603528",
            kl_type="30m",
            entry_price=10.0,
            monitor_start_time="2026-12-18 15:00:00",
            group_id=gid,
        )
        assert m_daily and m_30m

        rows = monitor_store.list_monitoring(group_id=gid)
        by_id = {r["id"]: r for r in rows}

        d_row = by_id[m_daily["id"]]
        assert d_row["monitor_start_time"] == "2026-12-18 00:00:00"
        d_dt = datetime.fromtimestamp(d_row["bsp_date"] / 1000)
        assert (d_dt.year, d_dt.month, d_dt.day, d_dt.hour, d_dt.minute) == (2026, 12, 18, 0, 0)

        m_row = by_id[m_30m["id"]]
        assert m_row["monitor_start_time"] == "2026-12-18 15:00:00"
        m_dt = datetime.fromtimestamp(m_row["bsp_date"] / 1000)
        assert (m_dt.year, m_dt.month, m_dt.day, m_dt.hour, m_dt.minute) == (2026, 12, 18, 15, 0)
    finally:
        monitor_store.delete_group(gid)
