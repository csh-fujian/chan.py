# -*- coding: utf-8 -*-
"""真实行情上的形态预测统计（离线 DuckDB，无需联网）。

用法：
  .venv/bin/python Debug/pattern_predict_stats.py                          # 全部 49 只日线（买向）
  .venv/bin/python Debug/pattern_predict_stats.py --code sz.000001
  .venv/bin/python Debug/pattern_predict_stats.py --direction sell         # 卖向 14 形态

输出：每个形态的确认信号数 / 有预测点数 / 三态分布 / 预测点相对确认点的
提前量（trading bars），用于判断预测是否真的「更早」而不是事后诸葛。
"""

import argparse
import os
import sys
from collections import Counter, defaultdict

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ChanAnalyse.Chan import CChan                      # noqa: E402
from ChanAnalyse.ChanConfig import CChanConfig          # noqa: E402
from ChanAnalyse.Common.CEnum import AUTYPE, KL_TYPE    # noqa: E402
from WebAPI.pattern_detector import _klus, run_detection  # noqa: E402

DATA_SRC = "custom:DuckDBAPI.CDuckDB"
KL = KL_TYPE.K_DAY
KL_NAME = "K_DAY"


def analyse(code: str, direction: str) -> dict:
    chan = CChan(code=code, data_src=DATA_SRC, lv_list=[KL], autype=AUTYPE.QFQ)
    kl = chan[KL]
    candles = _klus(kl)
    hits = run_detection(kl.bi_list, kl)
    out = defaultdict(list)
    for h in hits:
        if h.direction != direction:
            continue
        out[h.pattern_type].append({
            "confirm_idx": h.breakout.confirm_idx,
            "pre_idx": h.pre_idx,
            "outcome": h.pre_outcome,
            "pre_score": h.pre_score,
            "pre_veto": h.pre_veto,
            "n": len(candles),
        })
    return out, len(candles)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--code", default="")
    ap.add_argument("--direction", default="buy", choices=["buy", "sell"],
                    help="统计买向或卖向形态（卖向 14 种）")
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

    print(f"股票数: {len(codes)}  周期: {KL_TYPE}  方向: {args.direction}\n")
    by_type = defaultdict(lambda: {"signals": 0, "pred": 0,
                                   "outcome": Counter(), "lead": []})
    total_bars = 0
    failures = 0
    for i, code in enumerate(codes, 1):
        try:
            res, n = analyse(code, args.direction)
        except Exception as e:
            failures += 1
            print(f"  [跳过] {code}: {e}")
            continue
        total_bars += n
        for ptype, items in res.items():
            agg = by_type[ptype]
            for it in items:
                agg["signals"] += 1
                if it["pre_idx"] is not None:
                    agg["pred"] += 1
                    agg["outcome"][it["outcome"]] += 1
                    if it["confirm_idx"] is not None:
                        agg["lead"].append(it["confirm_idx"] - it["pre_idx"])
        if i % 10 == 0:
            print(f"  ... {i}/{len(codes)}")

    print(f"\n总 K 线: {total_bars}  跳过: {failures}\n")
    hdr = f"{'形态':<20}{'确认信号':>8}{'有预测':>8}{'预测率':>8}{'确认':>6}{'失败':>6}{'待定':>6}{'平均提前':>10}"
    print(hdr)
    print("-" * len(hdr.encode("gbk", errors="ignore")))
    for ptype in sorted(by_type):
        a = by_type[ptype]
        rate = a["pred"] / a["signals"] if a["signals"] else 0
        oc = a["outcome"]
        lead = sum(a["lead"]) / len(a["lead"]) if a["lead"] else 0
        print(f"{ptype:<20}{a['signals']:>8}{a['pred']:>8}{rate:>7.0%}"
              f"{oc['confirmed']:>6}{oc['failed']:>6}{oc['pending']:>6}{lead:>9.1f}根")

    total_sig = sum(a["signals"] for a in by_type.values())
    total_pred = sum(a["pred"] for a in by_type.values())
    if total_sig:
        print(f"\n合计: {total_sig} 个{args.direction}向确认信号，其中 {total_pred} 个在破位前给出过预测"
              f"（{total_pred / total_sig:.0%}）")


if __name__ == "__main__":
    main()