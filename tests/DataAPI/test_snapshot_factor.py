# -*- coding: utf-8 -*-
"""``Data/snapshot_factor.py`` 测试：动态因子清单、batch 分块、失败开放与落库口径。

全部使用 fake client（有 ``get`` / ``post``），不触网；落库只写 ``tmp_path``
下的临时 DuckDB。计划中的 7 个用例名保持不变。
"""

from __future__ import annotations

import importlib.util
import logging
import sys
from pathlib import Path

import pytest

from ChanAnalyse.DataAPI.DuckStore import DuckStore
from ChanAnalyse.DataAPI.mairui_client import MairuiError

ROOT = Path(__file__).resolve().parents[2]
LICENCE = "TEST-LIC-FACTOR-0001"


def load_snapshot_factor():
    """按文件路径加载 Data/snapshot_factor.py（它不在包里，不能直接 import）。"""
    path = ROOT / "Data" / "snapshot_factor.py"
    spec = importlib.util.spec_from_file_location("snapshot_factor", path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["snapshot_factor"] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def snapshot_factor():
    return load_snapshot_factor()


def make_catalog(factor_ids, *, category="valuation", tier="free"):
    """构造 ``/factor/list`` 的 data 数组。"""
    return [
        {
            "factor_id": factor_id,
            "category": category,
            "tier": tier,
            "name": factor_id,
            "description": f"{factor_id} description",
        }
        for factor_id in factor_ids
    ]


class FakeClient:
    """最小 MairuiClient 替身：GET 返回因子清单，POST 返回 batch 截面。"""

    def __init__(
        self,
        catalog=None,
        *,
        values=None,
        missing_codes=(),
        get_error=None,
        post_error=None,
    ):
        self._licence = LICENCE
        self.catalog = list(catalog or [])
        self.values = dict(values or {})
        self.missing_codes = set(missing_codes)
        self.get_error = get_error
        self.post_error = post_error
        self.get_calls: list[str] = []
        self.post_calls: list[tuple[str, dict]] = []

    def get(self, path, params=None, *, pro=False):
        self.get_calls.append(path)
        if self.get_error is not None:
            raise self.get_error
        return {"code": 200, "data": self.catalog, "msg": "success"}

    def post(self, path, payload, *, pro=False):
        self.post_calls.append((path, payload))
        if self.post_error is not None:
            raise self.post_error
        items = {}
        for code in payload["codes"]:
            if code in self.missing_codes:
                continue
            items[code] = {
                factor_id: self.values.get((code, factor_id))
                for factor_id in payload["factor_ids"]
            }
        return {
            "code": 200,
            "data": {"items": items, "trade_date": payload["trade_date"]},
            "msg": "success",
        }


# ---------------------------------------------------------------------------
# 计划 Step 1 的 7 个用例
# ---------------------------------------------------------------------------
def test_factor_ids_come_from_list_endpoint_not_hardcoded(snapshot_factor):
    """因子清单必须来自 ``/factor/list``：只返回 3 个就只请求这 3 个。"""
    catalog = make_catalog(["pe_ttm", "roe", "graham_value"])
    client = FakeClient(catalog)

    rows = snapshot_factor.collect_factor_snapshot(
        client, ["sh.600519", "sz.000001"], "2026-12-11"
    )

    assert len(client.get_calls) == 1
    assert client.get_calls[0] == f"/factor/list/{LICENCE}"
    assert len(client.post_calls) == 1
    posted_ids = client.post_calls[0][1]["factor_ids"]
    assert posted_ids == ["pe_ttm", "roe", "graham_value"]
    assert {row["factor_id"] for row in rows} == {"pe_ttm", "roe", "graham_value"}
    assert len(rows) == 2 * 3


def test_batch_chunks_respect_50_codes_x_20_factors(snapshot_factor):
    """60 只 × 25 因子 → 2×2 = 4 次 batch，单次不超过 50 股 / 20 因子。"""
    factor_ids = [f"f{index:02d}" for index in range(25)]
    codes = [f"sh.600{index:03d}" for index in range(60)]
    client = FakeClient(make_catalog(factor_ids))

    snapshot_factor.collect_factor_snapshot(client, codes, "2026-12-11")

    assert len(client.post_calls) == 4
    for _, payload in client.post_calls:
        assert len(payload["codes"]) <= 50
        assert len(payload["factor_ids"]) <= 20
    sent_pairs = {
        (code, factor_id)
        for _, payload in client.post_calls
        for code in payload["codes"]
        for factor_id in payload["factor_ids"]
    }
    assert len(sent_pairs) == 60 * 25  # 分块无缝且不重复


def test_batch_uses_trade_date_for_backfill(snapshot_factor):
    """``trade_date`` 必须进 payload（API 用 YYYYMMDD），落库保持 YYYY-MM-DD。"""
    client = FakeClient(make_catalog(["pe_ttm"]))

    rows = snapshot_factor.collect_factor_snapshot(
        client, ["sh.600519"], "2026-12-11"
    )

    assert client.post_calls[0][1]["trade_date"] == "20261211"
    assert rows[0]["trade_date"] == "2026-12-11"


def test_403_skips_whole_run_without_retry(snapshot_factor, caplog):
    """403 未加购：只请求一次、不重试、返回空、记 warning（失败开放）。"""
    caplog.set_level(logging.WARNING, logger="snapshot_factor")
    client = FakeClient(
        make_catalog(["pe_ttm"]),
        post_error=MairuiError("403 因子模块未开通", code=403, retryable=False),
    )

    rows = snapshot_factor.collect_factor_snapshot(
        client, ["sh.600519"], "2026-12-11"
    )

    assert rows == []
    assert len(client.post_calls) == 1
    assert "403" in caplog.text
    assert "跳过" in caplog.text


def test_null_factor_value_stored_as_none(snapshot_factor, tmp_db_path):
    """值为 null 仍写行，``value`` 存 None（不是 0），可区分「取到但为空」。"""
    values = {("600519", "pe_ttm"): None, ("600519", "roe"): 12.5}
    client = FakeClient(make_catalog(["pe_ttm", "roe"]), values=values)

    rows = snapshot_factor.collect_factor_snapshot(
        client, ["sh.600519"], "2026-12-11"
    )
    assert snapshot_factor.save_factor_rows(tmp_db_path, rows) == 2

    stored = {
        factor_id: value
        for factor_id, value in DuckStore(tmp_db_path).execute(
            "SELECT factor_id, value FROM factor_daily ORDER BY factor_id"
        )
    }
    assert stored["pe_ttm"] is None
    assert stored["roe"] == pytest.approx(12.5)


def test_north_fields_stay_none(snapshot_factor):
    """北向三字段按设计返回空：照实存 None，不当 bug 丢弃。"""
    north = ["north_5d_net", "north_20d_net", "north_holding_ratio"]
    client = FakeClient(make_catalog(north, category="money"), values={})

    rows = snapshot_factor.collect_factor_snapshot(
        client, ["sh.600519"], "2026-12-11"
    )

    assert [row["factor_id"] for row in rows] == north
    assert all(row["value"] is None for row in rows)


def test_tier_and_category_persisted(snapshot_factor, tmp_db_path):
    """category / tier 来自 ``/factor/list`` 并随行落库。"""
    catalog = [
        {
            "factor_id": "pe_ttm",
            "category": "valuation",
            "tier": "free",
            "name": "市盈率(TTM)",
        },
        {
            "factor_id": "graham_value",
            "category": "valuation",
            "tier": "pro",
            "name": "格雷厄姆价值",
        },
    ]
    client = FakeClient(catalog)

    rows = snapshot_factor.collect_factor_snapshot(
        client, ["sh.600519"], "2026-12-11"
    )
    assert snapshot_factor.save_factor_rows(tmp_db_path, rows) == 2

    stored = {
        factor_id: (category, tier)
        for factor_id, category, tier in DuckStore(tmp_db_path).execute(
            "SELECT factor_id, category, tier FROM factor_daily ORDER BY factor_id"
        )
    }
    assert stored == {
        "graham_value": ("valuation", "pro"),
        "pe_ttm": ("valuation", "free"),
    }


def test_explicit_date_is_used_verbatim_not_rewritten_by_db(monkeypatch):
    """``--date`` 显式指定时直接用该日，不被「库内最近交易日」改写。

    实测踩坑：库内最新 K 线是 2026-12-04，``--date 2026-12-11`` 被改写成
    12-04，采到了错误的截面。
    """
    from Data import snapshot_factor as sf

    monkeypatch.setattr(sf, "_kline_dates", lambda *a, **k: ["2026-12-04"])
    assert sf._resolve_dates("2026-12-11", 1, "unused.duckdb") == ["2026-12-11"]


def test_backfill_days_still_uses_db_dates(monkeypatch):
    """回补多天时仍以库内交易日为准（显式 date 只定上界）。"""
    from Data import snapshot_factor as sf

    monkeypatch.setattr(
        sf, "_kline_dates", lambda db, count, end=None: ["2026-12-03", "2026-12-04"]
    )
    assert sf._resolve_dates("2026-12-11", 2, "unused.duckdb") == [
        "2026-12-03",
        "2026-12-04",
    ]


def test_client_for_batch_uses_long_timeout(monkeypatch):
    """batch 客户端超时必须长于默认 5s（20 因子 × 50 股实测 ReadTimeout）。"""

    monkeypatch.setenv("MAIRUI_LICENCE", "TEST-LICENCE")
    from Data import snapshot_factor as sf

    captured = {}
    real_cls = sf.MairuiClient

    def spy(licence, **kwargs):
        captured.update(kwargs)
        return real_cls(licence, **kwargs)

    monkeypatch.setattr(sf, "MairuiClient", spy)
    monkeypatch.setattr(sf, "collect_factor_snapshot", lambda *a, **k: [])
    monkeypatch.setattr(sf, "_kline_codes", lambda *a, **k: ["sz.000001"])
    sf.main(["--date", "2026-12-11", "--dry-run"])
    assert captured.get("timeout") == sf.BATCH_TIMEOUT_SECONDS
    assert sf.BATCH_TIMEOUT_SECONDS > 5.0


def test_batch_skips_when_served_trade_date_differs(monkeypatch, caplog):
    """服务端回显的 trade_date 与请求不符 → 跳过该批并 warning（钉住 M2）。

    实测响应为 {"code":200,"data":{"items":{...},"trade_date":"20261211"}}；
    服务端回落到别的交易日时，不能把 A 日的值标成 B 日。
    """
    from Data import snapshot_factor as sf

    class Fake:
        def get(self, path, params=None):
            return {
                "code": 200,
                "data": [
                    {"factor_id": "pe_ttm", "category": "valuation", "tier": "free"}
                ],
                "msg": "success",
            }

        def post(self, path, payload=None):
            return {
                "code": 200,
                "data": {"items": {"600519": {"pe_ttm": 8.8}}, "trade_date": "20261210"},
                "msg": "success",
            }

    with caplog.at_level("WARNING"):
        rows = sf.collect_factor_snapshot(Fake(), ["sh.600519"], "2026-12-11")

    assert rows == []
    assert any("不符合" in r.message or "不符" in r.message for r in caplog.records)


def test_batch_keeps_rows_when_served_date_matches(monkeypatch):
    """服务端回显与请求一致时正常落行（防止上面的校验误杀）。"""
    from Data import snapshot_factor as sf

    class Fake:
        def get(self, path, params=None):
            return {
                "code": 200,
                "data": [
                    {"factor_id": "pe_ttm", "category": "valuation", "tier": "free"}
                ],
                "msg": "success",
            }

        def post(self, path, payload=None):
            return {
                "code": 200,
                "data": {"items": {"600519": {"pe_ttm": 8.8}}, "trade_date": "20261211"},
                "msg": "success",
            }

    rows = sf.collect_factor_snapshot(Fake(), ["sh.600519"], "2026-12-11")
    assert len(rows) == 1
    assert rows[0]["value"] == pytest.approx(8.8)
    assert rows[0]["trade_date"] == "2026-12-11"


def test_batch_accepts_dashed_served_date(monkeypatch):
    """服务端回显带横线（``2026-12-11``）时不能整批误杀。

    只比对 ``trade_date.replace("-", "")`` 的实现遇到带横线的回显会把每一批都
    判成不符 → 整轮静默 0 行，只留一条 warning。
    """
    from Data import snapshot_factor as sf

    class Fake:
        def get(self, path, params=None):
            return {
                "code": 200,
                "data": [
                    {"factor_id": "pe_ttm", "category": "valuation", "tier": "free"}
                ],
                "msg": "success",
            }

        def post(self, path, payload=None):
            return {
                "code": 200,
                "data": {"items": {"600519": {"pe_ttm": 8.8}}, "trade_date": "2026-12-11"},
                "msg": "success",
            }

    rows = sf.collect_factor_snapshot(Fake(), ["sh.600519"], "2026-12-11")
    assert len(rows) == 1
    assert rows[0]["value"] == pytest.approx(8.8)


def test_batch_stops_after_budget_instead_of_running_past_eod_timeout(monkeypatch, caplog):
    """batch 循环超过软截止后停止发新请求（钉住 M5）。

    200 股 × 85 因子 = 20 个 chunk，每个最坏 90s（``retries=0``）合计 1800s，
    日终 ``SNAPSHOT_TIMEOUT_SECONDS`` 只有 600s，不设截止必然被 kill。
    """
    from Data import snapshot_factor as sf

    calls = {"n": 0}

    class Fake:
        def get(self, path, params=None):
            return {
                "code": 200,
                "data": [
                    {"factor_id": "pe_ttm", "category": "valuation", "tier": "free"}
                ],
                "msg": "success",
            }

        def post(self, path, payload=None):
            calls["n"] += 1
            return {
                "code": 200,
                "data": {"items": {"600519": {"pe_ttm": 8.8}}, "trade_date": "20261211"},
                "msg": "success",
            }

    # 时钟：started=0、首个 chunk 检查=0（未超时）、第二个 chunk 检查=已超时。
    ticks = iter([0.0, 0.0] + [1e9] * 20)
    monkeypatch.setattr(sf.time, "monotonic", lambda: next(ticks))

    # 51 只 → 2 个 code chunk（MAX_CODES_PER_BATCH=50），才能观察到「中途截止」。
    codes = [f"sh.{600000 + i:06d}" for i in range(51)]

    with caplog.at_level("WARNING"):
        rows = sf.collect_factor_snapshot(Fake(), codes, "2026-12-11")

    assert calls["n"] == 1, "超截止后不应继续发请求"
    assert len(rows) == 1, "已采集的 chunk 仍应返回（缺行即缺席，不写 0）"
    assert any("软截止" in r.message for r in caplog.records)


def test_dry_run_does_not_write(monkeypatch, tmp_path):
    """``--dry-run`` 只打印请求次数/覆盖率：不调 ``save_factor_rows``、不建库。"""
    monkeypatch.setenv("MAIRUI_LICENCE", "TEST-LICENCE")
    from Data import snapshot_factor as sf

    catalog = make_catalog(["pe_ttm"])
    db_path = str(tmp_path / "dry_run.duckdb")
    saved: list = []

    monkeypatch.setattr(
        sf, "MairuiClient", lambda licence, **kwargs: FakeClient(catalog)
    )
    monkeypatch.setattr(sf, "_kline_codes", lambda *args, **kwargs: ["sz.000001"])
    monkeypatch.setattr(
        sf,
        "save_factor_rows",
        lambda path, rows: saved.append((path, len(rows))) or 0,
    )

    code = sf.main(["--date", "2026-12-11", "--dry-run", "--db-path", db_path])

    assert code == 0
    assert saved == [], "dry-run 不得写库"
    assert not Path(db_path).exists()
