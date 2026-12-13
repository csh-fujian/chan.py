# -*- coding: utf-8 -*-
"""``Data/snapshot_money_flow.py`` 单元测试。

全部用例不触网：用 ``FakeClient`` 模拟 ``MairuiClient.get``，只验证
路径/参数、字段口径与合并逻辑；写库用例只写 ``tmp_path`` 下的临时库。

覆盖计划 Task 2.4 Step 1 的 7 个用例（另加 1 个 DuckStore 写入用例）。
"""

from __future__ import annotations

from datetime import datetime

import pytest

from ChanAnalyse.DataAPI.DuckStore import DuckStore
from ChanAnalyse.DataAPI.mairui_client import MairuiError
from Data.snapshot_money_flow import (
    backfill_from_transaction,
    collect_daily_cross_section,
    write_rows,
)

#: FakeClient 自带证书，避免用例依赖进程环境变量。
LIC = "TESTLIC"

NET_INFLOW_PATH = f"/higg/jlr/{LIC}"
NET_RATE_PATH = f"/higg/jlrl/{LIC}"
STREAK_PATH = f"/hizj/lxlr/{LIC}"
#: 已废弃：/higg/zljlr|zljlrl|shzlr|shjlrl 实测与 transaction 自算比值 0.18–3.87，
#: 不再用于主力/散户列（见 _raw/实测记录-phase2接口.md §2.14）。

TRANSACTION_PATH = f"/hsstock/history/transaction/000001.SZ/{LIC}"


class FakeClient:
    """最小 ``MairuiClient`` 替身：记录调用并按路径返回数据。"""

    def __init__(self, handler, licence: str = LIC):
        self._licence = licence
        self._handler = handler
        self.calls: list[tuple[str, dict]] = []

    def get(self, path, params=None, pro=False):
        self.calls.append((path, dict(params or {})))
        result = self._handler(path, params)
        if isinstance(result, Exception):
            raise result
        return result


def _ranking_handler(by_path: dict):
    """按路径返回排名数据；未声明的路径返回空列表。"""

    def handler(path, params):
        return by_path.get(path, [])

    return handler


def test_daily_cross_section_uses_transaction_for_main_net():
    """主力/散户逐股 transaction 自算；总净流入取 /higg/jlr/ 且独立成列。

    实测（§2.14）：``/higg/zljlr/`` 的 ``zljlr`` 与 transaction 自算比值
    0.18–3.87，不能当主力净额。本条钉住两套口径不混用。
    """
    client = FakeClient(
        _ranking_handler(
            {
                NET_INFLOW_PATH: [
                    {"t": "2026-12-1116:12:02", "dm": "000001", "jlr": -363423696.0}
                ],
                NET_RATE_PATH: [
                    {"t": "2026-12-1116:12:02", "dm": "000001", "jlrl": -8.15}
                ],
                STREAK_PATH: [{"t": "2026-12-1116:12:02", "dm": "000001", "ts": 3}],
                TRANSACTION_PATH: [
                    {
                        "t": "2026-12-11",
                        "zmbtdcjzl": 1000.0,
                        "zmbddcjzl": 500.0,
                        "zmstdcjzl": 200.0,
                        "zmsddcjzl": 100.0,
                        "zmbzdcjzl": 300.0,
                        "zmbxdcjzl": 50.0,
                        "zmszdcjzl": 80.0,
                        "zmsxdcjzl": 20.0,
                    }
                ],
            }
        )
    )

    rows = collect_daily_cross_section(client, "2026-12-11", codes=["sz.000001"])

    paths = [path for path, _ in client.calls]
    assert paths == [NET_INFLOW_PATH, NET_RATE_PATH, TRANSACTION_PATH, STREAK_PATH]
    assert len(rows) == 1
    row = rows[0]
    assert row["code"] == "sz.000001"
    assert row["trade_date"] == "2026-12-11"
    # 主力/散户来自 transaction（1000+500-200-100=1200；(300+50)-(80+20)=250）
    assert row["main_net_inflow"] == pytest.approx(1200.0)
    assert row["retail_net_inflow"] == pytest.approx(250.0)
    # 总口径独立成列，不覆盖主力列
    assert row["net_inflow"] == pytest.approx(-363423696.0)
    assert row["net_inflow_rate"] == pytest.approx(-8.15)
    assert row["main_streak_days"] == 3


