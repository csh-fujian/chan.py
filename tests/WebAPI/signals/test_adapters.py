"""适配器契约：去重键、止损/目标推导、各来源行映射。"""

from __future__ import annotations

import os
from datetime import UTC, date, datetime

import pytest

from tests.conftest import use_pg
from WebAPI import bsp_store, pattern_store
from WebAPI.signals import adapters, signal_store, sync

TEST_PG_DSN = os.environ.get("TEST_PG_DSN")


def _ms(text: str) -> int:
    return int(datetime.strptime(text, "%Y-%m-%d %H:%M").timestamp() * 1000)


T0 = _ms("2026-11-25 15:00")
T1 = _ms("2026-12-01 15:00")


def test_bsp_stop_target_buy_uses_bi_low_and_zs_high():
    structure = {
        "bi": [
            {"begin": {"t": T0, "v": 11.0}, "end": {"t": T1, "v": 9.5}, "dir": "down"}
        ],
        "zs": [
            {"begin_t": T0 - 86400000, "end_t": T1, "low": 9.0, "high": 10.5}
        ],
    }
    assert adapters.bsp_stop_target(
        "sz.000001", "K_DAY", "2026-12-01", True, _structure=structure
    ) == (9.5, 10.5)
    assert adapters.bsp_stop_target(
        "sz.000001", "K_DAY", "2026-12-01", False, _structure=structure
    ) == (11.0, 9.0)
    assert adapters.bsp_stop_target(
        "sz.000001", "K_DAY", "2026-12-01", True, _structure={"bi": [], "zs": []}
    ) == (None, None)


def test_bsp_stop_target_falls_back_to_latest_bi_ending_before_instant():
    structure = {
        "bi": [
            {"begin": {"t": T0, "v": 8.0}, "end": {"t": T1, "v": 9.0}},
            {"begin": {"t": T1, "v": 9.0}, "end": {"t": T1 + 86400000, "v": 10.0}},
        ],
        "zs": [{"begin_t": T1 + 86400000, "end_t": T1 + 2 * 86400000,
                "low": 9.2, "high": 10.2}],
    }
    # 2026-12-01 15:00 恰在第二笔起点、第一笔终点：取包含的笔（第二笔）
    assert adapters.bsp_stop_target(
        "sz.000001", "K_DAY", "2026-12-01", True, _structure=structure
    )[0] == 9.0
    # 更晚的买点：无包含笔，回退到 end.t 最接近且早于该时刻的笔
    assert adapters.bsp_stop_target(
        "sz.000001", "K_DAY", "2026-12-04", True, _structure=structure
    )[0] == 9.0
    # 目标位只认 begin_t 不晚于该时刻的中枢：2026-12-01 时该中枢尚未开始
    assert adapters.bsp_stop_target(
        "sz.000001", "K_DAY", "2026-12-01", True, _structure=structure
    )[1] is None


def test_bsp_dedup_key_is_stable():
    assert (
        adapters.bsp_dedup_key("sz.000001", "K_DAY", "1", "2026-12-01 15:00")
        == "bsp:sz.000001:K_DAY:1:2026-12-01 15:00"
    )


def test_pattern_dedup_key_is_stable():
    assert (
        adapters.pattern_dedup_key(
            "sh.600000", "K_DAY", "w_bottom", "2026-12-01 15:00"
        )
        == "pattern:sh.600000:K_DAY:w_bottom:2026-12-01 15:00"
    )


def _bsp_item(**over) -> dict:
    item = {
        "code": "sz.000001",
        "name": "平安银行",
        "kl_type": "K_DAY",
        "autype": "QFQ",
        "bsp_date": "2026-12-01",
        "bsp_type": "1",
        "is_buy": True,
        "price": 10.0,
        "time_key": "2026-12-01 15:00",
        "is_sure": True,
        "ladder": "L4",
        "entry_point": False,
        "entry_method": None,
        "entry_level": None,
        "grade_score": 88.0,
        "grade_qual": "good",
    }
    item.update(over)
    return item


