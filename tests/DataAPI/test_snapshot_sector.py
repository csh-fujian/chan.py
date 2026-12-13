# -*- coding: utf-8 -*-
"""``Data/snapshot_sector.py`` 单元测试（Phase 2 Task 2.3）。

覆盖六条口径（见 ``调研与需求分析/plans/2026-12-12-phase2-新数据落库与直连Provider.md``
Task 2.3 与 ``_raw/实测记录-phase2接口.md`` §2.4/§2.5）：

1. ``trade_date`` 来自服务器时间 ``t`` 的日期前缀（无空格 18 位形态），
   不是原始 ``t`` 字符串；
2. 四个接口按 ``(sector_type, sector_code)`` 合并成每板块一行；
3. 服务端在非交易日返回的是前一交易日，直接信 ``t``（不再跑交易日历）；
4. 某个接口失败只丢该接口的列，当日列仍保留；
5. ``sector_code`` 原样保存（``BK####``，不改写成 ``gn_*``）；
6. 只有当日快照、无法回补 → 脚本不提供 ``--backfill``。

全部用例用假 client，不触网、不连库。
"""

from __future__ import annotations

import logging
import os

import pytest

from ChanAnalyse.DataAPI.mairui_client import MairuiError

import Data.snapshot_sector as snapshot_sector

LICENCE = "TEST-LICENCE-FAKE-0000"

#: 概念板块当日资金行（实测 ``/hibk/gnbk/`` 原样，2026-12-11）。
QUOTE_CONCEPT = {
    "t": "2026-12-1115:39:57",
    "mc": "贬值受益",
    "dm": "BK0812",
    "jj": 1469.55,
    "zdf": 0.92,
    "lrzj": 4086854400.0,
    "lczj": 0.0,
    "jlr": 4086854400.0,
    "jlrl": 4.64,
    "lzgmc": "长鑫科技",
    "lzgdm": "688825",
    "lzgjlrl": 0.0,
}

#: 行业板块当日资金行（字段与概念相同，代码体系同为 ``BK####``）。
QUOTE_INDUSTRY = {
    "t": "2026-12-1115:39:57",
    "mc": "银行",
    "dm": "BK0475",
    "jj": 3001.2,
    "zdf": -0.31,
    "jlr": -120000000.0,
    "jlrl": -0.85,
    "lzgmc": "招商银行",
    "lzgdm": "600036",
    "lzgjlrl": 1.2,
}

#: 概念板块 3/5/10 日行（实测 ``/hizj/bk/`` 原样，2026-12-11）。
PERIOD_CONCEPT = {
    "t": "2026-12-1115:39:57",
    "mc": "贬值受益",
    "dm": "BK0812",
    "ac3": 6.6,
    "net3": -597530816.0,
    "ra3": -0.5,
    "ac5": 11.91,
    "net5": -2718926112.0,
    "ra5": -1.61,
    "ac10": 19.09,
    "net10": 11171149040.0,
    "ra10": 1.23,
}

#: 行业板块 3/5/10 日行。
PERIOD_INDUSTRY = {
    "t": "2026-12-1115:39:57",
    "mc": "银行",
    "dm": "BK0475",
    "ac3": 1.1,
    "net3": 1000.0,
    "ra3": 0.2,
    "ac5": 2.2,
    "net5": 2000.0,
    "ra5": 0.4,
    "ac10": 3.3,
    "net10": 3000.0,
    "ra10": 0.6,
}


class FakeClient:
    """按路由前缀返回构造数据的假麦蕊客户端，并记录请求路径。"""

    def __init__(self, responses):
        #: 路由前缀 → list[dict] 或 Exception（模拟该接口失败）。
        self._responses = dict(responses)
        self._licence = LICENCE
        self.calls: list[str] = []

    def get(self, path, params=None, pro=False):
        self.calls.append(path)
        for route, value in self._responses.items():
            if path.startswith(route):
                if isinstance(value, Exception):
                    raise value
                return value
        # 未配置的路由按「该接口无数据」处理，避免用例互相干扰。
        return []


def _all_ok(**overrides):
    """四个接口全部成功时的默认响应。"""
    responses = {
        "/hibk/gnbk/": [dict(QUOTE_CONCEPT, t=overrides.get("t", QUOTE_CONCEPT["t"]))],
        "/hibk/zjhhy/": [
            dict(QUOTE_INDUSTRY, t=overrides.get("t", QUOTE_INDUSTRY["t"]))
        ],
        "/hizj/bk/": [
            dict(PERIOD_CONCEPT, t=overrides.get("t", PERIOD_CONCEPT["t"]))
        ],
        "/hizj/zjh/": [
            dict(PERIOD_INDUSTRY, t=overrides.get("t", PERIOD_INDUSTRY["t"]))
        ],
    }
    responses.update(overrides.get("responses", {}))
    return responses


def _by_key(rows):
    return {(row["sector_type"], row["sector_code"]): row for row in rows}


# ---------------------------------------------------------------- 1. 交易日
def test_trade_date_mapped_from_server_time_not_raw_t():
    """``t`` 是无空格的 ``2026-12-1115:39:57``，落库只取日期前缀。"""
    rows = snapshot_sector.collect_sector_daily(FakeClient(_all_ok()))

    assert rows
    for row in rows:
        assert row["trade_date"] == "2026-12-11"
        # 绝不能把原始 t（含时刻）写进主键列。
        assert row["trade_date"] != QUOTE_CONCEPT["t"]


