# -*- coding: utf-8 -*-
"""指数搜索与 stock_store 幂等建表一次守卫测试（不连 PG、不触网）。

覆盖：
1. ``stock_store._ensure_tables_once``：同 ``_get_pg_conn`` + 同 ``PG_DSN`` 多次调用只执行一次
   ``_ensure_tables``；更换 ``_get_pg_conn`` 或返回 False/None 时不锁死并重新执行；
2. ``Data/sync_stock_master.py:fetch_mairui_basics`` 过滤指数，不对指数调用麦蕊个股接口；
3. ``Data/sync_stock_master.py:sync_one`` 对 ``sz.399006`` / ``sh.000688`` 写入简称与 ``board='指数'``，
   且不调用 ``apply_instrument``；
4. ``Data/download_kl.py:sync_pg_stock_master`` 对指数传入中文简称、交易所与 ``board='指数'``，
   对个股保持不覆盖名称的原有行为。
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

from WebAPI import stock_store

ROOT = Path(__file__).resolve().parents[2]
LICENCE = "TEST-LICENCE-FAKE-0000"


def _load_script(name: str):
    path = ROOT / "Data" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


class _FakeMairui:
    def __init__(self, responses=None):
        self.responses = responses or {}
        self.paths = []

    def get(self, path, params=None, *, pro=False):
        self.paths.append(path)
        return self.responses[path]


def test_ensure_tables_once_caches_by_conn_factory_and_recovers(monkeypatch):
    """同连接工厂/DSN 只跑一次 _ensure_tables；失败(False/None)不缓存，换工厂重跑。"""
    calls = []
    results = iter([False, True, None, True])

    def _fake_ensure():
        calls.append(1)
        return next(results)

    def _conn_a():
        return None

    def _conn_b():
        return None

    monkeypatch.setattr(stock_store, "_tables_ensured_key", None)
    monkeypatch.setattr(stock_store, "_ensure_tables", _fake_ensure)
    monkeypatch.setattr(stock_store, "_get_pg_conn", _conn_a)
    monkeypatch.setattr(stock_store, "PG_DSN", "dsn_1")

    # 1) 首次返回 False → 不缓存 key
    stock_store._ensure_tables_once()
    assert len(calls) == 1

    # 2) 再次调用仍触发，返回 True → 缓存 key
    stock_store._ensure_tables_once()
    assert len(calls) == 2

    # 3) 同工厂 + 同 DSN → 命中缓存，不再执行
    stock_store._ensure_tables_once()
    stock_store._ensure_tables_once()
    assert len(calls) == 2

    # 4) 更换 _get_pg_conn → 重新执行；返回 None → 不缓存
    monkeypatch.setattr(stock_store, "_get_pg_conn", _conn_b)
    stock_store._ensure_tables_once()
    assert len(calls) == 3

    # 5) 再调用仍触发，返回 True → 缓存新 key
    stock_store._ensure_tables_once()
    assert len(calls) == 4
    stock_store._ensure_tables_once()
    assert len(calls) == 4


def test_sync_stock_master_fetch_mairui_basics_skips_indices():
    """fetch_mairui_basics 必须跳过指数，避免麦蕊个股接口误返回同号个股数据。"""
    mod = _load_script("sync_stock_master")
    client = _FakeMairui(
        {
            f"/hsstock/instrument/000001.SZ/{LICENCE}": {
                "ei": "SZ",
                "ii": "000001",
                "name": "平安银行",
                "od": "1991-04-03",
                "up": 13.3,
                "dp": 10.88,
                "fv": 100,
                "tv": 200,
                "is": 0,
            }
        }
    )

    basics = mod.fetch_mairui_basics(
        ["sh.000688", "sz.399006", "sz.000001"], client=client, licence=LICENCE
    )

    assert client.paths == [f"/hsstock/instrument/000001.SZ/{LICENCE}"]
    assert list(basics.keys()) == ["sz.000001"]
    assert basics["sz.000001"]["is_index"] is False


@pytest.mark.parametrize(
    ("code", "expected_name", "expected_exchange"),
    [
        ("sz.399006", "创业板指", "深交所"),
        ("sh.000688", "科创50", "上交所"),
    ],
)
def test_sync_stock_master_sync_one_writes_index_alias_and_skips_instrument(
    monkeypatch, code, expected_name, expected_exchange
):
    """指数即使无 instrument 数据也应写入中文简称与 board='指数'，且不调 apply_instrument。"""
    mod = _load_script("sync_stock_master")

    captured_ensure = {}
    apply_calls = []

    def _ensure(**kwargs):
        captured_ensure.update(kwargs)
        return "created"

    monkeypatch.setattr(stock_store, "ensure_stock_row", _ensure)
    monkeypatch.setattr(stock_store, "sync_kl_types", lambda *a: True)
    monkeypatch.setattr(
        stock_store, "apply_instrument", lambda *a, **kw: apply_calls.append((a, kw))
    )

    outcome = mod.sync_one(code, ["K_DAY"], ["QFQ"], {}, dry_run=False)

    assert outcome == "created"
    assert captured_ensure["code"] == code
    assert captured_ensure["name"] == expected_name
    assert captured_ensure["exchange"] == expected_exchange
    assert captured_ensure["board"] == stock_store.INDEX_BOARD
    assert apply_calls == []


def test_download_kl_sync_pg_stock_master_sets_index_name_and_exchange(monkeypatch):
    """download_kl.sync_pg_stock_master 对指数写入中文简称/交易所，对个股保持不覆盖名称。"""
    mod = _load_script("download_kl")

    captured = []

    def _ensure(**kwargs):
        captured.append(kwargs)
        return "created"

    monkeypatch.setenv("PG_DSN", "host=127.0.0.1 dbname=chan")
    monkeypatch.setattr(stock_store, "ensure_stock_row", _ensure)
    monkeypatch.setattr(stock_store, "sync_kl_types", lambda *a: True)

    mod.sync_pg_stock_master("sz.399006", "K_DAY", "QFQ")
    mod.sync_pg_stock_master("sh.000688", "K_5M", "NONE")
    mod.sync_pg_stock_master("sz.000001", "K_DAY", "QFQ")

    assert captured[0] == {
        "code": "sz.399006",
        "name": "创业板指",
        "exchange": "深交所",
        "board": stock_store.INDEX_BOARD,
        "overwrite_name": True,
    }
    assert captured[1] == {
        "code": "sh.000688",
        "name": "科创50",
        "exchange": "上交所",
        "board": stock_store.INDEX_BOARD,
        "overwrite_name": True,
    }
    assert captured[2] == {
        "code": "sz.000001",
        "name": "",
        "exchange": "",
        "board": "",
        "overwrite_name": False,
    }
