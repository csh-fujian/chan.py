# -*- coding: utf-8 -*-
"""``Data/snapshot_institution.py`` 单元测试（Phase 6 Task 6.2）。

全部用例不触网：``FakeClient`` 模拟 ``MairuiClient.get``，只验证路径、字段
口径、前视防护与主键行为；写库用例只写 ``tmp_path`` 下的临时库。
"""

from __future__ import annotations

import pandas as pd
import pytest

from ChanAnalyse.DataAPI.DuckStore import DuckStore
from Data.snapshot_institution import (
    SEAT_DETAIL_PATH,
    TABLE,
    collect_seats,
    main,
    write_rows,
)

LIC = "TESTLIC"
PATH = SEAT_DETAIL_PATH.format(licence=LIC)


class FakeClient:
    """最小 ``MairuiClient`` 替身：记录调用并按路径返回数据。"""

    def __init__(self, handler, licence: str = LIC):
        self._licence = licence
        self._handler = handler
        self.calls: list[str] = []

    def get(self, path, params=None, pro=False):
        self.calls.append(path)
        result = self._handler(path)
        if isinstance(result, Exception):
            raise result
        return result


def _row(dm="600895", t="2026-12-11", buy=0.0, sell=27790.2, type_=0):
    return {
        "dm": dm,
        "mc": "样例",
        "t": t,
        "buy": buy,
        "sell": sell,
        "type": type_,
    }


def test_only_xwmx_endpoint_is_called():
    """只打机构席位成交明细端点，不碰 jgxw（字段不可信）。"""
    client = FakeClient(lambda path: [_row()])
    rows = collect_seats(client)
    assert client.calls == [PATH]
    assert len(rows) == 1


def test_net_amount_is_buy_minus_sell_and_source_is_xwmx():
    client = FakeClient(lambda path: [_row(buy=1000.0, sell=250.5, type_=3)])
    (row,) = collect_seats(client, end_date="2026-12-11")
    assert row["code"] == "sh.600895"
    assert row["trade_date"] == "2026-12-11"
    assert row["seat_type"] == 3
    assert row["buy_amount"] == 1000.0
    assert row["sell_amount"] == 250.5
    assert row["net_amount"] == pytest.approx(749.5)
    assert row["source"] == "mairui_xwmx"


def test_different_amounts_across_types_are_kept():
    """同股同日不同 type 且金额不同：可能是真实多笔席位成交，都保留。"""
    client = FakeClient(
        lambda path: [
            _row(dm="603778", buy=0.0, sell=128.8, type_=2),
            _row(dm="603778", buy=50.0, sell=0.0, type_=5),
        ]
    )
    rows = collect_seats(client, end_date="2026-12-11")
    assert [(row["code"], row["seat_type"]) for row in rows] == [
        ("sh.603778", 2),
        ("sh.603778", 5),
    ]


def test_identical_amounts_across_types_collapse_to_one(caplog):
    """同一笔成交的多个 type 标签（金额完全相同）只保留一条，不相加。"""
    client = FakeClient(
        lambda path: [
            _row(dm="603778", buy=0.0, sell=128.8, type_=2),
            _row(dm="603778", buy=0.0, sell=128.8, type_=5),
        ]
    )
    (row,) = collect_seats(client, end_date="2026-12-11")
    assert row["seat_type"] == 2  # 确定性：保留最小 type
    assert row["net_amount"] == pytest.approx(-128.8)
    assert "'duplicate': 1" in caplog.text


def test_future_rows_are_dropped_before_end_date(caplog):
    """接口可能返回比 --date 更晚的日期，必须按前视防护丢弃。"""
    client = FakeClient(
        lambda path: [_row(t="2026-12-11"), _row(t="2026-12-14", dm="000001")]
    )
    rows = collect_seats(client, end_date="2026-12-11")
    assert [row["trade_date"] for row in rows] == ["2026-12-11"]
    assert "'future': 1" in caplog.text