def test_bsp_rows_pages_through_all_items(monkeypatch):
    monkeypatch.setattr(adapters, "PAGE_SIZE", 1)
    pages = {1: [_bsp_item()], 2: [_bsp_item(bsp_type="2", time_key="2026-12-02 15:00")]}

    def fake_query(page=1, page_size=20, **kwargs):
        return {
            "items": pages.get(page, []),
            "total": 2,
            "page": page,
            "page_size": page_size,
        }

    monkeypatch.setattr(adapters.bsp_store, "query_bsp", fake_query)
    monkeypatch.setattr(
        adapters.bsp_store, "get_chan_structure", lambda *a, **k: None
    )

    rows = adapters.bsp_rows()

    assert [r["dedup_key"] for r in rows] == [
        "bsp:sz.000001:K_DAY:1:2026-12-01 15:00",
        "bsp:sz.000001:K_DAY:2:2026-12-02 15:00",
    ]
    assert rows[0]["kind"] == "bsp"
    assert rows[0]["market"] == "cn"
    assert rows[0]["direction"] == "buy"
    assert rows[0]["grade_score"] == 88.0
    assert rows[0]["source_ref"] == "bsp_index"
    assert rows[0]["payload"] == {
        "source_ref": "bsp_index",
        "bsp_date": "2026-12-01",
        "price": 10.0,
        "is_sure": True,
        "ladder": "L4",
        "entry_point": False,
        "stop": None,
        "target": None,
    }


def test_pattern_rows_payload_uses_pre_ref_price(monkeypatch):
    detail = {
        "predict": {"outcome": "pending", "pre_ref_price": 12.3, "pre_score": 60}
    }

    def fake_query(**kwargs):
        return {
            "items": [
                {
                    "code": "sh.600000",
                    "kl_type": "K_DAY",
                    "pattern_type": "w_bottom",
                    "pattern_date": date(2026, 12, 1),
                    "confirm_time_key": "2026-12-01 15:00",
                    "price": 11.0,
                    "score": 72,
                    "qual": "A",
                    "invalid": False,
                    "direction": "buy",
                    "detail": detail,
                }
            ],
            "total": 1,
        }

    monkeypatch.setattr(adapters.pattern_store, "query_patterns", fake_query)

    rows = adapters.pattern_rows()

    assert len(rows) == 1
    row = rows[0]
    assert row["kind"] == "pattern"
    assert row["type"] == "w_bottom"
    assert row["dedup_key"] == "pattern:sh.600000:K_DAY:w_bottom:2026-12-01 15:00"
    assert row["grade_score"] == 72.0
    assert row["source_ref"] == "pattern_signal"
    assert row["payload"]["predict"] == detail["predict"]
    assert row["payload"]["stop"] is None
    assert row["payload"]["target"] == 12.3


def test_strategy_row_maps_direction_and_dedup():
    row = adapters._strategy_row(
        {
            "task_id": 7,
            "code": "sz.000001",
            "signal_date": date(2026, 12, 1),
            "state": "confirmed",
            "is_buy": False,
            "entry_ref_price": 10.0,
            "stop_ref_price": 10.8,
            "payload": {"b_events": []},
        }
    )

    assert row["kind"] == "strategy"
    assert row["market"] == "cn"
    assert row["kl_type"] == ""
    assert row["type"] == "confirmed"
    assert row["direction"] == "sell"
    assert row["time_key"] == "2026-12-01"
    assert row["dedup_key"] == "strategy:7:sz.000001:2026-12-01"
    assert row["source_ref"] == "strategy_signal:is_buy"
    assert row["payload"] == {
        "source_ref": "strategy_signal:is_buy",
        "task_id": 7,
        "state": "confirmed",
        "entry_ref_price": 10.0,
        "stop": 10.8,
        "stop_ref_price": 10.8,
    }


def test_monitor_rows_emit_entry_and_settle():
    sold_at = datetime(2026, 12, 3, 15, 0, tzinfo=UTC)
    rows = adapters._monitor_rows(
        [
            {
                "id": 9,
                "code": "sz.000001",
                "kl_type": "K_DAY",
                "monitor_start_time": "2026-12-01 15:00",
                "entry_price": 10.0,
                "status": "completed",
                "sold_price": 11.0,
                "sold_at": sold_at,
                "pnl_pct": 10.0,
            }
        ]
    )

    assert [r["dedup_key"] for r in rows] == [
        "monitor:9:entry",
        "monitor:9:settle",
    ]
    entry, settle = rows
    assert entry["direction"] == "neutral"
    assert entry["time_key"] == "2026-12-01 15:00"
    assert entry["payload"]["price"] == 10.0
    assert settle["type"] == "settle"
    assert settle["time_key"] == "2026-12-03"
    assert settle["payload"]["price"] == 11.0
    assert settle["payload"]["pnl_pct"] == 10.0


