# -*- coding: utf-8 -*-
"""买向形态「预测点 + 确认点」的行情验证（离线 DuckDB，无需联网）。

验证目标：形态点之后是否真的出现一波上涨行情？
口径（与用户问题对齐）：
  - 确认点验证：确认日收盘买入，看未来 N=20/60 根内的最大涨幅（相对确认日收盘），
    以及期间是否先跌破保护位（确认日收盘 -2% 附近的结构低点）。
  - 预测点验证：预测日收盘买入（更便宜），看预测日 → 确认日的提前收益 +
    确认日之后的延续收益。
  - 「验证成功」的定义分三档：
      strong: 20 根内最大涨幅 ≥ +15%（一波像样的上涨）
      mild:   20 根内最大涨幅 ≥ +8%（温和上涨）
      fail:   先跌破止损位 / 20 根内最大涨幅 < +8%
  - 输出按 形态 × 点类型(确认/预测) × 分数段 汇总，并给失败样本明细，
    用于归因：特殊行情 / 方案不合理 / 代码错误 / 分数过低。
"""
import argparse
import os
import sys
from collections import defaultdict

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ChanAnalyse.Chan import CChan                      # noqa: E402
from ChanAnalyse.ChanConfig import CChanConfig          # noqa: E402
from ChanAnalyse.Common.CEnum import AUTYPE, KL_TYPE    # noqa: E402
from WebAPI.pattern_detector import _klus, run_detection  # noqa: E402

DATA_SRC = "custom:DuckDBAPI.CDuckDB"
KL = KL_TYPE.K_DAY
KL_NAME = "K_DAY"

STOP_PCT = 0.02        # 与预测引擎 stop_pct 同口径
HORIZON = 20           # 主观察窗（根）
STRONG = 0.15
MILD = 0.08


def fwd_stats(candles, idx, ref_low):
    """idx 买入后 HORIZON 根内的统计：最大涨幅、是否先破位。"""
    n = len(candles)
    hi = min(n, idx + 1 + HORIZON)
    if idx + 1 >= n:
        return None
    base = float(candles[idx].close)
    stop = min(base, ref_low) * (1 - STOP_PCT)
    max_gain = -1.0
    hit_stop = False
    stop_first = False  # 先破位后创新高 = 破位在先
    gained = False
    for j in range(idx + 1, hi):
        c = float(candles[j].close)
        gain = (c - base) / base
        if gain > max_gain:
            max_gain = gain
        if c >= base * (1 + MILD):
            gained = True
        if c < stop and not gained:
            hit_stop = True
            break
        if c < stop:
            hit_stop = True
            break
    return {"max_gain": max_gain, "hit_stop": hit_stop, "n_after": n - idx - 1}


def outcome_of(st):
    if st is None:
        return "no_data"
    if st["hit_stop"]:
        return "fail_stop"
    if st["max_gain"] >= STRONG:
        return "strong"
    if st["max_gain"] >= MILD:
        return "mild"
    return "fail_flat"


def score_band(score):
    if score is None:
        return "no_score"
    if score >= 80:
        return "80+"
    if score >= 60:
        return "60-79"
    if score >= 45:
        return "45-59"
    return "<45"


