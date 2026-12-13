# -*- coding: utf-8 -*-
"""东财板块列表采集测试。

全部用例 monkeypatch ``EastmoneyClient.get``，不触网、不写默认库；顶点
（分页、板块码原样、失败停止翻页、fs/fields 参数、控频）逐条断言。
"""

from __future__ import annotations

import json
import logging

import pytest

import Data.eastmoney_sectors as ems
from WebAPI.data.providers.eastmoney_client import EastmoneyClient, EastmoneyError


@pytest.fixture(autouse=True)
def _disable_ipv4(monkeypatch):
    """测试进程不安装 IPv4 全局钩子（避免污染同进程其它 requests 调用）。"""
    monkeypatch.setenv("EASTMONEY_FORCE_IPV4", "0")


def _item(code: str, name: str) -> dict:
    return {"f12": code, "f14": name}


def _page(rows: list[dict]) -> dict:
    return {"rc": 0, "data": {"total": len(rows), "diff": rows}}


@pytest.fixture
def client_spy(monkeypatch):
    """替换 ``EastmoneyClient.get``：按 ``params["pn"]`` 返回预置页或抛错。"""
    calls: list[dict] = []
    pages: dict[int, object] = {}

    def fake_get(self, url, params=None):
        params = dict(params or {})
        calls.append({"client": self, "url": url, "params": params})
        response = pages.get(params.get("pn", 1), _page([]))
        if isinstance(response, Exception):
            raise response
        return response

    monkeypatch.setattr(EastmoneyClient, "get", fake_get)
    return calls, pages


# ---------------------------------------------------------------- 分页
def test_pagination_until_empty(client_spy):
    calls, pages = client_spy
    pages[1] = _page([_item("BK0001", "甲"), _item("BK0002", "乙")])
    pages[2] = _page([_item("BK0003", "丙"), _item("BK0004", "丁")])
    pages[3] = _page([])

    rows = ems.fetch_sector_list("concept")

    assert [r["code"] for r in rows] == ["BK0001", "BK0002", "BK0003", "BK0004"]
    assert [c["params"]["pn"] for c in calls] == [1, 2, 3]
    assert all(c["url"] == ems.SECTOR_LIST_URL for c in calls)


def test_pagination_stops_when_no_new_codes(client_spy):
    calls, pages = client_spy
    # 第 2 页重复第 1 页 → 没有新增码，停止翻页（防御接口重复吐页）。
    pages[1] = _page([_item("BK0001", "甲")])
    pages[2] = _page([_item("BK0001", "甲")])

    rows = ems.fetch_sector_list("concept")

    assert [r["code"] for r in rows] == ["BK0001"]
    assert len(calls) == 2


# ---------------------------------------------------------------- 板块码原样
def test_code_kept_verbatim(client_spy):
    _, pages = client_spy
    pages[1] = _page([_item("BK0812", "贬值受益"), _item("BK0995", "华为昇腾")])

    rows = ems.fetch_sector_list("concept")

    assert rows == [
        {"code": "BK0812", "name": "贬值受益"},
        {"code": "BK0995", "name": "华为昇腾"},
    ]
    # 不加前缀、不改大小写、不做任何归一化（落库时才拼 bk.）。
    assert not any(r["code"].startswith(("bk.", "90.")) for r in rows)


# ---------------------------------------------------------------- 失败开放
def test_page_failure_stops_pagination(client_spy, caplog):
    calls, pages = client_spy
    pages[1] = _page([_item("BK0001", "甲")])
    pages[2] = EastmoneyError("eastmoney 限频：HTTP 429", retryable=True)
    pages[3] = _page([_item("BK0009", "不该被请求")])

    with caplog.at_level(logging.WARNING, logger="eastmoney_sectors"):
        rows = ems.fetch_sector_list("concept")

    assert [r["code"] for r in rows] == ["BK0001"]
    # 第 3 页从未被请求。
    assert [c["params"]["pn"] for c in calls] == [1, 2]
    assert any("停止翻页" in rec.getMessage() for rec in caplog.records)


