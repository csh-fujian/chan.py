# -*- coding: utf-8 -*-
"""板块缠论独立入口（Phase 7 Task 7.6）测试。

护栏（🔴）：
    - `CChan` 必须收到 `autype=AUTYPE.NONE` 与原始 `bk.BK0995`；
    - 不得调用 `chan_service`（它硬编码 QFQ）与 `autype_for`；
    - code 不得经过 `markets.normalize_code` / `detect_market` / `meta_sync.normalize_code`；
    - 无数据返回 None（失败开放），不抛异常；
    - 结构落 `sector_structure`，**不写** `bsp_index`。

不触网：全部 K 线来自 tmp DuckDB 或 fake CChan；PG 用例无 `TEST_PG_DSN` 时 skip。
"""

from __future__ import annotations

import ast
import logging
import math
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest

from ChanAnalyse.Bi.Bi import BI_DIR
from ChanAnalyse.Common.CEnum import AUTYPE, BSP_TYPE, KL_TYPE
from ChanAnalyse.Common.ChanException import CChanException, ErrCode
from ChanAnalyse.Common.CTime import CTime
from ChanAnalyse.DataAPI.DuckDBAPI import CDuckDB
from ChanAnalyse.DataAPI.KLineStore import KLineStore
from tests.conftest import use_pg
from WebAPI import sector_chan_service as svc
from WebAPI import sector_structure_store as store

TEST_PG_DSN = os.environ.get("TEST_PG_DSN")
_REPO_ROOT = Path(__file__).resolve().parents[2]


# ----------------------------------------------------------------------
# fake 对象：只实现 compute_sector_structure 消费的接口
# ----------------------------------------------------------------------
def _klu(year: int, month: int, day: int, close: float):
    # auto=False：分钟线语义，ctime_to_str 输出 15:00:00（日线快照日期取前 10 位）
    return SimpleNamespace(
        time=CTime(year, month, day, 15, 0, auto=False), close=close
    )


def _bi(begin, end, up: bool = True, is_sure: bool = True):
    return SimpleNamespace(
        dir=BI_DIR.UP if up else BI_DIR.DOWN,
        is_sure=is_sure,
        get_begin_klu=lambda: begin,
        get_end_klu=lambda: end,
        get_begin_val=lambda: begin.close,
        get_end_val=lambda: end.close,
    )


def _seg(begin, end, up: bool = True, is_sure: bool = True):
    return SimpleNamespace(
        is_up=lambda: up,
        is_sure=is_sure,
        get_begin_klu=lambda: begin,
        get_end_klu=lambda: end,
        get_begin_val=lambda: begin.close,
        get_end_val=lambda: end.close,
    )


def _zs(begin, end, low: float, high: float, is_sure: bool = True):
    return SimpleNamespace(
        begin=begin,
        end=end,
        low=low,
        high=high,
        mid=(low + high) / 2,
        is_sure=is_sure,
    )


def _bsp(bi, types, is_buy: bool):
    return SimpleNamespace(
        bi=bi,
        is_buy=is_buy,
        type=list(types),
        type2str=lambda: ",".join(t.value for t in types),
    )


class _FakeBSPList:
    def __init__(self, bsps):
        self._bsps = list(bsps)

    def getSortedBspList(self):
        return list(self._bsps)


class _FakeKL:
    """CKLine_List 的最小替身。"""

    def __init__(self, bi_list=(), seg_list=(), zs_list=(), segzs_list=(),
                 bsp_list=(), last_close=100.0):
        self.bi_list = list(bi_list)
        self.seg_list = list(seg_list)
        self.zs_list = list(zs_list)
        self.segzs_list = list(segzs_list)
        self.bs_point_lst = _FakeBSPList(bsp_list)
        self.lst = [
            SimpleNamespace(lst=[_klu(2024, 10, 28, last_close)])
        ]

    def __len__(self):
        return 3


def _default_kl() -> _FakeKL:
    k1 = _klu(2024, 9, 2, 100.0)
    k2 = _klu(2024, 10, 28, 103.0)
    bi1 = _bi(k1, k2, up=True)
    bi2 = _bi(_klu(2024, 10, 20, 98.0), k2, up=True)
    seg1 = _seg(k1, k2, up=True)
    zs1 = _zs(k1, k2, low=95.0, high=105.0)
    bsp1 = _bsp(bi2, [BSP_TYPE.T2, BSP_TYPE.T3A], True)
    return _FakeKL(
        bi_list=[bi1, bi2],
        seg_list=[seg1],
        zs_list=[zs1],
        segzs_list=[],
        bsp_list=[bsp1],
        last_close=103.0,
    )


