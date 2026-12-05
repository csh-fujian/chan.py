# -*- coding: utf-8 -*-
"""杯柄漏斗诊断：统计每个杯底卡在哪一步（重写后调参用）。

运行：PYTHONIOENCODING=utf-8 .venv/Scripts/python.exe Debug/diag_cup_funnel.py sh.000852 [--around 2025-07-24]
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ChanAnalyse.Chan import CChan                                # noqa: E402
from ChanAnalyse.Common.CEnum import AUTYPE, KL_TYPE               # noqa: E402
from WebAPI import pattern_detector as pd                          # noqa: E402
from WebAPI.pattern_meta import DETECT_PARAMS                      # noqa: E402

P = {**DETECT_PARAMS}


def d(k):
    return pd._klu_time_key(k)[:10].replace("/", "-")


def main(code, around=None):
    chan = CChan(code=code, data_src="custom:DuckDBAPI.CDuckDB",
                 lv_list=[KL_TYPE.K_DAY], autype=AUTYPE.QFQ)
    kl = chan[KL_TYPE.K_DAY]
    candles = pd._klus(kl)
    n = len(candles)
    half = P["cup_pivot_half"]
    probe_lo = P["min_pattern_bars"]
    probe_hi = n - P["handle_max_bars"] - P["invalid_window"] - 5
    stat = {}

    def bump(k):
        stat[k] = stat.get(k, 0) + 1

    rows = []
    for b in range(probe_lo, probe_hi + 1):
        if not pd._cup_is_valley(candles, b, half):
            bump("not_valley")
            continue
        bump("valley")
        lip = pd._cup_left_rim(candles, b, P)
        if lip is None:
            bump("no_left_rim")
            continue
        lip_high = float(candles[lip].high)
        low = float(candles[b].low)
        depth = (lip_high - low) / lip_high
        if not (P["cup_depth_band"][0] <= depth <= P["cup_depth_hard_max"]):
            bump("depth")
            continue
        rim = pd._cup_right_rim(candles, b, lip_high, P)
        if rim is None:
            bump("no_right_rim")
            continue
        ok, feat = pd._cup_u_shape(candles, lip, b, rim, P)
        if not ok:
            bump("u_shape")
            continue
        vok, vfeat = pd._cup_decline_vol(candles, lip, b, P)
        if not vok:
            bump("decline_vol")
            continue
        cup_avg = pd._vol_features(candles, lip, rim, P)["avg_vol"]
        h = pd._find_handle(candles, rim, low, lip_high, cup_avg, P)
        if h is None:
            bump("handle")
            continue
        bump("handle_ok")
        rows.append((b, lip, rim, h, depth, feat, vfeat))

    print(f"{code}: {n} 根")
    for k in ("valley", "no_left_rim", "depth", "no_right_rim", "u_shape",
              "decline_vol", "handle", "handle_ok"):
        print(f"  {k:14s} {stat.get(k, 0)}")
    print(f"\n通过全部结构门槛 {len(rows)} 个：")
    for b, lip, rim, h, depth, feat, vfeat in rows:
        hb, hh, hli, hlp = h
        print(f"  L={d(candles[lip])} B={d(candles[b])} R={d(candles[rim])} "
              f"HL={d(candles[hli])} 杯深={depth:.1%} "
              f"壁={feat['wall_l']}/{feat['wall_r']} vert={feat['cup_vertex_pos']:.2f} "
              f"r2={feat['cup_fit_r2']:.2f} 跌量比={vfeat['cup_decline_vol']:.2f} "
              f"柄高={hh:.1f} 柄低={hlp:.1f}")
    print(f"\n落库命中 {len([x for x in pd.run_detection(kl.bi_list, kl) if x.pattern_type == 'cup_handle'])} 个")


if __name__ == "__main__":
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    main(args[0] if args else "sh.000852")