def test_monitor_rows_skip_settle_when_still_monitoring():
    rows = adapters._monitor_rows(
        [
            {
                "id": 9,
                "code": "sz.000001",
                "kl_type": "K_DAY",
                "monitor_start_time": "2026-12-01 15:00",
                "entry_price": 10.0,
                "status": "monitoring",
                "sold_price": None,
                "sold_at": None,
                "pnl_pct": None,
            }
        ]
    )

    assert [r["dedup_key"] for r in rows] == ["monitor:9:entry"]


# ---------------------------------------------------------------- R15 同侧校验

def _bsp_row_with(price: float, is_buy: bool, structure: dict) -> dict:
    item = _bsp_item(price=price, is_buy=is_buy)
    cache = {(item["code"], item["kl_type"], item["autype"]): structure}
    return adapters._bsp_row(item, cache)


def test_bsp_row_buy_drops_stop_above_price():
    # 回退到更早的笔：两端 11.0/11.5，均在信号价 10 之上 → 止损不合法
    structure = {
        "bi": [
            {
                "begin": {"t": T1 - 2 * 86400000, "v": 11.0},
                "end": {"t": T1 - 86400000, "v": 11.5},
            }
        ],
        "zs": [
            {"begin_t": T1 - 86400000, "end_t": T1, "low": 9.8, "high": 10.5}
        ],
    }

    row = _bsp_row_with(10.0, True, structure)

    assert row["payload"]["stop"] is None
    assert row["payload"]["target"] == 10.5


def test_bsp_row_buy_drops_target_below_price():
    structure = {
        "bi": [
            {
                "begin": {"t": T1 - 2 * 86400000, "v": 9.0},
                "end": {"t": T1 - 86400000, "v": 9.5},
            }
        ],
        "zs": [
            {"begin_t": T1 - 86400000, "end_t": T1, "low": 9.2, "high": 9.8}
        ],
    }

    row = _bsp_row_with(10.0, True, structure)

    assert row["payload"]["stop"] == 9.0
    assert row["payload"]["target"] is None


def test_bsp_row_sell_mirrors_same_side_clamp():
    stop_side = {
        "bi": [
            {
                "begin": {"t": T1 - 2 * 86400000, "v": 9.0},
                "end": {"t": T1 - 86400000, "v": 9.5},
            }
        ],
        "zs": [
            {"begin_t": T1 - 86400000, "end_t": T1, "low": 9.5, "high": 11.0}
        ],
    }
    row = _bsp_row_with(10.0, False, stop_side)
    assert row["payload"]["stop"] is None
    assert row["payload"]["target"] == 9.5

    target_side = {
        "bi": [
            {
                "begin": {"t": T1 - 2 * 86400000, "v": 11.0},
                "end": {"t": T1 - 86400000, "v": 11.5},
            }
        ],
        "zs": [
            {"begin_t": T1 - 86400000, "end_t": T1, "low": 10.5, "high": 11.0}
        ],
    }
    row = _bsp_row_with(10.0, False, target_side)
    assert row["payload"]["stop"] == 11.5
    assert row["payload"]["target"] is None


# ---------------------------------------------------------------- 形态 target/stop

def _pattern_row_with(price, direction, predict: dict, confirmed=None) -> dict:
    detail = {"predict": predict}
    if confirmed is not None:
        detail["confirmed"] = confirmed
    item = {
        "code": "sh.600000",
        "kl_type": "K_DAY",
        "pattern_type": "w_bottom",
        "confirm_time_key": "2026-12-01 15:00",
        "price": price,
        "score": 70,
        "qual": "A",
        "invalid": False,
        "direction": direction,
        "detail": detail,
    }
    return adapters._pattern_row(item)