def _install_fake_chan(monkeypatch, kl=None, captured=None, exc=None):
    """把服务模块的 CChan 换成记录参数的替身。"""

    class _FakeCChan:
        def __init__(self, **kwargs):
            if captured is not None:
                captured.append(kwargs)
            if exc is not None:
                raise exc

        def __getitem__(self, lv):
            return kl

    monkeypatch.setattr(svc, "CChan", _FakeCChan)


def _module_imports(module_file: str) -> tuple[set[str], set[str]]:
    """解析模块的 import：返回 (导入的模块名, 导入的符号名)。"""
    tree = ast.parse(Path(module_file).read_text(encoding="utf-8"))
    modules: set[str] = set()
    symbols: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                modules.add(node.module)
            symbols.update(alias.name for alias in node.names)
    return modules, symbols


# ----------------------------------------------------------------------
# 🔴 护栏：复权口径 / 独立入口 / code 不归一化
# ----------------------------------------------------------------------
def test_uses_autype_none_not_qfq(monkeypatch):
    captured: list[dict] = []
    _install_fake_chan(monkeypatch, _default_kl(), captured)

    row = svc.compute_sector_structure("bk.BK0995", "K_DAY", "2024-10-28")

    assert row is not None
    assert len(captured) == 1
    kwargs = captured[0]
    assert kwargs["autype"] is AUTYPE.NONE
    assert kwargs["code"] == "bk.BK0995"
    assert kwargs["data_src"] == "custom:DuckDBAPI.CDuckDB"
    assert kwargs["lv_list"] == [KL_TYPE.K_DAY]

    modules, symbols = _module_imports(svc.__file__)
    assert "autype_for" not in symbols
    assert AUTYPE.QFQ not in {kwargs["autype"]}


def test_does_not_call_chan_service(monkeypatch):
    from WebAPI import chan_service

    def _boom(*args, **kwargs):
        raise AssertionError("板块入口不得调用 chan_service")

    monkeypatch.setattr(chan_service, "get_serialized_chan", _boom, raising=False)
    monkeypatch.setattr(chan_service, "_compute_chan", _boom, raising=False)

    captured: list[dict] = []
    _install_fake_chan(monkeypatch, _default_kl(), captured)
    assert svc.compute_sector_structure("BK0995", "K_DAY", "2024-10-28") is not None

    modules, symbols = _module_imports(svc.__file__)
    assert not any("chan_service" in m for m in modules)
    assert not any("bsp_store" in m for m in modules)
    assert "get_serialized_chan" not in symbols


def test_code_not_normalized(monkeypatch):
    from WebAPI import markets, meta_sync

    def _boom(*args, **kwargs):
        raise AssertionError("板块码不得经过代码归一化")

    monkeypatch.setattr(markets, "normalize_code", _boom, raising=False)
    monkeypatch.setattr(markets, "detect_market", _boom, raising=False)
    monkeypatch.setattr(meta_sync, "normalize_code", _boom, raising=False)

    captured: list[dict] = []
    _install_fake_chan(monkeypatch, _default_kl(), captured)
    svc.compute_sector_structure("BK0995", "K_DAY", "2024-10-28")

    assert captured[0]["code"] == "bk.BK0995"
    assert svc.compute_sector_structure("bk.BK0995", "K_DAY", "2024-10-28") is not None
    assert captured[1]["code"] == "bk.BK0995"

    modules, _ = _module_imports(svc.__file__)
    assert not any(m.endswith("markets") or m.endswith("meta_sync") for m in modules)


# ----------------------------------------------------------------------
# 无数据：失败开放
# ----------------------------------------------------------------------
def test_no_data_returns_none_not_exception(monkeypatch):
    exc = CChanException("最高级别没有获得任何数据", ErrCode.NO_DATA)
    _install_fake_chan(monkeypatch, kl=None, exc=exc)

    assert svc.compute_sector_structure("BK0995", "K_DAY", "2024-10-28") is None