def test_daily_cross_section_trade_date_comes_from_data_t(caplog):
    """传入日期与数据 ``t`` 不符时按数据日期落库并 warning（钉住 C1）。

    早期实现把入参直接写进主键：``--date 2026-12-10`` 会把 12-11 的截面标成
    12-10，并覆盖同键的历史行。
    """
    client = FakeClient(
        _ranking_handler(
            {
                NET_INFLOW_PATH: [
                    {"t": "2026-12-1116:12:02", "dm": "000001", "jlr": 1.0}
                ],
                STREAK_PATH: [],
            }
        )
    )
    with caplog.at_level("WARNING"):
        rows = collect_daily_cross_section(client, "2026-12-10", codes=[])

    assert rows and rows[0]["trade_date"] == "2026-12-11"
    assert any("不一致" in r.message for r in caplog.records)


def test_transaction_date_is_not_overwritten_by_ranking_date(caplog):
    """排名接口与 transaction 日期不一致时各按自己的 ``t`` 落库（钉住 C1 回归）。

    ``--date 2026-12-05`` 补跑：排名接口无日期参数、永远返回最新交易日 12-12，
    ``transaction`` 按入参返回 12-05。曾经的「取众数」实现把两个来源混进同一个
    池子，排名接口数千行压倒逐股 1 行，于是 12-05 的主力净额被标成 12-12，
    再经 ``_merge_rows`` 覆盖掉库里 12-12 的正确行。
    """
    client = FakeClient(
        _ranking_handler(
            {
                NET_INFLOW_PATH: [
                    {"t": "2026-12-1216:12:02", "dm": "000001", "jlr": -1.0},
                    {"t": "2026-12-1216:12:02", "dm": "000002", "jlr": -2.0},
                    {"t": "2026-12-1216:12:02", "dm": "000003", "jlr": -3.0},
                ],
                NET_RATE_PATH: [
                    {"t": "2026-12-1216:12:02", "dm": "000001", "jlrl": -1.0}
                ],
                STREAK_PATH: [{"t": "2026-12-1216:12:02", "dm": "000001", "ts": 3}],
                TRANSACTION_PATH: [
                    {
                        "t": "2026-12-05",
                        "zmbtdcjzl": 1000.0,
                        "zmbddcjzl": 500.0,
                        "zmstdcjzl": 200.0,
                        "zmsddcjzl": 100.0,
                        "zmbzdcjzl": 300.0,
                        "zmbxdcjzl": 50.0,
                        "zmszdcjzl": 80.0,
                        "zmsxdcjzl": 20.0,
                    }
                ],
            }
        )
    )

    with caplog.at_level("WARNING"):
        rows = collect_daily_cross_section(
            client, "2026-12-05", codes=["sz.000001"]
        )

    by_key = {(row["trade_date"], row["code"]): row for row in rows}
    # transaction 行保留它自己的 12-05，绝不被排名接口的 12-12 改写。
    assert ("2026-12-05", "sz.000001") in by_key
    tx_row = by_key[("2026-12-05", "sz.000001")]
    assert tx_row["main_net_inflow"] == pytest.approx(1200.0)
    assert tx_row["source"] == "transaction"
    # 12-12 只有排名接口的总口径，没有主力列 —— 不再是「12-05 的数据标成 12-12」。
    assert ("2026-12-12", "sz.000001") in by_key
    assert by_key[("2026-12-12", "sz.000001")]["main_net_inflow"] is None
    assert by_key[("2026-12-12", "sz.000001")]["net_inflow"] == pytest.approx(-1.0)
    # lxlr 的 ts 只落在 lxlr 自己 t 的那一日。
    assert by_key[("2026-12-12", "sz.000001")]["main_streak_days"] == 3
    assert tx_row["main_streak_days"] is None


