# -*- coding: utf-8 -*-
"""调试：sh.000852 杯柄命中明细（用户人工核验为误判）。

运行：PYTHONIOENCODING=utf-8 .venv/Scripts/python.exe Debug/debug_cup_handle_000852.py
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ChanAnalyse.Chan import CChan                       # noqa: E402
from ChanAnalyse.Common.CEnum import AUTYPE, KL_TYPE      # noqa: E402
from WebAPI.pattern_detector import (                     # noqa: E402
    run_detection, _klus, _volume, _klu_time_key,
)

CODE = "sh.000852"
LO, HI = "2025-03-01", "2025-09-30"


def tk(k):
    return _klu_time_key(k)[:10].replace("/", "-")


def main():
    chan = CChan(code=CODE, data_src="custom:DuckDBAPI.CDuckDB",
                 lv_list=[KL_TYPE.K_DAY], autype=AUTYPE.QFQ)
    kl = chan[KL_TYPE.K_DAY]
    candles = _klus(kl)
    print(f"K 线 {len(candles)} 根 {tk(candles[0])} → {tk(candles[-1])}")

    hits = [h for h in run_detection(kl.bi_list, kl) if h.pattern_type == "cup_handle"]
    print(f"杯柄命中 {len(hits)} 个")
    for h in hits:
        b, e = h.struct_begin_idx, h.struct_end_idx
        c = h.breakout.confirm_idx
        print(f"\n--- struct[{b},{e}] = {tk(candles[b])} ~ {tk(candles[e])}  "
              f"confirm={c}({tk(candles[c]) if c is not None else '-'})  score={h.score}")
        print(f"  key_points={h.key_points}")
        print("  features=" + str({k: round(v, 4) for k, v in (h.features or {}).items()
                                   if isinstance(v, float)}))
        print(f"  pre_idx={h.pre_idx} pre_outcome={h.pre_outcome} "
              f"pre_veto={h.pre_veto} pre_score={h.pre_score}")
        if h.pre_idx is not None:
            print(f"  pre_time={tk(candles[h.pre_idx])}")

    print(f"\n=== {LO} ~ {HI} K 线 ===")
    for i, k in enumerate(candles):
        if LO <= tk(k) <= HI:
            print(f"{i:5d} {tk(k)} O={float(k.open):7.2f} H={float(k.high):7.2f} "
                  f"L={float(k.low):7.2f} C={float(k.close):7.2f} V={_volume(k):12.0f}")


if __name__ == "__main__":
    main()
