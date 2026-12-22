# -*- coding: utf-8 -*-
"""东财板块 K 线采集测试。

全部用例 monkeypatch ``EastmoneyClient.get``，不触网。重点断言**字段位置**
（收盘在第 3 位）、三种时间语义（日线补零 / 分钟不改时刻 / 周线周五原样）
与月线未走完过滤。
"""

from __future__ import annotations

import logging
from datetime import datetime

import pandas as pd
import pytest

import Data.eastmoney_kline as emk
from WebAPI.data.providers.eastmoney_client import EastmoneyClient, EastmoneyError


@pytest.fixture(autouse=True)
def _disable_ipv4(monkeypatch):
    """测试进程不安装 IPv4 全局钩子。"""
    monkeypatch.setenv("EASTMONEY_FORCE_IPV4", "0")


def _kline(
    t: str,
    open_: float,
    close: float,
    high: float,
    low: float,
    volume=12345,
    turnover=6789.0,
    amplitude=2.5,
    pct=0.53,
    change=0.71,
    turnover_rate=1.2,
) -> str:
    """按东财字段顺序拼一行：日期,开盘,收盘,最高,最低,量,额,振幅,涨跌幅,涨跌额,换手率。"""
    return ",".join(
        str(x) for x in (
            t, open_, close, high, low, volume, turnover,
            amplitude, pct, change, turnover_rate,
        )
    )


def _payload(klines: list[str]) -> dict:
    return {"rc": 0, "data": {"code": "BK0995", "market": 90,
                              "klines": klines, "dktotal": len(klines)}}


@pytest.fixture
def client_spy(monkeypatch):
    """替换 ``EastmoneyClient.get``：记录调用，响应可替换。"""
    calls: list[dict] = []
    response: dict = {"payload": _payload([])}

    def fake_get(self, url, params=None):
        calls.append({"client": self, "url": url, "params": dict(params or {})})
        payload = response["payload"]
        if isinstance(payload, Exception):
            raise payload
        return payload

    monkeypatch.setattr(EastmoneyClient, "get", fake_get)
    return calls, response


class _FakeCalendar:
    """最小日历替身：``sessions`` + IngestUtil 需要的 session 查询方法。"""

    def __init__(self, days):
        self.sessions = pd.DatetimeIndex([pd.Timestamp(d) for d in days])

    def is_session(self, ts):
        return pd.Timestamp(ts).normalize() in self.sessions

    def previous_session(self, ts):
        prior = self.sessions[self.sessions < pd.Timestamp(ts).normalize()]
        if len(prior) == 0:
            raise ValueError("没有更早的交易日")
        return prior[-1]

    def date_to_session(self, ts, direction="previous"):
        t = pd.Timestamp(ts).normalize()
        if direction == "previous":
            cand = self.sessions[self.sessions <= t]
        else:
            cand = self.sessions[self.sessions >= t]
        if len(cand) == 0:
            raise ValueError("超出日历覆盖范围")
        return cand[-1] if direction == "previous" else cand[0]


def _dec_calendar() -> _FakeCalendar:
    return _FakeCalendar(pd.bdate_range("2026-11-01", "2026-12-31"))


# ---------------------------------------------------------------- 字段位置（核心）
def test_field_positions_close_is_third(client_spy):
    _, response = client_spy
    response["payload"] = _payload([
        _kline("2026-12-11", 1370.0, 1374.01, 1380.0, 1365.0, 12345, 6789.0)
    ])

    rows = emk.fetch_sector_kline("BK0995", 101, "20260101", "20261231")

    assert len(rows) == 1
    row = rows[0]
    # 下标 1/2/3/4 = 开/收/高/低；收盘是第 3 位，不是第 4 位。
    assert row["open"] == 1370.0
    assert row["close"] == 1374.01
    assert row["high"] == 1380.0
    assert row["low"] == 1365.0
    # 第 5 位东财原始为 12345 手，入库统一换算为股（× 100）
    assert row["volume"] == 1234500.0
    assert row["turnover"] == 6789.0
    assert row["turnover_rate"] == 1.2


def test_ohlc_are_not_swapped(client_spy):
    """回归护栏：若按 OHLC 习惯解析，close 会变成 high（1380）或 low（1365）。"""
    _, response = client_spy
    response["payload"] = _payload([
        _kline("2026-12-11", 1370.0, 1374.01, 1380.0, 1365.0)
    ])

    row = emk.fetch_sector_kline("BK0995", 101, "20260101", "20261231")[0]

    assert row["close"] == 1374.01
    assert row["close"] not in (row["high"], row["low"])


