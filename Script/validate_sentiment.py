# -*- coding: utf-8 -*-
"""市场情绪判定的统计区分度验证（Phase 3 Task 3.3，只读、不写库）。

对 ``market_daily`` 的每个交易日，用与线上完全相同的纯函数
（``WebAPI.predictions.sentiment.compute_sentiment``）重算 verdict，再统计
「该状态之后 T+N 个交易日」上证指数（``sh.000001``）的涨跌幅分布：

- 样本数 / 均值 / 中位数 / 上涨占比（胜率）；
- **样本数 < 30 的状态只报样本数，不给结论**（避免小样本过度解读）；
- 情绪是市场级环境变量，本脚本**不产买卖信号**，输出末尾统一附免责。

用法::

    PYTHONPATH=. .venv/Scripts/python.exe Script/validate_sentiment.py \\
        --start 2026-01-01 --end 2026-12-11 --horizon 5,10

数据缺失（DuckDB 无 ``market_daily`` 或指数日线）时打印「暂无数据」并以
退出码 0 结束（失败开放，与其它只读脚本一致）。
"""

from __future__ import annotations

import argparse
import statistics
import sys
from datetime import date, timedelta
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from WebAPI.disclaimer import DISCLAIMER  # noqa: E402
from WebAPI.predictions import sentiment  # noqa: E402
from WebAPI.signals import kl_reader  # noqa: E402

BENCHMARK = "sh.000001"
#: 低于该样本数只报样本数，不给胜率/收益结论。
MIN_SAMPLES = 30
#: 状态展示顺序（判定优先级 + 无结论档）。
VERDICT_ORDER = (
    sentiment.VERDICT_CLIMAX,
    sentiment.VERDICT_EBB,
    sentiment.VERDICT_ICE,
    sentiment.VERDICT_WARM,
    sentiment.VERDICT_UNCLEAR,
    sentiment.VERDICT_INSUFFICIENT,
)
NO_DATA_TEXT = "暂无数据：需要 market_daily 与 sh.000001 日线"


def _parse_horizons(text: str) -> list[int]:
    """``"5,10"`` → ``[5, 10]``（非法项忽略，空则回退 5/10）。"""
    values: list[int] = []
    for part in str(text or "").split(","):
        part = part.strip()
        if not part:
            continue
        try:
            value = int(part)
        except ValueError:
            continue
        if value > 0 and value not in values:
            values.append(value)
    return values or [5, 10]


def _index_closes(start: str, end: str) -> dict[str, float]:
    """指数日线 ``{date: close}``（只保留有效正收盘价）。"""
    bars = kl_reader.daily_bars(BENCHMARK, start=start, end=end) or []
    closes: dict[str, float] = {}
    for bar in bars:
        day = str(bar.get("date") or "")[:10]
        close = bar.get("close")
        if day and close is not None and float(close) > 0:
            closes[day] = float(close)
    return closes


def _forward_return(
    dates: list[str], closes: dict[str, float], day: str, horizon: int
) -> float | None:
    """``day`` 收盘 → 其后第 ``horizon`` 个指数交易日收盘的涨跌幅（%）。"""
    if day not in closes:
        return None
    try:
        position = dates.index(day)
    except ValueError:
        return None
    target = position + horizon
    if target >= len(dates):
        return None
    entry = closes[day]
    exit_ = closes[dates[target]]
    if entry <= 0:
        return None
    return (exit_ / entry - 1.0) * 100.0


def _bootstrap_ci(values: list[float], rounds: int = 2000) -> tuple[float, float]:
    """均值的 bootstrap 95% 置信区间（固定种子，可复现）。

    样本量小（n≈40）时只报均值会显得比实际更确定；CI 跨 0 就说明「方向不显著」。
    用 numpy（pandas 已依赖）做 2000 次有放回重采样，固定种子保证同一数据出同一
    CI。numpy 不可用时返回 ``None, None``（脚本仍可用，只是没有 CI 列）。
    """
    try:
        import numpy as np
    except Exception:  # noqa: BLE001 - 可选增强，不阻断报告
        return None, None
    array = np.asarray(values, dtype=float)
    if array.size == 0:
        return None, None
    rng = np.random.default_rng(20261213)
    means = rng.choice(array, size=(rounds, array.size), replace=True).mean(axis=1)
    return float(np.percentile(means, 2.5)), float(np.percentile(means, 97.5))


def _stats(returns: list[float]) -> dict:
    ci_low, ci_high = _bootstrap_ci(returns)
    return {
        "samples": len(returns),
        "mean": statistics.fmean(returns) if returns else None,
        "median": statistics.median(returns) if returns else None,
        "win": (sum(1 for value in returns if value > 0) / len(returns))
        if returns
        else None,
        "ci_low": ci_low,
        "ci_high": ci_high,
    }


