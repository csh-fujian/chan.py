"""手动灌数（Task 2）：build_ingest_config 指定代码、run_kl_ingest 参数透传。

子进程用替身，不触网；DuckDB 代码表用 monkeypatch 替身，临时 JSON 真实落盘
并断言清理。
"""

from __future__ import annotations

import json
import os
import subprocess

from WebAPI.tasks import eod


def _read_config(path: str) -> dict:
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def _fake_run_factory(captured: dict, returncode: int = 0):
    def fake_run(cmd, **kwargs):
        captured["cmd"] = cmd
        captured["path"] = cmd[3]
        captured["config"] = _read_config(cmd[3])
        return subprocess.CompletedProcess(cmd, returncode, "ok", "")

    return fake_run


def _no_full_list():
    raise AssertionError("指定代码时不应读取 DuckDB 全量代码")


# ---------------------------------------------------------------- build_ingest_config


def test_build_ingest_config_with_codes_writes_temp_json(monkeypatch):
    """非空 codes → 只含这些代码的临时 JSON（K_DAY/QFQ + 同一限频键）。"""
    monkeypatch.setattr(eod, "_db_path", lambda: "C:/tmp/kl_store.duckdb")
    monkeypatch.setattr(eod, "_list_daily_codes", _no_full_list)

    path = eod.build_ingest_config(["sh.600000", "sz.000001"])

    try:
        assert os.path.exists(path)
        config = _read_config(path)
    finally:
        os.unlink(path)

    assert config["db_path"] == "C:/tmp/kl_store.duckdb"
    assert config["stocks"] == [
        {"code": "sh.600000", "kl_types": ["K_DAY"], "autypes": ["QFQ"]},
        {"code": "sz.000001", "kl_types": ["K_DAY"], "autypes": ["QFQ"]},
    ]
    for key in (
        "poll_interval_seconds",
        "trading_sessions",
        "request_interval_seconds",
        "retry_attempts",
        "max_consecutive_failures",
        "defaults",
    ):
        assert key in config


def test_build_ingest_config_none_uses_full_duckdb_list(monkeypatch):
    """codes 为 None → 沿用 DuckDB 现有 K_DAY/QFQ 全量代码。"""
    monkeypatch.setattr(eod, "_db_path", lambda: "db.duckdb")
    monkeypatch.setattr(
        eod, "_list_daily_codes", lambda: ["sh.600000", "sz.000001"]
    )

    path = eod.build_ingest_config()

    try:
        config = _read_config(path)
    finally:
        os.unlink(path)

    assert [s["code"] for s in config["stocks"]] == ["sh.600000", "sz.000001"]


# ---------------------------------------------------------------- run_kl_ingest


def test_run_kl_ingest_honors_codes_param(monkeypatch):
    """传入 codes 时只为这些代码建临时配置，不读取全量代码。"""
    captured: dict = {}
    monkeypatch.setattr(eod, "KL_INGEST_CONFIG", "")
    monkeypatch.setattr(eod, "_db_path", lambda: "db.duckdb")
    monkeypatch.setattr(eod, "_list_daily_codes", _no_full_list)
    monkeypatch.setattr(eod.subprocess, "run", _fake_run_factory(captured))

    result = eod.run_kl_ingest(0, codes=["sz.000001"])

    assert result["returncode"] == 0
    assert [s["code"] for s in captured["config"]["stocks"]] == ["sz.000001"]
    # 临时配置必须删除
    assert not os.path.exists(captured["path"])


def test_run_kl_ingest_without_codes_uses_full_list(monkeypatch):
    captured: dict = {}
    monkeypatch.setattr(eod, "KL_INGEST_CONFIG", "")
    monkeypatch.setattr(eod, "_db_path", lambda: "db.duckdb")
    monkeypatch.setattr(
        eod, "_list_daily_codes", lambda: ["sh.600000", "sz.000001"]
    )
    monkeypatch.setattr(eod.subprocess, "run", _fake_run_factory(captured))

    result = eod.run_kl_ingest(0)

    assert result["returncode"] == 0
    assert [s["code"] for s in captured["config"]["stocks"]] == [
        "sh.600000",
        "sz.000001",
    ]
    assert not os.path.exists(captured["path"])


