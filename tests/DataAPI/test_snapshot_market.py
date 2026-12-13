# -*- coding: utf-8 -*-
"""``Data/snapshot_market.py``（market_daily 采集）单元测试。

全部用例用 fake client / monkeypatch 注入，**不触网、不连 PG**，
落库只写 ``tmp_path`` 下的临时 DuckDB。

端点口径见 ``调研与需求分析/_raw/实测记录-phase2接口.md``：

- 股池 ``/hslt/*gc/{date}/`` 非交易日 404（不重试）；
- ``lup/limit`` 偶发 404（单股重试）；
- 全市场 ``/hsrl/ssjy/all/`` 需剔除 ``dm`` 首位 5/1 的 ETF/LOF/可转债。
"""

from __future__ import annotations

import os

import pytest

import Data.snapshot_market as sm
from ChanAnalyse.DataAPI.DuckStore import DuckStore
from ChanAnalyse.DataAPI.mairui_client import MairuiError

DATE = "2026-12-11"
LICENCE = "test-licence"

#: 涨停池 3 行（含 5 连板），用于验证「count 行数而不是读字段」。
ZT_ROWS = [
    {"dm": "000721", "mc": "西安饮食", "lbc": 5, "zf": 9.98},
    {"dm": "000722", "mc": "湖南发展", "lbc": "2", "zf": 9.99},
    {"dm": "000723", "mc": "美锦能源", "lbc": 1},
]

#: 全市场快照：股票口径 up=1 / down=1 / flat=1，另含 ETF（5）与可转债（1）。
SSJY_ROWS = [
    {"dm": "000001", "p": 11.0, "yc": 10.0, "cje": 100.0},
    {"dm": "600000", "p": 9.0, "yc": 10.0, "cje": 200.0},
    {"dm": "300001", "p": 10.0, "yc": 10.0, "cje": 50.0},
    {"dm": "000002", "p": None, "yc": 10.0, "cje": 10.0},  # 无价：不计涨跌，仍计成交额
    {"dm": "510300", "p": 4.0, "yc": 3.9, "cje": 9999.0},  # ETF，剔除
    {"dm": "110001", "p": 120.0, "yc": 119.0, "cje": 8888.0},  # 可转债，剔除
]


class FakeClient:
    """按 path 子串路由的假客户端；未匹配路径抛错并记录（证明没被误调）。"""

    def __init__(self, routes: dict):
        self._routes = routes
        self.calls: list[str] = []

    def get(self, path, params=None, pro=False):
        self.calls.append(path)
        for key, value in self._routes.items():
            if key in path:
                if isinstance(value, Exception):
                    raise value
                return value
        raise RuntimeError(f"unexpected path: {path}")


def _base_routes(**overrides) -> dict:
    routes = {
        "/hslt/ztgc/": ZT_ROWS,
        "/hslt/dtgc/": [{"dm": "000001"}, {"dm": "600001"}],
        "/hslt/zbgc/": [{"dm": "000002"}],
        "/hsrl/ssjy/all/": SSJY_ROWS,
    }
    routes.update(overrides)
    return routes


def test_counts_come_from_pool_rows_not_fields(tmp_db_path, monkeypatch):
    """家数 = 池子返回行数（与行内字段无关），炸板率由计数计算。"""
    monkeypatch.setenv("MAIRUI_LICENCE", LICENCE)
    client = FakeClient(_base_routes())

    row = sm.collect_market_daily(client, DATE, codes=[])

    assert row["trade_date"] == DATE
    assert row["limit_up_count"] == 3
    assert row["limit_down_count"] == 2
    assert row["broken_count"] == 1
    assert row["broken_rate"] == pytest.approx(1 / (3 + 1))
    # 全市场口径：只算 0/3/6/9 开头，ETF/可转债剔除。
    assert row["up_count"] == 1
    assert row["down_count"] == 1
    assert row["flat_count"] == 1
    assert row["turnover_total"] == pytest.approx(360.0)
    assert row["source"] == "mairui"
    assert row["collected_at"]


def test_max_streak_is_max_of_lbc(tmp_db_path, monkeypatch):
    """连板高度 = 涨停池 ``lbc`` 的最大值（字符串数字也能解析）。"""
    monkeypatch.setenv("MAIRUI_LICENCE", LICENCE)
    client = FakeClient(_base_routes())

    row = sm.collect_market_daily(client, DATE, codes=[])

    assert row["max_streak"] == 5


