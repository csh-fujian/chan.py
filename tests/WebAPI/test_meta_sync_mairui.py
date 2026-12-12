# -*- coding: utf-8 -*-
"""股票元数据换麦蕊测试（不触网、不连 PG）。

覆盖：
1. ``meta_sync`` 新增 ``instrument`` 域：``/hsstock/instrument/{code}.{market}``
   → ``stock`` 表 ``up``/``dp``/``is``/``fv``/``tv``/``od``（ipo_date）；
2. ``limit_flag`` 首次被赋值（``is=1`` → 停牌 2，否则 0）；
3. ``Data/sync_stock_master.py`` 的麦蕊基础信息与 ``stock`` 写入；
4. ``Data/gen_stock_list.py`` 用 ``/hslt/list/{licence}`` 并把 ``000001.SZ``
   转成项目格式 ``sz.000001``（指数被 A 股前缀过滤掉）。

许可证只从环境变量 ``MAIRUI_LICENCE`` 读取；这里的值只是测试占位符。
"""

from __future__ import annotations

import importlib.util
import sys
from datetime import date
from pathlib import Path

import pytest

from ChanAnalyse.DataAPI import mairui_basics
from WebAPI import meta_sync

ROOT = Path(__file__).resolve().parents[2]
LICENCE = "TEST-LICENCE-FAKE-0000"

PAYLOAD_000001 = {
    "ei": "SZ",
    "ii": "000001",
    "name": "平安银行",
    "od": "1991-04-03",
    "pc": 12.09,
    "up": 13.3,
    "dp": 10.88,
    "fv": 19405684991,
    "tv": 19405918198,
    "pk": 0.01,
    "is": 0,
}


def _load_script(name: str):
    """按文件路径加载 Data/ 下的脚本（它们不在包里，不能直接 import）。"""
    path = ROOT / "Data" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def sync_stock_master():
    return _load_script("sync_stock_master")


@pytest.fixture(scope="module")
def gen_stock_list():
    return _load_script("gen_stock_list")


class FakeMairui:
    """按路径返回预设响应；记录全部请求路径。"""

    def __init__(self, responses=None, error=None):
        self.responses = responses or {}
        self.error = error
        self.paths = []

    def get(self, path, params=None, *, pro=False):
        self.paths.append(path)
        if self.error is not None:
            raise self.error
        try:
            return self.responses[path]
        except KeyError:  # pragma: no cover - 测试自身错误
            raise AssertionError(f"未预期的麦蕊路径：{path}")


class FakeCtx:
    """``meta_sync._SyncCtx`` 的最小替身，只记录域循环产生的副作用。"""

    def __init__(self, codes, due=None):
        self.codes = list(codes)
        self.due = set(codes if due is None else due)
        self.skips = 0
        self.counts = []
        self.failures = []
        self.done = []
        self.sleep = 0.0

    def pool_codes(self, enabled_only, exclude_st=False):
        return list(self.codes)

    def unit_due(self, code, domain):
        return code in self.due

    def skip(self):
        self.skips += 1

    def count(self, outcome):
        self.counts.append(outcome)

    def fail(self, code, domain, error):
        self.failures.append((code, domain, str(error)))

    def mark_done(self, code, domain):
        self.done.append((code, domain))


# ---------------------------------------------------------------------------
# 1. instrument 域注册
# ---------------------------------------------------------------------------


def test_instrument_domain_is_registered():
    assert "instrument" in meta_sync.DOMAINS
    assert "instrument" in meta_sync.DOMAIN_ORDER
    assert meta_sync.DOMAIN_INTERVALS["instrument"] == 86400
    assert meta_sync._DOMAIN_RUNNERS["instrument"] is meta_sync._sync_instrument


# ---------------------------------------------------------------------------
# 2. 基础信息写入 up/dp/is/fv/tv/od
# ---------------------------------------------------------------------------