def test_empty_kernel_index_error_also_returns_none(monkeypatch):
    # 内核在空 lst 上实际抛 IndexError（cal_seg_and_zs 取 self.lst[-1]），
    # CChan.load 末尾的 NO_DATA 异常走不到——两种都要吞掉。
    _install_fake_chan(monkeypatch, kl=None, exc=IndexError("list index out of range"))

    assert svc.compute_sector_structure("BK0995", "K_DAY", "2024-10-28") is None


# ----------------------------------------------------------------------
# 契约字段
# ----------------------------------------------------------------------
def test_bsp_and_zs_fields_populated(monkeypatch):
    _install_fake_chan(monkeypatch, _default_kl())

    row = svc.compute_sector_structure("BK0995", "K_DAY", "2024-10-28")

    assert row["sector_code"] == "BK0995"
    assert row["kl_type"] == "K_DAY"
    assert row["trade_date"] == "2024-10-28"
    assert row["has_bsp"] is True
    assert row["bsp_types"] == "2,3a"
    assert row["bsp_is_buy"] is True
    assert row["last_zs_low"] == 95.0
    assert row["last_zs_high"] == 105.0
    assert row["price"] == 103.0

    sj = row["structure_json"]
    assert sj["kline_code"] == "bk.BK0995"
    assert sj["autype"] == "NONE"
    assert sj["bi_count"] == 2
    assert sj["seg_count"] == 1
    assert sj["zs_count"] == 1
    assert sj["last_zs"]["high"] == 105.0
    assert sj["last_bsp"]["types"] == ["2", "3a"]
    assert sj["last_bsp"]["date"] == "2024-10-28"
    assert len(sj["bi"]) == 2


def test_no_bsp_no_zs_leaves_nulls(monkeypatch):
    _install_fake_chan(
        monkeypatch, _FakeKL(bi_list=[], seg_list=[], zs_list=[], bsp_list=[])
    )

    row = svc.compute_sector_structure("BK0995", "K_DAY", "2024-10-28")

    assert row["has_bsp"] is False
    assert row["bsp_types"] is None
    assert row["bsp_is_buy"] is None
    assert row["last_zs_low"] is None
    assert row["last_zs_high"] is None
    assert row["structure_json"]["last_bsp"] is None
    assert row["structure_json"]["last_zs"] is None


def test_trade_date_defaults_to_last_kline_date(monkeypatch):
    _install_fake_chan(monkeypatch, _default_kl())

    row = svc.compute_sector_structure("BK0995", "K_DAY")

    assert row["trade_date"] == "2024-10-28"


def test_trade_date_mismatch_is_rejected_as_lookahead(monkeypatch, caplog):
    """🔴 前视防护：结构按**全量最新历史**算，打上别的日期会让 Phase 4 点查拿到前视数据。

    第二轮 review 7.6 M1 的这个守卫分支此前**没有任何用例覆盖**——所有既有用例
    传的都是与末根 K 线同日的 ``2024-10-28``，把守卫整个删掉后 21 个用例依然
    全绿。本用例钉住「早于 / 晚于末根 K 线」两个方向都必须拒绝。
    """
    _install_fake_chan(monkeypatch, _default_kl())

    with caplog.at_level(logging.WARNING, logger="sector_chan_service"):
        earlier = svc.compute_sector_structure("BK0995", "K_DAY", "2024-10-27")
        later = svc.compute_sector_structure("BK0995", "K_DAY", "2024-10-29")

    assert earlier is None
    assert later is None
    assert "前视" in caplog.text


# ----------------------------------------------------------------------
# 端到端（tmp DuckDB，不触网）：证明 autype=NONE + bk.* 真的读得到
# ----------------------------------------------------------------------
def _write_sector_bars(db_path: str, code: str = "bk.BK0995", n: int = 300):
    rows = []
    for i in range(n):
        day = pd.Timestamp("2024-01-01") + pd.Timedelta(days=i)
        close = 1000.0 + 100 * math.sin(i / 11.0) + 0.8 * i
        open_ = close - 2 * math.sin(i / 3.0)
        rows.append({
            "code": code,
            "kl_type": "K_DAY",
            "autype": "NONE",
            "time_key": day.strftime("%Y-%m-%d 00:00:00"),
            "open": open_,
            "high": max(open_, close) + 3,
            "low": min(open_, close) - 3,
            "close": close,
            "volume": 1000.0,
            "turnover": 1e6,
            "turnover_rate": 0.5,
            "source": "eastmoney",
        })
    with KLineStore(db_path) as s:
        assert s.upsert(pd.DataFrame(rows)) == n


