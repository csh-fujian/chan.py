"""适配器契约：去重键、止损/目标推导、各来源行映射。"""

from __future__ import annotations

from datetime import UTC, date, datetime

from WebAPI.signals import adapters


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
    detail = {"predict": {"pre_ref_price": 12.3, "pre_score": 60}}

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