def test_main_falls_back_to_kline_codes_instead_of_exit_2(monkeypatch, caplog):
    """日终链路只传 ``--date``，无股池时回退 DuckDB kline（钉住新 Critical）。

    ``WebAPI/tasks/eod.py`` 的 ``_run_snapshot_script`` 不传 ``--codes``；
    若 ``main()`` 仍然 exit 2，``money_flow_snapshot`` 步骤每天必然失败。
    """
    from Data import snapshot_money_flow as smf

    monkeypatch.setenv(smf.LICENCE_ENV, LIC)
    monkeypatch.setattr(smf, "_kline_codes", lambda db_path, limit: ["sz.000001"])
    captured: dict = {}

    def fake_collect(client, trade_date, *, codes, licence=None):
        captured["codes"] = list(codes)
        return []

    monkeypatch.setattr(smf, "collect_daily_cross_section", fake_collect)

    with caplog.at_level("INFO"):
        assert smf.main(["--date", "2026-12-11", "--dry-run"]) == 0

    assert captured["codes"] == ["sz.000001"]


def test_main_returns_2_when_no_codes_anywhere(monkeypatch):
    """显式股池与 kline 回退都为空时才 exit 2。"""
    from Data import snapshot_money_flow as smf

    monkeypatch.setenv(smf.LICENCE_ENV, LIC)
    monkeypatch.setattr(smf, "_kline_codes", lambda db_path, limit: [])

    assert smf.main(["--date", "2026-12-11", "--dry-run"]) == 2


def test_daily_cross_section_partial_failure_keeps_other_columns(caplog):
    """任一接口失败只丢该列，不整轮抛错（失败开放，钉住 M3）。"""

    def handler(path, params):
        if path == NET_RATE_PATH:
            return MairuiError("503", code=503, retryable=True)
        if path == NET_INFLOW_PATH:
            return [{"t": "2026-12-1116:12:02", "dm": "000001", "jlr": 5.0}]
        if path == STREAK_PATH:
            return []
        return []

    with caplog.at_level("WARNING"):
        rows = collect_daily_cross_section(
            FakeClient(handler), "2026-12-11", codes=[]
        )

    assert len(rows) == 1
    assert rows[0]["net_inflow"] == pytest.approx(5.0)
    assert rows[0]["net_inflow_rate"] is None
    assert any("net_inflow_rate" in r.message for r in caplog.records)


def test_streak_computed_from_series_when_lxlr_unavailable(caplog):
    """lxlr 失败时截面照常返回，``main_streak_days`` 留 None 并告警。"""

    def handler(path, params):
        if path == STREAK_PATH:
            return MairuiError("503", code=503, retryable=True)
        return [{"t": "2026-12-1116:12:02", "dm": "688825", "jlr": 1.0}]

    client = FakeClient(handler)
    with caplog.at_level("WARNING"):
        rows = collect_daily_cross_section(client, "2026-12-11", codes=[])

    assert len(rows) == 1
    assert rows[0]["net_inflow"] == pytest.approx(1.0)
    assert rows[0]["main_streak_days"] is None
    assert any("lxlr" in record.message for record in caplog.records)


def test_backfill_requires_both_st_and_et():
    """只给 st 不发请求；422 视为不可回补，只请求一次、不重试。"""
    client = FakeClient(lambda path, params: [])
    assert backfill_from_transaction(client, ["sz.000001"], "2026-01-01", None) == []
    assert client.calls == []

    def raise_422(path, params):
        return MairuiError("422 参数不完整", code=422, retryable=False)

    client_422 = FakeClient(raise_422)
    rows = backfill_from_transaction(
        client_422, ["sz.000001"], "2026-01-01", "2026-01-10"
    )
    assert rows == []
    assert len(client_422.calls) == 1


