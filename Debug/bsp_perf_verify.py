# -*- coding: utf-8 -*-
"""对 bsp_index 落库的缠论买卖点做正向绩效验证（只读分析，不改任何数据）。

方法：对每个已确认（is_sure=true）的买卖点，在其后 N=10 / 20 / 60 个交易日
（T+N 收盘 vs 信号日收盘，QFQ 复权口径）计算持有期收益率，并统计:
  - 买点：T+N 收盘 > 信号日收盘 视为正确
  - 卖点：T+N 收盘 < 信号日收盘 视为正确（逃顶成功）
同时对比「随机基准」（全部信号收益均值 vs 0），并按 kl_type / bsp_type /
年代分段归因，用于区分：
  1) 特殊行情（如 2015 崩盘、2007 顶部）系统性影响
  2) 候选点计算方案固有胜率（缠论买点本就「左侧」，短窗胜率<50% 是常态）
  3) 代码实现错误（若重算结果与库不一致、或个别点位价格/日期错位）

用法：
  PYTHONIOENCODING=utf-8 .venv/Scripts/python.exe Debug/bsp_perf_verify.py
"""
import os
import sys
import json
from collections import defaultdict

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("PG_DSN", "")

import duckdb
import psycopg2

HORIZONS = (10, 20, 60)
PG = dict(host="127.0.0.1", port=5432, dbname="chan", user="postgres", password="postgres")
KL_MAP = {"5m": "K_5M", "15m": "K_15M", "30m": "K_30M", "60m": "K_60M", "D": "K_DAY", "W": "K_WEEK", "M": "K_MON"}


def load_pg_bsps():
    conn = psycopg2.connect(**PG)
    cur = conn.cursor()
    cur.execute("""
        SELECT code, kl_type, bsp_type, is_buy, price, time_key, is_sure, ladder, grade_score
        FROM bsp_index ORDER BY code, kl_type, time_key
    """)
    rows = cur.fetchall()
    conn.close()
    return rows


def load_candles(con, code, kl_col):
    rows = con.execute(
        f"SELECT time_key, close FROM kline WHERE code=? AND kl_type=? AND autype='QFQ' ORDER BY time_key",
        [code, kl_col]).fetchall()
    # time_key 形如 '1996-01-23 00:00:00'，bsp 的 time_key 同款；直接建索引映射
    dates = [r[0][:10] for r in rows]
    closes = [float(r[1]) for r in rows]
    idx = {d: i for i, d in enumerate(dates)}
    return dates, closes, idx


def main():
    bsps = load_pg_bsps()
    con = duckdb.connect(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "Data", "kl_store.duckdb"), read_only=True)
    cache = {}

    def candles_for(code, kl_type):
        key = (code, kl_type)
        if key not in cache:
            cache[key] = load_candles(con, code, KL_MAP.get(kl_type, kl_type))
        return cache[key]

    stats = defaultdict(lambda: defaultdict(lambda: [0, 0, 0.0]))  # seg-key -> horizon -> [total, win, sum_ret]
    misses = []   # 信号日找不到对应 K 线（落库 time_key 与 DuckDB 不一致 → 代码实现问题线索）
    samples = []  # 明细（用于抽样核对）

    for code, kl_type, bsp_type, is_buy, price, time_key, is_sure, ladder, gscore in bsps:
        if not is_sure:
            continue  # 未确认点无法做绩效判定（未来未展开）
        dates, closes, idx = candles_for(code, kl_type)
        d = str(time_key)[:10]
        if d not in idx:
            misses.append((code, kl_type, bsp_type, d, price))
            continue
        i = idx[d]
        entry = closes[i]
        for h in HORIZONS:
            j = i + h
            if j >= len(closes):
                continue  # 超出数据末端（近端信号）
            ret = (closes[j] / entry) - 1.0
            win = (ret > 0) if is_buy else (ret < 0)
            for seg_key in (("ALL", ""), (kl_type, ""), (kl_type, bsp_type), (kl_type + "|" + ("90s" if d < "2000" else "00s" if d < "2010" else "10s" if d < "2020" else "20s"),)):
                rec = stats[seg_key][h]
                rec[0] += 1
                rec[1] += 1 if win else 0
                rec[2] += ret if is_buy else -ret  # 方向化收益：买=正收益，卖=下跌为正
            if len(samples) < 400000:
                samples.append((code, kl_type, bsp_type, is_buy, d, price, entry, h, round(ret * 100, 2), win))

    print("=" * 96)
    print(f"bsp_index 总行数: {len(bsps)}  已确认: {sum(1 for b in bsps if b[6])}  未确认: {sum(1 for b in bsps if not b[6])}")
    print(f"信号日与 DuckDB K 线无法对齐的行: {len(misses)}")
    for m in misses[:10]:
        print("  MISS", m)
    print("=" * 96)
    # 输出
    def show(k, label):
        if k not in stats:
            return
        print(f"[{label}]")
        for h in HORIZONS:
            t, w, s = stats[k][h]
            if t == 0:
                continue
            print(f"  T+{h:<3d} 样本={t:<5d} 胜率={w / t:6.1%}  方向化平均收益={s / t:+7.2%}")
    show(("ALL",), "全部周期合计")
    for kl in ("D", "W", "60m", "30m", "15m", "5m"):
        show((kl, ""), f"周期 {kl}")
    print("-" * 96)
    for kl in ("D",):
        for t in ("1", "1p", "2", "2s", "3a", "3b"):
            show((kl, t), f"日线 类型 {t}（买+卖合并口径）")
    print("-" * 96)
    for era in ("90s", "00s", "10s", "20s"):
        show((f"D|{era}",), f"日线 年代 {era}")

    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "bsp_perf_samples.json"), "w", encoding="utf-8") as f:
        json.dump(samples, f, ensure_ascii=False)
    print(f"\n明细已存 Debug/bsp_perf_samples.json（{len(samples)} 条）")
    con.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