def test_run_kl_ingest_empty_codes_falls_back_to_full_list(monkeypatch):
    """空列表按「全量」处理（前端未填代码的默认行为）。"""
    captured: dict = {}
    monkeypatch.setattr(eod, "KL_INGEST_CONFIG", "")
    monkeypatch.setattr(eod, "_db_path", lambda: "db.duckdb")
    monkeypatch.setattr(eod, "_list_daily_codes", lambda: ["sh.600000"])
    monkeypatch.setattr(eod.subprocess, "run", _fake_run_factory(captured))

    result = eod.run_kl_ingest(0, codes=[])

    assert result["returncode"] == 0
    assert [s["code"] for s in captured["config"]["stocks"]] == ["sh.600000"]


def test_run_kl_ingest_explicit_codes_skip_pg_readback(monkeypatch):
    """显式 codes（路由闭包传入）优先于 task_run 回读；PG 抖动不影响子集。"""
    captured: dict = {}
    monkeypatch.setattr(eod, "KL_INGEST_CONFIG", "")
    monkeypatch.setattr(eod, "_db_path", lambda: "db.duckdb")
    monkeypatch.setattr(eod, "_list_daily_codes", _no_full_list)
    monkeypatch.setattr(
        eod.task_store,
        "get_run",
        lambda rid: (_ for _ in ()).throw(AssertionError("不应回读 task_run")),
    )
    monkeypatch.setattr(eod.subprocess, "run", _fake_run_factory(captured))

    result = eod.run_kl_ingest(3, codes=["sz.000001"])

    assert result["returncode"] == 0
    assert [s["code"] for s in captured["config"]["stocks"]] == ["sz.000001"]
    assert not os.path.exists(captured["path"])


def test_run_kl_ingest_reads_codes_from_task_params(monkeypatch):
    """路由以 params={"codes": [...]} 提交，任务函数从 task_run 读取。"""
    captured: dict = {}
    monkeypatch.setattr(eod, "KL_INGEST_CONFIG", "")
    monkeypatch.setattr(eod, "_db_path", lambda: "db.duckdb")
    monkeypatch.setattr(eod, "_list_daily_codes", _no_full_list)
    monkeypatch.setattr(
        eod.task_store,
        "get_run",
        lambda rid: {"id": rid, "params": {"codes": ["sh.600000", "sz.000001"]}},
    )
    monkeypatch.setattr(eod.subprocess, "run", _fake_run_factory(captured))

    result = eod.run_kl_ingest(12)

    assert result["returncode"] == 0
    assert [s["code"] for s in captured["config"]["stocks"]] == [
        "sh.600000",
        "sz.000001",
    ]
    assert not os.path.exists(captured["path"])


def test_run_kl_ingest_empty_task_params_uses_full_list(monkeypatch):
    """params 中 codes 为空 → 按全量处理（前端未填代码）。"""
    captured: dict = {}
    monkeypatch.setattr(eod, "KL_INGEST_CONFIG", "")
    monkeypatch.setattr(eod, "_db_path", lambda: "db.duckdb")
    monkeypatch.setattr(eod, "_list_daily_codes", lambda: ["sz.000001"])
    monkeypatch.setattr(
        eod.task_store, "get_run", lambda rid: {"id": rid, "params": {"codes": []}}
    )
    monkeypatch.setattr(eod.subprocess, "run", _fake_run_factory(captured))

    result = eod.run_kl_ingest(12)

    assert result["returncode"] == 0
    assert [s["code"] for s in captured["config"]["stocks"]] == ["sz.000001"]


def test_run_kl_ingest_explicit_config_ignores_codes(monkeypatch):
    """配置了 KL_INGEST_CONFIG 时仍以该文件为准（手动灌数不改该语义）。"""
    calls: list = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, "ok", "")

    monkeypatch.setattr(eod, "KL_INGEST_CONFIG", "Data/ingest_config.example.json")
    monkeypatch.setattr(eod, "_list_daily_codes", _no_full_list)
    monkeypatch.setattr(eod.subprocess, "run", fake_run)

    result = eod.run_kl_ingest(0, codes=["sz.000001"])

    assert result["returncode"] == 0
    assert calls[0][1:] == [
        "Data/download_kl.py",
        "--config",
        "Data/ingest_config.example.json",
    ]