def test_end_to_end_with_tmp_duckdb(tmp_db_path):
    _write_sector_bars(tmp_db_path)
    original = CDuckDB.db_path
    try:
        row = svc.compute_sector_structure("BK0995", "K_DAY", db_path=tmp_db_path)
    finally:
        CDuckDB.db_path = original

    assert row is not None
    assert row["sector_code"] == "BK0995"
    assert row["price"] > 0
    assert row["structure_json"]["autype"] == "NONE"
    assert row["structure_json"]["bi_count"] >= 1
    # 若误用 QFQ，DuckDB 里没有该 autype 的行 → CChan 无数据 → None，
    # 上述断言就会失败；这条用例同时守护复权口径。


def test_no_data_in_tmp_duckdb_returns_none(tmp_db_path):
    # 空库：CChan 抛 CChanException/IndexError，服务返回 None
    original = CDuckDB.db_path
    try:
        row = svc.compute_sector_structure("BK9999", "K_DAY", db_path=tmp_db_path)
    finally:
        CDuckDB.db_path = original

    assert row is None


# ----------------------------------------------------------------------
# PG 落库：写 sector_structure，不写 bsp_index（无 TEST_PG_DSN 时 skip）
# ----------------------------------------------------------------------
@pytest.mark.skipif(not TEST_PG_DSN, reason="需要 TEST_PG_DSN")
def test_structure_persisted_to_sector_structure(pg_conn, monkeypatch):
    use_pg(monkeypatch, store, pg_conn)
    _install_fake_chan(monkeypatch, _default_kl())

    row = svc.compute_and_persist_sector_structure("BK0995", "K_DAY", "2024-10-28")
    assert row is not None

    with pg_conn.cursor() as cur:
        cur.execute(
            "SELECT sector_code, kl_type, trade_date, has_bsp, bsp_types, "
            "bsp_is_buy, last_zs_high, last_zs_low, price, structure_json "
            "FROM sector_structure"
        )
        got = cur.fetchall()

    assert len(got) == 1
    (sector_code, kl_type, trade_date, has_bsp, bsp_types, bsp_is_buy,
     last_zs_high, last_zs_low, price, structure_json) = got[0]
    assert sector_code == "BK0995"
    assert kl_type == "K_DAY"
    assert trade_date.isoformat() == "2024-10-28"
    assert has_bsp is True
    assert bsp_types == "2,3a"
    assert bsp_is_buy is True
    assert last_zs_high == 105.0
    assert last_zs_low == 95.0
    assert price == 103.0
    assert structure_json["bi_count"] == 2


@pytest.mark.skipif(not TEST_PG_DSN, reason="需要 TEST_PG_DSN")
def test_does_not_write_bsp_index(pg_conn, monkeypatch):
    use_pg(monkeypatch, store, pg_conn)
    _install_fake_chan(monkeypatch, _default_kl())

    assert svc.compute_and_persist_sector_structure(
        "BK0995", "K_DAY", "2024-10-28"
    ) is not None

    with pg_conn.cursor() as cur:
        # 板块结构链路不应创建/写入个股买卖点索引表
        cur.execute("SELECT to_regclass('bsp_index')")
        assert cur.fetchone()[0] is None


# ----------------------------------------------------------------------
# 内核不可改
# ----------------------------------------------------------------------
def test_no_kernel_modification():
    """开发期护栏：7.6 的实现不应顺手改缠论内核。

    局限（第二轮 review Minor 5）：它只看**工作区**状态，对已提交的内核改动
    无效，且任何无关的 ``ChanAnalyse/`` 未提交改动都会让它红。作为「开发时
    不要边做边改内核」的提醒保留；真正的内核回归由 `ChanAnalyse` 自身的测试
    覆盖。
    """
    out = subprocess.run(
        ["git", "status", "--porcelain", "--", "ChanAnalyse"],
        cwd=_REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    assert out.stdout.strip() == "", f"ChanAnalyse/ 不应被修改: {out.stdout}"
