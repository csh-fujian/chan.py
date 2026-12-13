# -*- coding: utf-8 -*-
"""``MairuiProvider``（Phase 2 Task 2.7）单元测试。

全部不触网：注入 fake client；无 licence 场景用 monkeypatch 环境变量。
重点钉住：单位与键与腾讯 provider 一致、20 只分块、无证书时静默 unsupported、
回退顺序配置化、门面在 mairui 失败时仍返回其他源。
"""

from __future__ import annotations

import pytest

from WebAPI.data import manager
from WebAPI.data.base import ProviderError
from WebAPI.data.providers.mairui import MairuiProvider


class FakeMairui:
    """按路径返回预设响应，并记录 (path, params)。"""

    def __init__(self, responses=None):
        self.responses = responses or {}
        self.calls: list[tuple[str, dict]] = []
        self._licence = "TEST-LIC"

    def get(self, path, params=None):
        self.calls.append((path, dict(params or {})))
        if path not in self.responses:
            raise AssertionError(f"未预期的麦蕊路径：{path}")
        value = self.responses[path]
        if isinstance(value, Exception):
            raise value
        return value


def _ssjy_more_row(dm="600519", price=1542.0, pre=1525.52, v=49685):
    return {
        "dm": dm,
        "p": price,
        "yc": pre,
        "o": 1538.68,
        "h": 1550.0,
        "l": 1510.6,
        "v": v,
        "cje": 7631113400.0,
        "pc": 1.0803,
        "tr": 0.4,
        "pe": 22.43,
        "t": "2026-12-11 15:30:16",
    }


# ---------------------------------------------------------------- 协议与字段
def test_provider_implements_protocol_methods():
    provider = MairuiProvider(client=FakeMairui({}))
    assert provider.name == "mairui"
    assert provider.markets == {"cn"}
    for method in (
        "get_quotes",
        "get_index_quotes",
        "get_sector_ranking",
        "get_limit_pool",
        "get_breadth",
    ):
        assert callable(getattr(provider, method))


def test_field_keys_match_other_providers():
    """get_quotes 的键集合必须与腾讯 provider 同构（上层不做二次换算）。"""
    provider = MairuiProvider(
        client=FakeMairui({"/hsrl/ssjy_more/TEST-LIC": [_ssjy_more_row()]})
    )
    quote = provider.get_quotes(["sh.600519"])["sh.600519"]

    tencent_keys = {
        "name", "price", "pre_close", "open", "volume", "high", "low",
        "amount", "change_pct",
    }
    assert tencent_keys <= set(quote)
    assert quote["price"] == pytest.approx(1542.0)
    assert quote["pre_close"] == pytest.approx(1525.52)
    # 批量接口 v 是「手」→ volume 必须 ×100 成股
    assert quote["volume"] == pytest.approx(49685 * 100)
    assert quote["change_pct"] == pytest.approx(1.0803)


def test_quotes_chunked_by_20():
    """21 个代码必须分 2 批（``stock_codes`` 参数，20 只/批）。"""
    class EchoClient(FakeMairui):
        """按请求的 stock_codes 回显对应行情（验证分批参数本身）。"""

        def get(self, path, params=None):
            self.calls.append((path, dict(params or {})))
            codes = str((params or {}).get("stock_codes") or "").split(",")
            return [_ssjy_more_row(dm=code) for code in codes if code]

    client = EchoClient()
    provider = MairuiProvider(client=client)

    codes = [f"sh.{i:06d}" for i in range(600000, 600021)]  # 21 只
    quotes = provider.get_quotes(codes)
    assert len(quotes) == 21

    assert len(client.calls) == 2
    first_params = client.calls[0][1]["stock_codes"]
    assert len(first_params.split(",")) == 20
    assert len(client.calls[1][1]["stock_codes"].split(",")) == 1


def test_missing_licence_makes_all_methods_unsupported(monkeypatch):
    """无 MAIRUI_LICENCE：所有方法抛 unsupported（不构造失败、不参与熔断）。"""
    monkeypatch.delenv("MAIRUI_LICENCE", raising=False)
    provider = MairuiProvider()

    for call in (
        lambda: provider.get_quotes(["sh.600519"]),
        lambda: provider.get_index_quotes(),
        lambda: provider.get_sector_ranking(),
        lambda: provider.get_limit_pool("2026-12-11"),
        lambda: provider.get_breadth(),
    ):
        with pytest.raises(ProviderError) as excinfo:
            call()
        assert str(excinfo.value) == "unsupported"


def test_non_retryable_error_counts_for_breaker():
    """权限/参数类错误必须参与熔断（不能无限重试无效请求）。"""
    from ChanAnalyse.DataAPI.mairui_client import MairuiError

    client = FakeMairui(
        {"/hsrl/ssjy_more/TEST-LIC": MairuiError("403", code=403, retryable=False)}
    )
    provider = MairuiProvider(client=client)

    with pytest.raises(ProviderError) as excinfo:
        provider.get_quotes(["sh.600519"])
    assert excinfo.value.counts_for_breaker is True


