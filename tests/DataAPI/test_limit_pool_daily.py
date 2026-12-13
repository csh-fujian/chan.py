# -*- coding: utf-8 -*-
"""``limit_pool_daily``（涨停池/炸板池个股明细）单元测试。

Task 4.0：把 Phase 2 Task 2.2 已经请求过的股池与逐股 ``lup/limit`` 明细
落库，**不新增任何 HTTP 调用**。全部用例用 fake client / monkeypatch 注入，
不触网、不连 PG，落库只写 ``tmp_path`` 下的临时 DuckDB。

端点口径见 ``调研与需求分析/_raw/hsdata.txt``：

- 涨停池 ``/hslt/ztgc/``：``dm/mc/zf/cje/lbc/zj/zbc/hy``（``hy`` 文档重复 6 次）；
- 炸板池 ``/hslt/zbgc/``：没有 ``lbc``/``zj``/``hy``，只有 ``zbc`` 等；
- ``/hsstock/lup/limit/``：``vr`` 封成比 / ``fr`` 封流比，``dr=1`` 才是涨停日。
"""

from __future__ import annotations

import pytest

import Data.snapshot_market as sm
from ChanAnalyse.DataAPI.DuckStore import DuckStore

DATE = "2026-12-11"
LICENCE = "test-licence"

#: 涨停池：3 只，带行业字段（含空串占位，验证取第一个非空）。
ZT_ROWS = [
    {
        "dm": "000721",
        "mc": "西安饮食",
        "zf": 9.98,
        "cje": 1.2e8,
        "lbc": 5,
        "zj": 3.7e8,
        "zbc": 0,
        "hy": "酒店餐饮",
    },
    {
        "dm": "sz000722",
        "mc": "湖南发展",
        "zf": "9.99",
        "cje": "8.0e7",
        "lbc": "2",
        "zj": 1.0e8,
        "zbc": "1",
        "hy": "",
        "hy2": "电力",
    },
    {
        "dm": "600000",
        "mc": "浦发银行",
        "zf": 10.0,
        "cje": 2.0e8,
        "lbc": 1,
        "zj": 5.0e7,
        "zbc": 2,
        "hy": "银行",
    },
]

#: 炸板池：1 只（无 lbc / zj / hy）。
ZB_ROWS = [
    {
        "dm": "000002",
        "mc": "万科A",
        "zf": 6.64,
        "cje": 2.6e8,
        "zbc": 3,
    },
]

SSJY_ROWS = [
    {"dm": "000001", "p": 11.0, "yc": 10.0, "cje": 100.0},
]


class FakeClient:
    """按 path 子串路由的假客户端；未匹配路径抛错并记录（证明没被误调）。"""

    def __init__(self, routes: dict):
        self._routes = routes
        self.calls: list[str] = []

    def get(self, path, params=None, pro=False):
        self.calls.append(path)
        for key, value in self._routes.items():
            if key in path:
                if isinstance(value, Exception):
                    raise value
                return value
        raise RuntimeError(f"unexpected path: {path}")


def _routes(**overrides) -> dict:
    routes = {
        "/hslt/ztgc/": ZT_ROWS,
        "/hslt/dtgc/": [],
        "/hslt/zbgc/": ZB_ROWS,
        "/hsrl/ssjy/all/": SSJY_ROWS,
    }
    routes.update(overrides)
    return routes


def _collect(client, codes=None):
    """统一走新入口，返回 (market_row, detail_rows)。"""
    return sm.collect_market_snapshot(client, DATE, codes=codes, licence=LICENCE)


def test_pool_rows_persisted_with_industry(tmp_db_path):
    """涨停/炸板逐行落库：字段映射、代码归一、行业取非空、pool 标记。"""
    client = FakeClient(_routes())

    _, detail = _collect(client, codes=[])

    assert len(detail) == 4
    by_code = {row["code"]: row for row in detail}
    # 纯 6 位 / sz 前缀两种形态都归一为项目格式。
    assert set(by_code) == {
        "sz.000721",
        "sz.000722",
        "sh.600000",
        "sz.000002",
    }

    limit_up = by_code["sz.000721"]
    assert limit_up["trade_date"] == DATE
    assert limit_up["name"] == "西安饮食"
    assert limit_up["industry"] == "酒店餐饮"
    assert limit_up["pool"] == "limit_up"
    assert limit_up["change_pct"] == pytest.approx(9.98)
    assert limit_up["turnover"] == pytest.approx(1.2e8)
    assert limit_up["streak"] == 5
    assert limit_up["broken_count"] == 0
    assert limit_up["seal_amount"] == pytest.approx(3.7e8)

    broken = by_code["sz.000002"]
    assert broken["pool"] == "broken"
    assert broken["industry"] is None
    assert broken["streak"] is None
    assert broken["seal_amount"] is None
    # 炸板股不在涨停池 ∩ 股池里，没有封成比。
    assert broken["seal_ratio"] is None
    assert broken["seal_flow_ratio"] is None

    assert sm.upsert_limit_pool_daily(tmp_db_path, detail) == 4
    with DuckStore(tmp_db_path, read_only=True) as store:
        df = store.query("limit_pool_daily", where={"trade_date": DATE})
    assert len(df) == 4
    assert set(df["pool"]) == {"limit_up", "broken"}


