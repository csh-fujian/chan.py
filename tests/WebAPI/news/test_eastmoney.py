"""东财公告提供者契约：列名映射、代码归一、过滤与异常上抛（不触网）。"""

from __future__ import annotations

import sys
import types
from datetime import date, datetime

import pandas as pd
import pytest

from WebAPI.data.base import ProviderError
from WebAPI.news.providers import eastmoney


def _install(monkeypatch, frame=None, error: Exception | None = None) -> list:
    calls: list = []
    module = types.ModuleType("akshare")

    def stock_notice_report(symbol="全部", date="20220511"):
        calls.append({"symbol": symbol, "date": date})
        if error is not None:
            raise error
        return frame

    module.stock_notice_report = stock_notice_report
    monkeypatch.setitem(sys.modules, "akshare", module)
    return calls


def _frame(rows: list[dict]) -> pd.DataFrame:
    return pd.DataFrame(rows)


def test_fetch_maps_chinese_columns_and_normalizes_codes(monkeypatch):
    frame = _frame(
        [
            {
                "代码": "000001",
                "名称": "平安银行",
                "公告标题": "2025年年度报告",
                "公告类型": "财务报告",
                "公告日期": date(2026, 12, 5),
                "网址": "https://example.com/1",
            },
            {
                "代码": "600000",
                "名称": "浦发银行",
                "公告标题": "关于股东股份质押的公告",
                "公告类型": "持股变动",
                "公告日期": date(2026, 12, 5),
                "网址": "https://example.com/2",
            },
        ]
    )
    calls = _install(monkeypatch, frame)

    items = eastmoney.fetch_announcements("2026-12-05")

    assert calls == [{"symbol": "全部", "date": "20261205"}]
    assert [item["code"] for item in items] == ["sz.000001", "sh.600000"]
    first = items[0]
    assert first["source"] == "eastmoney"
    assert first["title"] == "2025年年度报告"
    assert first["summary"] == "2025年年度报告"
    assert first["url"] == "https://example.com/1"
    assert first["published_at"] == datetime(2026, 12, 5)
    assert first["raw"]["名称"] == "平安银行"


def test_fetch_filters_by_codes(monkeypatch):
    frame = _frame(
        [
            {
                "代码": "000001",
                "名称": "平安银行",
                "公告标题": "甲",
                "公告类型": "财务报告",
                "公告日期": date(2026, 12, 5),
                "网址": "u1",
            },
            {
                "代码": "600000",
                "名称": "浦发银行",
                "公告标题": "乙",
                "公告类型": "财务报告",
                "公告日期": date(2026, 12, 5),
                "网址": "u2",
            },
        ]
    )
    _install(monkeypatch, frame)

    items = eastmoney.fetch_announcements("2026-12-05", ["sz.000001"])
    assert [item["code"] for item in items] == ["sz.000001"]


def test_fetch_empty_codes_does_not_call_akshare(monkeypatch):
    _install(monkeypatch, _frame([]))
    assert eastmoney.fetch_announcements("2026-12-05", []) == []


def test_fetch_skips_rows_without_code_or_title(monkeypatch):
    frame = _frame(
        [
            {"代码": None, "名称": "无代码", "公告标题": "甲", "公告日期": date(2026, 12, 5)},
            {"代码": "000002", "名称": "无标题", "公告标题": "", "公告日期": date(2026, 12, 5)},
            {"代码": "000003", "名称": "正常", "公告标题": "丙", "公告日期": date(2026, 12, 5)},
        ]
    )
    _install(monkeypatch, frame)

    items = eastmoney.fetch_announcements("2026-12-05")
    assert [item["code"] for item in items] == ["sz.000003"]


def test_fetch_accepts_column_aliases(monkeypatch):
    frame = _frame(
        [
            {
                "股票代码": "000001",
                "股票名称": "平安银行",
                "标题": "季度报告",
                "发布日期": "2026-12-05",
                "链接": "https://example.com/alias",
                "摘要": "季度摘要",
            }
        ]
    )
    _install(monkeypatch, frame)

    items = eastmoney.fetch_announcements("2026-12-05")
    assert len(items) == 1
    assert items[0]["code"] == "sz.000001"
    assert items[0]["title"] == "季度报告"
    assert items[0]["summary"] == "季度摘要"
    assert items[0]["published_at"] == datetime(2026, 12, 5)


def test_fetch_keeps_chinese_title_encoding(monkeypatch):
    """中文标题（GBK 源解码后）按原样入库所需字段，不出现乱码。"""
    title = "关于控股股东部分股份解除质押及再质押的公告"
    frame = _frame(
        [
            {
                "代码": "300001",
                "名称": "特锐德",
                "公告标题": title,
                "公告类型": "持股变动",
                "公告日期": date(2026, 12, 5),
                "网址": "u",
            }
        ]
    )
    _install(monkeypatch, frame)

    items = eastmoney.fetch_announcements("2026-12-05")
    assert items[0]["title"] == title
    assert items[0]["code"] == "sz.300001"


def test_fetch_wraps_akshare_error(monkeypatch):
    _install(monkeypatch, error=RuntimeError("network down"))
    with pytest.raises(ProviderError):
        eastmoney.fetch_announcements("2026-12-05")


def test_fetch_no_data_day_returns_empty(monkeypatch):
    """无数据日（如周末）AkShare 抛 ``KeyError('代码')``：视为当日无公告。"""
    _install(monkeypatch, error=KeyError("代码"))
    assert eastmoney.fetch_announcements("2026-12-06") == []


def test_fetch_no_data_index_error_returns_empty(monkeypatch):
    _install(monkeypatch, error=IndexError("list index out of range"))
    assert eastmoney.fetch_announcements("2026-12-06") == []


def test_fetch_network_error_still_raises(monkeypatch):
    class NetworkBoom(Exception):
        pass

    _install(monkeypatch, error=NetworkBoom("connection reset"))
    with pytest.raises(ProviderError):
        eastmoney.fetch_announcements("2026-12-05")


def test_fetch_empty_frame_returns_empty(monkeypatch):
    _install(monkeypatch, _frame([]))
    assert eastmoney.fetch_announcements("2026-12-05") == []


def test_fetch_invalid_frame_raises(monkeypatch):
    _install(monkeypatch, frame="not a dataframe")
    with pytest.raises(ProviderError):
        eastmoney.fetch_announcements("2026-12-05")


def test_fetch_missing_required_columns_raises(monkeypatch):
    frame = _frame([{"名称": "平安银行", "公告类型": "财务报告"}])
    _install(monkeypatch, frame)
    with pytest.raises(ProviderError):
        eastmoney.fetch_announcements("2026-12-05")