def test_seal_ratio_mean_only_for_pool_stocks(tmp_db_path, monkeypatch):
    """封成比均值只对「涨停池 ∩ 股池」逐股取当日 ``vr``，且不除 100。"""
    monkeypatch.setenv("MAIRUI_LICENCE", LICENCE)
    routes = _base_routes()
    # 000721 当日有 61.149234%（原值），000722 只有前一交易日 → 不计入。
    routes["/hsstock/lup/limit/000721/"] = [
        {"t": DATE, "vr": 61.149234, "sc": 5},
    ]
    routes["/hsstock/lup/limit/000722/"] = [
        {"t": "2026-12-10", "vr": 30.0, "sc": 1},
    ]
    client = FakeClient(routes)

    row = sm.collect_market_daily(
        client, DATE, codes=["sz.000721", "000722"]
    )

    assert row["seal_ratio_mean"] == pytest.approx(61.149234)
    lup_calls = [path for path in client.calls if "/lup/limit/" in path]
    assert len(lup_calls) == 2
    assert all("000723" not in path for path in lup_calls)


def test_missing_source_leaves_none_not_zero(tmp_db_path, monkeypatch):
    """子项失败只把该列置 None（不是 0），其余列照常。"""
    monkeypatch.setenv("MAIRUI_LICENCE", LICENCE)
    client = FakeClient(
        _base_routes(
            **{
                "/hsrl/ssjy/all/": RuntimeError("boom"),
                "/hslt/zbgc/": RuntimeError("boom"),
            }
        )
    )

    row = sm.collect_market_daily(client, DATE, codes=[])

    # 全市场失败：三项涨跌家数 + 成交额均为 None。
    assert row["turnover_total"] is None
    assert row["up_count"] is None
    assert row["down_count"] is None
    assert row["flat_count"] is None
    # 炸板池失败：炸板家数与炸板率均 None，但涨停家数仍有值。
    assert row["broken_count"] is None
    assert row["broken_rate"] is None
    assert row["limit_up_count"] == 3
    assert row["max_streak"] == 5


def test_non_trading_day_writes_nothing(tmp_db_path, monkeypatch):
    """非交易日：不发任何请求、不建库、不写行。"""
    monkeypatch.setenv("MAIRUI_LICENCE", LICENCE)
    monkeypatch.setattr(sm, "is_session_day", lambda trade_date: False)

    class ExplodingClient:
        def __init__(self, *args, **kwargs):
            raise AssertionError("非交易日不应构造客户端")

    monkeypatch.setattr(sm, "MairuiClient", ExplodingClient)

    code = sm.main(
        ["--date", "2026-12-13", "--db-path", tmp_db_path]
    )

    assert code == 0
    assert not os.path.exists(tmp_db_path)


def test_upsert_is_idempotent_for_same_date(tmp_db_path, monkeypatch):
    """同一交易日重复落库 → 主键覆盖，库里只有一行且为最新值。"""
    monkeypatch.setenv("MAIRUI_LICENCE", LICENCE)
    client = FakeClient(_base_routes())

    first = sm.collect_market_daily(client, DATE, codes=[])
    assert sm.upsert_market_daily(tmp_db_path, first) == 1

    second = dict(first, limit_up_count=4)
    assert sm.upsert_market_daily(tmp_db_path, second) == 1

    with DuckStore(tmp_db_path, read_only=True) as store:
        df = store.query("market_daily", where={"trade_date": DATE})

    assert len(df) == 1
    assert int(df.iloc[0]["limit_up_count"]) == 4


def test_all_market_rows_without_fields_leaves_none(tmp_db_path):
    """全市场接口成功但字段全缺 → 三项必须 None，不能写 0（钉住 review M1）。

    0 会被 Phase 3 当成「全市场 0 家上涨 / 0 元成交」。
    """

    def fake_get(path, params=None):
        if "ssjy/all" in path:
            # 行存在、dm 是股票，但 cje / p / yc 全部缺失
            return [{"dm": "000001"}, {"dm": "600519"}]
        if "ztgc" in path:
            return []
        return []

    class FakeClient:
        def get(self, path, params=None):
            return fake_get(path, params)

    row = sm.collect_market_daily(
        FakeClient(), "2026-12-11", codes=[], licence="TESTLIC"
    )
    assert row["turnover_total"] is None
    assert row["up_count"] is None
    assert row["down_count"] is None
    assert row["flat_count"] is None


def test_all_market_rows_filtered_out_leaves_none(tmp_db_path):
    """全市场全是 ETF/转债（被前缀过滤光）→ 三项保持 None。"""

    def fake_get(path, params=None):
        if "ssjy/all" in path:
            return [
                {"dm": "510300", "p": 4.0, "yc": 3.9, "cje": 1e8},
                {"dm": "113050", "p": 100.0, "yc": 99.0, "cje": 1e7},
            ]
        return []

    class FakeClient:
        def get(self, path, params=None):
            return fake_get(path, params)

    row = sm.collect_market_daily(
        FakeClient(), "2026-12-11", codes=[], licence="TESTLIC"
    )
    assert row["turnover_total"] is None
    assert row["up_count"] is None