def test_pattern_pending_uses_ref_as_target():
    row = _pattern_row_with(
        11.0, "buy", {"outcome": "pending", "pre_ref_price": 12.0}
    )
    assert row["payload"]["target"] == 12.0
    assert row["payload"]["stop"] is None


def test_pattern_confirmed_uses_ref_as_stop_not_target():
    row = _pattern_row_with(
        11.0, "buy", {"outcome": "confirmed", "pre_ref_price": 9.5}
    )
    assert row["payload"]["target"] is None
    assert row["payload"]["stop"] == 9.5


def test_pattern_ref_on_wrong_side_yields_none():
    pending_wrong = _pattern_row_with(
        11.0, "buy", {"outcome": "pending", "pre_ref_price": 10.0}
    )
    assert pending_wrong["payload"]["stop"] is None
    assert pending_wrong["payload"]["target"] is None

    confirmed_wrong = _pattern_row_with(
        11.0, "buy", {"outcome": "confirmed", "pre_ref_price": 12.0}
    )
    assert confirmed_wrong["payload"]["stop"] is None
    assert confirmed_wrong["payload"]["target"] is None


def test_pattern_sell_mirrors_pending_and_confirmed():
    pending = _pattern_row_with(
        11.0, "sell", {"outcome": "pending", "pre_ref_price": 10.0}
    )
    assert pending["payload"]["target"] == 10.0
    assert pending["payload"]["stop"] is None

    confirmed = _pattern_row_with(
        11.0, "sell", {"outcome": "confirmed", "pre_ref_price": 12.0}
    )
    assert confirmed["payload"]["stop"] == 12.0
    assert confirmed["payload"]["target"] is None


# ---------------------------------------------------------------- R14 分页稳定

def _pg_only(fn):
    return pytest.mark.skipif(not TEST_PG_DSN, reason="需要 TEST_PG_DSN")(fn)


def _silence_other_adapters(monkeypatch):
    monkeypatch.setattr(adapters, "pattern_rows", list)
    monkeypatch.setattr(adapters, "strategy_rows", list)
    monkeypatch.setattr(adapters, "monitor_rows", list)


@_pg_only
def test_bsp_pagination_same_leading_keys_keeps_all_keys(pg_conn, monkeypatch):
    use_pg(monkeypatch, bsp_store, pg_conn)
    use_pg(monkeypatch, signal_store, pg_conn)
    with pg_conn.cursor() as cur:
        cur.execute(
            "CREATE TABLE IF NOT EXISTS stock "
            "(code VARCHAR PRIMARY KEY, name VARCHAR, name_py VARCHAR)"
        )
    bsp_store._ensure_tables()
    with pg_conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO bsp_index
                (code, kl_type, autype, bsp_date, bsp_type, is_buy, price, time_key)
            VALUES
                ('sz.000001', 'K_DAY', 'QFQ', '2026-12-01', '1', TRUE, 10.0,
                 '2026-12-01 15:00'),
                ('sz.000001', 'K_WEEK', 'QFQ', '2026-12-01', '1', TRUE, 10.0,
                 '2026-12-01 15:00'),
                ('sz.000001', 'K_DAY', 'QFQ', '2026-12-01', '2', FALSE, 10.0,
                 '2026-12-01 15:00')
            """
        )

    monkeypatch.setattr(adapters, "PAGE_SIZE", 1)
    _silence_other_adapters(monkeypatch)

    expected = {
        "bsp:sz.000001:K_DAY:1:2026-12-01 15:00",
        "bsp:sz.000001:K_WEEK:1:2026-12-01 15:00",
        "bsp:sz.000001:K_DAY:2:2026-12-01 15:00",
    }
    first = sync.sync_once()
    assert first["backfilled"] is True
    assert signal_store.active_keys("bsp") == expected

    second = sync.sync_once()
    assert second["invalidated"] == 0
    assert signal_store.active_keys("bsp") == expected


@_pg_only
def test_pattern_pagination_same_leading_keys_keeps_all_keys(pg_conn, monkeypatch):
    use_pg(monkeypatch, pattern_store, pg_conn)
    use_pg(monkeypatch, signal_store, pg_conn)
    pattern_store._ensure_tables()
    with pg_conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO pattern_signal
                (code, kl_type, autype, pattern_type, pattern_date,
                 confirm_time_key, price, score, qual, invalid, detail, direction)
            VALUES
                ('sh.600000', 'K_DAY', 'QFQ', 'w_bottom', '2026-12-01',
                 '2026-12-01 15:00', 11.0, 70, 'A', FALSE,
                 '{"predict": {"outcome": "pending", "pre_ref_price": 12.0}}',
                 'buy'),
                ('sh.600000', 'K_WEEK', 'QFQ', 'w_bottom', '2026-12-01',
                 '2026-12-01 15:00', 11.0, 70, 'A', FALSE,
                 '{"predict": {"outcome": "pending", "pre_ref_price": 12.0}}',
                 'buy'),
                ('sh.600000', 'K_DAY', 'QFQ', 'w_top', '2026-12-01',
                 '2026-12-01 15:00', 11.0, 70, 'A', FALSE,
                 '{"predict": {"outcome": "pending", "pre_ref_price": 12.0}}',
                 'buy')
            """
        )

    monkeypatch.setattr(adapters, "PAGE_SIZE", 1)
    monkeypatch.setattr(adapters, "bsp_rows", list)
    monkeypatch.setattr(adapters, "strategy_rows", list)
    monkeypatch.setattr(adapters, "monitor_rows", list)

    expected = {
        "pattern:sh.600000:K_DAY:w_bottom:2026-12-01 15:00",
        "pattern:sh.600000:K_WEEK:w_bottom:2026-12-01 15:00",
        "pattern:sh.600000:K_DAY:w_top:2026-12-01 15:00",
    }
    first = sync.sync_once()
    assert first["backfilled"] is True
    assert signal_store.active_keys("pattern") == expected

    second = sync.sync_once()
    assert second["invalidated"] == 0
    assert signal_store.active_keys("pattern") == expected


