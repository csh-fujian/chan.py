# -*- coding: utf-8 -*-
"""诊断：现有 cup_handle 命中的几何/量能特征（找误判根因）。

运行：PYTHONIOENCODING=utf-8 .venv/Scripts/python.exe Debug/diag_cup_handle.py sh.000852
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import numpy as np                                            # noqa: E402

from ChanAnalyse.Chan import CChan                            # noqa: E402
from ChanAnalyse.Common.CEnum import AUTYPE, KL_TYPE          # noqa: E402
from WebAPI.pattern_detector import (                         # noqa: E402
    run_detection, _klus, _volume, _klu_time_key, _mid_prices,
)
from WebAPI.pattern_meta import DETECT_PARAMS                 # noqa: E402


def d(k):
    return _klu_time_key(k)[:10].replace("/", "-")


def main(code):
    chan = CChan(code=code, data_src="custom:DuckDBAPI.CDuckDB",
                 lv_list=[KL_TYPE.K_DAY], autype=AUTYPE.QFQ)
    kl = chan[KL_TYPE.K_DAY]
    candles = _klus(kl)
    hits = [h for h in run_detection(kl.bi_list, kl) if h.pattern_type == "cup_handle"]
    print(f"{code}: {len(candles)} 根, {len(hits)} 个杯柄\n")
    P = DETECT_PARAMS
    for h in sorted(hits, key=lambda x: x.struct_begin_idx):
        kp = {k["role"]: k for k in h.key_points}
        b, e = h.struct_begin_idx, h.struct_end_idx
        cb = kp["cup_bottom"]["idx"]
        hl = kp["handle_low"]["idx"]
        lip = kp["cup_lip_left"]["price"]
        bottom_px = kp["cup_bottom"]["price"]
        # 反推窗口（w 从 struct 长度猜）
        w = e - b + 1
        mids = _mid_prices(candles, b, b + w - 1)
        x = np.arange(len(mids), dtype=float)
        a, bb, c0 = np.polyfit(x, mids, 2)
        yh = a * x ** 2 + bb * x + c0
        r2 = 1 - float(np.sum((mids - yh) ** 2)) / max(float(np.sum((mids - mids.mean()) ** 2)), 1e-12)
        vpos = -bb / (2 * a) / (len(mids) - 1) if a else 0.0
        # 右沿：bottom 之后到 handle 之前的最高 high
        rr = max(range(cb, hl + 1), key=lambda i: float(candles[i].high))
        # 量能：下跌段三分位、杯底、柄
        decline = list(range(b, cb + 1))
        thirds = [decline[i::3] for i in range(3)]
        v3 = [np.mean([_volume(candles[i]) for i in seg]) / 1e8 for seg in thirds]
        handle_vols = [_volume(candles[i]) / 1e8 for i in range(hl - 1, min(hl + 3, len(candles)))]
        rise = [float(candles[i].low) for i in range(cb, hl + 1)]
        print(f"[{b}→{e}] {d(candles[b])} ~ {d(candles[e])}  w={w}")
        print(f"  fit: a={a:.2e} r2={r2:.3f} vertex_pos={vpos:.2f}")
        print(f"  左沿={lip:.1f} 底={bottom_px:.1f}@{d(candles[cb])} 深度={(lip-bottom_px)/lip:.1%}")
        print(f"  右沿={float(candles[rr].high):.1f}@{d(candles[rr])} "
              f"左右沿差={(float(candles[rr].high)-lip)/lip:+.1%}")
        print(f"  柄低={kp['handle_low']['price']:.1f}@{d(candles[hl])} "
              f"柄根数={e - hl + 2 if e >= hl else '?'} 柄回撤={(lip-kp['handle_low']['price'])/(lip-bottom_px):.1%}杯深")
        print(f"  下跌段三分位量(亿)=(%) {v3[0]:.1f} → {v3[1]:.1f} → {v3[2]:.1f}")
        print(f"  柄低前后量(亿)={[round(v,1) for v in handle_vols]}  "
              f"左壁量/柄量={v3[0]/max(np.mean(handle_vols),1e-9):.1f}x")
        mono = sum(1 for i in range(1, len(rise)) if rise[i] >= rise[i-1]) / max(len(rise)-1, 1)
        print(f"  底→柄低 low 单调上行占比={mono:.0%}（≈100% ⇒ 这段是上涨，不是柄部回调）")
        print(f"  confirm={h.breakout.confirm_idx}({d(candles[h.breakout.confirm_idx]) if h.breakout.confirm_idx else '-'}) "
              f"score={h.score} pre={h.pre_idx and d(candles[h.pre_idx])} veto={h.pre_veto}\n")


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "sh.000852")
