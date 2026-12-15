# -*- coding: utf-8 -*-
"""灌数脚本 source 参数化测试（不触网）。

覆盖：
1. ``--source mairui`` → ``CMairui``，``--source baostock`` → ``CBaoStock``（备份源仍可用）；
2. 指数分钟线前置剔除按源区分：麦蕊支持（不剔除），BaoStock 保持剔除
   （``iter_ingest_jobs`` 与 ``main`` 两层）；
3. ``NON_RETRYABLE_MARKERS`` 按源区分：BaoStock 的「指数无分钟」不作用于麦蕊；
4. ``--autype`` 缺省按级别取值（分钟级 ``NONE``、日线及以上 ``QFQ``），显式指定则尊重；
5. ``ingest_config.*.json`` 的 ``source`` 字段生效，``--source`` 覆盖配置。
"""

from __future__ import annotations

import importlib.util
import json
import logging
import sys
import threading
import types
from pathlib import Path

import pytest

from ChanAnalyse.Common.CEnum import AUTYPE, KL_TYPE
from ChanAnalyse.Common.CTime import CTime
from ChanAnalyse.DataAPI.IngestUtil import iter_ingest_jobs
from ChanAnalyse.DataAPI.MairuiAPI import CMairui
from ChanAnalyse.DataAPI.mairui_client import MairuiClient, MairuiError

ROOT = Path(__file__).resolve().parents[2]
LICENCE = "TEST-LICENCE-FAKE-0000"