@_pg_only
def test_pattern_source_invalid_marks_existing_key_invalidated(pg_conn, monkeypatch):
    """来源行 invalid=True 后不再产出，由 invalidate_missing 标失效。"""
    use_pg(monkeypatch, pattern_store, pg_conn)
    use_pg(monkeypatch, signal_store, pg_conn)
    pattern_store._ensure_tables()
    with pg_conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO pattern_signal
                (code, kl_type, autype, pattern_type, pattern_date,
                 confirm_time_key, price, score, qual, invalid, detail, direction)
            VALUES
                ('sh.600000', 'K_DAY', 'QFQ', 'w_bottom', '2026-12-01',
                 '2026-12-01 15:00', 11.0, 70, 'A', FALSE, '{}', 'buy')
            """
        )
    monkeypatch.setattr(adapters, "bsp_rows", list)
    monkeypatch.setattr(adapters, "strategy_rows", list)
    monkeypatch.setattr(adapters, "monitor_rows", list)

    first = sync.sync_once()
    key = "pattern:sh.600000:K_DAY:w_bottom:2026-12-01 15:00"
    assert first["backfilled"] is True
    assert signal_store.get_event_by_key(key)["status"] == "active"

    with pg_conn.cursor() as cur:
        cur.execute("UPDATE pattern_signal SET invalid = TRUE")

    second = sync.sync_once()

    assert second["invalidated"] == 1
    assert signal_store.get_event_by_key(key)["status"] == "invalidated"


def test_monitor_rows_skip_blank_start_time():
    """缺 monitor_start_time 的监控不产出信号（避免永久 active / 空 time_key）。"""
    rows = adapters._monitor_rows(
        [
            {
                "id": 1,
                "code": "sz.000001",
                "kl_type": "K_DAY",
                "monitor_start_time": "",
                "entry_price": 10.0,
                "status": "monitoring",
            },
            {
                "id": 2,
                "code": "sz.000002",
                "kl_type": "K_DAY",
                "monitor_start_time": "2026-12-01 15:00",
                "entry_price": 11.0,
                "status": "monitoring",
            },
            {
                "id": 3,
                "code": "sz.000003",
                "kl_type": "K_DAY",
                "monitor_start_time": "   ",
                "entry_price": 12.0,
                "status": "completed",
                "sold_price": 13.0,
                "sold_at": "2026-12-03 15:00",
            },
        ]
    )

    assert [row["dedup_key"] for row in rows] == ["monitor:2:entry"]