def test_missing_one_side_amount_skips_row_instead_of_zero(caplog):
    """缺一侧金额时整行跳过，不把缺失伪装成 0。"""
    client = FakeClient(
        lambda path: [
            {"dm": "000001", "t": "2026-12-11", "buy": None, "sell": 10.0, "type": 0},
            _row(dm="000002", buy=5.0, sell=1.0),
        ]
    )
    rows = collect_seats(client, end_date="2026-12-11")
    assert [row["code"] for row in rows] == ["sz.000002"]
    assert "'amount': 1" in caplog.text


def test_unparseable_code_date_or_type_is_skipped(caplog):
    client = FakeClient(
        lambda path: [
            _row(dm="??????"),
            _row(t="not-a-date", dm="000003"),
            {"dm": "000004", "t": "2026-12-11", "buy": 1.0, "sell": 0.0},
        ]
    )
    rows = collect_seats(client, end_date="2026-12-11")
    assert rows == []
    for key in ("code", "date", "type"):
        assert f"'{key}': 1" in caplog.text


def test_exact_duplicate_rows_are_collapsed_and_counted(caplog):
    """服务端完全重复行（金额分毫不差）只保留一条，不相加。"""
    client = FakeClient(
        lambda path: [
            _row(buy=7212.6, sell=0.0, type_=0),
            _row(buy=7212.6, sell=0.0, type_=0),
        ]
    )
    (row,) = collect_seats(client, end_date="2026-12-11")
    assert row["buy_amount"] == 7212.6
    assert "'duplicate': 1" in caplog.text


def test_conflicting_primary_key_keeps_last_and_warns(caplog):
    """同主键金额不同（实测未出现）保留最后一条并告警，不静默。"""
    client = FakeClient(
        lambda path: [
            _row(buy=1.0, sell=0.0, type_=0),
            _row(buy=9.0, sell=0.0, type_=0),
        ]
    )
    (row,) = collect_seats(client, end_date="2026-12-11")
    assert row["buy_amount"] == 9.0
    assert "'conflict': 1" in caplog.text


def test_different_amounts_same_stock_day_keep_both_and_flag_conflict(caplog):
    """同股同日不同金额保留两条，并把「金额冲突」计入统计。"""
    client = FakeClient(
        lambda path: [
            _row(dm="603778", buy=0.0, sell=128.8, type_=2),
            _row(dm="603778", buy=0.0, sell=99.0, type_=5),
        ]
    )
    rows = collect_seats(client, end_date="2026-12-11")
    assert len(rows) == 2
    assert "'conflict': 1" in caplog.text


def test_missing_licence_raises(monkeypatch):
    monkeypatch.delenv("MAIRUI_LICENCE", raising=False)
    client = FakeClient(lambda path: [], licence="")
    with pytest.raises(ValueError):
        collect_seats(client)


def test_main_without_licence_returns_2(monkeypatch):
    monkeypatch.delenv("MAIRUI_LICENCE", raising=False)
    assert main(["--dry-run"]) == 2


def test_invalid_date_is_rejected_by_argparse():
    """非 ISO 日期会让前视防护静默失效，必须在入口拒绝（argparse exit 2）。"""
    with pytest.raises(SystemExit) as excinfo:
        main(["--date", "2026/12/11", "--dry-run"])
    assert excinfo.value.code == 2


def test_write_rows_upserts_with_seat_type_in_primary_key(tmp_db_path):
    """两行同股同日不同 type 都要在库里，不能互相覆盖。"""
    client = FakeClient(
        lambda path: [
            _row(dm="600933", buy=16174.3, sell=15565.6, type_=5),
            _row(dm="600933", buy=5175.02, sell=1120.09, type_=3),
        ]
    )
    rows = collect_seats(client, end_date="2026-12-11")
    assert write_rows(tmp_db_path, rows) == 2

    store = DuckStore(tmp_db_path, read_only=True)
    df = store.query(TABLE, where={"trade_date": "2026-12-11"})
    assert isinstance(df, pd.DataFrame)
    assert len(df) == 2
    assert set(df["seat_type"].tolist()) == {3, 5}
    net = dict(zip(df["seat_type"].tolist(), df["net_amount"].tolist()))
    assert net[5] == pytest.approx(608.7000000000007)
    assert net[3] == pytest.approx(4054.93)