def test_live_market_dropped_when_data_date_differs(caplog):
    """回补历史时全市场快照必须丢弃（它无日期参数，只有当日）。

    实测陷阱：回补 12-10 与 12-11 会得到完全相同的涨跌家数（2945/2495/182），
    若照写会把「今天」的数据盖到历史每一天。
    """

    def fake_get(path, params=None):
        if "ssjy/all" in path:
            return [
                {"dm": "000001", "p": 11.0, "yc": 10.0, "cje": 100.0,
                 "t": "2026-12-11 15:00:00"},
            ]
        if "ztgc" in path:
            return [{"dm": "000721", "lbc": 3}]
        return []

    class FakeClient:
        def get(self, path, params=None):
            return fake_get(path, params)

    with caplog.at_level("WARNING"):
        row = sm.collect_market_daily(
            FakeClient(), "2026-12-10", codes=[], licence="TESTLIC"
        )

    assert row["limit_up_count"] == 1          # 股池按日期取，保留
    assert row["up_count"] is None             # 全市场是当日快照，丢弃
    assert row["turnover_total"] is None
    assert any("全市场快照日期" in r.message for r in caplog.records)


def test_live_market_kept_when_data_date_matches():
    """当日采集（日期一致）保留全市场字段。"""

    class FakeClient:
        def get(self, path, params=None):
            if "ssjy/all" in path:
                return [
                    {"dm": "000001", "p": 11.0, "yc": 10.0, "cje": 100.0,
                     "t": "2026-12-11 15:00:00"},
                    {"dm": "600000", "p": 9.0, "yc": 10.0, "cje": 200.0,
                     "t": "2026-12-11 15:00:00"},
                ]
            return []

    row = sm.collect_market_daily(
        FakeClient(), "2026-12-11", codes=[], licence="TESTLIC"
    )
    assert row["up_count"] == 1
    assert row["down_count"] == 1
    assert row["turnover_total"] == pytest.approx(300.0)


def test_include_live_market_false_skips_request():
    """include_live_market=False 时根本不发 ssjy/all 请求（省 1 次/分钟限流）。"""
    calls = []

    class FakeClient:
        def get(self, path, params=None):
            calls.append(path)
            return []

    sm.collect_market_daily(
        FakeClient(), "2026-12-10", codes=[], licence="TESTLIC",
        include_live_market=False,
    )
    assert not any("ssjy/all" in path for path in calls)


def test_lup_limit_404_is_retried():
    """``lup/limit`` 的 404 是 upstream 偶发 → 同一只股重试到 200。

    与股池 404（确定性、不重试）是两套语义，见实测记录 §2.2。
    """
    attempts = {"n": 0}

    class FlakyClient:
        def get(self, path, params=None):
            if "/hslt/ztgc/" in path:
                return ZT_ROWS
            if "/lup/limit/000721/" in path:
                attempts["n"] += 1
                if attempts["n"] < 3:
                    raise MairuiError("404 Not Found", code=None, retryable=False)
                return [{"t": DATE, "vr": 61.149234, "fr": 6.676194, "dr": 1}]
            return []  # 其余接口（跌停/炸板/全市场）无数据

    row = sm.collect_market_daily(
        FlakyClient(), DATE, codes=["000721"], licence="TESTLIC"
    )

    assert attempts["n"] == 3, "lup/limit 的 404 必须重试"
    assert row["seal_ratio_mean"] == pytest.approx(61.149234)


def test_pool_404_is_not_retried():
    """股池 404 是「该日无池」的确定语义 → 每个池只请求一次，不重试。"""
    calls: list[str] = []

    class Pool404Client:
        def get(self, path, params=None):
            calls.append(path)
            if "/hslt/" in path:
                raise MairuiError("404 Not Found", code=None, retryable=False)
            return []

    row = sm.collect_market_daily(
        Pool404Client(), "2026-12-13", codes=[], licence="TESTLIC"
    )

    pool_calls = [path for path in calls if "/hslt/" in path]
    assert len(pool_calls) == 3, "涨停/跌停/炸板三个池各一次，不得重试"
    assert len(set(pool_calls)) == 3
    assert row["limit_up_count"] is None
    assert row["broken_count"] is None


def test_dry_run_does_not_write_db(tmp_db_path, monkeypatch):
    """``--dry-run`` 只打印，不建库、不写行。"""
    monkeypatch.setenv("MAIRUI_LICENCE", LICENCE)
    monkeypatch.setattr(sm, "is_session_day", lambda trade_date: True)
    monkeypatch.setattr(
        sm, "MairuiClient", lambda *args, **kwargs: FakeClient(_base_routes())
    )

    code = sm.main(["--date", DATE, "--dry-run", "--db-path", tmp_db_path])

    assert code == 0
    assert not os.path.exists(tmp_db_path)
