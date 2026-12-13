# -*- coding: utf-8 -*-
"""DuckDB 读取收敛（Phase 2 Task 2.8）的护栏测试。

三条契约：

1. **应用代码里不得有裸 ``duckdb.connect``**——只允许 ``KLineStore`` /
   ``DuckStore`` 内部持有连接（锁冲突自旋、只读兜底都在那里）。
2. **新表 reader 在表不存在时返回空**（失败开放，不抛）。
3. **``factors.load_bars`` 与 ``kl_reader.load_bars`` 输出逐字一致**：前者是
   选股侧稳定入口，后者是唯一实现；任何一侧改动导致分叉都要在这里红。
"""

from __future__ import annotations

import re
from pathlib import Path

import pandas as pd
import pytest

from ChanAnalyse.DataAPI.KLineStore import KLineStore
from WebAPI.signals import kl_reader

ROOT = Path(__file__).resolve().parents[2]


def _python_files(root: Path):
    for path in root.rglob("*.py"):
        if "__pycache__" in path.parts:
            continue
        yield path


def test_no_bare_duckdb_connect_in_app_code():
    """``WebAPI/`` 与 ``Data/`` 下不得出现裸 ``duckdb.connect(`` 调用。

    注释/docstring 里提到该 API 不算（按「调用」匹配带左括号的形式，并跳过
    以 # 开头与三引号内的情况——这里用「行内出现 ``duckdb.connect(`` 且不在
    注释行」近似，足够挡住真实回归）。
    """
    offenders: list[str] = []
    pattern = re.compile(r"\bduckdb\.connect\s*\(")
    for base in (ROOT / "WebAPI", ROOT / "Data"):
        for path in _python_files(base):
            for lineno, line in enumerate(
                path.read_text(encoding="utf-8", errors="replace").splitlines(), 1
            ):
                stripped = line.strip()
                if stripped.startswith("#"):
                    continue
                if pattern.search(line):
                    offenders.append(f"{path.relative_to(ROOT)}:{lineno}")
    assert offenders == [], (
        "应用代码出现裸 duckdb.connect，请改用 WebAPI.signals.kl_reader / KLineStore / DuckStore："
        + ", ".join(offenders)
    )


def test_new_table_readers_return_empty_when_table_absent(tmp_path, monkeypatch):
    """只有 kline 表的库上，四张日频表的 reader 全部失败开放返回空。"""
    db_path = str(tmp_path / "only_kline.duckdb")
    with KLineStore(db_path) as store:
        store.upsert(
            pd.DataFrame(
                [
                    {
                        "code": "sh.600000",
                        "klu": "K_DAY",
                        "kl_type": "K_DAY",
                        "autype": "QFQ",
                        "time_key": "2026-12-11 00:00:00",
                        "open": 10.0,
                        "high": 10.5,
                        "low": 9.9,
                        "close": 10.2,
                        "volume": 1000.0,
                        "amount": 1e7,
                        "source": "mairui",
                    }
                ]
            )
        )

    import WebAPI.config as config

    monkeypatch.setattr(config, "DUCKDB_PATH", db_path)

    assert kl_reader.market_daily("2026-12-11") is None
    assert kl_reader.market_daily_series("2026-12-01", "2026-12-31") == []
    assert kl_reader.sector_daily("2026-12-11") == []
    assert kl_reader.sector_daily_series("BK0995", "2026-12-01", "2026-12-31") == []
    assert kl_reader.money_flow("sh.600000", 10) == []
    assert kl_reader.factor_snapshot(["sh.600000"], ["pe_ttm"], "2026-12-11") == {}


def test_reader_returns_empty_when_db_missing(tmp_path, monkeypatch):
    """库文件不存在：所有 reader 返回空，不抛。"""
    import WebAPI.config as config

    monkeypatch.setattr(config, "DUCKDB_PATH", str(tmp_path / "nope.duckdb"))

    assert kl_reader.daily_bars("sh.600000") == []
    assert kl_reader.load_bars(["sh.600000"]) == {}
    assert kl_reader.watermark() is None
    assert kl_reader.list_daily_codes() == []
    assert kl_reader.last_bar_timestamp("sh.600000") is None
    assert kl_reader.max_bar_date() is None
    assert kl_reader.latest_close(["sh.600000"]) == {}


def test_factors_load_bars_matches_reader(tmp_path, monkeypatch):
    """``factors.load_bars`` 与 ``kl_reader.load_bars`` 输出逐字一致。"""
    db_path = str(tmp_path / "bars.duckdb")
    with KLineStore(db_path) as store:
        rows = []
        for day, close in (("2026-12-09", 10.0), ("2026-12-10", 10.3), ("2026-12-11", 10.1)):
            rows.append(
                {
                    "code": "sh.600000",
                    "klu": "K_DAY",
                    "kl_type": "K_DAY",
                    "autype": "QFQ",
                    "time_key": f"{day} 00:00:00",
                    "open": 10.0,
                    "high": close + 0.2,
                    "low": close - 0.2,
                    "close": close,
                    "volume": 1000.0,
                    "amount": 1e7,
                    "source": "mairui",
                }
            )
        store.upsert(pd.DataFrame(rows))

    import WebAPI.config as config

    monkeypatch.setattr(config, "DUCKDB_PATH", db_path)

    from WebAPI.screening import factors

    assert factors.load_bars(["sh.600000"], days=10) == kl_reader.load_bars(
        ["sh.600000"], days=10
    )


def test_load_bars_missing_values_stay_none(tmp_path, monkeypatch):
    """缺失的高/成交量/成交额保持 None（不伪装 0.0）。"""
    db_path = str(tmp_path / "bars2.duckdb")
    with KLineStore(db_path) as store:
        store.upsert(
            pd.DataFrame(
                [
                    {
                        "code": "sh.600000",
                        "klu": "K_DAY",
                        "kl_type": "K_DAY",
                        "autype": "QFQ",
                        "time_key": "2026-12-11 00:00:00",
                        "open": 10.0,
                        "high": None,
                        "low": 9.8,
                        "close": 10.0,
                        "volume": None,
                        "amount": None,
                        "source": "mairui",
                    }
                ]
            )
        )
    import WebAPI.config as config

    monkeypatch.setattr(config, "DUCKDB_PATH", db_path)

    bar = kl_reader.load_bars(["sh.600000"])["sh.600000"][-1]
    assert bar["high"] is None
    assert bar["volume"] is None
    assert bar["close"] == pytest.approx(10.0)


def test_reader_excludes_sector_rows_in_code_list(tmp_path, monkeypatch):
    """``list_daily_codes`` 不含板块（``bk.*``）。"""
    db_path = str(tmp_path / "mixed.duckdb")
    with KLineStore(db_path) as store:
        store.upsert(
            pd.DataFrame(
                [
                    {"code": "sh.600000", "klu": "K_DAY", "kl_type": "K_DAY",
                     "autype": "QFQ", "time_key": "2026-12-11 00:00:00",
                     "open": 1.0, "high": 1.0, "low": 1.0, "close": 1.0,
                     "volume": 1.0, "amount": 1.0, "source": "mairui"},
                    {"code": "bk.BK0995", "klu": "K_DAY", "kl_type": "K_DAY",
                     "autype": "NONE", "time_key": "2026-12-11 00:00:00",
                     "open": 1.0, "high": 1.0, "low": 1.0, "close": 1.0,
                     "volume": 1.0, "amount": 1.0, "source": "eastmoney"},
                ]
            )
        )
    import WebAPI.config as config

    monkeypatch.setattr(config, "DUCKDB_PATH", db_path)

    assert kl_reader.list_daily_codes() == ["sh.600000"]
