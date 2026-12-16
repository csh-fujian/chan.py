# -*- coding: utf-8 -*-
"""K 线页板块信息（行业/地区/概念）展示与麦蕊板块同步单元测试。"""

from __future__ import annotations

import os

import pytest

from tests.conftest import use_pg
from WebAPI import bsp_store, meta_sync, stock_store

TEST_PG_DSN = os.environ.get("TEST_PG_DSN")
pg_only = pytest.mark.skipif(not TEST_PG_DSN, reason="需要 TEST_PG_DSN")

LICENCE = "TEST-LICENCE-FAKE-0000"


class _FakeCursor:
    def __init__(self, handler):
        self._handler = handler
        self._rows = []

    def execute(self, sql, params=None):
        self._rows = self._handler(sql, params) or []

    def fetchall(self):
        return list(self._rows)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class _FakeConn:
    def __init__(self, handler):
        self._handler = handler

    def cursor(self):
        return _FakeCursor(self._handler)

    def close(self):
        pass


class _FakeMairui:
    def __init__(self, responses):
        self.responses = responses
        self.paths = []

    def get(self, path, params=None, *, pro=False):
        self.paths.append(path)
        return self.responses[path]


class _FakeCtx:
    def __init__(self, codes):
        self.codes = list(codes)
        self.targets = None
        self.sleep = 0.0
        self.skips = 0
        self.counts = []
        self.failures = []
        self.done = []
        self.summary = {"degraded": False, "failed": []}

    def pool_codes(self, enabled_only, exclude_st=False):
        return list(self.codes)

    def watermarks(self, domain, codes):
        return {}

    def unit_due(self, code, domain):
        return True

    def skip(self):
        self.skips += 1

    def count(self, outcome):
        self.counts.append(outcome)

    def fail(self, code, domain, err):
        self.failures.append((code, domain, str(err)))

    def mark_done(self, code, domain):
        self.done.append((code, domain))

    def mark_done_batch(self, codes, domain):
        for c in codes:
            self.done.append((c, domain))


# ---------------------------------------------------------------------------
# 1. 短名归一
# ---------------------------------------------------------------------------


def test_sector_short_name_strips_mairui_prefixes_and_preserves_hyphens():
    assert stock_store.sector_short_name("A股-申万行业-银行", "sw1") == "银行"
    assert stock_store.sector_short_name("A股-申万二级-股份制银行Ⅱ", "sw2") == "股份制银行Ⅱ"
    assert stock_store.sector_short_name("A股-地域板块-广东省", "region") == "广东省"
    assert stock_store.sector_short_name("A股-热门概念-长期破净", "gn") == "长期破净"
    assert stock_store.sector_short_name("A股-概念板块-AI-PC", "gn") == "AI-PC"
    assert (
        stock_store.sector_short_name("A股-证监会行业-金融业-货币金融服务", "csrc")
        == "货币金融服务"
    )
    assert stock_store.sector_short_name("AI-PC", "gn") == "AI-PC"


# ---------------------------------------------------------------------------
# 2. 读路径：行业/地区/概念聚合与回退
# ---------------------------------------------------------------------------


def test_get_stocks_with_daily_close_returns_sectors_and_fallbacks(monkeypatch):
    def handle_sql(sql, params):
        if "FROM stock WHERE code = ANY" in sql:
            return [
                ("sz.000001", "平安银行", "深交所", "", ""),
                ("sh.600519", "贵州茅台", "上交所", "白酒", "贵州省"),
                ("sh.000300", "沪深300", "上交所", "", ""),
            ]
        if "FROM stock_industry" in sql:
            return [
                ("sz.000001", "sw1", "A股-申万行业-银行", "银行"),
                ("sz.000001", "sw2", "A股-申万二级-股份制银行Ⅱ", "股份制银行Ⅱ"),
                ("sz.000001", "csrc", "A股-证监会行业-金融业-货币金融服务", "货币金融服务"),
                ("sz.000001", "region", "A股-地域板块-广东省", "广东省"),
                ("sz.000001", "gn", "A股-热门概念-融资融券", "融资融券"),
                ("sz.000001", "gn", "A股-概念板块-融资融券", "融资融券"),
                ("sz.000001", "gn", "A股-概念板块-深圳本地", "深圳本地"),
            ]
        return []

    monkeypatch.setattr(stock_store, "_get_pg_conn", lambda: _FakeConn(handle_sql))
    monkeypatch.setattr(
        stock_store,
        "_get_latest_close_from_duckdb",
        lambda codes: {"sz.000001": {"close": 12.19, "change_pct": 0.74}},
    )

    items = stock_store.get_stocks_with_daily_close(
        ["sz.000001", "sh.600519", "sh.000300"]
    )
    by_code = {item["code"]: item for item in items}

    assert by_code["sz.000001"]["industries"] == ["银行", "股份制银行Ⅱ", "货币金融服务"]
    assert by_code["sz.000001"]["region"] == "广东省"
    assert by_code["sz.000001"]["concepts"] == ["融资融券", "深圳本地"]
    assert by_code["sz.000001"]["price"] == 12.19

    # stock_industry 缺失时回退 stock.industry_l1 / stock.region
    assert by_code["sh.600519"]["industries"] == ["白酒"]
    assert by_code["sh.600519"]["region"] == "贵州省"
    assert by_code["sh.600519"]["concepts"] == []

    # 指数等全缺失时返回安全默认
    assert by_code["sh.000300"]["industries"] == []
    assert by_code["sh.000300"]["region"] == "--"
    assert by_code["sh.000300"]["concepts"] == []


