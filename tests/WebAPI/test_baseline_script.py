# -*- coding: utf-8 -*-
"""Script/baseline_bsp_outcome.py 的轻量契约测试。

不连 PG：用假 cursor / monkeypatch 替换连接，只验证 SQL 口径与报告渲染。
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

_SCRIPT_PATH = (
    Path(__file__).resolve().parents[2] / "Script" / "baseline_bsp_outcome.py"
)

# SQL SELECT 的列顺序（与 Script/baseline_bsp_outcome.py::SUMMARY_SQL 一致）。
_ROW_COLUMNS = (
    "bucket",
    "is_sure",
    "horizon",
    "direction",
    "samples",
    "with_return",
    "dir_known",
    "win_rate_dir",
    "win_rate_ret",
    "avg_return_pct",
    "avg_excess_pct",
    "stop_hits",
    "stop_known",
)


def _row(
    *,
    bucket,
    is_sure,
    horizon,
    direction="buy",
    samples,
    with_return=None,
    dir_known=None,
    win_rate_dir=0.5,
    win_rate_ret=0.5,
    avg_return_pct=0.0,
    avg_excess_pct=0.0,
    stop_hits=0,
    stop_known=0,
) -> tuple:
    """按 SELECT 列顺序拼一行假 aggregate 结果。"""
    if with_return is None:
        with_return = samples
    if dir_known is None:
        dir_known = samples
    values = {
        "bucket": bucket,
        "is_sure": is_sure,
        "horizon": horizon,
        "direction": direction,
        "samples": samples,
        "with_return": with_return,
        "dir_known": dir_known,
        "win_rate_dir": win_rate_dir,
        "win_rate_ret": win_rate_ret,
        "avg_return_pct": avg_return_pct,
        "avg_excess_pct": avg_excess_pct,
        "stop_hits": stop_hits,
        "stop_known": stop_known,
    }
    return tuple(values[name] for name in _ROW_COLUMNS)


class _FakeCursor:
    def __init__(self, rows: list[tuple], executed: list[tuple]) -> None:
        self._rows = rows
        self._executed = executed

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False

    def execute(self, sql, params=None):
        self._executed.append((sql, params))

    def fetchall(self):
        return list(self._rows)


class _FakeConn:
    def __init__(self, rows: list[tuple]) -> None:
        self._rows = rows
        self.executed: list[tuple] = []
        self.closed = False

    def cursor(self):
        return _FakeCursor(self._rows, self.executed)

    def close(self):
        self.closed = True


@pytest.fixture(scope="module")
def baseline():
    spec = importlib.util.spec_from_file_location(
        "baseline_bsp_outcome", _SCRIPT_PATH
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run(baseline, monkeypatch, tmp_path, rows):
    conn = _FakeConn(rows)
    monkeypatch.setattr(baseline, "_connect", lambda: conn)
    out = tmp_path / "baseline.md"
    assert baseline.main(["--out", str(out)]) == 0
    assert conn.closed is True
    return out.read_text(encoding="utf-8"), conn


def test_script_groups_by_grade_bucket_and_is_sure(baseline, monkeypatch, tmp_path):
    rows = [
        _row(
            bucket="80+",
            is_sure=True,
            horizon=5,
            direction="buy",
            samples=40,
            win_rate_dir=0.6,
            win_rate_ret=0.6,
            avg_return_pct=1.5,
            avg_excess_pct=0.8,
            stop_hits=4,
            stop_known=10,
        ),
        _row(
            bucket="60-79",
            is_sure=False,
            horizon=5,
            direction="sell",
            samples=35,
            win_rate_dir=0.4,
            win_rate_ret=0.4,
            avg_return_pct=-0.5,
            avg_excess_pct=-0.2,
            stop_hits=6,
            stop_known=12,
        ),
    ]

    text, conn = _run(baseline, monkeypatch, tmp_path, rows)
    sql = conn.executed[0][0]

    assert "GROUP BY 1, 2, 3, 4" in sql
    assert "AS grade_bucket" in sql
    assert "COALESCE(b.is_sure" in sql
    assert "e.direction AS direction" in sql
    assert "e.kind = 'bsp'" in sql
    assert "o.status = 'ok'" in sql
    # 止损分母必须是 hit_stop IS NOT NULL 的 FILTER，与 outcome_summary 一致。
    assert "COUNT(*) FILTER (WHERE o.hit_stop)" in sql
    assert "COUNT(*) FILTER (WHERE o.hit_stop IS NOT NULL)" in sql
    # 主胜率用 direction_correct；参考胜率保留 return_pct > 0。
    assert "WHEN o.direction_correct THEN 1.0" in sql
    assert "WHEN o.return_pct > 0 THEN 1.0" in sql

    assert "80+" in text and "60-79" in text
    assert "已确认" in text and "未确认" in text
    assert "买入" in text and "卖出" in text
    assert "| 80+ | 已确认 | 买入 | 40 | 60.00% |" in text
    assert "| 60-79 | 未确认 | 卖出 | 35 | 40.00% |" in text


def test_null_grade_is_separate_bucket(baseline, monkeypatch, tmp_path):
    sql = baseline.SUMMARY_SQL

    # NULL 落到「未评分」，且最后一个数值档用 IS NOT NULL 兜底。
    assert "ELSE '未评分' END" in sql
    assert "WHEN e.grade_score IS NOT NULL THEN '0-19'" in sql
    # 不允许把 NULL 合并进数值档（例如 COALESCE(grade_score, 0)）。
    assert "COALESCE(e.grade_score" not in sql

    rows = [
        _row(
            bucket="未评分",
            is_sure=True,
            horizon=5,
            direction="buy",
            samples=40,
            win_rate_dir=0.5,
            win_rate_ret=0.5,
            avg_return_pct=1.0,
            avg_excess_pct=0.5,
            stop_hits=2,
            stop_known=10,
        ),
        _row(
            bucket="0-19",
            is_sure=True,
            horizon=5,
            direction="buy",
            samples=40,
            win_rate_dir=0.3,
            win_rate_ret=0.3,
            avg_return_pct=-1.0,
            avg_excess_pct=-0.5,
            stop_hits=3,
            stop_known=10,
        ),
    ]

    text, _ = _run(baseline, monkeypatch, tmp_path, rows)

    # 两档各自成行，未评分没有被并入 0-19。
    assert "| 未评分 | 已确认 | 买入 | 40 |" in text
    assert "| 0-19 | 已确认 | 买入 | 40 |" in text


def test_unconfirmed_signals_are_included(baseline, monkeypatch, tmp_path):
    rows = [
        _row(
            bucket="80+",
            is_sure=False,
            horizon=10,
            direction="sell",
            samples=50,
            win_rate_dir=0.42,
            win_rate_ret=0.42,
            avg_return_pct=-0.82,
            avg_excess_pct=-1.14,
            stop_hits=5,
            stop_known=20,
        ),
    ]

    text, conn = _run(baseline, monkeypatch, tmp_path, rows)
    sql = conn.executed[0][0]

    # 不得像 Debug/bsp_perf_verify.py 那样把未确认点过滤掉。
    assert "is_sure = TRUE" not in sql
    assert "is_sure = true" not in sql
    assert "| 80+ | 未确认 | 卖出 | 50 |" in text
    assert "42.00%" in text
    assert "-0.82%" in text


def test_small_sample_cells_report_count_only(baseline, monkeypatch, tmp_path):
    rows = [
        _row(
            bucket="80+",
            is_sure=True,
            horizon=5,
            direction="buy",
            samples=12,
            win_rate_dir=0.75,
            win_rate_ret=0.75,
            avg_return_pct=2.5,
            avg_excess_pct=1.0,
            stop_hits=1,
            stop_known=5,
        ),
        _row(
            bucket="80+",
            is_sure=False,
            horizon=5,
            direction="sell",
            samples=40,
            win_rate_dir=0.55,
            win_rate_ret=0.55,
            avg_return_pct=1.0,
            avg_excess_pct=0.5,
            stop_hits=2,
            stop_known=10,
        ),
    ]

    text, _ = _run(baseline, monkeypatch, tmp_path, rows)

    # n=12 的格子只报样本数，胜率/收益/止损都不出现。
    assert "| 80+ | 已确认 | 买入 | 12 | 样本不足 | — | — | — | — |" in text
    assert "75.00%" not in text
    assert "2.50%" not in text
    # n=40 的格子正常给结论。
    assert "| 80+ | 未确认 | 卖出 | 40 | 55.00% |" in text


def test_horizons_cover_1_3_5_10(baseline, monkeypatch, tmp_path):
    assert baseline.HORIZONS == (1, 3, 5, 10)
    assert "IN (1, 3, 5, 10)" in baseline.SUMMARY_SQL

    rows = [
        _row(
            bucket="80+",
            is_sure=True,
            horizon=horizon,
            direction="buy",
            samples=40,
            win_rate_dir=0.5,
            win_rate_ret=0.5,
            avg_return_pct=1.0,
            avg_excess_pct=0.5,
            stop_hits=2,
            stop_known=10,
        )
        for horizon in (1, 3, 5, 10)
    ]

    text, _ = _run(baseline, monkeypatch, tmp_path, rows)

    for horizon in (1, 3, 5, 10):
        assert f"## T+{horizon}" in text


def test_sell_negative_return_but_correct_direction_counts_as_win(
    baseline, monkeypatch, tmp_path
):
    """卖点价格下跌：return_pct<0 但 direction_correct=true → 方向胜率算胜。"""
    rows = [
        _row(
            bucket="80+",
            is_sure=False,
            horizon=10,
            direction="sell",
            samples=40,
            with_return=40,
            dir_known=40,
            win_rate_dir=1.0,
            win_rate_ret=0.0,
            avg_return_pct=-2.0,
            avg_excess_pct=-1.0,
            stop_hits=0,
            stop_known=10,
        ),
    ]

    text, conn = _run(baseline, monkeypatch, tmp_path, rows)
    sql = " ".join(conn.executed[0][0].split())

    # 主胜率表达式来自 direction_correct，不是 return_pct。
    assert (
        "AVG(CASE WHEN o.direction_correct IS NULL THEN NULL "
        "WHEN o.direction_correct THEN 1.0 ELSE 0.0 END)"
    ) in sql
    # 同一卖出点：方向胜率 100%，收益>0 胜率 0%。
    assert "| 80+ | 未确认 | 卖出 | 40 | 100.00% | 0.00% |" in text
    assert text.index("胜率(方向)") < text.index("胜率(收益>0)")
    assert "多空混合口径，仅参考" in text


def test_pg_unavailable_prints_message_and_exits_zero(baseline, monkeypatch, capsys):
    monkeypatch.setattr(baseline, "_connect", lambda: None)

    assert baseline.main(["--out", "should-not-exist.md"]) == 0

    captured = capsys.readouterr()
    assert "PG 不可用，无法生成基线" in captured.out
