# -*- coding: utf-8 -*-
"""MairuiAPI 适配器测试。

全部 monkeypatch ``MairuiClient.get``，不触网；证书使用测试假值，
真实证书只从环境变量读取。
"""

from __future__ import annotations

import logging

import pytest

from ChanAnalyse.Common.CEnum import AUTYPE, DATA_FIELD, KL_TYPE
from ChanAnalyse.DataAPI.MairuiAPI import CMairui, from_mairui_code, to_mairui_code
from ChanAnalyse.DataAPI.mairui_client import MairuiClient, MairuiError

LICENCE = "TEST-LICENCE-FAKE-0000"


@pytest.fixture
def api_calls(monkeypatch):
    """替换 MairuiClient.get：记录每次调用，响应可由测试替换。"""
    monkeypatch.setenv("MAIRUI_LICENCE", LICENCE)
    calls: list[dict] = []
    response = {"rows": []}

    def fake_get(self, path, params=None, *, pro=False):
        calls.append({"path": path, "params": params or {}, "pro": pro})
        return response["rows"]

    monkeypatch.setattr(MairuiClient, "get", fake_get)
    return calls, response


def consume(api: CMairui):
    return list(api.get_kl_data())


def _minute_row(t, o, h, low, c, v=1000, a=10000.0, pc=None, sf=0):
    return {
        "t": t, "o": o, "h": h, "l": low, "c": c,
        "v": v, "a": a, "pc": o if pc is None else pc, "sf": sf,
    }


# ---------------------------------------------------------------- 代码格式
def test_code_format_conversion_both_ways():
    assert to_mairui_code("sz.000001") == "000001.SZ"
    assert to_mairui_code("sh.600000") == "600000.SH"
    assert to_mairui_code("bj.430047") == "430047.BJ"
    # 已经是麦蕊格式时也能识别并规范化
    assert to_mairui_code("000001.SZ") == "000001.SZ"
    assert to_mairui_code("600000.sh") == "600000.SH"

    assert from_mairui_code("000001.SZ") == "sz.000001"
    assert from_mairui_code("600000.SH") == "sh.600000"
    assert from_mairui_code("430047.BJ") == "bj.430047"
    assert from_mairui_code(to_mairui_code("sz.000001")) == "sz.000001"


# ---------------------------------------------------------------- 周期映射
def test_period_mapping(api_calls):
    calls, _ = api_calls
    expected = {
        KL_TYPE.K_5M: "5",
        KL_TYPE.K_15M: "15",
        KL_TYPE.K_30M: "30",
        KL_TYPE.K_60M: "60",
        KL_TYPE.K_DAY: "d",
        KL_TYPE.K_WEEK: "w",
        KL_TYPE.K_MON: "m",
    }
    for k_type, period in expected.items():
        consume(CMairui("sz.000001", k_type=k_type))
        assert calls[-1]["path"].split("/")[4] == period

    assert calls[-1]["path"] == f"/hsstock/history/000001.SZ/m/fr/{LICENCE}"


# ---------------------------------------------------------------- 除权映射
def test_dividend_mapping_and_minute_forced_to_n(api_calls):
    calls, _ = api_calls

    # QFQ/HFQ 都必须是等比口径（fr/br）；f/b 是减法口径，会算出负价
    for autype, dividend in ((AUTYPE.QFQ, "fr"), (AUTYPE.HFQ, "br"), (AUTYPE.NONE, "n")):
        consume(CMairui("sz.000001", k_type=KL_TYPE.K_DAY, autype=autype))
        assert calls[-1]["path"].split("/")[5] == dividend

    # 分钟级只有不复权：无论传入什么 autype 都必须是 n
    for k_type in (KL_TYPE.K_5M, KL_TYPE.K_15M, KL_TYPE.K_30M, KL_TYPE.K_60M):
        for autype in (AUTYPE.QFQ, AUTYPE.HFQ, AUTYPE.NONE):
            consume(CMairui("sz.000001", k_type=k_type, autype=autype))
            assert calls[-1]["path"].split("/")[5] == "n"