def test_bsp_and_stock_top_industries_fallback_to_mairui(monkeypatch):
    def handle_sql(sql, params):
        if "sector_type IS NULL" in sql:
            return []
        if "sector_type IN ('sw1', 'sw2', 'csrc')" in sql:
            if "FROM stock_industry" in sql and "ANY" in sql:
                return [
                    ("sz.000001", "A股-申万行业-银行", "银行", "sw1"),
                    ("sz.000001", "A股-申万二级-股份制银行Ⅱ", "股份制银行Ⅱ", "sw2"),
                ]
            return [
                ("A股-申万行业-银行", "银行", 0, True, "sw1"),
                ("A股-申万二级-股份制银行Ⅱ", "股份制银行Ⅱ", 0, False, "sw2"),
            ]
        return []

    monkeypatch.setattr(stock_store, "_get_pg_conn", lambda: _FakeConn(handle_sql))
    monkeypatch.setattr(bsp_store, "_get_pg_conn", lambda: _FakeConn(handle_sql))

    assert [i["name"] for i in stock_store.get_top_industries("sz.000001", 2)] == [
        "银行",
        "股份制银行Ⅱ",
    ]
    assert bsp_store.get_industries_for_codes(["sz.000001"], limit=2) == {
        "sz.000001": ["银行", "股份制银行Ⅱ"]
    }


# ---------------------------------------------------------------------------
# 3. meta_sync._sync_industry 麦蕊主路径 + 降级
# ---------------------------------------------------------------------------


def test_meta_sync_industry_small_batch_uses_mairui_zg(monkeypatch):
    client = _FakeMairui(
        {
            f"/hszg/zg/000001/{LICENCE}": [
                {"code": "sw_yx", "name": "A股-申万行业-银行"},
                {"code": "sw2_480300", "name": "A股-申万二级-股份制银行Ⅱ"},
                {"code": "diyu_440000", "name": "A股-地域板块-广东省"},
                {"code": "chgn_700095", "name": "A股-热门概念-融资融券"},
                {"code": "hangye_ZJ66", "name": "A股-证监会行业-金融业-货币金融服务"},
                {"code": "zhishu_399106", "name": "A股-指数成分-深市-深证综指"},
            ]
        }
    )
    monkeypatch.setattr(meta_sync, "_get_mairui_client", lambda: (client, LICENCE))

    written: list[dict] = []
    monkeypatch.setattr(
        meta_sync.stock_store,
        "upsert_sector_map",
        lambda rows, ensure=True: written.extend(rows) or len(rows),
    )

    ctx = _FakeCtx(["sz.000001"])
    meta_sync._sync_industry(ctx, None)

    assert client.paths == [f"/hszg/zg/000001/{LICENCE}"]
    assert ctx.done == [("sz.000001", "industry")]
    assert ctx.counts == ["updated"]
    by_type = {r["sector_type"]: r for r in written}
    assert set(by_type) == {"sw1", "sw2", "region", "gn", "csrc"}
    assert by_type["sw1"]["short_name"] == "银行"
    assert by_type["sw1"]["is_primary"] is True
    assert by_type["region"]["short_name"] == "广东省"
    assert by_type["csrc"]["short_name"] == "货币金融服务"


