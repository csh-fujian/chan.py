"""日终链路契约：自动灌数、日线水位门与顺序链路的失败隔离（不触网、不起子进程）。

子进程用 monkeypatch 替身；DuckDB 用临时文件（真实只读查询规则由
``_list_daily_codes`` 一条测试覆盖）。
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
from datetime import date
from pathlib import Path

import pytest

from WebAPI.tasks import eod


# ---------------------------------------------------------------- 工具


def _fake_run_factory(calls: list, returncode: int = 0, stdout="ok", stderr=""):
    def fake_run(*args, **kwargs):
        calls.append((args, kwargs))
        return subprocess.CompletedProcess(args[0], returncode, stdout, stderr)

    return fake_run


# ---------------------------------------------------------------- 灌数


def test_run_kl_ingest_unconfigured_builds_temp_config(monkeypatch):
    """未配置 KL_INGEST_CONFIG → 从 DuckDB 代码表生成临时配置并清理。"""
    captured: dict = {}

    def fake_run(cmd, **kwargs):
        path = cmd[3]
        captured["cmd"] = cmd
        captured["kwargs"] = kwargs
        captured["path"] = path
        captured["existed_during"] = os.path.exists(path)
        with open(path, "r", encoding="utf-8") as f:
            captured["config"] = json.load(f)
        return subprocess.CompletedProcess(cmd, 0, "ok", "")

    monkeypatch.setattr(eod, "KL_INGEST_CONFIG", "")
    monkeypatch.setattr(eod, "_list_daily_codes", lambda: ["sh.600000", "sz.000001"])
    monkeypatch.setattr(
        eod, "_db_path", lambda: "C:/tmp/kl_store.duckdb"
    )
    monkeypatch.setattr(eod.subprocess, "run", fake_run)

    result = eod.run_kl_ingest(0)

    assert result == {"returncode": 0, "stdout_tail": "ok", "stderr_tail": ""}
    assert captured["existed_during"] is True
    config = captured["config"]
    assert config["db_path"] == "C:/tmp/kl_store.duckdb"
    assert config["stocks"] == [
        {"code": "sh.600000", "kl_types": ["K_DAY"], "autypes": ["QFQ"]},
        {"code": "sz.000001", "kl_types": ["K_DAY"], "autypes": ["QFQ"]},
    ]
    # 例配置的限频/会话键齐备，ingest_from_config 才能按同一口径节流
    for key in (
        "poll_interval_seconds",
        "trading_sessions",
        "request_interval_seconds",
        "retry_attempts",
        "max_consecutive_failures",
        "defaults",
    ):
        assert key in config
    # 临时配置必须删除（即使脚本已执行完）
    assert not os.path.exists(captured["path"])
    # argv 与子进程契约
    assert captured["cmd"][1:] == ["Data/download_kl.py", "--config", captured["path"]]
    assert captured["kwargs"]["cwd"] == str(eod.REPO_ROOT)
    assert captured["kwargs"]["capture_output"] is True
    assert captured["kwargs"]["text"] is True
    assert captured["kwargs"]["timeout"] == eod.KL_INGEST_TIMEOUT_SECONDS
    # 子进程必须继承环境并把仓库根放进 PYTHONPATH（否则 import 不到 ChanAnalyse）
    assert str(eod.REPO_ROOT) in captured["kwargs"]["env"]["PYTHONPATH"].split(
        os.pathsep
    )
    assert captured["kwargs"]["encoding"] == "utf-8"
    assert captured["kwargs"]["errors"] == "replace"
    assert captured["kwargs"]["env"]["PYTHONIOENCODING"] == "utf-8"


def test_ingest_env_dedupes_repo_and_sets_io_encoding(monkeypatch):
    repo = str(eod.REPO_ROOT)
    # 已包含仓库根：不重复前置
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join([repo, "/other_dir"]))
    env = eod._ingest_env()
    assert env["PYTHONPATH"].split(os.pathsep) == [repo, "/other_dir"]
    assert env["PYTHONIOENCODING"] == "utf-8"

    # 未包含仓库根：前置一次
    monkeypatch.setenv("PYTHONPATH", "/other_dir")
    env = eod._ingest_env()
    assert env["PYTHONPATH"].split(os.pathsep) == [repo, "/other_dir"]


def test_run_kl_ingest_configured_uses_path_directly(monkeypatch):
    """配置了 KL_INGEST_CONFIG → 直接作为 --config，不建临时文件。"""
    calls: list = []
    monkeypatch.setattr(eod, "KL_INGEST_CONFIG", "Data/ingest_config.example.json")
    monkeypatch.setattr(eod.subprocess, "run", _fake_run_factory(calls))

    result = eod.run_kl_ingest(0)

    assert result["returncode"] == 0
    assert calls[0][0][0][1:] == [
        "Data/download_kl.py",
        "--config",
        "Data/ingest_config.example.json",
    ]
    assert calls[0][0][0][0]  # sys.executable


def test_run_kl_ingest_no_codes_skips(monkeypatch):
    """库内没有 K_DAY/QFQ 代码 → 不启动脚本，run 记为 skipped（不是 succeeded）。"""
    calls: list = []
    finished: dict = {}
    monkeypatch.setattr(eod, "KL_INGEST_CONFIG", "")
    monkeypatch.setattr(
        eod,
        "_list_daily_codes",
        lambda: {"skipped": "DuckDB 无 K_DAY/QFQ 股票"},
    )
    monkeypatch.setattr(eod.subprocess, "run", _fake_run_factory(calls))
    monkeypatch.setattr(eod.task_store, "create_run", lambda kind, params=None: 5)
    monkeypatch.setattr(eod.task_store, "start_run", lambda rid: True)
    monkeypatch.setattr(
        eod.task_store,
        "finish_run",
        lambda rid, status, error=None: finished.update(
            rid=rid, status=status, error=error
        ),
    )
    monkeypatch.setattr(eod.task_store, "get_run", lambda rid: None)

    run = eod.task_manager.record("kl_ingest", eod.run_kl_ingest)

    assert calls == []
    assert finished == {
        "rid": 5,
        "status": "skipped",
        "error": "DuckDB 无 K_DAY/QFQ 股票",
    }
    assert run["status"] == "skipped"


def test_run_kl_ingest_nonzero_exit_raises_with_tail(monkeypatch):
    calls: list = []
    monkeypatch.setattr(eod, "KL_INGEST_CONFIG", "cfg.json")
    monkeypatch.setattr(
        eod.subprocess,
        "run",
        _fake_run_factory(calls, returncode=2, stdout="out", stderr="boom-detail"),
    )

    with pytest.raises(RuntimeError) as excinfo:
        eod.run_kl_ingest(0)

    assert "boom-detail" in str(excinfo.value)
    assert "2" in str(excinfo.value)


def test_run_kl_ingest_timeout_raises(monkeypatch):
    monkeypatch.setattr(eod, "KL_INGEST_CONFIG", "cfg.json")

    def fake_run(cmd, **kwargs):
        raise subprocess.TimeoutExpired(
            cmd, kwargs.get("timeout", 0), output="partial-out", stderr="partial-err"
        )

    monkeypatch.setattr(eod.subprocess, "run", fake_run)

    with pytest.raises(RuntimeError) as excinfo:
        eod.run_kl_ingest(0)

    assert "超时" in str(excinfo.value)
    # TimeoutExpired 自带的输出尾部也要进错误信息，便于排查卡在哪
    assert "partial-err" in str(excinfo.value)


def test_run_kl_ingest_timeout_removes_temp_file(monkeypatch):
    """超时同样走 finally，临时配置不得残留。"""
    captured: dict = {}

    def fake_run(cmd, **kwargs):
        captured["path"] = cmd[3]
        raise subprocess.TimeoutExpired(cmd, kwargs.get("timeout", 0))

    monkeypatch.setattr(eod, "KL_INGEST_CONFIG", "")
    monkeypatch.setattr(eod, "_list_daily_codes", lambda: ["sz.000001"])
    monkeypatch.setattr(eod, "_db_path", lambda: "db.duckdb")
    monkeypatch.setattr(eod.subprocess, "run", fake_run)

    with pytest.raises(RuntimeError):
        eod.run_kl_ingest(0)

    assert not os.path.exists(captured["path"])


def test_run_kl_ingest_temp_file_removed_on_failure(monkeypatch):
    """脚本失败也必须在 finally 中清理临时配置。"""
    captured: dict = {}

    def fake_run(cmd, **kwargs):
        captured["path"] = cmd[3]
        return subprocess.CompletedProcess(cmd, 1, "", "failed")

    monkeypatch.setattr(eod, "KL_INGEST_CONFIG", "")
    monkeypatch.setattr(eod, "_list_daily_codes", lambda: ["sz.000001"])
    monkeypatch.setattr(eod, "_db_path", lambda: "db.duckdb")
    monkeypatch.setattr(eod.subprocess, "run", fake_run)

    with pytest.raises(RuntimeError):
        eod.run_kl_ingest(0)

    assert not os.path.exists(captured["path"])


def test_list_daily_codes_reads_duckdb(monkeypatch, tmp_path):
    """只取 K_DAY/QFQ 的 DISTINCT code，升序且去重。"""
    duckdb = pytest.importorskip("duckdb")
    db_path = tmp_path / "kl.duckdb"
    conn = duckdb.connect(str(db_path))
    try:
        conn.execute(
            "CREATE TABLE kline (code VARCHAR, kl_type VARCHAR, autype VARCHAR, "
            "time_key TIMESTAMP)"
        )
        conn.executemany(
            "INSERT INTO kline VALUES (?, ?, ?, ?)",
            [
                ("sz.000001", "K_DAY", "QFQ", "2026-12-04 00:00:00"),
                ("sz.000001", "K_DAY", "QFQ", "2026-12-05 00:00:00"),
                ("sh.600000", "K_DAY", "QFQ", "2026-12-05 00:00:00"),
                ("sh.600000", "K_60M", "QFQ", "2026-12-05 00:00:00"),
                ("sh.600000", "K_DAY", "HFQ", "2026-12-05 00:00:00"),
            ],
        )
    finally:
        conn.close()

    import WebAPI.config as config

    monkeypatch.setattr(config, "DUCKDB_PATH", str(db_path))

    assert eod._list_daily_codes() == ["sh.600000", "sz.000001"]


def test_list_daily_codes_missing_db_returns_skipped(monkeypatch, tmp_path):
    import WebAPI.config as config

    monkeypatch.setattr(config, "DUCKDB_PATH", str(tmp_path / "absent.duckdb"))
    assert eod._list_daily_codes() == {"skipped": "DuckDB 无 K_DAY/QFQ 股票"}


def test_list_daily_codes_empty_table_returns_skipped(monkeypatch, tmp_path):
    """库可读但没有 K_DAY/QFQ 行 → 同样返回 skipped，而不是空列表。"""
    duckdb = pytest.importorskip("duckdb")
    db_path = tmp_path / "empty.duckdb"
    conn = duckdb.connect(str(db_path))
    try:
        conn.execute(
            "CREATE TABLE kline (code VARCHAR, kl_type VARCHAR, autype VARCHAR, "
            "time_key TIMESTAMP)"
        )
    finally:
        conn.close()

    import WebAPI.config as config

    monkeypatch.setattr(config, "DUCKDB_PATH", str(db_path))
    assert eod._list_daily_codes() == {"skipped": "DuckDB 无 K_DAY/QFQ 股票"}


# ---------------------------------------------------------------- 水位与后链


def test_has_today_daily_bar_compares_latest(monkeypatch):
    monkeypatch.setattr(
        eod.kl_reader, "latest_daily_bar_date", lambda: "2026-12-05"
    )
    assert eod.has_today_daily_bar("2026-12-05") is True
    assert eod.has_today_daily_bar("2026-12-04") is False


def test_post_chain_skips_without_today_bar(monkeypatch):
    recorded: list = []
    runs: list = []

    def fake_create_run(kind, params=None):
        runs.append(("create", kind, params))
        return 11

    def fake_finish_run(run_id, status, error=None):
        runs.append(("finish", run_id, status, error))

    monkeypatch.setattr(eod, "has_today_daily_bar", lambda today: False)
    monkeypatch.setattr(eod.task_store, "create_run", fake_create_run)
    monkeypatch.setattr(eod.task_store, "finish_run", fake_finish_run)
    monkeypatch.setattr(
        eod.task_manager, "record", lambda *a, **kw: recorded.append(a)
    )

    eod.run_post_chain("2026-12-05")

    assert recorded == []
    assert runs[0] == ("create", "eod_post", {"skipped": "当日无日线"})
    kind, run_id, status, error = runs[1]
    assert (kind, run_id, status) == ("finish", 11, "skipped")
    assert json.loads(error) == {"skipped": "当日无日线"}


def test_post_chain_continues_after_one_failure(monkeypatch):
    calls: list = []
    notes: list = []

    def fake_record(kind, fn, params=None):
        calls.append(kind)
        if kind == "signal_sync":
            raise RuntimeError("sync down")
        return {"id": 1, "kind": kind, "status": "succeeded"}

    monkeypatch.setattr(eod, "has_today_daily_bar", lambda today: True)
    monkeypatch.setattr(eod.task_manager, "record", fake_record)
    monkeypatch.setattr(eod.notifier, "notify", lambda msg: notes.append(msg))

    eod.run_post_chain("2026-12-05")

    assert calls == [
        "signal_sync",
        "outcome_eval",
        "prediction_eval",
        "alert_eod",
        "market_snapshot",
        "sentiment_judge",
        "sector_snapshot",
        "money_flow_snapshot",
        "sector_flow_judge",
        "mainline_judge",
        "style_judge",
        "ebb_judge",
        "divergence_judge",
        "prediction_notify",
        "factor_snapshot",
        "institution_snapshot",
        "institution_judge",
        "market_review",
    ]
    assert len(notes) == 1
    msg = notes[0]
    assert msg.event_type == "task.failed"
    assert msg.owner_user_id is None
    assert msg.context["kind"] == "signal_sync"
    assert "sync down" in msg.context["error"]


def test_post_chain_notifies_each_failure(monkeypatch):
    calls: list = []
    notes: list = []

    def fake_record(kind, fn, params=None):
        calls.append(kind)
        raise RuntimeError("%s down" % kind)

    monkeypatch.setattr(eod, "has_today_daily_bar", lambda today: True)
    monkeypatch.setattr(eod.task_manager, "record", fake_record)
    monkeypatch.setattr(eod.notifier, "notify", lambda msg: notes.append(msg))

    eod.run_post_chain("2026-12-05")

    assert calls == [
        "signal_sync",
        "outcome_eval",
        "prediction_eval",
        "alert_eod",
        "market_snapshot",
        "sentiment_judge",
        "sector_snapshot",
        "money_flow_snapshot",
        "sector_flow_judge",
        "mainline_judge",
        "style_judge",
        "ebb_judge",
        "divergence_judge",
        "prediction_notify",
        "factor_snapshot",
        "institution_snapshot",
        "institution_judge",
        "market_review",
    ]
    assert [m.context["kind"] for m in notes] == calls


def test_post_chain_dispatches_new_signal_events_once(monkeypatch):
    """日终 signal_sync 发现的新键必须分发（通知/预警）且只分发一次。"""
    new = [{"id": 1, "kind": "bsp", "code": "sz.000001", "type": "1"}]
    dispatched: list = []

    def fake_record(kind, fn, params=None):
        # 快照/判定步骤不真跑（否则会起子进程/读库）；本用例只关心同步分发。
        if kind.endswith("_snapshot") or kind.endswith("_judge"):
            return {}
        return fn(0)

    monkeypatch.setattr(eod, "has_today_daily_bar", lambda today: True)
    monkeypatch.setattr(eod.sync, "sync_once", lambda: {"new": new})
    monkeypatch.setattr(
        eod.sync,
        "dispatch_new_events",
        lambda events: dispatched.append(events) or events,
    )
    monkeypatch.setattr(eod.outcome, "evaluate_due", lambda today: {})
    monkeypatch.setattr(eod.alert_engine, "run_eod", lambda: {})
    monkeypatch.setattr(eod.task_manager, "record", fake_record)

    eod.run_post_chain("2026-12-05")

    assert dispatched == [new]


def test_snapshot_step_accepts_iso_string_date(monkeypatch):
    """调度器传字符串日期：快照步骤仍能起子进程（C1 回归）。

    真实链路 ``run_post_chain(date.today().isoformat())`` 传的是 str；早期
    ``_run_snapshot_script`` 直接调 ``trade_date.isoformat()`` 会 AttributeError，
    5 个快照步骤全部在起子进程前失败。
    """
    calls: list = []

    def fake_record(kind, fn, params=None):
        if kind == "market_snapshot":
            return fn("2026-12-05")  # 真实 lambda：走 _run_snapshot_script
        return {}

    monkeypatch.setattr(eod, "has_today_daily_bar", lambda today: True)
    monkeypatch.setattr(eod.task_manager, "record", fake_record)
    monkeypatch.setattr(eod.subprocess, "run", _fake_run_factory(calls))

    eod.run_post_chain("2026-12-05")

    assert len(calls) == 1
    cmd = calls[0][0][0]
    assert str(cmd[1]).endswith("snapshot_market.py")
    assert cmd[cmd.index("--date") + 1] == "2026-12-05"


# ---------------------------------------------------------------- 定时灌数


def test_scheduled_ingest_skips_when_running(monkeypatch):
    """已有 running 的 kl_ingest → 跳过本次定时灌数（不重复写 DuckDB）。"""
    called: list = []
    monkeypatch.setattr(
        eod.task_store,
        "list_runs",
        lambda kind="", status="", limit=50: (
            [{"id": 1, "kind": kind, "status": status}]
            if status == "running"
            else []
        ),
    )
    monkeypatch.setattr(
        eod.task_manager, "record", lambda *a, **kw: called.append(a)
    )

    asyncio.run(eod._run_scheduled_ingest())

    assert called == []


def test_scheduled_ingest_skips_when_queued(monkeypatch):
    """已有 queued 的 kl_ingest → 同样跳过本次。"""
    called: list = []
    monkeypatch.setattr(
        eod.task_store,
        "list_runs",
        lambda kind="", status="", limit=50: (
            [{"id": 2, "kind": kind, "status": status}]
            if status == "queued"
            else []
        ),
    )
    monkeypatch.setattr(
        eod.task_manager, "record", lambda *a, **kw: called.append(a)
    )

    asyncio.run(eod._run_scheduled_ingest())

    assert called == []


def test_scheduled_ingest_runs_when_idle(monkeypatch):
    """无活跃灌数任务 → 照常 record。"""
    called: list = []
    monkeypatch.setattr(
        eod.task_store, "list_runs", lambda kind="", status="", limit=50: []
    )
    monkeypatch.setattr(
        eod.task_manager,
        "record",
        lambda kind, fn, params=None: called.append(kind),
    )

    asyncio.run(eod._run_scheduled_ingest())

    assert called == ["kl_ingest"]


def test_scheduled_ingest_notifies_on_failure(monkeypatch):
    """灌数失败仍发 task.failed 通知（与原循环语义一致）。"""
    notes: list = []
    monkeypatch.setattr(
        eod.task_store, "list_runs", lambda kind="", status="", limit=50: []
    )

    def boom(kind, fn, params=None):
        raise RuntimeError("ingest down")

    monkeypatch.setattr(eod.task_manager, "record", boom)
    monkeypatch.setattr(eod.notifier, "notify", lambda msg: notes.append(msg))

    asyncio.run(eod._run_scheduled_ingest())

    assert len(notes) == 1
    assert notes[0].context["kind"] == "kl_ingest"


def test_scheduled_ingest_runs_when_status_query_fails(monkeypatch):
    """活跃任务查询异常（按无活跃处理）→ 仍照常灌数，不阻塞定时链路。"""
    called: list = []

    def boom(kind="", status="", limit=50):
        raise RuntimeError("pg down")

    monkeypatch.setattr(eod.task_store, "list_runs", boom)
    monkeypatch.setattr(
        eod.task_manager,
        "record",
        lambda kind, fn, params=None: called.append(kind),
    )

    asyncio.run(eod._run_scheduled_ingest())

    assert called == ["kl_ingest"]


# ---------------------------------------------------------------- 循环


def test_eod_loop_ingests_then_posts_in_order(monkeypatch):
    events: list = []
    sleeps: list = []

    monkeypatch.setattr(eod, "KL_INGEST_AT", "15:35")
    monkeypatch.setattr(eod, "EOD_POST_AT", "17:00")
    monkeypatch.setattr(
        eod,
        "_seconds_until",
        lambda hhmm: {"15:35": 1.0, "17:00": 2.0}[hhmm],
    )

    async def fake_sleep(seconds):
        sleeps.append(seconds)
        if len(sleeps) == 3:  # 第二轮开始等待时退出循环
            raise asyncio.CancelledError()

    monkeypatch.setattr(eod.asyncio, "sleep", fake_sleep)
    # 循环内先查活跃灌数任务：固定为空，避免真实 PG 探测。
    monkeypatch.setattr(
        eod.task_store, "list_runs", lambda kind="", status="", limit=50: []
    )
    monkeypatch.setattr(
        eod.task_manager,
        "record",
        lambda kind, fn, params=None: events.append(kind),
    )
    monkeypatch.setattr(
        eod, "run_post_chain", lambda today: events.append("post:" + today)
    )

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(eod.eod_loop())

    assert sleeps[:2] == [1.0, 2.0]
    assert events == ["kl_ingest", "post:" + date.today().isoformat()]


def _run_lifespan_with_eod_flag(monkeypatch, enabled: bool) -> list:
    """跑一次最小化 lifespan；返回 eod_loop 被创建/调用的记录。"""
    from WebAPI import app as app_module

    created: list = []

    async def fake_loop():
        created.append("eod")

    async def noop_async():
        return None

    monkeypatch.setattr(eod, "eod_loop", fake_loop)
    monkeypatch.setattr(eod, "EOD_CHAIN_ENABLED", enabled)
    # 关闭其余后台入口：测试不需要真实日历/企微/网络，只验证门控。
    monkeypatch.setattr(app_module, "BSP_CATCHUP_ENABLED", False)
    monkeypatch.setattr(app_module, "STRATEGY_SCAN_ENABLED", False)
    monkeypatch.setattr(app_module, "WECOM_ENABLED", False)
    monkeypatch.setattr(app_module.signal_sync, "SIGNAL_SYNC_ENABLED", False)
    monkeypatch.setattr(
        app_module.alert_engine, "ALERT_QUOTE_ENABLED", False
    )
    monkeypatch.setattr(
        app_module.system_store, "ensure_permission_seeds", lambda: None
    )
    monkeypatch.setattr(app_module.task_manager, "start", noop_async)
    monkeypatch.setattr(app_module.task_manager, "stop", noop_async)

    async def scenario():
        async with app_module._lifespan(app_module.app):
            await asyncio.sleep(0)

    asyncio.run(scenario())
    return created


def test_lifespan_skips_eod_chain_when_disabled(monkeypatch):
    assert _run_lifespan_with_eod_flag(monkeypatch, False) == []


def test_lifespan_starts_eod_chain_when_enabled(monkeypatch):
    assert _run_lifespan_with_eod_flag(monkeypatch, True) == ["eod"]


def test_seconds_until_is_shared_from_eod():
    """_seconds_until 迁到 eod 后 app 仍引用同一实现。"""
    from WebAPI import app

    assert app._seconds_until is eod._seconds_until
    seconds = eod._seconds_until("00:00")
    assert seconds > 0
    # 非法时间回退 16:30：必须返回正数而不是抛出
    assert eod._seconds_until("nope") > 0


def test_repo_root_points_at_project():
    assert (Path(eod.REPO_ROOT) / "Data" / "download_kl.py").exists()