def test_backfill_chunks_by_365_days():
    """单次区间不超过 365 自然日，st/et 成对下发。"""
    client = FakeClient(lambda path, params: [])
    backfill_from_transaction(client, ["sz.000001"], "2024-01-01", "2025-06-30")

    assert client.calls == [
        (TRANSACTION_PATH, {"st": "20240101", "et": "20241230"}),
        (TRANSACTION_PATH, {"st": "20241231", "et": "20250630"}),
    ]
    for _, params in client.calls:
        start = datetime.strptime(params["st"], "%Y%m%d").date()
        end = datetime.strptime(params["et"], "%Y%m%d").date()
        assert (end - start).days + 1 <= 365


def test_backfill_skips_missing_days():
    """区间内缺失的交易日不补行；无法解析的 ``t`` 直接跳过。"""

    def handler(path, params):
        return [
            {
                "t": "2026-12-10",
                "zmbddcje": 10.0,
                "zmbtdcje": 0.0,
                "zmsddcje": 4.0,
                "zmstdcje": 0.0,
            },
            {"t": "not-a-date", "zmbddcje": 999.0},
            {
                "t": "2026-12-12",
                "zmbddcje": 20.0,
                "zmbtdcje": 0.0,
                "zmsddcje": 5.0,
                "zmstdcje": 0.0,
            },
        ]

    client = FakeClient(handler)
    rows = backfill_from_transaction(
        client, ["sz.000001"], "2026-12-10", "2026-12-12"
    )

    assert [row["trade_date"] for row in rows] == ["2026-12-10", "2026-12-12"]
    assert [row["main_net_inflow"] for row in rows] == [
        pytest.approx(6.0),
        pytest.approx(15.0),
    ]


def test_main_net_formula_matches_manual_calc():
    """主力净额 = 主动大单+特大单买入 − 主动大单+特大单卖出（手算一致）。

    实测 ``jlrddcjzl`` / ``jlrcddcjzl`` 恒为 0（phase2_probe 23 个交易日全 0），
    因此实现回退到主动买卖差；``bdmb*``/``bdms*`` 是同一笔成交的另一侧，
    不参与主力净额计算。
    """
    row = {
        "t": "2026-12-11",
        "zmbtdcje": 1000.0,
        "zmbddcje": 500.0,
        "zmstdcje": 200.0,
        "zmsddcje": 100.0,
        "zmbzdcje": 300.0,
        "zmbxdcje": 50.0,
        "zmszdcje": 80.0,
        "zmsxdcje": 20.0,
        # 官方净额字段实测恒为 0，回退到自算。
        "jlrddcjzl": 0.0,
        "jlrcddcjzl": 0.0,
        # 被动侧与主动侧互为同一笔成交，若混入会让买卖差恒为 0。
        "bdmbddcjzl": 999.0,
        "bdmbtdcjzl": 999.0,
        "bdmsddcjzl": 888.0,
        "bdmstdcjzl": 888.0,
    }
    client = FakeClient(lambda path, params: [row])

    rows = backfill_from_transaction(
        client, ["sz.000001"], "2026-12-11", "2026-12-11"
    )
    assert len(rows) == 1
    result = rows[0]
    # 手算：1000 + 500 − 200 − 100 = 1200。
    assert result["main_net_inflow"] == pytest.approx(1200.0)
    assert result["raw_main_buy"] == pytest.approx(1500.0)
    assert result["raw_main_sell"] == pytest.approx(300.0)
    # 手算散户净额：(300 + 50) − (80 + 20) = 250。
    assert result["retail_net_inflow"] == pytest.approx(250.0)
    # 率列自算：分母 = 主动买四档合计 1000+500+300+50 = 1850（每笔成交恰有一个
    # 主动侧，故等于当日成交额）。留 None 会让 bsp_context(4/15) 与选股资金轴
    # (6/20) 静默少分。
    assert result["main_net_inflow_rate"] == pytest.approx(1200.0 / 1850.0 * 100.0)
    assert result["retail_net_inflow_rate"] == pytest.approx(250.0 / 1850.0 * 100.0)
    assert result["main_streak_days"] == 1
    assert result["source"] == "transaction"