def test_stock_master_from_mairui(monkeypatch):
    """``/hsstock/instrument`` → apply_instrument 的字段映射（含 ipo_date）。"""
    client = FakeMairui({f"/hsstock/instrument/000001.SZ/{LICENCE}": PAYLOAD_000001})
    monkeypatch.setenv("MAIRUI_LICENCE", LICENCE)
    monkeypatch.setattr(meta_sync, "_get_mairui_client", lambda: (client, LICENCE))

    captured = {}

    def _apply(code, **kwargs):
        captured[code] = kwargs
        return True

    monkeypatch.setattr(meta_sync.stock_store, "apply_instrument", _apply)

    ctx = FakeCtx(["sz.000001"])
    meta_sync._sync_instrument(ctx, None)

    assert client.paths == [f"/hsstock/instrument/000001.SZ/{LICENCE}"]
    info = captured["sz.000001"]
    assert info["up_price"] == 13.3
    assert info["dp_price"] == 10.88
    assert info["is_suspended"] is False
    assert info["float_shares"] == 19405684991
    assert info["total_shares"] == 19405918198
    assert info["ipo_date"] == date(1991, 4, 3)
    assert info["instrument_at"] is not None
    assert ctx.done == [("sz.000001", "instrument")]
    assert ctx.counts == ["updated"]


def test_limit_flag_is_populated(monkeypatch):
    """``limit_flag`` 首次被赋值：``is=1`` → 2（停牌），``is=0`` → 0（普通）。"""
    payloads = {
        f"/hsstock/instrument/000001.SZ/{LICENCE}": dict(PAYLOAD_000001, **{"is": 1}),
        f"/hsstock/instrument/600000.SH/{LICENCE}": dict(
            PAYLOAD_000001, ei="SH", ii="600000", name="浦发银行", **{"is": 0}
        ),
    }
    client = FakeMairui(payloads)
    monkeypatch.setenv("MAIRUI_LICENCE", LICENCE)
    monkeypatch.setattr(meta_sync, "_get_mairui_client", lambda: (client, LICENCE))

    captured = {}

    def _apply(code, **kwargs):
        captured[code] = kwargs
        return True

    monkeypatch.setattr(meta_sync.stock_store, "apply_instrument", _apply)

    ctx = FakeCtx(["sz.000001", "sh.600000"])
    meta_sync._sync_instrument(ctx, None)

    assert captured["sz.000001"]["limit_flag"] == 2
    assert captured["sz.000001"]["is_suspended"] is True
    assert captured["sh.600000"]["limit_flag"] == 0
    assert captured["sh.600000"]["is_suspended"] is False


def test_instrument_failure_is_isolated_per_code(monkeypatch):
    """单只失败只记该 code，不中断域内其它标的。"""
    payloads = {f"/hsstock/instrument/600000.SH/{LICENCE}": PAYLOAD_000001}
    client = FakeMairui(payloads)
    monkeypatch.setenv("MAIRUI_LICENCE", LICENCE)
    monkeypatch.setattr(meta_sync, "_get_mairui_client", lambda: (client, LICENCE))
    monkeypatch.setattr(
        meta_sync.stock_store, "apply_instrument", lambda code, **kw: True
    )

    ctx = FakeCtx(["sz.000001", "sh.600000"])
    meta_sync._sync_instrument(ctx, None)

    assert [f[0] for f in ctx.failures] == ["sz.000001"]
    assert ctx.done == [("sh.600000", "instrument")]


def test_missing_licence_fails_domain_without_raising(monkeypatch):
    """缺证书：整个 instrument 域记一次失败并返回，不抛到 sync()。"""
    monkeypatch.delenv("MAIRUI_LICENCE", raising=False)

    ctx = FakeCtx(["sz.000001"])
    meta_sync._sync_instrument(ctx, None)

    assert len(ctx.failures) == 1
    assert ctx.failures[0][0] == "*"
    assert ctx.failures[0][1] == "instrument"
    assert "MAIRUI_LICENCE" in ctx.failures[0][2]
    assert ctx.done == []


def test_parse_instrument_never_fabricates_missing_values():
    data = mairui_basics.parse_instrument({"name": "测试", "up": "", "dp": None})
    assert data["up_price"] is None
    assert data["dp_price"] is None
    assert data["is_suspended"] is None
    assert data["limit_flag"] is None
    assert data["float_shares"] is None
    assert data["total_shares"] is None
    assert data["ipo_date"] is None


# ---------------------------------------------------------------------------
# 3. Data/sync_stock_master.py
# ---------------------------------------------------------------------------


def test_sync_stock_master_fetches_instrument(sync_stock_master):
    client = FakeMairui({f"/hsstock/instrument/000001.SZ/{LICENCE}": PAYLOAD_000001})

    basics = sync_stock_master.fetch_mairui_basics(
        ["sz.000001"], client=client, licence=LICENCE
    )

    assert client.paths == [f"/hsstock/instrument/000001.SZ/{LICENCE}"]
    info = basics["sz.000001"]
    assert info["name"] == "平安银行"
    assert info["ipo_date"] == date(1991, 4, 3)
    assert info["up_price"] == 13.3
    assert info["limit_flag"] == 0
    assert info["is_index"] is False


