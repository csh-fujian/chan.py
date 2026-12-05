# -*- coding: utf-8 -*-
"""杯柄重写后的全库抽样核验：命中数 / 耗时 / 典型样本。

运行：PYTHONIOENCODING=utf-8 .venv/Scripts/python.exe Debug/verify_cup_handle_new.py [--limit 8]
"""
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from duckdb import connect                                     # noqa: E402

from ChanAnalyse.Chan import CChan                             # noqa: E402
from ChanAnalyse.Common.CEnum import AUTYPE, KL_TYPE            # noqa: E402
from WebAPI import pattern_detector as pd                       # noqa: E402
from WebAPI.pattern_meta import DETECT_PARAMS                   # noqa: E402

P = {**DETECT_PARAMS}


def d(k):
    return pd._klu_time_key(k)[:10].replace("/", "-")


def main(limit):
    conn = connect("Data/kl_store.duckdb", read_only=True)
    codes = [r[0] for r in conn.execute(
        "SELECT DISTINCT code FROM kline WHERE kl_type='K_DAY' ORDER BY code"
    ).fetchall()]
    conn.close()
    if limit > 0:
        codes = codes[:: max(1, len(codes) // limit)][:limit]

    total = 0
    t0 = time.time()
    for code in codes:
        chan = CChan(code=code, data_src="custom:DuckDBAPI.CDuckDB",
                     lv_list=[KL_TYPE.K_DAY], autype=AUTYPE.QFQ)
        kl = chan[KL_TYPE.K_DAY]
        candles = pd._klus(kl)
        t1 = time.time()
        hits = [h for h in pd.run_detection(kl.bi_list, kl)
                if h.pattern_type == "cup_handle"]
        dt = time.time() - t1
        total += len(hits)
        print(f"\n{code}: {len(candles)} 根, 杯柄 {len(hits)} 个, 检测 {dt:.1f}s")
        for h in hits[:4]:
            kp = {k["role"]: k for k in h.key_points}
            print(f"  L={d(candles[kp['cup_lip_left']['idx']])} "
                  f"B={d(candles[kp['cup_bottom']['idx']])} "
                  f"R={d(candles[kp['cup_lip_right']['idx']])} "
                  f"柄低={d(candles[kp['handle_low']['idx']])} "
                  f"确认={d(candles[h.breakout.confirm_idx]) if h.breakout.confirm_idx else '-'} "
                  f"分={h.score} 柄根数={h.features.get('handle_bars')} "
                  f"缩量比={h.features.get('handle_shrink', 0):.2f} "
                  f"预={d(candles[h.pre_idx]) if h.pre_idx is not None else '无'}"
                  f"({h.pre_score}/{h.pre_outcome})")
    print(f"\n合计 {len(codes)} 只 / 杯柄 {total} 个 / 总耗时 {time.time() - t0:.1f}s")


if __name__ == "__main__":
    lim = 8
    if "--limit" in sys.argv:
        lim = int(sys.argv[sys.argv.index("--limit") + 1])
    main(lim)