def test_rate_columns_are_none_when_turnover_missing():
    """分母（成交额）缺失或为 0 时率列保持 None，不除零、不写 0。"""

    def handler(path, params):
        # 只有主力买卖额，没有主动中单/小单 → 成交额四档合计缺项。
        return [
            {
                "t": "2026-12-11",
                "zmbtdcje": 1000.0,
                "zmbddcje": 500.0,
                "zmstdcje": 200.0,
                "zmsddcje": 100.0,
            }
        ]

    rows = backfill_from_transaction(
        FakeClient(handler), ["sz.000001"], "2026-12-11", "2026-12-11"
    )
    assert len(rows) == 1
    assert rows[0]["main_net_inflow"] == pytest.approx(1200.0)
    assert rows[0]["main_net_inflow_rate"] is None
    assert rows[0]["retail_net_inflow_rate"] is None


def test_rate_is_none_when_turnover_is_zero():
    """成交额为 0（停牌）时率列 None，不抛 ZeroDivisionError。"""

    def handler(path, params):
        return [
            {
                "t": "2026-12-11",
                "zmbtdcje": 0.0,
                "zmbddcje": 0.0,
                "zmbzdcje": 0.0,
                "zmbxdcje": 0.0,
                "zmstdcje": 0.0,
                "zmsddcje": 0.0,
            }
        ]

    rows = backfill_from_transaction(
        FakeClient(handler), ["sz.000001"], "2026-12-11", "2026-12-11"
    )
    assert len(rows) == 1
    assert rows[0]["main_net_inflow_rate"] is None


def test_missing_fields_are_none():
    """数值字段缺失一律 None（不能伪装成 0）。"""

    def daily_handler(path, params):
        if path == STREAK_PATH:
            return MairuiError("404", code=404, retryable=False)
        # 只有 dm 与 t：所有数值字段缺失 → 必须全 None（不能伪装成 0）。
        return [{"dm": "688825", "t": "2026-12-1116:12:02"}]

    daily_rows = collect_daily_cross_section(
        FakeClient(daily_handler), "2026-12-11", codes=[]
    )
    assert len(daily_rows) == 1
    for column in (
        "main_net_inflow",
        "main_net_inflow_rate",
        "retail_net_inflow",
        "retail_net_inflow_rate",
        "net_inflow",
        "net_inflow_rate",
        "main_streak_days",
        "raw_main_buy",
        "raw_main_sell",
    ):
        assert daily_rows[0][column] is None

    hist_rows = backfill_from_transaction(
        FakeClient(lambda path, params: [{"t": "2026-12-11"}]),
        ["sz.000001"],
        "2026-12-11",
        "2026-12-11",
    )
    assert len(hist_rows) == 1
    for column in (
        "main_net_inflow",
        "main_net_inflow_rate",
        "retail_net_inflow",
        "retail_net_inflow_rate",
        "main_streak_days",
        "raw_main_buy",
        "raw_main_sell",
    ):
        assert hist_rows[0][column] is None


