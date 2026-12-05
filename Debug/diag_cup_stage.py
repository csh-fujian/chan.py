# -*- coding: utf-8 -*-
"""杯柄漏斗：逐级统计淘汰率（调参用）。

运行：PYTHONIOENCODING=utf-8 .venv/Scripts/python.exe Debug/diag_cup_stage.py sh.000001
"""
import os
import sys
from collections import Counter

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ChanAnalyse.Chan import CChan                             # noqa: E402
from ChanAnalyse.Common.CEnum import AUTYPE, KL_TYPE            # noqa: E402
from WebAPI import pattern_detector as pd                       # noqa: E402
from WebAPI.pattern_meta import DETECT_PARAMS                   # noqa: E402


def d(k):
    return pd._klu_time_key(k)[:10].replace("/", "-")


def main(code):
    P = {**DETECT_PARAMS}
    chan = CChan(code=code, data_src="custom:DuckDBAPI.CDuckDB",
                 lv_list=[KL_TYPE.K_DAY], autype=AUTYPE.QFQ)
    kl = chan[KL_TYPE.K_DAY]
    cd = pd._klus(kl)
    n = len(cd)
    half = P["cup_pivot_half"]
    hi = n - P["handle_max_bars"] - P["invalid_window"] - 5
    c = Counter()
    row = 0
    detail = {"u_shape": Counter(), "handle": Counter()}

    for b in range(P["min_pattern_bars"], hi + 1):
        if not pd._cup_is_valley(cd, b, half):
            c["0_not_valley"] += 1
            continue
        c["1_valley"] += 1
        row = 0
        lip = pd._cup_left_rim(cd, b, P)
        if lip is None:
            c["2_no_left"] += 1
            continue
        if not pd._prior_cup_rally(cd, lip, P)[0]:
            c["2b_no_rally"] += 1
            continue
        c["2_left"] += 1
        lh = float(cd[lip].high)
        lo = float(cd[b].low)
        dep = (lh - lo) / lh
        if not (P["cup_depth_band"][0] <= dep <= P["cup_depth_hard_max"]):
            c["3_depth"] += 1
            continue
        c["3_depth_ok"] += 1
        rim = pd._cup_right_rim(cd, b, lh, lo, P)
        if rim is None:
            c["4_no_right"] += 1
            continue
        c["4_right"] += 1
        ok, feat = pd._cup_u_shape(cd, lip, b, rim, P)
        if not ok:
            c["5_u_shape"] += 1
            if feat["wall_l"] < P["cup_min_wall_bars"] or feat["wall_r"] < P["cup_min_wall_bars"]:
                detail["u_shape"]["wall"] += 1
            elif not (P["cup_vertex_band"][0] <= feat["cup_vertex_pos"] <= P["cup_vertex_band"][1]):
                detail["u_shape"]["vertex"] += 1
            elif feat["cup_fit_r2"] < P["cup_fit_min_r2"]:
                detail["u_shape"]["r2"] += 1
            else:
                detail["u_shape"]["a"] += 1
            continue
        c["5_u_ok"] += 1
        vok, vf = pd._cup_decline_vol(cd, lip, b, P)
        if not vok:
            c["6_decline_vol"] += 1
            continue
        c["6_vol_ok"] += 1
        cavg = pd._vol_features(cd, lip, rim, P)["avg_vol"]
        bv = pd._vol_features(cd, max(lip, b - P["arc_base_min_bars"] // 2),
                              min(rim, b + P["arc_base_min_bars"] // 2), P)["avg_vol"]
        h = pd._find_handle(cd, lip, rim, lo, lh, bv, P)
        if h is None:
            c["7_handle"] += 1
            continue
        c["7_handle_ok"] += 1
        print(f"  命中候选 L={d(cd[lip])} B={d(cd[b])} R={d(cd[rim])} "
              f"dep={dep:.1%} vert={feat['cup_vertex_pos']:.2f} r2={feat['cup_fit_r2']:.2f}")

    print(f"\n{code} ({n} 根)")
    for k in sorted(c):
        print(f"  {k:16s} {c[k]}")
    print(f"  u_shape 内部: {dict(detail['u_shape'])}")


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "sh.000001")