# ---------------------------------------------------------------- 请求参数
def test_concept_and_industry_use_different_fs(client_spy):
    calls, pages = client_spy
    pages[1] = _page([])

    ems.fetch_sector_list("concept")
    ems.fetch_sector_list("industry")

    assert calls[0]["params"]["fs"] == "m:90+t:3"
    assert calls[1]["params"]["fs"] == "m:90+t:2"


def test_fields_are_f12_f14(client_spy):
    calls, pages = client_spy
    pages[1] = _page([_item("BK0001", "甲")])

    ems.fetch_sector_list("concept")

    for call in calls:
        assert call["params"]["fields"] == "f12,f14"
        assert call["params"]["pz"] == ems.DEFAULT_PAGE_SIZE
        assert call["params"]["po"] == 1
        assert call["params"]["np"] == 1


def test_invalid_kind_raises():
    with pytest.raises(ValueError):
        ems.fetch_sector_list("sw1")


# ---------------------------------------------------------------- 控频
def test_respects_min_interval_between_pages(client_spy):
    calls, pages = client_spy
    pages[1] = _page([_item("BK0001", "甲")])
    pages[2] = _page([_item("BK0002", "乙")])
    pages[3] = _page([])

    ems.fetch_sector_list("concept")

    # 所有翻页共用同一个客户端实例：控频（min_interval）与串行锁由它统一保证。
    assert len(calls) == 3
    assert len({id(call["client"]) for call in calls}) == 1


# ---------------------------------------------------------------- 本地缓存
def test_save_and_load_roundtrip(tmp_path):
    path = str(tmp_path / "concepts.json")
    rows = [{"code": "BK0995", "name": "华为昇腾"}]

    ems.save_sector_list(path, "concept", rows)

    with open(path, "r", encoding="utf-8") as fp:
        payload = json.load(fp)
    assert payload["kind"] == "concept"
    assert payload["count"] == 1
    assert ems.load_sector_list(path) == rows


def test_load_missing_or_bad_file_returns_none(tmp_path):
    assert ems.load_sector_list(str(tmp_path / "missing.json")) is None

    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    assert ems.load_sector_list(str(bad)) is None


def test_incomplete_fetch_does_not_overwrite_cache(tmp_path):
    """页失败导致的半截结果不得覆盖已有缓存（钉住 review C2）。"""
    from Data import eastmoney_sectors as es

    path = str(tmp_path / "sectors.json")
    good = [{"code": "BK0995", "name": "华为昇腾"}]
    assert es.save_sector_list(path, "concept", good) is True

    # 半截结果（complete=False）→ 不覆盖
    assert es.save_sector_list(path, "concept", [], complete=False) is False
    assert es.save_sector_list(
        path, "concept", [{"code": "BK0001", "name": "x"}], complete=False
    ) is False
    assert es.load_sector_list(path) == good


def test_empty_cache_is_treated_as_missing(tmp_path):
    """``sectors: []`` 的历史污染缓存不得被当成有效缓存。"""
    import json

    from Data import eastmoney_sectors as es

    path = tmp_path / "sectors.json"
    path.write_text(
        json.dumps({"kind": "concept", "sectors": [], "count": 0}),
        encoding="utf-8",
    )
    assert es.load_sector_list(str(path)) is None


def test_cache_kind_mismatch_is_ignored(tmp_path):
    """概念缓存不能被行业请求复用。"""
    from Data import eastmoney_sectors as es

    path = str(tmp_path / "sectors.json")
    es.save_sector_list(path, "concept", [{"code": "BK0995", "name": "x"}])
    assert es.load_sector_list(path, "industry") is None
    assert es.load_sector_list(path, "concept") is not None


def test_fetch_marks_incomplete_on_page_failure(monkeypatch):
    """页失败时 stats['complete'] 必须为 False。"""
    from Data import eastmoney_sectors as es

    calls = {"n": 0}

    class FakeClient:
        def get(self, url, params=None):
            calls["n"] += 1
            if calls["n"] == 1:
                return {"data": {"total": 500, "diff": [{"f12": "BK0995", "f14": "x"}]}}
            raise es.EastmoneyError("429")

    stats: dict = {}
    rows = es.fetch_sector_list("concept", client=FakeClient(), stats=stats)
    assert len(rows) == 1
    assert stats["complete"] is False
    assert stats["total"] == 500