def test_write_rows_upserts_money_flow_daily(tmp_db_path):
    """落库走 DuckStore.upsert，主键 (trade_date, code) 可回读。"""
    rows = [
        {
            "trade_date": "2026-12-11",
            "code": "sz.000001",
            "main_net_inflow": 1200.0,
            "main_net_inflow_rate": None,
            "retail_net_inflow": 250.0,
            "retail_net_inflow_rate": None,
            "net_inflow": None,
            "net_inflow_rate": None,
            "main_streak_days": 1,
            "raw_main_buy": 1500.0,
            "raw_main_sell": 300.0,
            "source": "transaction",
            "collected_at": "2026-12-11T16:30:00",
        }
    ]

    assert write_rows(tmp_db_path, rows) == 1

    stored = DuckStore(tmp_db_path, read_only=True).query("money_flow_daily")
    assert len(stored) == 1
    assert stored.loc[0, "code"] == "sz.000001"
    assert stored.loc[0, "main_net_inflow"] == pytest.approx(1200.0)

    # 同一主键再写一次是覆盖而非追加。
    assert write_rows(tmp_db_path, rows) == 1
    assert len(DuckStore(tmp_db_path, read_only=True).query("money_flow_daily")) == 1


def test_official_jlr_is_ignored_even_when_nonzero():
    """``jlr*`` 不可靠：即使非零也必须用主动买卖差（实测符号都能反）。

    2026-12-11 真实数据：``jlrddcjzl = 6,964,005``，主动买卖差 ``= -232,265,146``。
    早期实现「官方非零就覆盖」会把这个错误值落库，本条钉住该行为不再出现。
    """
    row = {
        "t": "2026-12-11",
        "zmbtdcjzl": 1000.0,
        "zmbddcjzl": 500.0,
        "zmstdcjzl": 200.0,
        "zmsddcjzl": 100.0,
        # 官方净额字段非零（真实接口后段交易日会给出这种值）。
        "jlrddcjzl": 6964005.0,
        "jlrcddcjzl": 0.0,
    }
    client = FakeClient(lambda path, params: [row])

    rows = backfill_from_transaction(
        client, ["sz.000001"], "2026-12-11", "2026-12-11"
    )
    assert rows[0]["main_net_inflow"] == pytest.approx(1200.0)


def test_dirty_lxlr_ts_over_1000_is_nulled(caplog):
    """``lxlr`` 的 ``ts`` 有脏值（实测 max=5562）→ >1000 一律置 None。

    落 242 这种真值、丢掉 5562 这种「连续流入 22 年」的脏值；不能截断成
    1000（会被下游当成真实的连续天数）。
    """
    client = FakeClient(
        _ranking_handler(
            {
                NET_INFLOW_PATH: [
                    {"t": "2026-12-1116:12:02", "dm": "688825", "jlr": 1.0},
                    {"t": "2026-12-1116:12:02", "dm": "688729", "jlr": 1.0},
                ],
                STREAK_PATH: [
                    {"t": "2026-12-1116:12:02", "dm": "688825", "ts": 5562},
                    {"t": "2026-12-1116:12:02", "dm": "688729", "ts": 22},
                ],
            }
        )
    )
    with caplog.at_level("DEBUG"):
        rows = collect_daily_cross_section(client, "2026-12-11", codes=[])
    by_code = {row["code"]: row for row in rows}

    assert by_code["sh.688825"]["main_streak_days"] is None
    assert by_code["sh.688729"]["main_streak_days"] == 22


def test_streak_is_negative_for_consecutive_outflow():
    """连续净流出 → ``main_streak_days`` 为负（-1/-2/-3），符号必须保留。"""
    days = [
        ("2026-12-09", -100.0),
        ("2026-12-10", -200.0),
        ("2026-12-11", -300.0),
    ]

    def handler(path, params):
        return [
            {
                "t": day,
                "zmbddcjzl": 0.0,
                "zmbtdcjzl": 0.0,
                "zmsddcjzl": -net,  # 卖出为负 → 净额 = 0 - (-net) = net
                "zmstdcjzl": 0.0,
            }
            for day, net in days
        ]

    rows = backfill_from_transaction(
        FakeClient(handler), ["sz.000001"], "2026-12-09", "2026-12-11"
    )

    assert [row["main_net_inflow"] for row in rows] == [
        pytest.approx(-100.0),
        pytest.approx(-200.0),
        pytest.approx(-300.0),
    ]
    assert [row["main_streak_days"] for row in rows] == [-1, -2, -3]