def test_index_quotes_uses_hsindex_last_bar():
    """指数走 /hsindex/latest 的日 K 最后一条，涨跌幅自算。"""
    client = FakeMairui(
        {
            "/hsindex/latest/000001.SH/d/TEST-LIC": [
                {"t": "2026-12-10", "c": 3600.0, "pc": 3652.71},
                {"t": "2026-12-11", "c": 3629.1, "pc": 3652.71},
            ],
            "/hsindex/latest/399001.SZ/d/TEST-LIC": [
                {"t": "2026-12-11", "c": 10684.36, "pc": 10795.1},
            ],
            "/hsindex/latest/399006.SZ/d/TEST-LIC": [
                {"t": "2026-12-11", "c": 2000.0, "pc": 2000.0},
            ],
            "/hsindex/latest/000688.SH/d/TEST-LIC": [
                {"t": "2026-12-11", "c": 1000.0, "pc": 990.0},
            ],
        }
    )
    rows = MairuiProvider(client=client).get_index_quotes()

    by_code = {row["code"]: row for row in rows}
    sh = by_code["000001.SH"]
    assert sh["date"] == "2026-12-11"
    assert sh["price"] == pytest.approx(3629.1)
    assert sh["change_pct"] == pytest.approx((3629.1 / 3652.71 - 1) * 100)


def test_limit_pool_field_mapping():
    """涨停池字段对齐 akshare provider（seal_amount/first_seal_time/streak…）。"""
    client = FakeMairui(
        {
            "/hslt/ztgc/20261211/TEST-LIC": [
                {
                    "dm": "000721", "mc": "西安饮食", "zf": 9.98, "p": 9.14,
                    "cje": 137239650, "hs": 2.93, "zj": 371787780,
                    "fbt": "092500", "lbt": "092500", "zbc": 0,
                    "tj": "8/6", "lbc": 5, "hy": "酒店餐饮",
                }
            ]
        }
    )
    rows = MairuiProvider(client=client).get_limit_pool("2026-12-11")

    assert len(rows) == 1
    row = rows[0]
    assert row["code"] == "000721"
    assert row["seal_amount"] == pytest.approx(371787780.0)
    assert row["first_seal_time"] == "09:25:00"
    assert row["limit_up_stat"] == "8/6"
    assert row["streak"] == pytest.approx(5)
    assert row["break_count"] == pytest.approx(0)


def test_breadth_excludes_etf_and_bond():
    """广度剔除 dm 首位 5/1；p/yc 缺失不计涨跌。"""
    client = FakeMairui(
        {
            "/hsrl/ssjy/all/TEST-LIC": [
                {"dm": "000001", "p": 11.0, "yc": 10.0, "cje": 100.0},
                {"dm": "600000", "p": 9.0, "yc": 10.0, "cje": 200.0},
                {"dm": "300001", "p": 10.0, "yc": 10.0, "cje": 50.0},
                {"dm": "510300", "p": 5.0, "yc": 4.0, "cje": 9999.0},  # ETF
                {"dm": "113050", "p": 120.0, "yc": 119.0, "cje": 8888.0},  # 转债
                {"dm": "000002", "p": None, "yc": 10.0, "cje": 10.0},
            ]
        }
    )
    breadth = MairuiProvider(client=client).get_breadth()

    assert breadth["up"] == 1
    assert breadth["down"] == 1
    assert breadth["flat"] == 1
    assert breadth["turnover"] == pytest.approx(360.0)


# ---------------------------------------------------------------- 顺序配置
def test_api_order_reads_env_override():
    order = manager.load_api_order('{"quotes": ["sina"], "breadth": ["akshare"]}')
    assert order["quotes"] == ("sina",)
    assert order["breadth"] == ("akshare",)
    assert order["limit_pool"] == manager._DEFAULT_API_ORDER["limit_pool"]


def test_api_order_defaults_unchanged_when_env_absent():
    assert manager.load_api_order("") == manager._DEFAULT_API_ORDER
    assert manager._DEFAULT_API_ORDER["quotes"][0] == "mairui"


def test_api_order_ignores_invalid_payload():
    """非法 JSON / 未知能力 / 非法值都不抛，只回退默认。"""
    assert manager.load_api_order("not-json") == manager._DEFAULT_API_ORDER
    order = manager.load_api_order('{"unknown": ["x"], "quotes": "sina"}')
    assert order["quotes"] == manager._DEFAULT_API_ORDER["quotes"]


def test_manager_falls_back_when_mairui_fails(monkeypatch):
    """mairui 失败 → 门面静默回退下一个源，且不抛。"""
    from WebAPI.data import manager as ds_manager

    class BoomMairui:
        name = "mairui"
        markets = {"cn"}

        def get_quotes(self, codes):
            raise ProviderError("mairui down")

    class OkTencent:
        name = "tencent"
        markets = {"cn"}

        def get_quotes(self, codes):
            return {code: {"price": 1.0} for code in codes}

    monkeypatch.setattr(ds_manager, "_API_ORDER", {"quotes": ("mairui", "tencent")})
    ds_manager.clear_cache()
    facade = ds_manager.DataSourceManager(providers=[BoomMairui(), OkTencent()])

    assert facade.get_quotes(["sh.600000"]) == {"sh.600000": {"price": 1.0}}