def test_sync_stock_master_sync_one_writes_instrument(sync_stock_master, monkeypatch):
    from WebAPI import stock_store as web_stock_store

    captured_ensure = {}
    captured_instrument = {}

    def _ensure(**kwargs):
        captured_ensure.update(kwargs)
        return "exists"

    def _apply(code, **kwargs):
        captured_instrument.update(kwargs)
        return True

    monkeypatch.setattr(web_stock_store, "ensure_stock_row", _ensure)
    monkeypatch.setattr(web_stock_store, "sync_kl_types", lambda *a: True)
    monkeypatch.setattr(web_stock_store, "apply_instrument", _apply)

    basics = {
        "sz.000001": {
            "name": "平安银行",
            "ipo_date": date(1991, 4, 3),
            "is_index": False,
            "up_price": 13.3,
            "dp_price": 10.88,
            "is_suspended": True,
            "float_shares": 19405684991,
            "total_shares": 19405918198,
            "limit_flag": 2,
        }
    }

    outcome = sync_stock_master.sync_one(
        "sz.000001", ["K_DAY"], ["QFQ"], basics, dry_run=False
    )

    assert outcome == "exists"
    assert captured_ensure["ipo_date"] == date(1991, 4, 3)
    assert captured_ensure["overwrite_name"] is False
    assert captured_instrument["up_price"] == 13.3
    assert captured_instrument["dp_price"] == 10.88
    assert captured_instrument["is_suspended"] is True
    assert captured_instrument["limit_flag"] == 2
    assert captured_instrument["instrument_at"] is not None


def test_sync_stock_master_does_not_overwrite_index_name_without_source(
    sync_stock_master, monkeypatch
):
    """麦蕊查不到指数名时，不得把指数名覆盖成代码（overwrite_name 需有名字才开）。"""
    from WebAPI import stock_store as web_stock_store

    captured = {}

    def _ensure(**kwargs):
        captured.update(kwargs)
        return "exists"

    monkeypatch.setattr(web_stock_store, "ensure_stock_row", _ensure)
    monkeypatch.setattr(web_stock_store, "sync_kl_types", lambda *a: True)
    monkeypatch.setattr(web_stock_store, "apply_instrument", lambda *a, **kw: True)

    sync_stock_master.sync_one("sh.000001", ["K_DAY"], ["QFQ"], {}, dry_run=False)

    assert captured["overwrite_name"] is False


# ---------------------------------------------------------------------------
# 4. Data/gen_stock_list.py：/hslt/list 与代码格式转换
# ---------------------------------------------------------------------------


def test_stock_list_format_conversion(gen_stock_list):
    rows = [
        {"dm": "000001.SZ", "mc": "平安银行", "jys": "SZ"},
        {"dm": "600000.SH", "mc": "浦发银行", "jys": "SH"},
        {"dm": "920001.BJ", "mc": "北交所测试", "jys": "BJ"},
        {"dm": "399001.SZ", "mc": "深证成指", "jys": "SZ"},  # 指数：非 A 股前缀
        {"dm": "900901.SH", "mc": "云赛B股", "jys": "SH"},  # B 股
    ]
    client = FakeMairui({f"/hslt/list/{LICENCE}": rows})

    got = gen_stock_list.query_all_a_share(
        "2026-12-12", False, source="mairui", client=client, licence=LICENCE
    )

    assert client.paths == [f"/hslt/list/{LICENCE}"]
    assert got == [
        ("sz.000001", "平安银行"),
        ("sh.600000", "浦发银行"),
        ("bj.920001", "北交所测试"),
    ]


def test_stock_list_include_index_keeps_non_a_share(gen_stock_list):
    rows = [
        {"dm": "000001.SZ", "mc": "平安银行"},
        {"dm": "399001.SZ", "mc": "深证成指"},
    ]
    client = FakeMairui({f"/hslt/list/{LICENCE}": rows})

    got = gen_stock_list.query_all_a_share(
        "2026-12-12", True, source="mairui", client=client, licence=LICENCE
    )

    assert got == [("sz.000001", "平安银行"), ("sz.399001", "深证成指")]


def test_stock_list_requires_licence(gen_stock_list, monkeypatch):
    monkeypatch.delenv("MAIRUI_LICENCE", raising=False)
    with pytest.raises(RuntimeError, match="MAIRUI_LICENCE"):
        gen_stock_list.query_all_a_share("2026-12-12", False, source="mairui")
