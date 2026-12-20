# -*- coding: utf-8 -*-
"""盘中轮询「按 source 选分钟数据源」测试。

覆盖 Task 8：

- 麦蕊路径走「当日分钟K线增量」``/hsstock/today/{code}/{period}/{licence}``，
  一次拿到当日全部 bar；
- 空数组是「盘前/非交易日」的正常返回，不报错、不触发退避；
- akshare（``CMinute``）路径保持原样；
- ``filter_closed_bars`` 对麦蕊路径同样生效（未收盘 bar 不入库）。

全部 monkeypatch ``MairuiClient.get`` / 假 ``akshare`` 模块，不触网；
证书使用测试假值，真实证书只从环境变量读取。
"""

from __future__ import annotations

import sys
import threading

import pandas as pd
import pytest

from ChanAnalyse.Common.CEnum import AUTYPE, KL_TYPE
from ChanAnalyse.DataAPI.KLineStore import KLineStore, ctime_to_str
from ChanAnalyse.DataAPI.MairuiAPI import CMairui
from ChanAnalyse.DataAPI.MinuteAPI import CMinute
from ChanAnalyse.DataAPI.RecomputeCursor import MemoryCursor
from ChanAnalyse.DataAPI.mairui_client import MairuiClient, MairuiError

import Data.intraday_poll as ip

LICENCE = "TEST-LICENCE-FAKE-0000"


def _minute_row(t, o, h, low, c, v=1000, a=10000.0, pc=None, sf=0):
    return {
        "t": t, "o": o, "h": h, "l": low, "c": c,
        "v": v, "a": a, "pc": o if pc is None else pc, "sf": sf,
    }


@pytest.fixture
def mairui_client(monkeypatch):
    """返回可配置响应行/异常的麦蕊调用记录夹具。"""
    holder = {"rows": [], "calls": [], "error": None}

    def fake_get(self, path, params=None, *, pro=False):
        holder["calls"].append({"path": path, "params": params or {}, "pro": pro})
        if holder["error"] is not None:
            raise holder["error"]
        return holder["rows"]

    monkeypatch.setenv("MAIRUI_LICENCE", LICENCE)
    monkeypatch.setattr(MairuiClient, "get", fake_get)
    CMairui.do_close()
    yield holder
    CMairui.do_close()


# ---------------------------------------------------------------- 当日增量端点
def test_mairui_source_uses_today_endpoint(mairui_client):
    mairui_client["rows"] = [
        _minute_row("2026-12-11 09:35:00", 10.1, 10.2, 10.0, 10.15),
        _minute_row("2026-12-11 09:30:00", 10.0, 10.1, 9.9, 10.05),
    ]

    source = ip.resolve_minute_source("mairui")
    assert source is ip.CMairuiToday
    klus = list(
        source(
            code="sz.000001",
            k_type=KL_TYPE.K_5M,
            begin_date=None,
            end_date="2026-12-11 09:36:00",
            autype=AUTYPE.QFQ,
        ).get_kl_data()
    )

    # 只调当日增量端点，不带 st/et（一次拿全当日）
    assert mairui_client["calls"] == [
        {"path": f"/hsstock/today/000001.SZ/5/{LICENCE}", "params": {}, "pro": False}
    ]
    # 返回行按时间升序转成 CKLine_Unit，且成交量由「手」换算为「股」
    assert [ctime_to_str(k.time) for k in klus] == [
        "2026-12-11 09:30:00",
        "2026-12-11 09:35:00",
    ]
    assert [k.trade_info.metric["volume"] for k in klus] == [100000.0, 100000.0]

    # 已落库水位（begin_date）之前的 bar 在内存丢弃：仍只调一次端点，但不重复写
    klus = list(
        source(
            code="sz.000001",
            k_type=KL_TYPE.K_5M,
            begin_date="2026-12-11 09:30:00",
            end_date="2026-12-11 09:36:00",
            autype=AUTYPE.QFQ,
        ).get_kl_data()
    )
    assert [ctime_to_str(k.time) for k in klus] == ["2026-12-11 09:35:00"]
    assert len(mairui_client["calls"]) == 2

    # CLI 默认走麦蕊
    assert ip.build_arg_parser().parse_args(["--config", "cfg.json"]).source == "mairui"