def test_index_history_uses_hsindex_endpoint(api_calls):
    """指数必须走 /hsindex/history（不带除权参数），避免误拿同号股票行情。"""
    calls, _ = api_calls

    consume(CMairui("sh.000300", k_type=KL_TYPE.K_DAY))
    assert calls[-1]["path"] == f"/hsindex/history/000300.SH/d/{LICENCE}"

    consume(CMairui("sz.399001", k_type=KL_TYPE.K_5M))
    assert calls[-1]["path"] == f"/hsindex/history/399001.SZ/5/{LICENCE}"
    assert consume(CMairui("sh.000001", k_type=KL_TYPE.K_DAY)) == []


# ------------------------------------------------------------ 升序 / 字段
def test_get_kl_data_yields_ascending(api_calls):
    _, response = api_calls
    response["rows"] = [
        _minute_row("2026-12-11 10:30:00", 10.2, 10.4, 10.1, 10.3),
        _minute_row("2026-12-11 10:00:00", 10.0, 10.25, 9.95, 10.2),
        _minute_row("2026-12-11 09:35:00", 9.9, 10.1, 9.85, 10.0),
    ]

    klus = consume(CMairui("sz.000001", k_type=KL_TYPE.K_5M))

    assert [(k.time.hour, k.time.minute) for k in klus] == [(9, 35), (10, 0), (10, 30)]


def test_get_kl_data_maps_fields_to_ckline_unit(api_calls):
    _, response = api_calls
    response["rows"] = [_minute_row(
        "2026-12-11 10:30:00", 10.20, 10.40, 10.10, 10.30,
        v=1200, a=12360.0, pc=10.10, sf=0,
    )]

    [klu] = consume(CMairui("sz.000001", k_type=KL_TYPE.K_5M))

    assert (klu.open, klu.high, klu.low, klu.close) == (10.20, 10.40, 10.10, 10.30)
    assert (klu.time.year, klu.time.month, klu.time.day) == (2026, 12, 11)
    assert (klu.time.hour, klu.time.minute) == (10, 30)
    assert klu.trade_info.metric[DATA_FIELD.FIELD_VOLUME] == 120000.0
    assert klu.trade_info.metric[DATA_FIELD.FIELD_TURNOVER] == 12360.0
    # pc/sf 是麦蕊 K 线语义（前收价/停牌标志），CKLine_Unit 无对应字段
    assert not hasattr(klu, "pc")
    assert not hasattr(klu, "sf")


def test_ohlc_repaired_before_ckline_unit(api_calls):
    _, response = api_calls
    # 四价都为正、仅 high < close：构造 CKLine_Unit 前先修正，否则抛 KL_DATA_INVALID
    response["rows"] = [{
        "t": "2026-12-11", "o": 10.2, "h": 10.1, "l": 10.0, "c": 10.5,
        "v": 1000, "a": 10000.0, "pc": 10.0, "sf": 0,
    }]

    [klu] = consume(CMairui("sz.000001", k_type=KL_TYPE.K_DAY))

    assert klu.high == 10.5
    assert klu.low == 10.0


def test_row_with_missing_price_is_skipped(api_calls, caplog):
    _, response = api_calls
    response["rows"] = [
        {"t": "2026-12-11", "o": 10.0, "l": 9.9, "c": 10.0},  # 缺 high
        _minute_row("2026-12-12 10:00:00", 10.0, 10.2, 9.9, 10.1),
    ]

    with caplog.at_level(logging.WARNING, logger="mairui"):
        klus = consume(CMairui("sz.000001", k_type=KL_TYPE.K_5M))

    assert [str(k.time) for k in klus] == ["2026/12/12 10:00"]
    assert any("跳过" in record.getMessage() and "sz.000001" in record.getMessage()
               for record in caplog.records)


def test_non_positive_price_is_skipped(api_calls):
    _, response = api_calls
    response["rows"] = [
        {"t": "2026-12-11", "o": 0, "h": 10.2, "l": 9.9, "c": 10.1},
        {"t": "2026-12-12", "o": 10.0, "h": 10.2, "l": 9.9, "c": 10.1},
    ]

    klus = consume(CMairui("sz.000001", k_type=KL_TYPE.K_DAY))

    assert [str(k.time) for k in klus] == ["2026/12/12"]