def test_duplicate_hy_field_takes_first_non_empty(caplog):
    """``hy`` 在文档里重复多次：取第一个非空值，多个不同值时记 warning。"""
    row = {"dm": "000721", "hy": "", "hy2": "  ", "hy3": "酒店餐饮"}

    with caplog.at_level("WARNING", logger="snapshot_market"):
        industry = sm._industry_of(row, label="sz.000721")

    assert industry == "酒店餐饮"

    duplicated = {"dm": "000721", "hy": "酒店餐饮", "hy2": "食品饮料"}
    with caplog.at_level("WARNING", logger="snapshot_market"):
        industry = sm._industry_of(duplicated, label="sz.000721")

    assert industry == "酒店餐饮"
    assert any("hy" in record.message for record in caplog.records)


def test_seal_ratio_only_for_pool_stocks(tmp_db_path):
    """封成比/封流比只对「涨停池 ∩ 股池」有值；其余行显式 None。"""
    routes = _routes(
        **{
            "/hsstock/lup/limit/000721/": [
                {"t": DATE, "dr": 1, "vr": 61.149234, "fr": 2.5}
            ],
            "/hsstock/lup/limit/000722/": [
                {"t": "2026-12-10", "dr": 1, "vr": 30.0, "fr": 1.0}
            ],
        }
    )
    client = FakeClient(routes)

    market, detail = _collect(client, codes=["sz.000721", "000722"])
    by_code = {row["code"]: row for row in detail}

    assert by_code["sz.000721"]["seal_ratio"] == pytest.approx(61.149234)
    assert by_code["sz.000721"]["seal_flow_ratio"] == pytest.approx(2.5)
    # 000722 只有前一交易日的数据 → None；600000 不在股池里 → 根本没请求。
    assert by_code["sz.000722"]["seal_ratio"] is None
    assert by_code["sh.600000"]["seal_ratio"] is None
    assert market["seal_ratio_mean"] == pytest.approx(61.149234)
    lup_calls = [path for path in client.calls if "/lup/limit/" in path]
    assert len(lup_calls) == 2
    assert all("600000" not in path for path in lup_calls)


def test_no_extra_http_calls_beyond_phase2():
    """明细复用 Phase 2 的请求：端点集合与调用次数完全一致，不新增请求。"""
    client = FakeClient(
        _routes(
            **{
                "/hsstock/lup/limit/": [
                    {"t": DATE, "dr": 1, "vr": 60.0, "fr": 3.0}
                ]
            }
        )
    )

    _, detail = _collect(client, codes=None)

    pool_calls = [path for path in client.calls if "/hslt/" in path]
    assert len(pool_calls) == 3  # ztgc + dtgc + zbgc，各一次
    assert len([p for p in client.calls if "/hsrl/ssjy/all/" in p]) == 1
    # 逐股 lup/limit = 涨停池候选数（3），不是「明细行数」或重复请求。
    assert len([p for p in client.calls if "/lup/limit/" in p]) == 3
    assert len(detail) == 4
    # 没有未知端点（FakeClient 遇到未匹配路径会抛错，这里再兜一层）。
    allowed = ("/hslt/ztgc/", "/hslt/dtgc/", "/hslt/zbgc/", "/hsrl/ssjy/all/", "/lup/limit/")
    assert all(any(key in path for key in allowed) for path in client.calls)


def test_missing_lup_limit_leaves_seal_ratio_none(tmp_db_path):
    """``lup/limit`` 全失败：明细照常落库，封成比列 None（不写 0）。"""
    client = FakeClient(
        _routes(**{"/hsstock/lup/limit/": RuntimeError("boom")})
    )

    market, detail = _collect(client, codes=None)

    assert len(detail) == 4
    assert all(row["seal_ratio"] is None for row in detail)
    assert all(row["seal_flow_ratio"] is None for row in detail)
    assert market["seal_ratio_mean"] is None
    assert market["limit_up_count"] == 3


def test_upsert_idempotent_per_date(tmp_db_path):
    """同一交易日重复落库 → 按 (trade_date, code) 覆盖，不产生重复行。"""
    client = FakeClient(_routes())
    _, first = _collect(client, codes=[])
    assert sm.upsert_limit_pool_daily(tmp_db_path, first) == 4

    _, second = _collect(client, codes=[])
    assert sm.upsert_limit_pool_daily(tmp_db_path, second) == 4

    with DuckStore(tmp_db_path, read_only=True) as store:
        df = store.query("limit_pool_daily", where={"trade_date": DATE})
    assert len(df) == 4


def test_non_limit_up_dr_is_not_treated_as_seal(tmp_db_path):
    """``dr=0``（当日无涨停）的 lup/limit 行不能当封成比，即使有 ``vr=0``。"""
    routes = _routes(
        **{
            "/hsstock/lup/limit/000721/": [
                {"t": DATE, "dr": 0, "vr": 0.0, "fr": 0.0}
            ]
        }
    )
    client = FakeClient(routes)

    market, detail = _collect(client, codes=["sz.000721"])

    row = next(row for row in detail if row["code"] == "sz.000721")
    assert row["seal_ratio"] is None
    assert row["seal_flow_ratio"] is None
    assert market["seal_ratio_mean"] is None