def build_report(rows: list[dict], closes: dict[str, float], horizons: list[int]) -> str:
    """按 verdict × horizon 汇总并渲染 markdown 表（样本不足只报样本数）。"""
    dates = sorted(closes)
    by_verdict: dict[str, list[dict]] = {verdict: [] for verdict in VERDICT_ORDER}
    for index in range(len(rows)):
        today = rows[index]
        day = str(today.get("trade_date") or "")[:10]
        result = sentiment.compute_sentiment(day, today, rows[:index])
        if result is None:
            continue
        by_verdict.setdefault(result["verdict"], []).append(
            {"day": day, "score": result["score"]}
        )

    lines = [
        "# 市场情绪判定统计验证",
        "",
        f"- 区间：{rows[0].get('trade_date')} → {rows[-1].get('trade_date')}"
        f"（{len(rows)} 个交易日）",
        f"- 基准：{BENCHMARK} 收盘价；样本 < {MIN_SAMPLES} 的状态只报样本数",
        "- 口径：状态判定之后的 T+N 指数涨跌幅，仅作区分度参考，不是收益预测。",
        "- 显著性：均值 95% 置信区间为 bootstrap 2000 次（固定种子）；CI 跨 0 记「否」。",
        "",
        "## 状态样本分布",
        "",
        "| 状态 | 判定次数 |",
        "|---|---|",
    ]
    for verdict in VERDICT_ORDER:
        lines.append(f"| {verdict} | {len(by_verdict.get(verdict, []))} |")
    unknown = [key for key in by_verdict if key not in VERDICT_ORDER]
    for verdict in unknown:
        lines.append(f"| {verdict} | {len(by_verdict[verdict])} |")

    for horizon in horizons:
        lines.extend(
            [
                "",
                f"## T+{horizon} 指数涨跌幅",
                "",
                "| 状态 | 样本数 | 均值 | 中位数 | 上涨占比 | 均值95%CI | 显著偏离0 |",
                "|---|---|---|---|---|---|---|",
            ]
        )
        for verdict in VERDICT_ORDER:
            items = by_verdict.get(verdict, [])
            returns = []
            for item in items:
                value = _forward_return(dates, closes, item["day"], horizon)
                if value is not None:
                    returns.append(value)
            if not returns:
                lines.append(f"| {verdict} | 0 | - | - | - | - | - |")
                continue
            stats = _stats(returns)
            if stats["samples"] < MIN_SAMPLES:
                lines.append(
                    f"| {verdict} | {stats['samples']} | 样本不足，不给结论 "
                    "| - | - | - | - |"
                )
                continue
            if stats["ci_low"] is None:
                ci_text, significant = "暂无", "-"
            else:
                ci_text = f"[{stats['ci_low']:+.2f}%, {stats['ci_high']:+.2f}%]"
                significant = (
                    "是"
                    if stats["ci_low"] > 0 or stats["ci_high"] < 0
                    else "否"
                )
            lines.append(
                "| {v} | {n} | {mean:+.2f}% | {median:+.2f}% | {win:.1%} "
                "| {ci} | {sig} |".format(
                    v=verdict,
                    n=stats["samples"],
                    mean=stats["mean"],
                    median=stats["median"],
                    win=stats["win"],
                    ci=ci_text,
                    sig=significant,
                )
            )

    lines.extend(
        [
            "",
            f"> {DISCLAIMER}",
            "",
        ]
    )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="市场情绪判定统计验证（只读）")
    parser.add_argument("--start", default="", help="起始交易日 YYYY-MM-DD")
    parser.add_argument("--end", default="", help="结束交易日 YYYY-MM-DD（含）")
    parser.add_argument("--horizon", default="5,10", help="持有期，如 5,10")
    parser.add_argument("--out", default="", help="输出 markdown 文件（可选）")
    args = parser.parse_args(argv)

    end = (args.end or date.today().isoformat())[:10]
    start = (args.start or "")[:10]
    if not start:
        try:
            start = (date.fromisoformat(end) - timedelta(days=365)).isoformat()
        except ValueError:
            start = "1990-01-01"

    rows = kl_reader.market_daily_series(start, end)
    if not rows:
        print(NO_DATA_TEXT)
        return 0
    rows = sorted(
        (row for row in rows if row.get("trade_date")),
        key=lambda row: str(row["trade_date"]),
    )
    closes = _index_closes(start, end)
    if not closes:
        print(NO_DATA_TEXT)
        return 0

    report = build_report(rows, closes, _parse_horizons(args.horizon))
    print(report)
    if args.out:
        Path(args.out).write_text(report, encoding="utf-8")
        print(f"\n已写入 {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