# ---------------------------------------------------------------- 2. 合并
def test_three_endpoints_merged_into_one_row_per_sector():
    """当日资金与 3/5/10 日两个来源合并为每 (类型, 代码) 一行。"""
    client = FakeClient(_all_ok())
    rows = snapshot_sector.collect_sector_daily(client)
    index = _by_key(rows)

    assert set(index) == {("concept", "BK0812"), ("csrc_industry", "BK0475")}
    assert len(rows) == 2
    # 四个接口各请求一次，没有重复请求。
    assert len(client.calls) == 4
    assert len(set(client.calls)) == 4

    concept = index[("concept", "BK0812")]
    assert concept["sector_name"] == "贬值受益"
    assert concept["change_pct"] == pytest.approx(0.92)
    assert concept["net_inflow"] == pytest.approx(4086854400.0)
    assert concept["net_inflow_rate"] == pytest.approx(4.64)
    assert concept["leader_name"] == "长鑫科技"
    assert concept["ac3"] == pytest.approx(6.6)
    assert concept["net3"] == pytest.approx(-597530816.0)
    assert concept["ra3"] == pytest.approx(-0.5)
    assert concept["ac5"] == pytest.approx(11.91)
    assert concept["ac10"] == pytest.approx(19.09)
    assert concept["net10"] == pytest.approx(11171149040.0)
    assert concept["source"] == "mairui"
    assert concept["collected_at"]

    industry = index[("csrc_industry", "BK0475")]
    assert industry["sector_name"] == "银行"
    assert industry["ac3"] == pytest.approx(1.1)


# ---------------------------------------------------------------- 3. 非交易日
def test_non_trading_server_time_maps_to_previous_session():
    """周日请求时服务端 ``t`` 已是周五 → 直接用 t 的日期，不跑交易日历。"""
    # 2026-12-13 是周日；实测返回的 t 是 2026-12-11（周五）。
    client = FakeClient(_all_ok(t="2026-12-1115:39:57"))
    rows = snapshot_sector.collect_sector_daily(client, trade_date="2026-12-13")

    assert {row["trade_date"] for row in rows} == {"2026-12-11"}


# ---------------------------------------------------------------- 4. 接口失败
def test_missing_route_endpoint_leaves_3_5_10_columns_none(caplog):
    """``/hizj/*`` 失败时只丢 3/5/10 日列，当日列与行仍在。"""
    responses = _all_ok(
        responses={
            "/hizj/bk/": MairuiError("upstream unavailable", code=503, retryable=True),
            "/hizj/zjh/": MairuiError("upstream unavailable", code=503, retryable=True),
        }
    )
    with caplog.at_level(logging.WARNING, logger="snapshot_sector"):
        rows = snapshot_sector.collect_sector_daily(FakeClient(responses))

    index = _by_key(rows)
    assert set(index) == {("concept", "BK0812"), ("csrc_industry", "BK0475")}
    concept = index[("concept", "BK0812")]
    assert concept["change_pct"] == pytest.approx(0.92)
    for column in (
        "ac3", "net3", "ra3",
        "ac5", "net5", "ra5",
        "ac10", "net10", "ra10",
    ):
        assert concept[column] is None
    assert any("取数失败" in record.message for record in caplog.records)


# ---------------------------------------------------------------- 5. 代码原样
def test_sector_code_kept_verbatim():
    """``BK####`` 原样保存，不改写成 ``gn_*`` 或其它体系。"""
    responses = _all_ok(
        responses={
            "/hibk/gnbk/": [dict(QUOTE_CONCEPT, dm="BK0995", mc="测试概念")],
            "/hizj/bk/": [dict(PERIOD_CONCEPT, dm="BK0995", mc="测试概念")],
        }
    )
    rows = snapshot_sector.collect_sector_daily(FakeClient(responses))

    codes = {row["sector_code"] for row in rows}
    assert codes == {"BK0995", "BK0475"}
    concept = _by_key(rows)[("concept", "BK0995")]
    assert concept["sector_code"] == "BK0995"
    assert concept["trade_date"] == "2026-12-11"


# ---------------------------------------------------------------- 6. 无回补
def test_no_backfill_flag_exists():
    """板块三接口只有当日快照 → 脚本不提供 ``--backfill``。"""
    parser = snapshot_sector.build_arg_parser()

    assert parser.parse_args([]).date is None
    assert parser.parse_args(["--date", "2026-12-11"]).date == "2026-12-11"

    with pytest.raises(SystemExit) as excinfo:
        parser.parse_args(["--backfill"])
    assert excinfo.value.code == 2


# ------------------------------------------------------- 调用方日期不一致（补充）
def test_caller_date_mismatch_keeps_data_date(caplog):
    """调用方传入的日期与数据 ``t`` 不符：记 warning，按数据自身日期落库。"""
    with caplog.at_level(logging.WARNING, logger="snapshot_sector"):
        rows = snapshot_sector.collect_sector_daily(
            FakeClient(_all_ok()), trade_date="2026-12-10"
        )

    assert {row["trade_date"] for row in rows} == {"2026-12-11"}
    assert any("不一致" in record.message for record in caplog.records)


# ------------------------------------------------------- 7. dry-run 不写库
def test_dry_run_does_not_write_db(tmp_path, monkeypatch):
    """``--dry-run`` 只采集打印，不建库、不写行。"""
    db_path = str(tmp_path / "dry_run.duckdb")
    monkeypatch.setenv("MAIRUI_LICENCE", LICENCE)
    monkeypatch.setattr(
        snapshot_sector, "MairuiClient", lambda licence: FakeClient(_all_ok())
    )

    code = snapshot_sector.main(
        ["--date", "2026-12-11", "--dry-run", "--db-path", db_path]
    )

    assert code == 0
    assert not os.path.exists(db_path)