# ---------------------------------------------------------------- 空数组是正常返回
def test_empty_array_is_not_an_error(mairui_client):
    mairui_client["rows"] = []
    cfg = {"stocks": [{"code": "sz.000001", "kl_types": ["K_5M"], "autypes": ["QFQ"]}]}
    cursor = MemoryCursor()

    with KLineStore(":memory:") as store:
        backoff = ip.run_once(
            cfg, store, ip.CMairuiToday, cursor, None, "2026-12-11 09:36:00"
        )
        assert backoff == {}  # 不进入退避
        assert cursor.get("sz.000001", "K_5M", "QFQ") is None  # 游标不前进
        assert store.query("sz.000001", "K_5M", "QFQ").empty

    assert len(mairui_client["calls"]) == 1


# ---------------------------------------------------------------- akshare 不变
def test_akshare_source_unchanged(monkeypatch):
    assert ip.resolve_minute_source("akshare") is CMinute

    captured = {}

    class FakeAkshare:
        @staticmethod
        def stock_zh_a_hist_min_em(symbol, period, start_date, end_date, adjust):
            captured.update(
                symbol=symbol, period=period,
                start_date=start_date, end_date=end_date, adjust=adjust,
            )
            return pd.DataFrame(
                {
                    "时间": ["2026-12-11 09:30:00", "2026-12-11 09:35:00"],
                    "开盘": [10.0, 10.1],
                    "收盘": [10.1, 10.2],
                    "最高": [10.2, 10.3],
                    "最低": [9.9, 10.0],
                    "成交量": [100, 200],
                    "成交额": [1000.0, 2000.0],
                }
            )

    monkeypatch.setitem(sys.modules, "akshare", FakeAkshare)

    cfg = {"stocks": [{"code": "sz.000001", "kl_types": ["K_5M"], "autypes": ["QFQ"]}]}
    cursor = MemoryCursor()
    with KLineStore(":memory:") as store:
        ip.run_once(
            cfg, store, ip.resolve_minute_source("akshare"), cursor, None,
            "2026-12-11 09:37:00",
        )
        df = store.query("sz.000001", "K_5M", "QFQ")

    # CMinute 仍按原参数调用 akshare（起始取库内水位兜底，5 分钟周期、QFQ）
    assert captured == {
        "symbol": "000001",
        "period": "5",
        "start_date": "2000-01-01 09:30:00",
        "end_date": "2026-12-11 09:37:00",
        "adjust": "qfq",
    }
    assert list(df["time_key"]) == ["2026-12-11 09:30:00", "2026-12-11 09:35:00"]


# ---------------------------------------------------------------- 已收盘过滤仍生效
def test_closed_bar_filter_still_applies(mairui_client):
    mairui_client["rows"] = [
        _minute_row("2026-12-11 09:30:00", 10.0, 10.1, 9.9, 10.05),
        _minute_row("2026-12-11 09:35:00", 10.1, 10.2, 10.0, 10.15),
        _minute_row("2026-12-11 09:40:00", 10.2, 10.3, 10.1, 10.25),  # 形成中
        _minute_row("2026-12-11 09:45:00", 10.3, 10.4, 10.2, 10.35),  # 形成中
    ]

    with KLineStore(":memory:") as store:
        wm = ip.poll_once(
            ip.CMairuiToday, "sz.000001", KL_TYPE.K_5M, AUTYPE.QFQ,
            store, "2026-12-11 09:37:00", source="mairui",
        )
        df = store.query("sz.000001", "K_5M", "QFQ")

    assert wm == "2026-12-11 09:35:00"
    assert list(df["time_key"]) == ["2026-12-11 09:30:00", "2026-12-11 09:35:00"]
    assert df["source"].tolist() == ["mairui", "mairui"]  # 分钟行也带来源标记


# ---------------------------------------------------------------- 失败开放 / 参数校验
def test_mairui_error_fails_open(mairui_client):
    mairui_client["error"] = MairuiError("fake 503", code=503, retryable=True)

    klus = list(
        ip.CMairuiToday("sz.000001", k_type=KL_TYPE.K_5M).get_kl_data()
    )

    assert klus == []
    assert len(mairui_client["calls"]) == 1


