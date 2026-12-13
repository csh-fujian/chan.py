# -*- coding: utf-8 -*-
"""板块缠论批算脚本（Phase 7 Task 7.6）的退出码契约。

cron / 运维靠退出码判断整批状态。旧实现在「库里没有板块 K 线」时返回 0，会把
「板块 K 线采集没有产出数据」误判成「一切正常、无事可做」——真实库里 ``bk.*``
行数为 0 时脚本就是这样静默成功的。

契约：
    0  至少一个板块算出了结构（非 dry-run 时至少一个成功落库）
    1  有板块计算异常，或非 dry-run 时全部落库失败
    2  没有任何板块可算（库里无 ``bk.*`` / ``autype='NONE'`` 数据，或全部无 K 线）
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

_SCRIPT_PATH = (
    Path(__file__).resolve().parents[2] / "Data" / "compute_sector_structure.py"
)
_spec = importlib.util.spec_from_file_location(
    "compute_sector_structure_cli", _SCRIPT_PATH
)
cli = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cli)


def _row(persisted: bool | None = None) -> dict:
    """批算结果行的最小替身（覆盖 main 日志与计数用到的全部键）。"""
    row = {
        "structure_json": {"klines": 300, "bi_count": 9},
        "last_zs_low": 1048.04,
        "last_zs_high": 1174.08,
        "price": 1374.01,
        "bsp_types": "1",
        "bsp_is_buy": True,
    }
    if persisted is not None:
        row["persisted"] = persisted
    return row


def _args(tmp_path, *extra: str) -> list[str]:
    return [
        "--kl-type", "K_DAY",
        "--db-path", str(tmp_path / "kl.duckdb"),
        *extra,
    ]


def test_no_sector_codes_returns_2(monkeypatch, tmp_path):
    """库里没有 bk.* 数据 → 2（采集管道没产出），绝不能是 0。"""
    monkeypatch.setattr(cli, "discover_sector_codes", lambda db_path, kl_type: [])

    assert cli.main(_args(tmp_path, "--dry-run")) == 2


def test_all_sectors_empty_returns_2(monkeypatch, tmp_path):
    """有板块码但全部无可用 K 线 → 2（未产出任何结构）。"""
    monkeypatch.setattr(
        cli, "discover_sector_codes", lambda db_path, kl_type: ["BK0995"]
    )
    monkeypatch.setattr(cli, "compute_sector_structure", lambda *a, **k: None)

    assert cli.main(_args(tmp_path, "--dry-run")) == 2


def test_computed_ok_returns_0(monkeypatch, tmp_path):
    """反向护栏：算出结构就返回 0（别把退出码修过头）。"""
    monkeypatch.setattr(
        cli, "discover_sector_codes", lambda db_path, kl_type: ["BK0995"]
    )
    monkeypatch.setattr(cli, "compute_sector_structure", lambda *a, **k: _row())

    assert cli.main(_args(tmp_path, "--dry-run")) == 0


def test_sector_exception_returns_1(monkeypatch, tmp_path):
    """单板块计算异常（已被隔离不中断批算）→ 1。"""
    monkeypatch.setattr(
        cli, "discover_sector_codes", lambda db_path, kl_type: ["BK0995"]
    )

    def _boom(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(cli, "compute_sector_structure", _boom)

    assert cli.main(_args(tmp_path, "--dry-run")) == 1


def test_all_persist_failed_returns_1(monkeypatch, tmp_path):
    """非 dry-run 且全部落库失败（PG 不可达）→ 1。"""
    monkeypatch.setattr(
        cli, "discover_sector_codes", lambda db_path, kl_type: ["BK0995"]
    )
    monkeypatch.setattr(
        cli,
        "compute_and_persist_sector_structure",
        lambda *a, **k: _row(persisted=False),
    )

    assert cli.main(_args(tmp_path)) == 1


def test_persisted_ok_returns_0(monkeypatch, tmp_path):
    """非 dry-run 且成功落库 → 0。"""
    monkeypatch.setattr(
        cli, "discover_sector_codes", lambda db_path, kl_type: ["BK0995"]
    )
    monkeypatch.setattr(
        cli,
        "compute_and_persist_sector_structure",
        lambda *a, **k: _row(persisted=True),
    )

    assert cli.main(_args(tmp_path)) == 0
