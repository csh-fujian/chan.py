#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""主线板块识别的历史区分度验证（Phase 4 Task 4.1 Step 4）。

对历史每个交易日重算主线判定，统计各 verdict 之后 N 个交易日：

- 板块自身涨幅（用 ``sector_daily.change_pct`` 逐日复利）；
- 全市场等权涨幅（当日全部板块 ``change_pct`` 的均值，再按 N 日复利）；
- 超额 = 板块 − 全市场；胜率 = 超额 > 0 的样本占比。

**样本数 < 30 只报样本数，不给结论**（避免小样本噪声被当成规律）。
脚本**只读 DuckDB、不写任何库**；成分映射不查 PG（``memberships={}``），
cluster 轴走股池 ``industry`` 名称兜底。

用法::

    PYTHONPATH=. python Script/validate_mainline.py --start 2026-08-01 --end 2026-12-11
    PYTHONPATH=. python Script/validate_mainline.py --start ... --horizon 5,10
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
from datetime import date, timedelta

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from WebAPI.predictions import mainline  # noqa: E402
from WebAPI.signals import kl_reader  # noqa: E402

log = logging.getLogger("validate_mainline")

#: 最小样本数：不足只报样本数，不给均值/胜率结论。
MIN_SAMPLES = 30


def _num(value) -> float | None:
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number == number else None


def _compound(changes: list[float | None]) -> float | None:
    """把逐日涨跌幅（%）复利成区间涨幅（%）；任一缺失返回 None。"""
    factor = 1.0
    for change in changes:
        if change is None:
            return None
        factor *= 1.0 + change / 100.0
    return (factor - 1.0) * 100.0


def _mean(values: list[float]) -> float | None:
    return sum(values) / len(values) if values else None


def _forward(
    series: dict[str, dict[str, float | None]],
    code: str,
    days: list[str],
    index: int,
    horizon: int,
) -> float | None:
    """``code`` 在 ``days[index]`` 之后 ``horizon`` 个交易日的复利涨幅。"""
    future = days[index + 1 : index + 1 + horizon]
    if len(future) < horizon:
        return None
    return _compound([series.get(code, {}).get(day) for day in future])


def _market_forward(
    day_changes: dict[str, list[float]],
    days: list[str],
    index: int,
    horizon: int,
) -> float | None:
    """全市场等权：逐日取全部板块 ``change_pct`` 均值，再复利。"""
    future = days[index + 1 : index + 1 + horizon]
    if len(future) < horizon:
        return None
    means = [_mean(day_changes.get(day) or []) for day in future]
    return _compound(means)


def _load_rows(start: str, end: str) -> list[dict]:
    """区间内全部板块快照（含首尾）；多留 2 倍日历冗余由调用方处理。"""
    return kl_reader.sector_daily_between(start, end)


def validate(start: str, end: str, horizons: list[int]) -> dict:
    """返回 ``{(verdict, horizon): {"sector": [...], "market": [...], "excess": [...]}}``。"""
    # 多读一段：forward 收益可能落在 end 之后（最多 max(horizons) 个交易日）。
    pad_days = max(horizons) * 3 + 10
    read_end = (date.fromisoformat(end) + timedelta(days=pad_days)).isoformat()
    rows = _load_rows(start, read_end)
    if not rows:
        return {}

    rows_by_day: dict[str, list[dict]] = {}
    series: dict[str, dict[str, float | None]] = {}
    day_changes: dict[str, list[float]] = {}
    for row in rows:
        day = str(row.get("trade_date") or "")[:10]
        code = str(row.get("sector_code") or "")
        change = _num(row.get("change_pct"))
        if not day or not code:
            continue
        rows_by_day.setdefault(day, []).append(row)
        series.setdefault(code, {})[day] = change
        if change is not None:
            day_changes.setdefault(day, []).append(change)

    days = sorted(day for day in rows_by_day if start <= day <= read_end)
    if not days:
        return {}

    buckets: dict[tuple[str, int], dict[str, list[float]]] = {}
    for index, day in enumerate(days):
        if day > end:
            break
        pool_rows = kl_reader.limit_pool_daily(day)
        market_row = kl_reader.market_daily(day)
        verdict_rows = mainline.compute_mainline(
            day,
            rows_by_day[day],
            pool_rows,
            memberships={},
            market_row=market_row,
            context={},
        )
        if not verdict_rows:
            continue
        for verdict_row in verdict_rows:
            code = verdict_row["target_key"]
            for horizon in horizons:
                sector_return = _forward(series, code, days, index, horizon)
                market_return = _market_forward(day_changes, days, index, horizon)
                if sector_return is None or market_return is None:
                    continue
                bucket = buckets.setdefault(
                    (verdict_row["verdict"], horizon),
                    {"sector": [], "market": [], "excess": []},
                )
                bucket["sector"].append(sector_return)
                bucket["market"].append(market_return)
                bucket["excess"].append(sector_return - market_return)
    return buckets


def _format_table(buckets: dict) -> str:
    lines = [
        "| verdict | horizon | n | 板块均值% | 全市场均值% | 超额% | 胜率 |",
        "|---|---|---|---|---|---|---|",
    ]
    for (verdict, horizon) in sorted(buckets, key=lambda key: (key[0], key[1])):
        bucket = buckets[(verdict, horizon)]
        samples = len(bucket["excess"])
        if samples < MIN_SAMPLES:
            lines.append(
                f"| {verdict} | T+{horizon} | {samples} | - | - | - | "
                "样本不足（仅报样本数） |"
            )
            continue
        sector_mean = _mean(bucket["sector"]) or 0.0
        market_mean = _mean(bucket["market"]) or 0.0
        excess_mean = _mean(bucket["excess"]) or 0.0
        win_rate = sum(1 for value in bucket["excess"] if value > 0) / samples
        lines.append(
            f"| {verdict} | T+{horizon} | {samples} | {sector_mean:.2f} | "
            f"{market_mean:.2f} | {excess_mean:+.2f} | {win_rate:.1%} |"
        )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="主线板块识别的历史区分度验证")
    parser.add_argument("--start", required=True, help="起始交易日 YYYY-MM-DD")
    parser.add_argument("--end", required=True, help="结束交易日 YYYY-MM-DD")
    parser.add_argument(
        "--horizon",
        default="5,10",
        help="前视交易日，逗号分隔（默认 5,10）",
    )
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    try:
        horizons = sorted({int(value) for value in args.horizon.split(",") if value.strip()})
    except ValueError:
        print("错误：--horizon 需要逗号分隔的整数", file=sys.stderr)
        return 2
    if not horizons or min(horizons) <= 0:
        print("错误：--horizon 必须是正整数", file=sys.stderr)
        return 2

    buckets = validate(args.start, args.end, horizons)
    if not buckets:
        print("样本不足：区间内没有可评估的主线判定（只报样本数 0）")
        return 0

    print(f"区间：{args.start} ~ {args.end}")
    print(_format_table(buckets))
    print()
    print("口径说明：板块收益 = sector_daily.change_pct 复利；全市场等权 = 当日")
    print("全部板块 change_pct 均值复利；样本 < %d 只报样本数。" % MIN_SAMPLES)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