# ---------------------------------------------------------------- 时间语义
def test_daily_time_gets_0000(client_spy):
    _, response = client_spy
    response["payload"] = _payload([
        _kline("2026-12-11", 1370.0, 1374.01, 1380.0, 1365.0)
    ])

    row = emk.fetch_sector_kline("BK0995", 101, "20260101", "20261231")[0]

    assert row["time_key"] == "2026-12-11 00:00:00"


def test_minute_time_unchanged(client_spy):
    _, response = client_spy
    response["payload"] = _payload([
        _kline("2026-12-11 15:00", 1373.43, 1374.01, 1374.08, 1372.78)
    ])

    row = emk.fetch_sector_kline("BK0995", 15, "20261201", "20261212")[0]

    # 时刻保持 15:00（收盘时刻），只补秒；不加任何偏移。
    assert row["time_key"] == "2026-12-11 15:00:00"
    assert not row["time_key"].startswith("2026-12-11 15:30")


def test_minute_time_with_seconds_is_unchanged(client_spy):
    _, response = client_spy
    response["payload"] = _payload([
        _kline("2026-12-11 15:00:00", 1373.43, 1374.01, 1374.08, 1372.78)
    ])

    row = emk.fetch_sector_kline("BK0995", 5, "20261201", "20261212")[0]

    assert row["time_key"] == "2026-12-11 15:00:00"


def test_weekly_friday_unchanged(client_spy):
    _, response = client_spy
    response["payload"] = _payload([
        _kline("2026-12-11", 1392.55, 1374.01, 1420.0, 1360.0)
    ])
    cal = _dec_calendar()
    now = datetime(2026, 12, 12, 16, 0)  # 周六，12-11 所在周已走完

    row = emk.fetch_sector_kline(
        "BK0995", 102, "20260101", "20261231", calendar=cal, now=now,
    )[0]

    # 日期仍是周五，不改成周日/其它工作日；只补 00:00:00 以便落库。
    day = datetime.strptime(row["time_key"][:10], "%Y-%m-%d").date()
    assert day.weekday() == 4
    assert row["time_key"] == "2026-12-11 00:00:00"


def test_unfinished_week_is_dropped(client_spy):
    _, response = client_spy
    response["payload"] = _payload([
        _kline("2026-12-11", 1392.55, 1374.01, 1420.0, 1360.0),
        # 周三采集时东财会带出「预期周五」的未完成周 bar。
        _kline("2026-12-18", 1400.0, 1410.0, 1430.0, 1390.0),
    ])
    cal = _dec_calendar()
    now = datetime(2026, 12, 16, 16, 0)  # 周三收盘后，本周（12-14~12-18）未走完

    rows = emk.fetch_sector_kline(
        "BK0995", 102, "20260101", "20261231", calendar=cal, now=now,
    )

    assert [r["time_key"][:10] for r in rows] == ["2026-12-11"]


def test_finished_week_is_kept(client_spy):
    _, response = client_spy
    response["payload"] = _payload([
        _kline("2026-12-18", 1400.0, 1410.0, 1430.0, 1390.0),
    ])
    cal = _dec_calendar()
    now = datetime(2026, 12, 18, 16, 0)  # 周五收盘后，本周已走完

    rows = emk.fetch_sector_kline(
        "BK0995", 102, "20260101", "20261231", calendar=cal, now=now,
    )

    assert [r["time_key"][:10] for r in rows] == ["2026-12-18"]


def test_weekly_calendar_unavailable_fails_open(client_spy, caplog):
    _, response = client_spy
    response["payload"] = _payload([
        _kline("2026-12-18", 1400.0, 1410.0, 1430.0, 1390.0),
    ])

    with caplog.at_level(logging.WARNING, logger="eastmoney_kline"):
        rows = emk.fetch_sector_kline(
            "BK0995", 102, "20260101", "20261231", calendar=None,
        )

    # 日历不可用 → 失败开放保留（宁可保留也不静默丢数据），并记 warning。
    assert [r["time_key"][:10] for r in rows] == ["2026-12-18"]
    assert any("失败开放" in rec.getMessage() for rec in caplog.records)