def load_download_kl():
    """按文件路径加载 Data/download_kl.py（它不在包里，不能直接 import）。"""
    path = ROOT / "Data" / "download_kl.py"
    spec = importlib.util.spec_from_file_location("download_kl", path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["download_kl"] = mod
    spec.loader.exec_module(mod)
    return mod


class FakeStore:
    """``main`` 里 KLineStore(...) 的最小替身（上下文管理器）。"""

    def __init__(self, *args, **kwargs):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


@pytest.fixture
def dk(monkeypatch):
    """加载 download_kl，并把 main 的副作用（写库/PG/日历）全部换成轻量替身。"""
    mod = load_download_kl()
    monkeypatch.setattr(mod, "KLineStore", FakeStore)
    monkeypatch.setattr(mod, "get_calendar", lambda: None)
    monkeypatch.setattr(mod, "sync_pg_stock_master", lambda *a, **kw: None)
    return mod


# ---------------------------------------------------------------- 源分派
def test_source_mairui_uses_cmairui(monkeypatch):
    from ChanAnalyse.DataAPI import MairuiAPI

    used = []
    sentinel = [object()]

    def fake_get(self):
        used.append(self)
        return iter(sentinel)

    monkeypatch.setattr(MairuiAPI.CMairui, "get_kl_data", fake_get)

    mod = load_download_kl()
    out = mod.fetch_klus(
        "mairui", "sz.000001", KL_TYPE.K_DAY, AUTYPE.QFQ, "2024-01-01", "2024-01-31"
    )

    assert out == sentinel
    assert len(used) == 1
    api = used[0]
    assert api.code == "sz.000001"
    assert api.k_type is KL_TYPE.K_DAY
    assert api.autype is AUTYPE.QFQ
    assert api.begin_date == "2024-01-01"
    assert api.end_date == "2024-01-31"


def test_source_baostock_still_works(monkeypatch):
    from ChanAnalyse.DataAPI import BaoStockAPI

    captured = {}

    class FakeBaoStock:
        def __init__(self, **kwargs):
            captured.update(kwargs)

        def get_kl_data(self):
            return iter(["k1", "k2"])

    monkeypatch.setattr(BaoStockAPI, "CBaoStock", FakeBaoStock)

    mod = load_download_kl()
    out = mod.fetch_klus(
        "baostock", "sz.000001", KL_TYPE.K_DAY, AUTYPE.QFQ, "2024-01-01", "2024-01-31"
    )

    assert out == ["k1", "k2"]
    assert captured["code"] == "sz.000001"
    assert captured["k_type"] is KL_TYPE.K_DAY
    assert captured["autype"] is AUTYPE.QFQ
    # 灌数仍按 min/max 修正 BaoStock 的脏 OHLC
    assert captured["repair_bad_ohlc"] is True


def test_unknown_source_rejected():
    mod = load_download_kl()
    with pytest.raises(ValueError):
        mod.fetch_klus(
            "sina", "sz.000001", KL_TYPE.K_DAY, AUTYPE.QFQ, "2024-01-01", "2024-01-31"
        )


# ---------------------------------------------------------------- 指数分钟剔除以源区分
def test_index_minute_not_skipped_for_mairui(dk, monkeypatch):
    cfg = {
        "source": "mairui",
        "stocks": [{"code": "sh.000001", "kl_types": ["K_DAY", "K_5M"]}],
    }
    jobs = list(iter_ingest_jobs(cfg))
    assert [(c, kt.name) for c, kt, _ in jobs] == [
        ("sh.000001", "K_DAY"),
        ("sh.000001", "K_5M"),
    ]

    called = []
    monkeypatch.setattr(dk, "ingest", lambda *a, **kw: called.append(a) or 0)
    rc = dk.main(["--source", "mairui", "--code", "sh.000001", "--kl-type", "K_5M"])

    assert rc == 0
    assert len(called) == 1  # 麦蕊支持指数分钟：照常请求，不前置退出


def test_index_minute_still_skipped_for_baostock(dk, monkeypatch):
    cfg = {
        "source": "baostock",
        "stocks": [{"code": "sh.000001", "kl_types": ["K_DAY", "K_5M"]}],
    }
    jobs = list(iter_ingest_jobs(cfg))
    assert [(c, kt.name) for c, kt, _ in jobs] == [("sh.000001", "K_DAY")]

    called = []
    monkeypatch.setattr(dk, "ingest", lambda *a, **kw: called.append(a) or 0)
    rc = dk.main(["--source", "baostock", "--code", "sh.000001", "--kl-type", "K_5M"])

    assert rc == 0
    assert called == []  # BaoStock 指数无分钟：前置跳过、不请求接口


# ---------------------------------------------------------------- 不可重试错误按源区分
def test_non_retryable_markers_are_source_specific(dk, monkeypatch):
    bao = dk.non_retryable_markers("baostock")
    mai = dk.non_retryable_markers("mairui")
    assert any("指数是没有分钟级别数据" in m for m in bao)
    assert not any("指数是没有分钟级别数据" in m for m in mai)

    attempts = []
    sleeps = []

    def fake_fetch_klus(source, *args, **kwargs):
        attempts.append(source)
        raise RuntimeError("指数是没有分钟级别数据")

    monkeypatch.setattr(dk, "fetch_klus", fake_fetch_klus)
    monkeypatch.setattr(dk, "relogin_for", lambda *a, **kw: None)
    monkeypatch.setattr(dk.time, "sleep", lambda s: sleeps.append(s))

    # 同样一句话：baostock 视为不可重试（只尝试 1 次）
    with pytest.raises(RuntimeError):
        dk.fetch_with_retry(
            "sh.000001", KL_TYPE.K_5M, AUTYPE.QFQ, "2024-01-01", "2024-01-02",
            source="baostock", retries=2,
        )
    assert len(attempts) == 1

    # 麦蕊没有该语义：照常退避重试（1 + retries 次）
    attempts.clear()
    with pytest.raises(RuntimeError):
        dk.fetch_with_retry(
            "sh.000001", KL_TYPE.K_5M, AUTYPE.QFQ, "2024-01-01", "2024-01-02",
            source="mairui", retries=2,
        )
    assert len(attempts) == 3
    assert len(sleeps) == 2


# ---------------------------------------------------------------- --autype 缺省
def _captured_autypes(dk, monkeypatch, argv):
    captured = []
    monkeypatch.setattr(
        dk, "ingest", lambda code, kt, au, store, **kw: captured.append(au) or 0
    )
    assert dk.main(argv) == 0
    return captured


def test_cli_autype_defaults_none_for_minute(dk, monkeypatch):
    captured = _captured_autypes(
        dk, monkeypatch, ["--code", "sz.000001", "--kl-type", "K_5M"]
    )
    assert captured == [AUTYPE.NONE]


def test_cli_autype_defaults_qfq_for_daily(dk, monkeypatch):
    captured = _captured_autypes(
        dk, monkeypatch, ["--code", "sz.000001", "--kl-type", "K_DAY"]
    )
    assert captured == [AUTYPE.QFQ]


def test_cli_autype_explicit_is_respected(dk, monkeypatch):
    captured = _captured_autypes(
        dk, monkeypatch, ["--code", "sz.000001", "--kl-type", "K_5M", "--autype", "QFQ"]
    )
    assert captured == [AUTYPE.QFQ]


# ---------------------------------------------------------------- 区间重刷空结果
class RecordingStore:
    """记录 delete/upsert 的 ingest 存储替身。"""

    def __init__(self):
        self.deleted = []
        self.upserted = 0

    def max_time_key(self, *args):
        return None

    def min_time_key(self, *args):
        return "2024-01-01 00:00:00"

    def delete(self, *args):
        self.deleted.append(args)
        return 5

    def upsert(self, df):
        self.upserted += len(df)


def _ingest_empty_refresh(dk, monkeypatch, source):
    monkeypatch.setattr(dk, "fetch_with_retry", lambda *a, **kw: [])
    store = RecordingStore()
    n = dk.ingest(
        "sz.000001", KL_TYPE.K_DAY, AUTYPE.QFQ, store,
        begin="2024-01-02", end="2024-01-03", manage_auth=False, source=source,
    )
    return n, store


def test_mairui_empty_refresh_keeps_local_rows(dk, monkeypatch):
    """麦蕊失败开放返回空：区间重刷不能把「空」当无数据删掉本地历史。"""
    n, store = _ingest_empty_refresh(dk, monkeypatch, "mairui")
    assert n == 0
    assert store.deleted == []


def test_baostock_empty_refresh_still_mirrors(dk, monkeypatch):
    """BaoStock 空结果表示数据源确实无数据：保持镜像语义（删除本地旧行）。"""
    n, store = _ingest_empty_refresh(dk, monkeypatch, "baostock")
    assert n == 0
    assert len(store.deleted) == 1


# ---------------------------------------------------------------- 配置文件 source
def test_config_source_field_and_cli_override(dk, monkeypatch, tmp_path):
    seen = []
    monkeypatch.setattr(
        dk, "ingest_from_config", lambda cfg: seen.append(cfg["source"]) or {}
    )
    path = tmp_path / "ingest.json"

    def write_cfg(**extra):
        cfg = {"stocks": [{"code": "sz.000001", "kl_types": ["K_DAY"]}]}
        cfg.update(extra)
        path.write_text(json.dumps(cfg), encoding="utf-8")

    # 配置未写 source：命令行缺省 mairui
    write_cfg()
    assert dk.main(["--config", str(path)]) == 0
    assert seen[-1] == "mairui"

    # 配置写 source：按配置走（BaoStock 备份源）
    write_cfg(source="baostock")
    assert dk.main(["--config", str(path)]) == 0
    assert seen[-1] == "baostock"

    # 命令行 --source 覆盖配置
    assert dk.main(["--config", str(path), "--source", "mairui"]) == 0
    assert seen[-1] == "mairui"


# ---------------------------------------------------------------- 重试走真实适配器
def test_fetch_with_retry_retries_mairui_transport_error(dk, monkeypatch):
    """MairuiError(retryable=True) 必须真的进入外层退避重试（不是死代码）。"""
    monkeypatch.setenv("MAIRUI_LICENCE", LICENCE)
    attempts = []

    def boom(self, path, params=None, *, pro=False):
        attempts.append(path)
        raise MairuiError("麦蕊接口错误：code=503 retryable=True", code=503, retryable=True)

    monkeypatch.setattr(MairuiClient, "get", boom)
    sleeps = []
    relogins = []
    monkeypatch.setattr(dk.time, "sleep", lambda s: sleeps.append(s))
    monkeypatch.setattr(dk, "relogin_for", lambda source, reason: relogins.append(source))

    try:
        with pytest.raises(MairuiError):
            dk.fetch_with_retry(
                "sz.000001", KL_TYPE.K_DAY, AUTYPE.QFQ, "2024-01-01", "2024-01-31",
                source="mairui", retries=2,
            )
    finally:
        CMairui.do_close()

    assert len(attempts) == 3          # 1 次首发 + 2 次重试
    assert sleeps == [5.0, 10.0]       # BACKOFF_BASE 指数退避
    assert relogins == ["mairui", "mairui"]


def test_fetch_with_retry_does_not_retry_mairui_permanent_error(dk, monkeypatch):
    """MairuiError(retryable=False)（证书/未开通等）不应退避重试。"""
    monkeypatch.setenv("MAIRUI_LICENCE", LICENCE)
    attempts = []

    def boom(self, path, params=None, *, pro=False):
        attempts.append(path)
        raise MairuiError("麦蕊接口错误：code=107 retryable=False", code=107, retryable=False)

    monkeypatch.setattr(MairuiClient, "get", boom)
    sleeps = []
    monkeypatch.setattr(dk.time, "sleep", lambda s: sleeps.append(s))
    monkeypatch.setattr(
        dk, "relogin_for", lambda *a, **kw: pytest.fail("永久错误不应重连")
    )

    try:
        with pytest.raises(MairuiError):
            dk.fetch_with_retry(
                "sz.000001", KL_TYPE.K_DAY, AUTYPE.QFQ, "2024-01-01", "2024-01-31",
                source="mairui", retries=3,
            )
    finally:
        CMairui.do_close()

    assert len(attempts) == 1
    assert sleeps == []


# ---------------------------------------------------------------- --full 防误删
def _fake_klu(day=2):
    return types.SimpleNamespace(
        time=CTime(2024, 1, day, 0, 0, auto=True),
        open=1.0, high=2.0, low=0.5, close=1.5,
        trade_info=types.SimpleNamespace(metric={}),
    )


def test_full_mairui_empty_keeps_old_rows(dk, monkeypatch):
    """--full + mairui 拉不到任何数据时不得先清空：旧历史必须原样保留。"""
    monkeypatch.setattr(dk, "fetch_with_retry", lambda *a, **kw: [])
    store = RecordingStore()
    n = dk.ingest(
        "sz.000001", KL_TYPE.K_DAY, AUTYPE.QFQ, store,
        full=True, manage_auth=False, source="mairui",
    )
    assert n == 0
    assert store.deleted == []
    assert store.upserted == 0


def test_full_mairui_clears_after_first_successful_chunk(dk, monkeypatch):
    """--full + mairui：首个成功分块到达后才清空，且随后写入。"""
    monkeypatch.setattr(dk, "fetch_with_retry", lambda *a, **kw: [_fake_klu()])
    store = RecordingStore()
    n = dk.ingest(
        "sz.000001", KL_TYPE.K_DAY, AUTYPE.QFQ, store,
        full=True, manage_auth=False, source="mairui",
    )
    assert n == 1
    assert store.deleted == [("sz.000001", "K_DAY", "QFQ")]  # 全表清空（无区间参数）
    assert store.upserted == 1


def test_full_mairui_empty_chunk_after_clear_warns_and_counts(dk, monkeypatch, caplog):
    """I-2：首块清空后后续分块为空 → 必须 warning，stats 记录 empty_chunks。"""
    chunks = iter([[_fake_klu()], []])
    monkeypatch.setattr(dk, "fetch_with_retry", lambda *a, **kw: next(chunks))
    store = RecordingStore()
    stats = {}

    with caplog.at_level(logging.WARNING, logger="download_kl"):
        n = dk.ingest(
            "sz.000001", KL_TYPE.K_DAY, AUTYPE.QFQ, store,
            full=True, begin="2024-01-01", end="2024-01-04", chunk_days=2,
            manage_auth=False, source="mairui", stats=stats,
        )

    assert n == 1
    assert store.deleted[0] == ("sz.000001", "K_DAY", "QFQ")  # 首块后清空
    assert stats["empty_chunks"] == 1
    assert stats["post_clear_failed_chunks"] == 0
    messages = [r.getMessage() for r in caplog.records]
    assert any("返回空结果" in m and "首块清空" in m for m in messages), messages
    assert any("汇总" in m and "1 个分块返回空" in m for m in messages), messages


def test_full_mairui_failed_chunk_after_clear_logs_error(dk, monkeypatch, caplog):
    """I-2：首块清空后分块拉取失败 → error 日志（异常仍上抛，由批量层统计）。"""
    state = {"n": 0}

    def _fetch(*a, **kw):
        state["n"] += 1
        if state["n"] == 1:
            return [_fake_klu()]
        raise RuntimeError("network down")

    monkeypatch.setattr(dk, "fetch_with_retry", _fetch)
    store = RecordingStore()

    with caplog.at_level(logging.ERROR, logger="download_kl"):
        with pytest.raises(RuntimeError):
            dk.ingest(
                "sz.000001", KL_TYPE.K_DAY, AUTYPE.QFQ, store,
                full=True, begin="2024-01-01", end="2024-01-04", chunk_days=2,
                manage_auth=False, source="mairui",
            )

    assert any("清空后中断" in r.getMessage() for r in caplog.records)


# ------------------------------------------------- I-5：内层重试不叠加
class _ServiceUnavailableSession:
    """每次请求都返回 503 并记录调用次数（不触网）。"""

    def __init__(self):
        self.calls = 0

    def get(self, url, **kwargs):
        self.calls += 1

        class _Resp:
            status_code = 503
            text = "Service Unavailable"

            def json(self):
                raise ValueError("not json")

        return _Resp()


def test_mairui_chunk_requests_bounded_by_outer_retries(dk, monkeypatch):
    """I-5：mairui 单分块最坏请求数 = 外层 retries+1（内层 0），绝不再 ×4。"""
    from ChanAnalyse.DataAPI import mairui_client
    from ChanAnalyse.DataAPI.MairuiAPI import CMairui

    monkeypatch.setenv("MAIRUI_LICENCE", LICENCE)
    session = _ServiceUnavailableSession()
    monkeypatch.setattr(mairui_client.requests, "Session", lambda: session)
    monkeypatch.setattr(dk.time, "sleep", lambda s: None)
    monkeypatch.setattr(mairui_client, "_sleep", lambda s: None)
    monkeypatch.setattr(dk, "relogin_for", lambda source, reason: None)

    CMairui.do_close()
    try:
        with pytest.raises(MairuiError):
            dk.fetch_with_retry(
                "sz.000001", KL_TYPE.K_DAY, AUTYPE.QFQ, "2024-01-01", "2024-01-31",
                source="mairui", retries=3,
            )
        assert CMairui._client is not None and CMairui._client.retries == 0
    finally:
        CMairui.do_close()

    assert session.calls == 4  # 1 次首发 + 3 次外层重试


def test_relogin_mairui_reuses_client_when_licence_unchanged(dk, monkeypatch):
    """I-5：证书未变时 relogin 不重建客户端（避免重置限速状态）。"""
    from ChanAnalyse.DataAPI.MairuiAPI import CMairui

    monkeypatch.setenv("MAIRUI_LICENCE", LICENCE)
    CMairui.do_close()
    try:
        client = CMairui._client_for()
        dk.relogin_mairui("test")
        assert CMairui._client is client
    finally:
        CMairui.do_close()


def test_full_baostock_still_clears_upfront(dk, monkeypatch):
    """BaoStock 的既有 --full 语义保持不变：入口先清空。"""
    monkeypatch.setattr(dk, "fetch_with_retry", lambda *a, **kw: [])
    store = RecordingStore()
    n = dk.ingest(
        "sz.000001", KL_TYPE.K_DAY, AUTYPE.QFQ, store,
        full=True, manage_auth=False, source="baostock",
    )
    assert n == 0
    assert store.deleted == [("sz.000001", "K_DAY", "QFQ")]


# ---------------------------------------------------------------- 落库行带 source
class _CapturingStore(RecordingStore):
    """在 RecordingStore 基础上保留最后一次 upsert 的 DataFrame。"""

    def __init__(self):
        super().__init__()
        self.df = None

    def upsert(self, df):
        self.df = df
        super().upsert(df)


def test_ingest_writes_source_into_rows(dk, monkeypatch):
    """落库行必须带 source（T10 验收：日线 source='mairui'，不能只按源取数而落 NULL）。"""
    monkeypatch.setattr(dk, "fetch_with_retry", lambda *a, **kw: [_fake_klu()])
    store = _CapturingStore()
    n = dk.ingest(
        "sz.000001", KL_TYPE.K_DAY, AUTYPE.QFQ, store,
        begin="2024-01-02", end="2024-01-02", manage_auth=False, source="mairui",
    )

    assert n == 1
    assert store.df["source"].tolist() == ["mairui"]


# ---------------------------------------------------------------- 指数分钟显式覆盖
def test_include_index_intraday_override():
    bao_cfg = {
        "source": "baostock",
        "stocks": [{"code": "sh.000001", "kl_types": ["K_DAY", "K_5M"]}],
    }
    mai_cfg = {
        "source": "mairui",
        "stocks": [{"code": "sh.000001", "kl_types": ["K_DAY", "K_5M"]}],
    }

    # None（缺省）：按源判定
    assert [kt.name for _, kt, _ in iter_ingest_jobs(bao_cfg)] == ["K_DAY"]
    assert [kt.name for _, kt, _ in iter_ingest_jobs(mai_cfg)] == ["K_DAY", "K_5M"]

    # 显式覆盖：与源无关
    assert [
        kt.name for _, kt, _ in iter_ingest_jobs(bao_cfg, include_index_intraday=True)
    ] == ["K_DAY", "K_5M"]
    assert [
        kt.name for _, kt, _ in iter_ingest_jobs(mai_cfg, include_index_intraday=False)
    ] == ["K_DAY"]


# ---------------------------------------------------------------- 并发批量拉取
def test_ingest_from_config_mairui_runs_jobs_concurrently(dk, monkeypatch):
    """workers>1 时多个（股票×级别×复权）任务必须同时在拉取，而不是串行排队。"""
    job_count = 4
    barrier = threading.Barrier(job_count, timeout=1)

    monkeypatch.setattr(dk, "init_source", lambda *a, **kw: None)
    monkeypatch.setattr(dk, "time", types.SimpleNamespace(sleep=lambda s: None))

    def fake_ingest(code, kt, au, store, **kw):
        barrier.wait()
        return 1

    monkeypatch.setattr(dk, "ingest", fake_ingest)
    cfg = {
        "source": "mairui",
        "workers": job_count,
        "max_consecutive_failures": 100,
        "stocks": [
            {"code": f"sz.{i:06d}", "kl_types": ["K_DAY"]}
            for i in range(1, job_count + 1)
        ],
    }

    results = dk.ingest_from_config(cfg)

    assert len(results) == job_count
    assert {r["status"] for r in results.values()} == {"ok"}


def test_mairui_config_ignores_per_job_request_interval(dk, monkeypatch):
    """麦蕊由客户端统一限速，不再给每个任务额外 sleep（否则并发吞吐被腰斩）。"""
    seen: list = []
    monkeypatch.setattr(dk, "init_source", lambda *a, **kw: None)
    monkeypatch.setattr(
        dk, "ingest", lambda code, kt, au, store, **kw: seen.append(kw.get("sleep")) or 0
    )
    cfg = {
        "source": "mairui",
        "workers": 1,
        "request_interval_seconds": 0.5,
        "stocks": [{"code": "sz.000001", "kl_types": ["K_DAY"]}],
    }

    dk.ingest_from_config(cfg)

    assert seen == [0.0]


def test_init_source_passes_max_qps_to_shared_client(dk, monkeypatch):
    """CLI/配置的 max_qps 必须真正传到 CMairui 共享客户端。"""
    monkeypatch.setenv("MAIRUI_LICENCE", LICENCE)
    CMairui.do_close()
    try:
        dk.init_source("mairui", max_qps=12.5)
        assert CMairui._client_for().max_qps == 12.5
    finally:
        CMairui.do_close()


def test_cli_workers_and_max_qps_override(dk, monkeypatch, tmp_path):
    seen: list = []
    monkeypatch.setattr(
        dk, "ingest_from_config", lambda cfg: seen.append(cfg) or {}
    )
    path = tmp_path / "ingest.json"
    path.write_text(
        json.dumps(
            {
                "source": "mairui",
                "workers": 2,
                "max_qps": 10,
                "stocks": [{"code": "sz.000001", "kl_types": ["K_DAY"]}],
            }
        ),
        encoding="utf-8",
    )

    assert dk.main(
        ["--config", str(path), "--workers", "8", "--max-qps", "50"]
    ) == 0
    assert seen[-1]["workers"] == 8
    assert seen[-1]["max_qps"] == pytest.approx(50.0)
