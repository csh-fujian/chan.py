"""市场广度计算契约：涨跌家数、涨跌停、中位涨幅与成交额。"""

from __future__ import annotations

from WebAPI.review import breadth


def test_compute_fixed_sample():
    rows = [
        {"change_pct": 10.0, "amount": 1000.0},
        {"change_pct": 9.8, "amount": 2000.0},
        {"change_pct": 2.0, "amount": 3000.0},
        {"change_pct": 0.0, "amount": 500.0},
        {"change_pct": -1.0, "amount": 400.0},
        {"change_pct": -9.8, "amount": 600.0},
        {"change_pct": -10.0, "amount": None},
        {"change_pct": None, "amount": 700.0},
        {"change_pct": 3.5},
    ]

    out = breadth.compute(rows)

    assert out == {
        "up": 4,
        "down": 3,
        "flat": 1,
        "limit_up": 2,
        "limit_down": 2,
        "total": 8,
        "up_ratio": 0.5,
        "median_change_pct": 1.0,
        "total_amount": 8200.0,
    }


def test_compute_empty_returns_zero_and_none():
    assert breadth.compute([]) == {
        "up": 0,
        "down": 0,
        "flat": 0,
        "limit_up": 0,
        "limit_down": 0,
        "total": 0,
        "up_ratio": None,
        "median_change_pct": None,
        "total_amount": 0.0,
    }


def test_compute_rows_without_change_do_not_count():
    out = breadth.compute(
        [
            {"change_pct": None, "amount": 100.0},
            {"change_pct": None, "amount": 200.0},
        ]
    )

    assert out["up"] == 0
    assert out["down"] == 0
    assert out["flat"] == 0
    assert out["total"] == 0
    assert out["up_ratio"] is None
    assert out["median_change_pct"] is None
    assert out["total_amount"] == 300.0


def test_compute_limit_boundaries_are_inclusive():
    out = breadth.compute(
        [
            {"change_pct": 9.79, "amount": 1.0},
            {"change_pct": 9.8, "amount": 1.0},
            {"change_pct": -9.79, "amount": 1.0},
            {"change_pct": -9.8, "amount": 1.0},
        ]
    )

    assert out["limit_up"] == 1
    assert out["limit_down"] == 1
    assert out["up"] == 2
    assert out["down"] == 2