def test_daily_time_auto_true_even_with_midnight(api_calls):
    _, response = api_calls
    response["rows"] = [
        {"t": "2026-12-11 00:00:00", "o": 10.0, "h": 10.2, "l": 9.9, "c": 10.1},
    ]

    [daily] = consume(CMairui("sz.000001", k_type=KL_TYPE.K_DAY))
    assert daily.time.auto is True

    response["rows"] = [_minute_row("2026-12-11 09:35:00", 10.0, 10.2, 9.9, 10.1)]
    [minute] = consume(CMairui("sz.000001", k_type=KL_TYPE.K_5M))
    assert minute.time.auto is False


def test_missing_time_raises_contextual_error(api_calls):
    _, response = api_calls
    response["rows"] = [{"o": 10.0, "h": 10.2, "l": 9.9, "c": 10.1}]

    with pytest.raises(ValueError, match="sz.000001") as exc:
        consume(CMairui("sz.000001", k_type=KL_TYPE.K_DAY))
    assert "t" in str(exc.value)


def test_unknown_autype_raises(api_calls):
    _, _ = api_calls
    with pytest.raises(ValueError, match="复权"):
        consume(CMairui("sz.000001", k_type=KL_TYPE.K_DAY, autype="bad"))


# ------------------------------------------------------------ 不联网 / 空
def test_set_basic_info_does_not_call_http(monkeypatch):
    def boom(*args, **kwargs):
        raise AssertionError("SetBasciInfo 不应发 HTTP 请求")

    monkeypatch.setattr(MairuiClient, "get", boom)
    monkeypatch.setattr("requests.Session.get", boom)

    api = CMairui("sz.000001")
    assert api.name is None
    assert api.is_stock is True

    # 指数：沪市 000xxx、深市 399xxx
    assert CMairui("sh.000001").is_stock is False
    assert CMairui("sz.399001").is_stock is False


def test_empty_response_yields_nothing(api_calls):
    _, response = api_calls
    response["rows"] = []

    assert consume(CMairui("sz.000001")) == []


# ------------------------------------------------------------ 证书 / 失败
def test_do_init_requires_licence(monkeypatch):
    monkeypatch.delenv("MAIRUI_LICENCE", raising=False)
    CMairui.do_close()

    with pytest.raises(RuntimeError, match="MAIRUI_LICENCE"):
        CMairui.do_init()


def test_do_init_and_close_with_licence(api_calls):
    CMairui.do_init()
    assert CMairui._client is not None
    CMairui.do_close()
    assert CMairui._client is None


def test_mairui_transport_error_is_raised_for_retry(monkeypatch, caplog):
    """传输层/接口错误必须上抛：灌数侧才能重试并统计连续失败（T7 fix round 1）。"""
    monkeypatch.setenv("MAIRUI_LICENCE", LICENCE)

    def boom(self, path, params=None, *, pro=False):
        raise MairuiError("麦蕊接口错误", code=503, retryable=True)

    monkeypatch.setattr(MairuiClient, "get", boom)

    with caplog.at_level(logging.WARNING, logger="mairui"):
        with pytest.raises(MairuiError) as exc_info:
            consume(CMairui("sz.000001"))
    assert exc_info.value.retryable is True
    assert any("取数失败" in record.getMessage() for record in caplog.records)


# ------------------------------------------------------------ 时间范围参数
def test_date_bounds_are_compact_ymd(api_calls):
    calls, _ = api_calls
    consume(CMairui(
        "sz.000001", k_type=KL_TYPE.K_DAY,
        begin_date="2024-01-01", end_date="2024-01-31 15:00:00",
    ))
    assert calls[-1]["params"] == {"st": "20240101", "et": "20240131150000"}


def test_index_and_zero_volume_scaled_to_shares(api_calls):
    _, response = api_calls
    response["rows"] = [
        {"t": "2026-12-17", "o": 3600.0, "h": 3630.0, "l": 3590.0, "c": 3616.0, "v": 0, "a": 100.0},
        {"t": "2026-12-18", "o": 3610.0, "h": 3630.0, "l": 3600.0, "c": 3619.74, "v": 423009350, "a": 620427172292.1},
    ]

    klus = consume(CMairui("sh.000001", k_type=KL_TYPE.K_DAY))

    assert len(klus) == 2
    assert klus[0].trade_info.metric[DATA_FIELD.FIELD_VOLUME] == 0.0
    assert klus[1].trade_info.metric[DATA_FIELD.FIELD_VOLUME] == 42300935000.0