def test_unfinished_month_is_dropped(client_spy):
    _, response = client_spy
    response["payload"] = _payload([
        _kline("2026-11-30", 1300.0, 1310.0, 1320.0, 1290.0),
        _kline("2026-12-11", 1347.71, 1374.01, 1460.0, 1340.0),
    ])
    cal = _dec_calendar()
    now = datetime(2026, 12, 12, 16, 0)  # 周六，最后完整收盘日 = 2026-12-11

    rows = emk.fetch_sector_kline(
        "BK0995", 103, "20260101", "20261231", calendar=cal, now=now,
    )

    assert [r["time_key"][:10] for r in rows] == ["2026-11-30"]


def test_finished_month_is_kept(client_spy):
    _, response = client_spy
    response["payload"] = _payload([
        _kline("2026-11-30", 1300.0, 1310.0, 1320.0, 1290.0),
    ])
    cal = _dec_calendar()
    now = datetime(2026, 12, 12, 16, 0)

    rows = emk.fetch_sector_kline(
        "BK0995", 103, "20260101", "20261231", calendar=cal, now=now,
    )

    assert [r["time_key"][:10] for r in rows] == ["2026-11-30"]


def test_month_filter_drops_instead_of_fail_open(client_spy):
    """月线日历不可用 → **丢弃**（与周线相反），避免同月两根不稳定键。

    东财未走完月线的 time_key 是当月当前日（2026-12-11），走完后才变月末
    （2026-12-31）；保留会让同月出现两根主键不同的 K_MON，且不完整那根永远
    不会被覆盖（第二轮 review 7.2–7.4 C3）。
    """
    _, response = client_spy
    response["payload"] = _payload([
        _kline("2026-12-11", 1347.71, 1374.01, 1460.0, 1340.0),
    ])

    rows = emk.fetch_sector_kline(
        "BK0995", 103, "20260101", "20261231", calendar=None,
    )

    assert rows == []


def test_month_filter_keeps_completed_with_calendar(client_spy):
    """有日历时，往月（已走完）保留、当月未走完剔除。"""
    _, response = client_spy
    response["payload"] = _payload([
        _kline("2026-10-31", 1300.0, 1310.0, 1320.0, 1290.0),
        _kline("2026-11-30", 1310.0, 1330.0, 1340.0, 1300.0),
    ])

    rows = emk.fetch_sector_kline(
        "BK0995", 103, "20260101", "20261231", calendar=None,
    )
    # 无日历 → 全丢（上面已覆盖）；这里只在有日历时才保留，故用过滤函数直接测。
    assert rows == []

    from datetime import datetime

    rows = emk.filter_unfinished_period(
        [
            {"time_key": "2026-10-31 00:00:00", "open": 1.0, "close": 1.0,
             "high": 1.0, "low": 1.0, "volume": 1.0, "amount": 1.0},
        ],
        103,
        _RealCal(),
        datetime(2026, 12, 11, 16, 0),
    )
    assert len(rows) == 1


class _RealCal:
    """用 exchange_calendars 的真实 XSHG 日历包一层（只给 filter 用）。"""

    def __init__(self):
        from exchange_calendars import get_calendar

        self._cal = get_calendar("XSHG")

    def __getattr__(self, name):
        return getattr(self._cal, name)


# ---------------------------------------------------------------- 映射与参数
def test_klt_to_kl_type_mapping():
    assert emk.KLT_TO_KL_TYPE == {
        5: "K_5M",
        15: "K_15M",
        30: "K_30M",
        60: "K_60M",
        101: "K_DAY",
        102: "K_WEEK",
        103: "K_MON",
    }


def test_request_params_use_sector_secid(client_spy):
    calls, response = client_spy
    response["payload"] = _payload([])

    emk.fetch_sector_kline("bk.BK0995", 101, "20200101", "20261212")

    params = calls[0]["params"]
    assert calls[0]["url"] == emk.KLINE_URL
    assert params["secid"] == "90.BK0995"
    assert params["klt"] == 101
    assert params["fqt"] == 1
    assert params["beg"] == "20200101"
    assert params["end"] == "20261212"
    assert params["fields1"] == "f1,f2,f3,f4,f5,f6"
    assert params["fields2"] == "f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61"


def test_unsupported_klt_raises():
    with pytest.raises(ValueError):
        emk.fetch_sector_kline("BK0995", 7, "20200101", "20261212")


def test_missing_data_returns_empty(client_spy):
    _, response = client_spy
    response["payload"] = {"rc": 0, "data": None}

    assert emk.fetch_sector_kline("BK0995", 101, "20200101", "20261212") == []

    response["payload"] = {"rc": 0, "data": {}}
    assert emk.fetch_sector_kline("BK0995", 101, "20200101", "20261212") == []


