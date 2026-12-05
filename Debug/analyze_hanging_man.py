"""高位吊颈线误判分析（sh.000001 日线）。

判定规则（用户口径）：
  信号确认后 **7 个交易日内**，若存在某个收盘价 ≤ 吊颈线最低点 × 1.02
  （「接近最低点」，2% 容差），则认定判断成功；否则失败。

输出：
  - 逐条信号明细（日期 / 分数 / 量比 / 5 日线斜率 / 后续是否触及 / 最小收盘距离）
  - 失败原因归类统计
  - 第 2 问：按 5 日线斜率三分（上升 / 平缓 / 下降），统计成功率与分数分布

用法：
  PYTHONIOENCODING=utf-8 .venv/Scripts/python.exe Debug/analyze_hanging_man.py
"""
from __future__ import annotations

import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import duckdb  # noqa: E402

from ChanAnalyse.DataAPI.KLineStore import str_to_ctime  # noqa: E402
from ChanAnalyse.KLine.KLine_Unit import CKLine_Unit  # noqa: E402
from ChanAnalyse.Common.CEnum import DATA_FIELD  # noqa: E402
from WebAPI.pattern_detector import detect_hanging_man  # noqa: E402
from WebAPI.pattern_meta import DETECT_PARAMS  # noqa: E402

CODE = "sh.000001"
KL_TYPE_NAME = "K_DAY"
AUTYPE = "QFQ"
FORWARD_BARS = 7
NEAR_LOW_TOL = 1.02
DB = str(ROOT / "Data" / "kl_store.duckdb")
# 5 日线斜率分档阈值（%/日）：一周不足 1% 的移动，语义上就是「平缓」
FLAT_SLOPE = 0.15


def load_candles() -> list:
    """DuckDB 原始 K 线 → CKLine_Unit 列表。

    直接造真实的 CKLine_Unit（而非私有轻量类），是为了让检测器里的
    `_volume()`（读 trade_info.metric）等取值路径与生产完全一致 ——
    否则量比会恒为 0，证据轴全判失败、分数全被压在 59。
    """
    con = duckdb.connect(DB, read_only=True)
    rows = con.execute(
        """
        SELECT time_key, open, high, low, close, volume, turnover, turnover_rate
        FROM kline
        WHERE code = ? AND kl_type = ? AND autype = ?
        ORDER BY time_key
        """,
        [CODE, KL_TYPE_NAME, AUTYPE],
    ).fetchall()
    con.close()
    out = []
    for time_key, o, h, l, c, v, to, tr in rows:
        out.append(CKLine_Unit({
            DATA_FIELD.FIELD_TIME: str_to_ctime(time_key),
            DATA_FIELD.FIELD_OPEN: float(o),
            DATA_FIELD.FIELD_HIGH: float(h),
            DATA_FIELD.FIELD_LOW: float(l),
            DATA_FIELD.FIELD_CLOSE: float(c),
            DATA_FIELD.FIELD_VOLUME: float(v) if v is not None else None,
            DATA_FIELD.FIELD_TURNOVER: float(to) if to is not None else None,
            DATA_FIELD.FIELD_TURNRATE: float(tr) if tr is not None else None,
        }))
    return out


def ma_slope(candles, idx: int, window: int = 5) -> float:
    """5 日均线斜率（%/日）：对最近 window 根收盘做线性回归，按均价归一化。"""
    lo = max(0, idx - window + 1)
    closes = [float(c.close) for c in candles[lo:idx + 1]]
    n = len(closes)
    if n < 3:
        return 0.0
    xs = list(range(n))
    mx = sum(xs) / n
    my = sum(closes) / n
    num = sum((xs[i] - mx) * (closes[i] - my) for i in range(n))
    den = sum((xs[i] - mx) ** 2 for i in range(n))
    return (num / den / my * 100) if den and my else 0.0


def trend_label(slope_pct: float) -> str:
    if slope_pct >= FLAT_SLOPE:
        return "上升"
    if slope_pct <= -FLAT_SLOPE:
        return "下降"
    return "平缓"