def test_non_list_response_fails_open(mairui_client):
    mairui_client["rows"] = {"error": "unexpected"}

    assert list(
        ip.CMairuiToday("sz.000001", k_type=KL_TYPE.K_5M).get_kl_data()
    ) == []


def test_non_minute_level_rejected(mairui_client):
    with pytest.raises(ValueError):
        list(ip.CMairuiToday("sz.000001", k_type=KL_TYPE.K_DAY).get_kl_data())


# ---------------------------------------------------------------- main 装配
def test_missing_licence_fails_closed(tmp_path, monkeypatch):
    monkeypatch.delenv("MAIRUI_LICENCE", raising=False)
    cfg = tmp_path / "cfg.json"
    cfg.write_text('{"stocks": []}', encoding="utf-8")

    rc = ip.main([
        "--config", str(cfg),
        "--db-path", str(tmp_path / "t.duckdb"),
        "--once", "--no-recompute",
    ])

    assert rc == 1


def test_main_passes_selected_source_to_run_once(tmp_path, monkeypatch):
    class DummySource:
        init_calls = 0

        @classmethod
        def do_init(cls):
            cls.init_calls += 1

    captured = {}

    monkeypatch.setattr(ip, "resolve_minute_source", lambda source: DummySource)
    monkeypatch.setattr(
        ip, "run_once",
        lambda cfg, store, minute_cls, cursor, rec, now, **kw: captured.update(
            minute_cls=minute_cls, **kw
        ),
    )

    cfg = tmp_path / "cfg.json"
    cfg.write_text('{"stocks": []}', encoding="utf-8")
    rc = ip.main([
        "--config", str(cfg),
        "--db-path", str(tmp_path / "t.duckdb"),
        "--once", "--no-recompute",
    ])

    assert rc == 0
    assert captured["minute_cls"] is DummySource
    assert captured["source"] == "mairui"  # 落库来源标记与 --source 一致
    assert DummySource.init_calls == 1  # 启动期 do_init 被调用


# ---------------------------------------------------------------- 指数分钟任务
_INDEX_MINUTE_CFG = {
    "stocks": [
        {"code": "sh.000001", "kl_types": ["K_5M", "K_DAY"], "autypes": ["QFQ"]},
    ]
}


def test_mairui_source_keeps_index_minute_jobs():
    """麦蕊支持指数分钟：--source mairui 时指数 K_5M 任务必须出现在 job 列表。"""
    minute_cls = ip.resolve_minute_source("mairui")
    jobs = list(ip.iter_intraday_jobs(_INDEX_MINUTE_CFG, minute_cls))

    assert [(code, kt.name, au.name) for code, kt, au in jobs] == [
        ("sh.000001", "K_5M", "QFQ")
    ]


def test_run_once_mairui_runs_poll_once_concurrently(monkeypatch):
    """盘中轮询的分钟拉取也必须并发；否则 5000 只 × 4 级别仍会被串行拖死。"""
    barrier = threading.Barrier(2, timeout=1)

    def fake_poll_once(minute_cls, code, kt, au, store, now, begin=None, source=None):
        barrier.wait()
        return "2026-12-11 09:35:00"

    monkeypatch.setattr(ip, "poll_once", fake_poll_once)
    cfg = {
        "workers": 2,
        "stocks": [
            {"code": "sz.000001", "kl_types": ["K_5M"], "autypes": ["QFQ"]},
            {"code": "sz.000002", "kl_types": ["K_5M"], "autypes": ["QFQ"]},
        ],
    }
    cursor = MemoryCursor()
    with KLineStore(":memory:") as store:
        backoff = ip.run_once(
            cfg, store, ip.CMairuiToday, cursor, None, "2026-12-11 09:36:00",
            source="mairui", workers=2,
        )

    assert backoff == {}
    assert cursor.get("sz.000001", "K_5M", "QFQ") == "2026-12-11 09:35:00"
    assert cursor.get("sz.000002", "K_5M", "QFQ") == "2026-12-11 09:35:00"


def test_akshare_source_drops_index_minute_jobs():
    """akshare 东财不支持指数分钟：--source akshare 时指数 K_5M 任务被剔除。"""
    minute_cls = ip.resolve_minute_source("akshare")
    jobs = list(ip.iter_intraday_jobs(_INDEX_MINUTE_CFG, minute_cls))

    assert jobs == []
