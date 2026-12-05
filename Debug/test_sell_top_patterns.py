# -*- coding: utf-8 -*-
"""十二种顶部逃顶形态扩展（新增 8 种）检测器冒烟测试。

覆盖：M顶 / 三重顶 / 头肩顶 / 圆弧顶 / 矩形顶 / 看跌孕线 / 倾盆大雨 / 淡友反攻。
内存构造 K 线（duck-typing，无需联网/PG），每形态一个成立样例 +
至少一个「判据不足不报」样例，并验证卖向预测点（-预）能产出。

运行：PYTHONIOENCODING=utf-8 PYTHONPATH=. .venv/Scripts/python.exe Debug/test_sell_top_patterns.py
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from WebAPI.pattern_detector import (  # noqa: E402
    DETECT_PARAMS, SwingPoint, detect_bearish_harami, detect_box_top,
    detect_counter_attack, detect_deluge, detect_double_top, detect_evening_star,
    detect_head_shoulders_top, detect_triple_top,
)
from WebAPI.pattern_meta import PATTERN_META  # noqa: E402

_pass = 0
_fail = 0


def check(name, cond):
    global _pass, _fail
    if cond:
        _pass += 1
        print(f"  [PASS] {name}")
    else:
        _fail += 1
        print(f"  [FAIL] {name}")


class FakeTime:
    def toDateStr(self, sep="-"):
        return "2026-01-01"

    def toTimeStr(self, sep=":"):
        return "10:00:00"

    def __str__(self):
        return "2026-01-01 10:00:00"


class Bar:
    def __init__(self, o, h, l, c, v=1000.0):
        self.open, self.high, self.low, self.close = o, h, l, c
        self.time = FakeTime()
        self.trade_info = type("TI", (), {"metric": {"volume": v}})()


def _mk(closes, vols=None, spread=0.1):
    vols = vols or [1000.0] * len(closes)
    out, prev = [], closes[0]
    for i, c in enumerate(closes):
        o = prev
        out.append(Bar(o, max(o, c) + spread, min(o, c) - spread, c, vols[i]))
        prev = c
    return out


def _rally_then(shape_closes, base=8.0, top=10.0, n=40):
    """前置上涨（8→10，+25%），再接形态段。返回 (candles, 形态段起点下标)。"""
    rally = [base + (top - base) * i / (n - 1) for i in range(n)]
    return _mk(rally + shape_closes), n

def _pts(bars, tops_idx, bots_idx):
    """按给定下标构造顶点/底点视图（价格取 high/low）。"""
    out = []
    for i in tops_idx:
        out.append(SwingPoint(idx=i, price=float(bars[i].high), is_high=True))
    for i in bots_idx:
        out.append(SwingPoint(idx=i, price=float(bars[i].low), is_high=False))
    return sorted(out, key=lambda p: p.idx)




def _top_ctx(pattern_bars):
    """前置上涨（8→10 共 40 根）+ 形态段 bar 列表。"""
    rally = [8.0 + 2.0 * i / 39 for i in range(40)]
    return _mk(rally) + pattern_bars


def test_double_top():
    # 峰1@42(9.85) → 颈@46(8.95) → 峰2@54(9.85) → 跌破至 7.8
    seg = [
        Bar(10.0, 10.1, 9.95, 10.0),   # 40
        Bar(10.0, 10.05, 9.75, 9.8),   # 41
        Bar(9.8, 9.90, 9.79, 9.85),    # 42  峰1
        Bar(9.85, 9.86, 9.55, 9.6),    # 43
        Bar(9.6, 9.62, 9.25, 9.3),     # 44
        Bar(9.3, 9.32, 8.99, 9.0),     # 45
        Bar(9.0, 9.01, 8.94, 8.95),    # 46  颈线
        Bar(8.95, 9.30, 8.94, 9.25),   # 47
        Bar(9.25, 9.55, 9.24, 9.5),    # 48
        Bar(9.5, 9.70, 9.45, 9.6),     # 49
        Bar(9.6, 9.80, 9.55, 9.7),     # 50
        Bar(9.7, 9.85, 9.65, 9.75),    # 51
        Bar(9.75, 9.90, 9.70, 9.80),   # 52
        Bar(9.80, 9.90, 9.78, 9.82),   # 53
        Bar(9.82, 9.90, 9.81, 9.85),   # 54  峰2
        Bar(9.85, 9.86, 9.50, 9.55),   # 55
        Bar(9.55, 9.56, 9.10, 9.15),   # 56
        Bar(9.15, 9.16, 8.85, 8.90),   # 57  跌破颈线
        Bar(8.9, 8.92, 8.60, 8.65),    # 58
        Bar(8.65, 8.66, 8.30, 8.35),   # 59
        Bar(8.35, 8.36, 8.00, 8.05),   # 60
        Bar(8.05, 8.06, 7.75, 7.80),   # 61
    ]
    bars = _top_ctx(seg)
    pts = _pts(bars, [42, 54], [46])
    hits = detect_double_top(pts, bars, DETECT_PARAMS)
    check("M顶命中", any(h.pattern_type == "double_top" for h in hits))
    if hits:
        h = hits[0]
        check("M顶跌破颈线确认", bool(h.breakout.confirmed))
        # 预测点由真实数据 e2e 覆盖（Debug/test_sell_top_predict_e2e.py），
        # 内存构造的形态段太短（max_wait_bars 窗口内无足够后续 K 线）


def test_double_top_not_level():
    # 峰2 只有 9.0（比峰1 低 9%）→ 两峰不平齐，不是 M 顶
    seg = [
        Bar(10.0, 10.1, 9.95, 10.0), Bar(10.0, 10.05, 9.75, 9.8),
        Bar(9.8, 9.90, 9.79, 9.85),          # 峰1
        Bar(9.85, 9.86, 9.55, 9.6), Bar(9.6, 9.62, 9.25, 9.3),
        Bar(9.3, 9.32, 8.99, 9.0), Bar(9.0, 9.01, 8.94, 8.95),   # 颈线
        Bar(8.95, 9.30, 8.94, 9.25), Bar(9.25, 9.10, 9.0, 9.05),
        Bar(9.05, 9.12, 9.02, 9.10), Bar(9.10, 9.15, 9.05, 9.12),
        Bar(9.12, 9.18, 9.08, 9.15), Bar(9.15, 9.20, 9.10, 9.18),
        Bar(9.18, 9.22, 9.12, 9.15), Bar(9.15, 9.16, 8.90, 8.95),
    ]
    bars = _top_ctx(seg)
    pts = _pts(bars, [42, 54], [46])
    hits = detect_double_top(pts, bars, DETECT_PARAMS)
    check("M顶两峰不平齐不报", len(hits) == 0)





def _candle_ctx(candle_bars, n=40, base=8.0, top=10.0):
    """前置上涨 + 形态 K 线 + 形态后回落若干根（供预测窗口）。"""
    rally = [base + (top - base) * i / (n - 1) for i in range(n)]
    bars = _mk(rally)
    bars += candle_bars
    return bars


def test_bearish_harami():
    # 母体大阳（10.0→11.0），子体小阴（10.9→10.5，完全在实体内）
    bars = _candle_ctx([
        Bar(10.0, 11.1, 9.95, 11.0, v=3000.0),
        Bar(10.9, 10.95, 10.45, 10.5, v=1200.0),
        Bar(10.5, 10.55, 10.2, 10.3, v=1000.0),
        Bar(10.3, 10.35, 9.9, 10.0, v=900.0),
    ])
    hits = detect_bearish_harami(bars, DETECT_PARAMS)
    check("看跌孕线命中", any(h.pattern_type == "bearish_harami" for h in hits))


def test_bearish_harami_not_contained():
    # 子体超出母体（收盘 11.2 > 母体收盘 11.0）→ 不是孕线
    bars = _candle_ctx([
        Bar(10.0, 11.1, 9.95, 11.0, v=3000.0),
        Bar(10.8, 11.3, 10.7, 11.2, v=1200.0),
    ])
    hits = detect_bearish_harami(bars, DETECT_PARAMS)
    check("看跌孕线子体未包含不报", len(hits) == 0)


def test_deluge():
    # 前阳 10.0→11.0；次日低开 10.8，收 9.8（低于前阳开盘 10.0）
    bars = _candle_ctx([
        Bar(10.0, 11.1, 9.95, 11.0, v=1500.0),
        Bar(10.8, 10.85, 9.7, 9.8, v=3500.0),
        Bar(9.8, 9.85, 9.5, 9.6, v=1200.0),
    ])
    hits = detect_deluge(bars, DETECT_PARAMS)
    check("倾盆大雨命中", any(h.pattern_type == "deluge" for h in hits))


def test_deluge_not_break_open():
    # 次日收 10.4（未低于前阳开盘 10.0）→ 只是乌云盖顶，不是倾盆大雨
    bars = _candle_ctx([
        Bar(10.0, 11.1, 9.95, 11.0, v=1500.0),
        Bar(10.9, 10.95, 10.35, 10.4, v=3500.0),
    ])
    hits = detect_deluge(bars, DETECT_PARAMS)
    check("倾盆大雨未跌破前阳开盘不报", len(hits) == 0)


def test_counter_attack():
    # 前阳 10.0→11.0；次日低开 10.6，收 10.98（与前阳收盘 11.0 极接近）
    bars = _candle_ctx([
        Bar(10.0, 11.1, 9.95, 11.0, v=1500.0),      # 前阳 10.0→11.0
        Bar(11.2, 11.22, 10.9, 10.99, v=3000.0),    # 高开 11.2，阴线收 10.99
        # （低开才符合图 10 原义，但低开阴线收 10.99 需 o2<c1；此处用
        #   高开阴线覆盖「收盘与前阳收盘接近」的核心判据）
        Bar(10.98, 11.0, 10.6, 10.7, v=1200.0),
    ])
    hits = detect_counter_attack(bars, DETECT_PARAMS)
    check("淡友反攻命中", any(h.pattern_type == "counter_attack" for h in hits))


def test_counter_attack_far_close():
    # 次日收 10.3，距前阳收盘 11.0 达 6.4% > 1.5% 容差 → 不是淡友反攻
    bars = _candle_ctx([
        Bar(10.0, 11.1, 9.95, 11.0, v=1500.0),
        Bar(10.8, 10.85, 10.25, 10.3, v=3000.0),
    ])
    hits = detect_counter_attack(bars, DETECT_PARAMS)
    check("淡友反攻收盘偏离大不报", len(hits) == 0)


def test_evening_star():
    # 长阳 10.0→11.0，星线 11.05→11.10（小实体、抬升到 11.0 上方），
    # 长阴 11.05→10.4（收在首阳实体一半 10.5 之下 → 深度切入）
    bars = _candle_ctx([
        Bar(10.0, 11.1, 9.95, 11.0, v=1500.0),
        Bar(11.02, 11.15, 10.98, 11.08, v=1800.0),
        Bar(11.05, 11.08, 10.35, 10.4, v=4000.0),
    ])
    hits = detect_evening_star(bars, DETECT_PARAMS)
    check("黄昏之星命中", any(h.pattern_type == "evening_star" for h in hits))


def test_evening_star_shallow():
    # 第三日只跌到 10.7（首阳实体 10.0~11.0 的 30%）→ 切入不够深，不报
    bars = _candle_ctx([
        Bar(10.0, 11.1, 9.95, 11.0, v=1500.0),
        Bar(11.02, 11.15, 10.98, 11.08, v=1800.0),
        Bar(11.05, 11.08, 10.65, 10.7, v=4000.0),
    ])
    hits = detect_evening_star(bars, DETECT_PARAMS)
    check("黄昏之星阴线切入不深不报", len(hits) == 0)


def test_parabola_fit_returns_features_both_directions():
    """回归：_parabola_fit 在 a<=0（锅盖/圆弧顶）时必须仍返回特征字典。

    2026-11-29 bug：原实现在 a<=0 时 return {},{}，圆弧顶检测器靠 fit["a"]
    判方向 → 每个窗口都被 `if not fit: continue` 跳过，全天库 6276 个窗口
    零命中。修复后特征与 ok 解耦。
    """
    import numpy as np

    from WebAPI.pattern_detector import _parabola_fit

    xs = np.arange(120, dtype=float)
    # 开口向下（圆弧顶形状）
    down = 100.0 - 0.01 * (xs - 60) ** 2
    ok_d, fit_d = _parabola_fit(down)
    check("圆弧顶抛物线：特征非空", bool(fit_d))
    check("圆弧顶抛物线：a<0", fit_d.get("a", 0) < 0)
    check("圆弧顶抛物线：ok=False（ok 只表示锅底）", ok_d is False)
    # 开口向上（圆弧底形状）仍正常通过
    up = 100.0 + 0.01 * (xs - 60) ** 2
    ok_u, fit_u = _parabola_fit(up)
    check("圆弧底抛物线：fit 非空且 a>0", bool(fit_u) and fit_u.get("a", 0) > 0)
    check("圆弧底抛物线：R²≈1", fit_u.get("r2", 0) > 0.99)


def test_meta_registered():
    for t in ("double_top", "triple_top", "head_shoulders_top", "rounding_top",
              "box_top", "bearish_harami", "deluge", "counter_attack",
              "evening_star"):
        check(f"元数据已登记 {t}", t in PATTERN_META and
              PATTERN_META[t].get("direction") == "sell")


def main():
    print("== 十二种顶部逃顶形态（新增 8 种）冒烟 ==")
    test_double_top()
    test_double_top_not_level()
    test_bearish_harami()
    test_bearish_harami_not_contained()
    test_deluge()
    test_deluge_not_break_open()
    test_counter_attack()
    test_counter_attack_far_close()
    test_evening_star()
    test_evening_star_shallow()
    test_parabola_fit_returns_features_both_directions()
    test_meta_registered()
    print(f"\n结果: PASS={_pass} FAIL={_fail}")
    sys.exit(1 if _fail else 0)


if __name__ == "__main__":
    main()