def analyse(code):
    chan = CChan(code=code, data_src=DATA_SRC, lv_list=[KL], autype=AUTYPE.QFQ)
    kl = chan[KL]
    candles = _klus(kl)
    hits = [h for h in run_detection(kl.bi_list, kl) if h.direction == "buy"]
    rows = []
    for h in hits:
        entry_struct_low = None
        # 保护位：结构区间（含段3）低点 —— 与预测引擎 guard 口径一致
        lo = h.struct_begin_idx
        hi_ = min(h.struct_end_idx, len(candles) - 1)
        if 0 <= lo <= hi_:
            entry_struct_low = min(float(candles[j].low) for j in range(lo, hi_ + 1))
        # 确认点
        if h.breakout.confirm_idx is not None and h.breakout.confirm_idx < len(candles) - 1:
            st = fwd_stats(candles, h.breakout.confirm_idx, entry_struct_low)
            rows.append({
                "kind": "confirm", "code": code, "type": h.pattern_type,
                "idx": h.breakout.confirm_idx, "date": str(candles[h.breakout.confirm_idx].time),
                "score": h.score, "qual": h.qual, "veto": h.veto or h.breakout.veto,
                "invalid": h.breakout.invalidated, "st": st, "oc": outcome_of(st),
                "n": len(candles),
            })
        # 预测点
        if h.pre_idx is not None and h.pre_idx < len(candles) - 1:
            st = fwd_stats(candles, h.pre_idx, entry_struct_low)
            rows.append({
                "kind": "predict", "code": code, "type": h.pattern_type,
                "idx": h.pre_idx, "date": str(candles[h.pre_idx].time),
                "score": h.pre_score, "qual": h.pre_qual, "veto": h.pre_veto,
                "invalid": False, "st": st, "oc": outcome_of(st),
                "pre_outcome": h.pre_outcome, "n": len(candles),
            })
    return rows


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--code", default="")
    ap.add_argument("--show-fails", type=int, default=12, help="每形态最多展示的失败样本数")
    args = ap.parse_args()

    if args.code:
        codes = [args.code]
    else:
        import duckdb
        con = duckdb.connect(os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "Data", "kl_store.duckdb"), read_only=True)
        codes = [r[0] for r in con.execute(
            f"select distinct code from kline where kl_type='{KL_NAME}' order by code"
        ).fetchall()]
        con.close()

    all_rows = []
    skip = 0
    for i, code in enumerate(codes, 1):
        try:
            all_rows.extend(analyse(code))
        except Exception as e:
            skip += 1
            print(f"  [跳过] {code}: {e}", file=sys.stderr)
        if i % 10 == 0:
            print(f"  ... {i}/{len(codes)}", file=sys.stderr)

    print(f"\n股票 {len(codes)} 只（跳过 {skip}），买向信号点 {len(all_rows)} 个\n")

    # 汇总 1：形态 × 点类型
    agg = defaultdict(lambda: defaultdict(int))
    for r in all_rows:
        agg[(r["type"], r["kind"])][r["oc"]] += 1
    print("=" * 86)
    print("【表1】形态 × 点类型 → 行情结局（strong ≥15% / mild ≥8% / fail_stop 破位 / fail_flat 平盘）")
    print("=" * 86)
    hdr = f"{'形态':<20}{'点':>7}{'总数':>6}{'大涨':>6}{'小涨':>6}{'破位':>6}{'平盘':>6}{'无数据':>7}{'胜率(涨)':>9}"
    print(hdr)
    for (t, k) in sorted(agg):
        c = agg[(t, k)]
        tot = sum(c.values())
        win = c["strong"] + c["mild"]
        wr = win / tot if tot else 0
        print(f"{t:<20}{k:>7}{tot:>6}{c['strong']:>6}{c['mild']:>6}"
              f"{c['fail_stop']:>6}{c['fail_flat']:>6}{c['no_data']:>7}{wr:>8.0%}")

    # 汇总 2：分数段 × 结局（回答问题4：低分是否该隐藏）
    print()
    print("=" * 86)
    print("【表2】分数段 × 点类型 → 行情结局（判断低分段的验证质量）")
    print("=" * 86)
    agg2 = defaultdict(lambda: defaultdict(int))
    for r in all_rows:
        agg2[(score_band(r["score"]), r["kind"])][r["oc"]] += 1
    print(f"{'分数段':<10}{'点':>7}{'总数':>6}{'大涨':>6}{'小涨':>6}{'破位':>6}{'平盘':>6}{'胜率(涨)':>9}")
    for (b, k) in sorted(agg2):
        c = agg2[(b, k)]
        tot = sum(c.values())
        win = c["strong"] + c["mild"]
        wr = win / tot if tot else 0
        print(f"{b:<10}{k:>7}{tot:>6}{c.get('strong',0):>6}{c.get('mild',0):>6}"
              f"{c.get('fail_stop',0):>6}{c.get('fail_flat',0):>6}{wr:>8.0%}")

    # 汇总 3：预测点的三态 vs 实际行情（交叉验证：预测引擎自己的三态判定准不准）
    print()
    print("=" * 86)
    print("【表3】预测点三态（引擎判定） vs 实际行情结局（外部口径）")
    print("=" * 86)
    agg3 = defaultdict(lambda: defaultdict(int))
    for r in all_rows:
        if r["kind"] == "predict":
            agg3[r.get("pre_outcome") or "?"][r["oc"]] += 1
    print(f"{'引擎三态':<12}{'总数':>6}{'大涨':>6}{'小涨':>6}{'破位':>6}{'平盘':>6}{'胜率(涨)':>9}")
    for o in sorted(agg3):
        c = agg3[o]
        tot = sum(c.values())
        win = c["strong"] + c["mild"]
        wr = win / tot if tot else 0
        print(f"{o:<12}{tot:>6}{c.get('strong',0):>6}{c.get('mild',0):>6}"
              f"{c.get('fail_stop',0):>6}{c.get('fail_flat',0):>6}{wr:>8.0%}")

    # 失败样本明细（按形态，分数高的优先——高分失败才是真问题）
    print()
    print("=" * 86)
    print(f"【表4】失败样本明细（每形态最多 {args.show_fails} 个，分数降序——高分失败优先归因）")
    print("=" * 86)
    by_type = defaultdict(list)
    for r in all_rows:
        if r["oc"] in ("fail_stop", "fail_flat"):
            by_type[r["type"]].append(r)
    for t in sorted(by_type):
        rs = sorted(by_type[t], key=lambda r: -(r["score"] or 0))[: args.show_fails]
        print(f"\n-- {t}（失败 {len(by_type[t])} 个，展示前 {len(rs)}）--")
        for r in rs:
            mg = f"{r['st']['max_gain']:+.1%}" if r["st"] else "  n/a"
            print(f"  {r['code']} {r['date'][:10]} [{r['kind']}] 分{r['score'] or '-'} {r['qual'] or ''}"
                  f"  最大涨幅 {mg}  {'破位' if r['oc']=='fail_stop' else '平盘'}"
                  + (f"  veto={r['veto']}" if r["veto"] else "")
                  + (f"  pre_outcome={r.get('pre_outcome')}" if r['kind'] == 'predict' else ""))


if __name__ == "__main__":
    main()
