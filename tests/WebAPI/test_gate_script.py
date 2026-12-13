# -*- coding: utf-8 -*-
"""Phase 5 Task 5.6 守门脚本的纯函数契约（不连 PG）。"""

from __future__ import annotations

import importlib.util
from pathlib import Path

_SCRIPT_PATH = (
    Path(__file__).resolve().parents[2] / "Script" / "gate_bsp_context.py"
)


def _load():
    spec = importlib.util.spec_from_file_location("gate_bsp_context", _SCRIPT_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _cell(group, horizon, direction="buy", samples=40, win=0.5, excess=0.0):
    return {
        "group": group,
        "horizon": horizon,
        "direction": direction,
        "samples": samples,
        "dir_known": samples,
        "win_rate_dir": win,
        "avg_excess_pct": excess,
    }


def _cells(high, low, horizon, direction="buy"):
    return [
        _cell("high", horizon, direction, **high),
        _cell("low", horizon, direction, **low),
    ]


def test_gate_requires_min_samples():
    module = _load()
    cells = _cells({"samples": 10}, {"samples": 40}, 10) + _cells(
        {"samples": 10}, {"samples": 40}, 5
    )

    result = module.evaluate_gate(cells)

    assert result["verdict"] == "undetermined"
    assert "样本不足" in " ".join(result["reasons"])


def test_gate_fails_on_score_inflation():
    module = _load()
    # 高/低组样本充足，但胜率与超额完全一致：分数上移没有带来差异。
    cells = _cells({"win": 0.6, "excess": 2.0}, {"win": 0.6, "excess": 2.0}, 10)
    cells += _cells({"win": 0.6}, {"win": 0.6}, 5)

    result = module.evaluate_gate(cells)

    assert result["verdict"] == "fail"
    assert "分数膨胀" in " ".join(result["reasons"])


def test_gate_fails_when_excess_gain_too_small():
    module = _load()
    cells = _cells({"win": 0.62, "excess": 1.5}, {"win": 0.50, "excess": 1.0}, 10)
    cells += _cells({"win": 0.60}, {"win": 0.50}, 5)

    result = module.evaluate_gate(cells)

    assert result["verdict"] == "fail"
    assert "超额" in " ".join(result["reasons"])


def test_gate_passes_on_win_rate_gain():
    module = _load()
    cells = _cells({"win": 0.62, "excess": 3.0}, {"win": 0.50, "excess": -1.0}, 10)
    cells += _cells({"win": 0.60}, {"win": 0.49}, 5)

    result = module.evaluate_gate(cells)

    assert result["verdict"] == "pass"


def test_insufficient_samples_reports_undetermined():
    module = _load()
    cells = [_cell("null", 10, samples=100), _cell("null", 5, samples=100)]

    result = module.evaluate_gate(cells)

    assert result["verdict"] == "undetermined"


def test_report_includes_baseline_table():
    module = _load()
    cells = _cells({"win": 0.62, "excess": 3.0}, {"win": 0.50, "excess": -1.0}, 10)
    cells += _cells({"win": 0.60}, {"win": 0.49}, 5)
    verdict = module.evaluate_gate(cells)

    text = module.render_markdown(
        cells,
        verdict,
        baseline_text="| 分档 | 样本数 |\n| 80+ | 863 |",
    )

    assert "结论：通过" in text
    assert "| 80+ | 863 |" in text
    assert "基线（Task 5.0）" in text


def test_gate_requires_min_dir_known():
    module = _load()
    cells = [
        _cell("high", 10, samples=40, win=0.8, excess=5.0),
        _cell("low", 10, samples=40, win=0.5, excess=0.0),
        _cell("high", 5, samples=40, win=0.8, excess=5.0),
        _cell("low", 5, samples=40, win=0.5, excess=0.0),
    ]
    for cell in cells:
        cell["dir_known"] = 3

    result = module.evaluate_gate(cells)

    assert result["verdict"] == "undetermined"
    assert "方向已知样本不足" in " ".join(result["reasons"])