def test_meta_sync_industry_large_batch_uses_mairui_list_and_gg(monkeypatch):
    codes = [f"sz.{i:06d}" for i in range(1, 55)]  # 54 > 50 → 走树+成分并发路径
    client = _FakeMairui(
        {
            f"/hszg/list/{LICENCE}": [
                {"code": "sw_yx", "name": "A股-申万行业-银行", "isleaf": 1},
                {"code": "diyu_440000", "name": "A股-地域板块-广东省", "isleaf": 1},
                {"code": "gn_root", "name": "概念根", "isleaf": 0},
            ],
            f"/hszg/gg/sw_yx/{LICENCE}": [
                {"dm": "000001", "mc": "平安银行", "jys": "sz"},
                {"dm": "999999", "mc": "库外股", "jys": "sz"},
            ],
            f"/hszg/gg/diyu_440000/{LICENCE}": [
                {"dm": "000001", "mc": "平安银行", "jys": "sz"},
            ],
        }
    )
    monkeypatch.setattr(meta_sync, "_get_mairui_client", lambda: (client, LICENCE))
    monkeypatch.setattr(
        meta_sync.stock_store, "list_stock_codes", lambda codes_arg=None: list(codes)
    )

    written: list[dict] = []
    monkeypatch.setattr(
        meta_sync.stock_store,
        "upsert_sector_map",
        lambda rows, ensure=True: written.extend(rows) or len(rows),
    )

    ctx = _FakeCtx(codes)
    meta_sync._sync_industry(ctx, None)

    assert f"/hszg/list/{LICENCE}" in client.paths
    assert len(written) == 2
    assert {(r["code"], r["sector_type"], r["short_name"]) for r in written} == {
        ("sz.000001", "sw1", "银行"),
        ("sz.000001", "region", "广东省"),
    }
    assert len(ctx.done) == len(codes)
    assert ctx.counts == ["updated"]
    assert ctx.skips == len(codes) - 1


def test_meta_sync_industry_falls_back_when_mairui_unavailable(monkeypatch):
    def no_mairui():
        raise RuntimeError("MAIRUI_LICENCE 未配置")

    monkeypatch.setattr(meta_sync, "_get_mairui_client", no_mairui)
    monkeypatch.setattr(meta_sync, "_probe_push2", lambda ctx, ak: (False, []))
    monkeypatch.setattr(
        meta_sync, "_fetch_profile", lambda ak, code: {"_industry": "银行"}
    )
    applied: list[tuple] = []
    monkeypatch.setattr(
        meta_sync.stock_store,
        "apply_industries",
        lambda code, rows: applied.append((code, rows)) or True,
    )

    ctx = _FakeCtx(["sz.000001"])
    meta_sync._sync_industry(ctx, None)

    assert ctx.summary["degraded"] is True
    assert applied == [("sz.000001", [{"name": "银行", "rank": 0, "is_primary": True}])]


# ---------------------------------------------------------------------------
# 4. PG 实库契约（需 TEST_PG_DSN）
# ---------------------------------------------------------------------------


@pg_only
def test_pg_upsert_sector_map_backfills_stock_and_reads_profile(pg_conn, monkeypatch):
    use_pg(monkeypatch, stock_store, pg_conn)
    stock_store._ensure_tables()
    with pg_conn.cursor() as cur:
        cur.execute(
            "INSERT INTO stock (code, name, exchange) VALUES ('sz.000001', '平安银行', '深交所') "
            "ON CONFLICT DO NOTHING"
        )
    pg_conn.commit()

    stock_store.upsert_sector_map(
        [
            {
                "code": "sz.000001",
                "sector_type": "sw1",
                "industry_name": "A股-申万行业-银行",
                "sector_code": "sw_yx",
                "is_primary": True,
            },
            {
                "code": "sz.000001",
                "sector_type": "region",
                "industry_name": "A股-地域板块-广东省",
                "sector_code": "diyu_440000",
            },
            {
                "code": "sz.000001",
                "sector_type": "gn",
                "industry_name": "A股-热门概念-融资融券",
                "sector_code": "chgn_700095",
            },
        ]
    )

    with pg_conn.cursor() as cur:
        cur.execute("SELECT industry_l1, region FROM stock WHERE code='sz.000001'")
        assert cur.fetchone() == ("银行", "广东省")

    profiles = stock_store.get_stocks_with_daily_close(["sz.000001"])
    assert profiles[0]["industries"] == ["银行"]
    assert profiles[0]["region"] == "广东省"
    assert profiles[0]["concepts"] == ["融资融券"]

    page = stock_store.list_stocks(industry="银行", page=1, page_size=10)
    assert page["total"] == 1
    assert [i["code"] for i in page["items"]] == ["sz.000001"]