# ---------------------------------------------------------------- 批量 / 预算 / 控频
def test_respects_min_interval(client_spy):
    calls, response = client_spy
    response["payload"] = _payload([
        _kline("2026-12-11", 1370.0, 1374.01, 1380.0, 1365.0)
    ])

    emk.fetch_sector_klines(
        ["BK0001", "BK0002", "BK0003"], 101, "20260101", "20261231",
    )

    assert len(calls) == 3
    # 批量共用同一个客户端：串行锁与 2s 最小间隔由它统一保证。
    assert len({id(c["client"]) for c in calls}) == 1


def test_max_sectors_limits_requests(client_spy):
    calls, response = client_spy
    response["payload"] = _payload([
        _kline("2026-12-11", 1370.0, 1374.01, 1380.0, 1365.0)
    ])

    result = emk.fetch_sector_klines(
        ["BK0001", "BK0002", "BK0003"], 101, "20260101", "20261231",
        max_sectors=2,
    )

    assert len(calls) == 2
    assert list(result) == ["BK0001", "BK0002"]


def test_single_sector_failure_is_fail_open(client_spy, monkeypatch):
    _calls, response = client_spy
    response["payload"] = _payload([
        _kline("2026-12-11", 1370.0, 1374.01, 1380.0, 1365.0)
    ])

    original = response["payload"]
    state = {"n": 0}

    def fake_get(self, url, params=None):
        state["n"] += 1
        if state["n"] == 1:
            raise EastmoneyError("eastmoney 限频：HTTP 429", retryable=True)
        return original

    monkeypatch.setattr(EastmoneyClient, "get", fake_get)

    result = emk.fetch_sector_klines(
        ["BK0001", "BK0002"], 101, "20260101", "20261231",
    )

    assert result["BK0001"] == []
    assert len(result["BK0002"]) == 1


# ---------------------------------------------------------------- 落库帧
def test_build_frame_code_autype_source():
    rows = [{
        "time_key": "2026-12-11 00:00:00",
        "open": 1370.0, "high": 1380.0, "low": 1365.0, "close": 1374.01,
        "volume": 1.0, "turnover": 2.0, "turnover_rate": None,
    }]

    df = emk.build_frame(rows, "BK0995", 101)

    assert list(df["code"]) == ["bk.BK0995"]
    assert list(df["kl_type"]) == ["K_DAY"]
    assert list(df["autype"]) == ["NONE"]
    assert list(df["source"]) == ["eastmoney"]
    assert df["turnover_rate"].isna().all()


def test_invalid_ohlc_rows_are_dropped_before_upsert(tmp_db_path, caplog):
    """OHLC 关系非法的行不落库（0 价 / high<close / low>open）。"""
    from ChanAnalyse.DataAPI.KLineStore import KLineStore

    rows = [
        {"time_key": "2026-12-10 00:00:00", "open": 100.0, "high": 110.0,
         "low": 95.0, "close": 105.0, "volume": 1.0, "amount": 1.0},
        # high < close
        {"time_key": "2026-12-11 00:00:00", "open": 100.0, "high": 101.0,
         "low": 95.0, "close": 105.0, "volume": 1.0, "amount": 1.0},
        # 0 价
        {"time_key": "2026-12-12 00:00:00", "open": 0.0, "high": 0.0,
         "low": 0.0, "close": 0.0, "volume": 0.0, "amount": 0.0},
    ]
    with KLineStore(tmp_db_path) as store:
        with caplog.at_level("WARNING"):
            written = emk.ingest_sector_kline(rows, "BK0995", 101, store)

    assert written == 1
    assert any("OHLC 非法" in r.message for r in caplog.records)


def test_codes_file_accepts_sectors_wrapper_and_bare_lines(tmp_path):
    """--codes-file 兼容 7.2 包装、裸数组与每行一个码。"""
    import json

    wrapper = tmp_path / "sectors.json"
    wrapper.write_text(
        json.dumps({"sectors": [{"code": "BK0995"}, {"code": "90.BK0812"}]}),
        encoding="utf-8",
    )
    assert emk._read_codes_file(str(wrapper)) == ["BK0995", "90.BK0812"]

    bare = tmp_path / "codes.txt"
    bare.write_text("BK0995\nBK0812\n", encoding="utf-8")
    assert emk._read_codes_file(str(bare)) == ["BK0995", "BK0812"]

    arr = tmp_path / "arr.json"
    arr.write_text(json.dumps(["BK0995"]), encoding="utf-8")
    assert emk._read_codes_file(str(arr)) == ["BK0995"]