def main() -> None:
    candles = load_candles()
    print(f"{CODE} {KL_TYPE_NAME} 共 {len(candles)} 根 K 线 "
          f"（{candles[0].time.toDateStr('-')} ~ {candles[-1].time.toDateStr('-')}）")
    # 与生产口径一致：涨跌停制度（1996-12-16）前不检测
    from WebAPI.pattern_detector import _pre_limit_start_offset
    offset = _pre_limit_start_offset(candles)
    if offset:
        print(f"过滤涨跌停制度前 K 线 {offset} 根（截止 1996-12-16）")
        candles = candles[offset:]

    hits = detect_hanging_man([], candles, DETECT_PARAMS)
    print(f"检测到高位吊颈线信号 {len(hits)} 个\n")

    results = []
    for h in hits:
        i = h.struct_end_idx
        if i + FORWARD_BARS >= len(candles):
            continue
        c = candles[i]
        low = float(c.low)
        near = low * NEAR_LOW_TOL
        fwd = candles[i + 1:i + 1 + FORWARD_BARS]
        min_close = min(float(x.close) for x in fwd)
        touched = min_close <= near
        gap_pct = (min_close / low - 1) * 100
        slope = ma_slope(candles, i)
        full = float(c.high) - low
        results.append({
            "date": c.time.toDateStr("-"),
            "idx": i,
            "score": h.score,
            "qual": h.qual,
            "veto": h.veto,
            "vr": round(h.breakout.volume_ratio, 2),
            "low": low,
            "min_close": min_close,
            "gap_pct": round(gap_pct, 2),
            "touch": touched,
            "slope": round(slope, 3),
            "trend": trend_label(slope),
            "body_pct": round(abs(float(c.close) - float(c.open)) / max(full, 1e-9) * 100, 1),
            # 下影线 / 实体 倍数（吊颈线的核心几何）
            "shadow_ratio": round(
                (min(float(c.open), float(c.close)) - low) / max(abs(float(c.close) - float(c.open)), 1e-9), 2
            ),
        })

    ok = [r for r in results if r["touch"]]
    bad = [r for r in results if not r["touch"]]
    print(f"可评估信号 {len(results)} 个：成功 {len(ok)}，失败 {len(bad)}")
    if results:
        print(f"成功率 {len(ok) / len(results) * 100:.1f}%\n")

    print("=" * 118)
    print("逐条明细")
    print("=" * 118)
    print(f"{'日期':<12}{'分数':>5}{'量比':>7}{'实体%':>7}{'影/体':>7}{'斜率%/日':>10}{'趋势':>6}"
          f"{'最低':>10}{'期后最低收':>11}{'差距%':>8}{'结果':>6}")
    for r in results:
        print(f"{r['date']:<12}{r['score']:>5}{r['vr']:>7.2f}{r['body_pct']:>7.1f}"
              f"{r['shadow_ratio']:>7.1f}{r['slope']:>10.3f}{r['trend']:>6}"
              f"{r['low']:>10.2f}{r['min_close']:>11.2f}{r['gap_pct']:>8.2f}"
              f"{'成功' if r['touch'] else '失败':>6}")

    print("\n" + "=" * 118)
    print("失败原因分类")
    print("=" * 118)
    checks = [
        ("无量（量比 < 1.5，证据轴无法确认）", lambda r: r["vr"] < 1.5),
        ("实体偏大（实体占全幅 > 20%）", lambda r: r["body_pct"] > 20),
        ("影线偏短（下影 < 实体 3 倍）", lambda r: r["shadow_ratio"] < 3),
        ("趋势非平缓（上升或下降）", lambda r: r["trend"] != "平缓"),
    ]
    for label, cond in checks:
        n = sum(1 for r in bad if cond(r))
        print(f"  {label}: {n} / {len(bad)}")
    if bad:
        avg_gap = sum(r["gap_pct"] for r in bad) / len(bad)
        print(f"  失败样本平均「期后最低收盘距最低点」: +{avg_gap:.2f}%")

    print("\n" + "=" * 118)
    print("第 2 问：按 5 日线斜率趋势分组")
    print("=" * 118)
    print(f"{'趋势':<8}{'数量':>6}{'成功':>6}{'成功率':>9}{'平均分':>8}{'平均量比':>10}{'分数区间':>14}")
    for t in ("上升", "平缓", "下降"):
        g = [r for r in results if r["trend"] == t]
        if not g:
            print(f"{t:<8}{0:>6}{'-':>6}{'-':>9}{'-':>8}{'-':>10}{'-':>14}")
            continue
        gok = sum(1 for r in g if r["touch"])
        scores = [r["score"] for r in g]
        vrs = [r["vr"] for r in g]
        print(f"{t:<8}{len(g):>6}{gok:>6}{gok / len(g) * 100:>8.1f}%"
              f"{sum(scores) / len(scores):>8.1f}{sum(vrs) / len(vrs):>10.2f}"
              f"{f'{min(scores)}~{max(scores)}':>14}")

    print("\n分数分布:", dict(sorted(Counter(r["score"] for r in results).items())))
    print("量比分布（分位）:", end=" ")
    vrs = sorted(r["vr"] for r in results)
    if vrs:
        q = lambda p: vrs[min(len(vrs) - 1, int(len(vrs) * p))]
        print(f"min={vrs[0]:.2f} p25={q(.25):.2f} p50={q(.5):.2f} p75={q(.75):.2f} max={vrs[-1]:.2f}")
    print("量比 ≥ 1.5 的信号数:", sum(1 for r in results if r["vr"] >= 1.5), "/", len(results))

    # ------------------------------------------------------------------
    # 补充分析 A：判定容差灵敏度（「接近最低点」的 2% 容差是否在扛数据）
    # ------------------------------------------------------------------
    print("\n" + "=" * 118)
    print("补充 A：容差灵敏度（收盘 ≤ 最低点 × (1+tol)）")
    print("=" * 118)
    for tol in (0.0, 0.01, 0.02, 0.03):
        okn = 0
        for h in hits:
            i = h.struct_end_idx
            if i + FORWARD_BARS >= len(candles):
                continue
            low = float(candles[i].low)
            okn += any(
                float(x.close) <= low * (1 + tol)
                for x in candles[i + 1:i + 1 + FORWARD_BARS]
            )
        print(f"  tol={tol:.0%}: 成功 {okn} / {len(results)}（{okn / len(results) * 100:.1f}%）")

    # ------------------------------------------------------------------
    # 补充分析 B：分数是否有区分度（59 组 vs 100 组的成功率）
    # ------------------------------------------------------------------
    print("\n" + "=" * 118)
    print("补充 B：分数组 vs 判定成败（分数有没有区分度）")
    print("=" * 118)
    for s in sorted({r["score"] for r in results}):
        g = [r for r in results if r["score"] == s]
        gok = sum(1 for r in g if r["touch"])
        print(f"  分数 {s}: {len(g)} 个，成功 {gok}（{gok / len(g) * 100:.1f}%）")

    # ------------------------------------------------------------------
    # 补充分析 C：失败样本与既有失效标志（invalidated）的重合度
    # ------------------------------------------------------------------
    print("\n" + "=" * 118)
    print("补充 C：失败样本 vs 既有失效标志（收盘升破形态最高价）")
    print("=" * 118)
    inv = 0
    inv_fail = 0
    for h in hits:
        i = h.struct_end_idx
        if i + FORWARD_BARS >= len(candles):
            continue
        if h.breakout.invalidated:
            inv += 1
            if not any(
                float(x.close) <= float(candles[i].low) * NEAR_LOW_TOL
                for x in candles[i + 1:i + 1 + FORWARD_BARS]
            ):
                inv_fail += 1
    print(f"  被标失效（invalidated）信号: {inv} 个，其中按 7 日口径判定失败: {inv_fail} 个")
    print(f"  28 个失败样本中被标失效: "
          f"{sum(1 for h in hits if h.breakout.invalidated and h.struct_end_idx + FORWARD_BARS < len(candles) and not any(float(x.close) <= float(candles[h.struct_end_idx].low) * NEAR_LOW_TOL for x in candles[h.struct_end_idx + 1:h.struct_end_idx + 1 + FORWARD_BARS]))} 个")

    # ------------------------------------------------------------------
    # 补充分析 D：失败样本的后续走势（没跌到最低点，那涨到哪了）
    # ------------------------------------------------------------------
    print("\n" + "=" * 118)
    print("补充 D：失败样本后续 7 日最高收盘 vs 信号收盘（反向运行幅度）")
    print("=" * 118)
    print(f"{'日期':<12}{'分数':>5}{'量比':>7}{'趋势':>6}{'信号收':>10}{'7日最高收':>11}{'反向涨幅%':>10}")
    for r in bad:
        i = r["idx"]
        mx = max(float(x.close) for x in candles[i + 1:i + 1 + FORWARD_BARS])
        sig_close = float(candles[i].close)
        print(f"{r['date']:<12}{r['score']:>5}{r['vr']:>7.2f}{r['trend']:>6}"
              f"{sig_close:>10.2f}{mx:>11.2f}{(mx / sig_close - 1) * 100:>10.2f}")


if __name__ == "__main__":
    main()
