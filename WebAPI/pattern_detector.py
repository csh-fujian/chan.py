# -*- coding: utf-8 -*-
"""底部形态买点检测器（chan-pattern-buy-signal）。

数据来源：文档/买卖点走势图/买点/ 9 张图（八大起涨形态）。本模块是缠论核心的
**只读消费者**——不改 CChan/CBiList 等计算逻辑，仅消费 bi_list 端点几何与
K 线 OHLCV。

架构（design D2）：一个框架 + 8 个薄检测器 + 共用突破确认引擎 + 置信分引擎。
- 离散形态（W底/头肩底/箱体/三角/旗形/V型）：笔端点（SwingPoint）几何检验；
- 连续形态（圆弧底/杯柄杯体）：K 线中值序列 (high+low)/2 抛物线拟合（design D3，
  用户提出的取中值方案，numpy.polyfit 实现，无需第三方形态识别库）。

避坑硬约束（spec「形态检测判据」）：高位出现丢弃、最小周期不足不报、
盘中脉冲不算（确认一律用 close，禁 high）。

所有阈值集中在 DETECT_PARAMS（design D9），每项注释对应文档条目。
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass, field
from itertools import accumulate as _accumulate
from typing import Any, Callable, List, Optional, Sequence, Tuple

import numpy as np

log = logging.getLogger("pattern_detector")

# ---------------------------------------------------------------------------
# 参数表（design D9）：每项对应文档条目，改值需注明依据
# ---------------------------------------------------------------------------

# 检测参数单出口在 pattern_meta.DETECT_PARAMS（routers/serializer 同源）。
# 此前本文件自带一份完整副本，两处会各自漂移（chan-config 教训）；现仅转发，
# 旧代码 `from pattern_detector import DETECT_PARAMS` 继续可用。
from .pattern_meta import DETECT_PARAMS as _meta_DET_PARAMS  # noqa: E402

DETECT_PARAMS = _meta_DET_PARAMS

# 置信分三轴上限与分数边界（design D6，沿用 bsp_grade 的 59/60/79 边界教训）
STRUCT_AXIS = 40
VOL_AXIS = 30
CONFIRM_AXIS = 30

# ---------------------------------------------------------------------------
# 量价权重分型（2026-11-28 用户核验反馈：量价关系对走势影响更大，按形态
# 语义差异化提升量能轴占比；二次上调：量价升为第一权重轴）。三轴总和
# 恒 100 分，避免分数尺度漂移。
#
# 量价关系理论依据（Granville OBV / Wyckoff 量价分析 / 经典形态学）：
#   - 价涨量增 = 需求真实；价涨量缩 = 上涨衰竭（诱多）
#   - 价跌量增 = 抛压真实（恐慌）；价跌量缩 = 抛压衰竭（见底前提）
#   - 缩量不破 = 浮码清洗完成（回踩健康的标志）
# 按形态语义分四档（量能轴恒为**第一权重轴**，但结构轴保底 30+——
# 量价拉到 60+ 会把结构压到 25 以下，分数退化为纯量比排序、
# 形态识别失去意义）：
#   breakout  突破类（箱体/三角/旗形）：「无量突破是假突破」是形态成立的
#             第一判据 → 量能轴 50
#   reversal  反转类（W底/头肩底/圆弧底/杯柄/V反）：核心是「抛压衰竭→需求
#             回归」的量能转换（左放量右缩量再突破放量）→ 量能轴 45
#   top_kline 顶部单 K（吞没/乌云/穿头破脚）：「阴线量压过阳线量」本身
#             就是信号核心判据（卖方压倒买方），巨量佐证多空分歧 → 量能轴 42
#   star      星线（射击之星/吊颈线）：长影线是量价搏杀现场，爆量是
#             「多空分歧顶峰」的判据原文 → 量能轴 38
# 剩余分按 2:1 压给结构/确认（位置）轴。
# ---------------------------------------------------------------------------
VOL_AXIS_BY_PATTERN = {
    # 突破类：量是第一判据
    "box_breakout":        50,
    "ascending_triangle":  50,
    "low_flag":            50,
    # 反转类：量能转换是形态灵魂
    "w_bottom":            45,
    "head_shoulders":      45,
    "rounding_bottom":     45,
    "cup_handle":          45,
    "v_reversal":          45,
    # 顶部单 K：阴线量压过阳线量是信号核心
    "dark_cloud_cover":    42,
    "high_engulfing":      42,
    "high_engulfing_gap":  42,
    # 星线：爆量是「多空分歧顶峰」判据原文
    "shooting_star":       38,
    "hanging_man":         38,
    # 十二种顶部逃顶形态扩展（2026-11-29）：顶部反转的量能转换是灵魂
    "double_top":          45,
    "triple_top":          45,
    "head_shoulders_top":  45,
    "rounding_top":        45,
    "box_top":             50,
    # 顶部单 K 组合
    "bearish_harami":      42,
    "deluge":              42,
    "counter_attack":      40,
    "evening_star":        45,
}


def _axis_weights(pattern_type: str) -> tuple:
    """(结构轴, 量能轴, 确认/位置轴) —— 按形态的量价依赖度取差异化配比。

    未登记的形态走默认 40/30/30。剩余 100-量能轴 的分按 2:1 压给结构轴与
    确认轴（结构是几何前提、确认/位置是语境），保持既有分数的大致可比性。
    量能轴为第一权重轴，结构轴保底 30+（防止分数退化为纯量比排序）。
    """
    vol = VOL_AXIS_BY_PATTERN.get(pattern_type)
    if vol is None:
        return STRUCT_AXIS, VOL_AXIS, CONFIRM_AXIS
    rest = 100 - vol
    return round(rest * 2 / 3), vol, rest - round(rest * 2 / 3)
_CAP_BLOCKED = 59          # 买向被否决项卡住时的分数封顶
_FLOOR_CONFIRMED = 60      # 确认成立的分数地板
_CAP_PENDING = 79          # 成立但缺回踩加分时的封顶
# 卖向无量软封顶（2026-12-01 用户规则）：卖点要「更大胆卖」，无量破位的
# 信号仍可信，只是证据打折——封顶比买向的 _CAP_BLOCKED 高 10 分、比
# _CAP_PENDING（缺回踩加分）低 10 分：无量把信号压出「强」档（80+），
# 但不压出「中」档（60+）。触发条件 = hit.veto == "no_volume"。
_SELL_CAP_NO_VOLUME = 69


# ---------------------------------------------------------------------------
# 数据结构
# ---------------------------------------------------------------------------

@dataclass
class SwingPoint:
    """笔端点抽象：检测器只依赖该视图，便于内存构造测试（duck-typing）。"""

    idx: int            # 原始 K 线下标
    price: float        # 端点价格（高点取 high，低点取 low）
    is_high: bool       # True=顶（笔高点），False=底（笔低点）
    time_key: str = ""
    klu: Any = None     # 关联原始 K 线（可空，供量能/确认取数）


@dataclass
class BreakoutResult:
    """共用突破确认引擎的输出。"""

    confirmed: bool = False
    confirm_idx: Optional[int] = None       # 突破确认 K 线下标
    volume_ratio: float = 0.0               # 突破日量 / 近期均量
    retest: bool = False                    # 回踩缩量不破（加分项）
    invalidated: bool = False               # 确认后收盘跌回参考线下方
    veto: Optional[str] = None              # 一票否决原因（"no_volume" 等）
    vetoed_attempts: int = 0                # 观察窗内被否决的假突破次数


@dataclass
class PatternHit:
    """一次形态命中：落库与展示的最小完整单元。"""

    pattern_type: str                     # PATTERN_META 中的键
    struct_begin_idx: int                 # 形态结构起点（左底/左肩/箱体左沿）
    struct_end_idx: int                   # 形态结构终点（右底/右肩/上轨最后一次触碰）
    ref_line: Tuple[float, float]         # 参考线两端价位（结构区间上的起止价，
                                          #   水平线两点相等；斜线按端点价位存）
    key_points: List[dict] = field(default_factory=list)
        # 关键点：[{role, idx, price}]，role 如 left_bottom/neck/right_bottom
    breakout: BreakoutResult = field(default_factory=BreakoutResult)
    score: int = 0
    qual: str = ""
    veto: Optional[str] = None            # 否决原因键（读取侧经 meta 现算文案）
    features: dict = field(default_factory=dict)   # 评分明细（现算文案用）
    direction: str = "buy"                # 信号方向：buy=底部形态 / sell=顶部形态

    # --- 预测三态（XXX-预，2026-11-29）-------------------------------------
    # 预测点在**突破之前**给出（pre_idx <= confirm_idx），随交易日推移演化为
    # confirmed / failed。pre_idx == confirm_idx 只在杯柄出现：「放量底分型
    # 右根」往往就是突破根本身（sh.600007 2019-07-10），当根即启动点。
    # pre_idx 为 None = 本形态没有可用预测点（历史形态早已确认，或结构数据不足）。
    pre_idx: Optional[int] = None         # 预测 K 线下标（首次满足判据那根）
    pre_price: float = 0.0                # 预测 K 线收盘价
    pre_score: int = 0                    # 预测可信度（0~100，天然低于确认分）
    pre_qual: str = ""
    pre_outcome: str = "pending"          # pending / confirmed / failed
    pre_outcome_idx: Optional[int] = None  # 判定确认/失败发生的 K 线下标
    pre_evidence: dict = field(default_factory=dict)   # 两族判据的量化证据
    pre_veto: Optional[str] = None        # 无预测点时的原因键（PREDICT_VETO_TEXT）
    # 斜线颈线（头肩顶两颈点连线等）：预测判定必须与 confirm_breakdown 共用
    # 同一条参考线，否则「是否已跌破」的判定与确认引擎不一致。不参与落库。
    pre_ref_at: Optional[Any] = None
    # 预测实际对比的参考价位（前端画预测点→目标位的竖向虚线用）。结构类=颈线
    # 下沿、蜡烛类=形态日最低价；不能用 ref_line 反推（蜡烛类的 ref_line 是
    # 前阳实体上下沿，与真实预测线差一整段实体）。
    pre_ref_price: Optional[float] = None
    # --- 多档预测点（2026-11-29 圆弧底张角分档）-----------------------------
    # 圆弧底按「C 点张角」分 30° / 60° / 90° 三档，每档独立触发一次预测。
    # pre_* 上述字段仍保留为**主预测点**（= 首个成立档，向后兼容旧读取侧）；
    # pre_tiers 是完整三档（每项同 pre_* 的字段子集 + tier 角度）。
    # 非圆弧底形态 pre_tiers 恒为空，读取侧按「单预测点」处理。
    pre_tiers: List[dict] = field(default_factory=list)


# ---------------------------------------------------------------------------
# 从 chan 对象提取视图
# ---------------------------------------------------------------------------

def extract_swing_points(bi_list) -> List[SwingPoint]:
    """笔列表 → 交替顶底的端点视图。

    bi_list 端点天然交替（顶/底分型），直接取每笔终点；起点若与首笔终点
    方向相反也纳入（保证序列从左到右完整覆盖）。
    """
    points: List[SwingPoint] = []
    if not bi_list:
        return points
    first = bi_list[0]
    bklu = first.get_begin_klu()
    points.append(SwingPoint(
        idx=bklu.idx, price=first.get_begin_val(),
        is_high=not first.is_up(),  # 下降笔的起点是顶
        time_key=_klu_time_key(bklu), klu=bklu,
    ))
    for bi in bi_list:
        eklu = bi.get_end_klu()
        points.append(SwingPoint(
            idx=eklu.idx, price=bi.get_end_val(),
            is_high=bi.is_up(),  # 上升笔的终点是顶
            time_key=_klu_time_key(eklu), klu=eklu,
        ))
    return points


def _klu_time_key(klu) -> str:
    """KLU → 'YYYY-MM-DD HH:MM:SS'（失败回退空串，检测不因展示字段中断）。"""
    try:
        t = klu.time
        return f"{t.toDateStr('-')} {t.toTimeStr(':')}"
    except Exception:
        try:
            return str(klu.time)
        except Exception:
            return ""


def _volume(klu) -> float:
    """成交量读取（trade_info.metric 键名兜底，缺量回退 0）。"""
    try:
        m = klu.trade_info.metric
        for k in ("volume", "vol", "amount"):
            if k in m and m[k]:
                return float(m[k])
    except Exception:
        pass
    return 0.0


# ---------------------------------------------------------------------------
# 连续强度工具（分数细化改造：判据不再 bool 一刀切）
# ---------------------------------------------------------------------------

_INVALIDATED_FACTOR = 0.7  # 失效形态分数折减系数（证据被市场否证）

# 展示/落库分数下限（2026-12-01 买点验证报告结论）：已确认信号 < 45 分
# 不落库不上图。全库验证：45 分以下确认点 20 根胜率 21%（低于随机买入
# 基线 ~30-40%）、80+ 段 56% —— 分数与胜率单调正相关，打分体系有效，
# 但 45 以下的信号对用户是负信息。45-59 段保留展示、前端标「弱信号」。
# 仅约束**已确认**行；未确认但有预测点的行不受此限（预测点的价值在
# 三态而非分数，见报告表 2/3）。查询路由 score_min 默认值与此对齐。
_MIN_DISPLAY_SCORE = 45


def _clamp01(x) -> float:
    """任意数值 → [0,1]（bool 自然映射 0/1）。"""
    v = float(x)
    if v < 0.0:
        return 0.0
    return 1.0 if v > 1.0 else v


def _ramp(x: float, lo: float, hi: float) -> float:
    """线性坡道：x ≤ lo → 0，x ≥ hi → 1，中间线性。

    连续判据（量比/影线比例/缩量幅度/高位分位）的边际强度基础：
    达到硬门槛只给 0 分（能入场），到满分线才给满（证据扎实）。
    """
    if hi <= lo:
        return 1.0 if x >= hi else 0.0
    return _clamp01((x - lo) / (hi - lo))


def _vr_strength(vr: float, k: float) -> float:
    """量比 → 量能强度（0~1 分段线性）：0.5k → 0.2，k → 0.6，2k → 1.0。

    量比不足不再一票封顶（实测 sh.000001 吊颈线：量比与 7 日验证成败
    无区分度），但不足阈值时只给部分佐证分，分数随量比连续铺开。
    """
    if k <= 0 or vr <= 0:
        return 0.0
    x = vr / k
    if x >= 2.0:
        return 1.0
    if x >= 1.0:
        return 0.6 + 0.4 * (x - 1.0)
    if x >= 0.5:
        return 0.2 + 0.8 * (x - 0.5) / 0.5
    return 0.4 * x / 0.5


def _shrink_strength(last_avg: float, first_avg: float) -> float:
    """区间量能缩量强度：末段/首段缩幅 30% 给满（右底缩量/右肩缩量类判据）。"""
    if first_avg <= 0:
        return 0.0
    return _ramp((first_avg - last_avg) / first_avg, 0.0, 0.3)


def _fmt_strength(ok) -> str:
    """features 明细的强度序列化：bool → 1/0，连续值 → 两位小数。"""
    if isinstance(ok, bool):
        return "1" if ok else "0"
    return f"{_clamp01(ok):.2f}"


def _items_ratio(items) -> float:
    """items 三元组 (名称, 权重, 强度) → 加权达成率。

    强度支持 bool（0/1）与 [0,1] 连续值：量比/缩量幅度/影线比例等
    连续判据按边际强度给分，分数不再塌缩成 59/100 两档。
    """
    total = sum(w for _, w, _ in items)
    if total <= 0:
        return 0.0
    got = sum(w * _clamp01(ok) for _, w, ok in items)
    return got / total


# ---------------------------------------------------------------------------
# MACD 背离附加分（2026-11-28 用户需求：形态 + 背离共振加分，满分 20）
#
# 背离判定（经典双峰法，与缠论背驰同源）：
#   顶背离（卖向形态加分）：价格创近期新高，MACD 柱/DIF 峰值反而走低
#   底背离（买向形态加分）：价格创近期新低，MACD 柱/DIF 谷值反而抬高
# 强度按「背离程度」分档（价格新高度 vs 动能萎缩度的组合）：
#   - 无背离 / 数据不足 → 0
#   - 轻度（动能缩 20%+）→ 0.4
#   - 中度（动能缩 40%+ 且价新高/新低 1%+）→ 0.7
#   - 重度（动能缩 60%+ 且价新高/新低 2%+）→ 1.0
# 加分 = 强度 × 20（满分 100 内的附加分轴，分数不破百）。
#
# 数据来源降级链：KLU.macd（CChan 管线逐根算，引擎链路恒有）→
# 自算标准 12/26/9 EMA（内存桩 / 序列断档时兜底，与
# strategy_engines.macd_columns 同口径）。
# ---------------------------------------------------------------------------

_MACD_DIVERGENCE_MAX = 20  # 背离附加分上限（满分 100 内的附加分）


def _macd_bar(klu) -> Optional[float]:
    """单根 K 线的 MACD 柱值（KLU 带 macd 属性时直接取，否则 None）。"""
    m = getattr(klu, "macd", None)
    if m is not None and getattr(m, "macd", None) is not None:
        try:
            return float(m.macd)
        except Exception:
            return None
    return None


def _macd_dif(klu) -> Optional[float]:
    """单根 K 线的 DIF 值（柱值缺失时的次选背离证据）。"""
    m = getattr(klu, "macd", None)
    if m is not None and getattr(m, "DIF", None) is not None:
        try:
            return float(m.DIF)
        except Exception:
            return None
    return None


def _fallback_macd_bars(candles: List[Any], idx: int, lookback: int) -> List[float]:
    """KLU 无 macd 属性时自算最近 lookback+1 根的 MACD 柱（标准 12/26/9）。

    EMA 递推口径与 ChanAnalyse.Math.MACD / strategy_engines.macd_columns
    一致（首值 EMA=首价、DIF/DEA 从 0 起）。只算需要的前缀——背离比较
    只看局部窗口。
    """
    begin = max(0, idx - lookback)
    closes = [float(c.close) for c in candles[begin:idx + 1]]
    if not closes:
        return []
    fast = slow = closes[0]
    dif = dea = 0.0
    bars = [0.0]
    for p in closes[1:]:
        fast = (2 * p + 11 * fast) / 13
        slow = (2 * p + 25 * slow) / 27
        dif = fast - slow
        dea = (2 * dif + 8 * dea) / 10
        bars.append(2 * (dif - dea))
    return bars


def _divergence_window(candles, idx: int, window: int = 40):
    """背离观察窗 [lo, hi]：形态 K 线往前 window 根（覆盖典型两波峰谷）。"""
    lo = max(0, idx - window)
    return lo, idx


def _macd_divergence_strength(candles, idx: int, direction: str) -> float:
    """背离强度（0~1）。

    direction='sell' 判顶背离（价升柱缩），direction='buy' 判底背离
    （价跌柱抬）。比较「形态点前最近的同号柱峰/谷」与「再前一个同号
    峰/谷」：价格端用峰/谷所在 K 线的 close 比较，动能端用柱峰值比较。

    数据不足（无 macd 且兜底也失败）或窗内只有一个峰/谷 → 0（不加不扣）。
    """
    if idx < 5:
        return 0.0
    lo, hi = _divergence_window(candles, idx)

    # 取 MACD 柱序列：优先管线值，缺则兜底自算（对齐窗口起点）
    bars: List[Optional[float]] = []
    for j in range(lo, hi + 1):
        v = _macd_bar(candles[j])
        bars.append(v)
    if bars and all(v is None for v in bars):
        fb = _fallback_macd_bars(candles, hi, hi - lo)
        if fb:
            bars = fb  # 与 [lo, hi] 等长（fb 从 lo 起算）
    if not bars or any(v is None for v in bars):
        return 0.0  # 部分缺失（管线断档）不做背离判定

    want_sign = 1 if direction == "sell" else -1  # 顶背离看红柱峰，底背离看绿柱谷
    # 找同号柱的局部极值（峰 for sell / 谷 for buy），跳过形态 K 线自身柱
    pivots: List[Tuple[int, float, float]] = []  # (bar_idx_in_window, bar_val, close)
    run_sign = 0
    run_ext = 0.0
    run_ext_j = 0
    for k in range(len(bars) - 1):  # 不含形态 K 线（k = len-1）
        b = bars[k]
        s = 1 if b > 0 else (-1 if b < 0 else 0)
        if s == 0:
            continue
        if s == run_sign:
            if (s > 0 and b >= run_ext) or (s < 0 and b <= run_ext):
                run_ext = b
                run_ext_j = k
        else:
            if run_sign != 0:
                pivots.append((run_ext_j, run_ext, float(candles[lo + run_ext_j].close)))
            run_sign = s
            run_ext = b
            run_ext_j = k
    if run_sign != 0:
        pivots.append((run_ext_j, run_ext, float(candles[lo + run_ext_j].close)))

    # 同号峰/谷（顶背离取正柱峰、底背离取负柱谷）
    same = [p for p in pivots if (p[1] > 0 if want_sign > 0 else p[1] < 0)]
    if len(same) < 2:
        return 0.0
    # 最近两个同号峰/谷
    (j_new, b_new, c_new), (j_old, b_old, c_old) = same[-1], same[-2]
    if j_new == j_old:
        return 0.0

    # 价格端与动能端
    if direction == "sell":
        # 顶背离：价格更高、柱峰值更低（红柱动能萎缩）
        price_ok = c_new > c_old
        momentum_drop = (b_old - b_new) / max(abs(b_old), 1e-9)  # >0 = 动能缩
    else:
        # 底背离：价格更低、柱谷值抬高（绿柱动能萎缩，b_new 更接近 0）
        price_ok = c_new < c_old
        momentum_drop = (abs(b_old) - abs(b_new)) / max(abs(b_old), 1e-9)
    if not price_ok or momentum_drop <= 0:
        return 0.0

    price_move = abs(c_new - c_old) / max(c_old, 1e-9)
    # 背离程度 → 强度：轻度 0.4 / 中度 0.7 / 重度 1.0（连续阶梯）
    if momentum_drop >= 0.6 and price_move >= 0.02:
        return 1.0
    if momentum_drop >= 0.4 and price_move >= 0.01:
        return 0.7
    if momentum_drop >= 0.2:
        return 0.4
    return 0.2  # 勉强构成背离但程度很浅


def _apply_divergence_bonus(hit: PatternHit, candles, idx: int) -> None:
    """把背离附加分打进 hit.score（沿形态方向），并把证据落 features。

    在各检测器 _score/_score_sell 之后调用。分数封顶 100（附加分不破百），
    features['divergence'] 记录方向/强度/加分值供前端与人工核验。
    """
    direction = hit.direction
    strength = _macd_divergence_strength(candles, idx, direction)
    if strength <= 0:
        return
    bonus = int(round(strength * _MACD_DIVERGENCE_MAX))
    hit.score = min(100, hit.score + bonus)
    hit.qual = _qual_of(hit.score)
    hit.features["divergence"] = {
        "type": "top" if direction == "sell" else "bottom",
        "strength": round(strength, 2),
        "bonus": bonus,
        "max": _MACD_DIVERGENCE_MAX,
    }


def _klus(kl) -> List[Any]:
    """CKLine_List → 原始 K 线列表（摊平合并 K 线）。

    迭代 CKLine_List 产出的是合并 K 线（CKLine，无 close/成交量语义），
    原始 CKLine_Unit 在各合并 K 线的 .lst 里；检测器需要逐根原始 K 线的
    OHLC 与量。形态检测基于原始 K 线而非合并 K 线（确认信号按收盘判定）。
    """
    try:
        combiners = list(kl)
    except Exception:
        combiners = []
        i = 0
        while True:
            try:
                combiners.append(kl[i])
                i += 1
            except Exception:
                break
    out: List[Any] = []
    for c in combiners:
        units = getattr(c, "lst", None)
        if units:
            out.extend(units)
        else:
            out.append(c)  # 已是原始 K 线（内存测试桩直接传列表时）
    return out


# A 股涨跌停制度实施日（1996-12-16）。此前无涨跌停（老八股时代单日可 ±100%），
# 波动结构与「高位滞涨→回落」类形态语义不符，且污染统计——sh.000001 吊颈线
# 28 个失败信号中 22 个来自 1991-1992。制度实施前的 K 线不参与形态检测。
_PRICE_LIMIT_REGIME_DATE = (1996, 12, 16)


def _pre_limit_regime(klu) -> bool:
    """K 线时间是否早于涨跌停制度实施（时间不可读时按制度内处理，不丢数据）。"""
    try:
        t = klu.time
        return (t.year, t.month, t.day) < _PRICE_LIMIT_REGIME_DATE
    except Exception:
        return False


def _pre_limit_start_offset(candles: List[Any]) -> int:
    """涨跌停制度实施前的 K 线数量（即截断偏移；时间不可读按制度内处理）。

    注意：返回的是**偏移量**而非截断列表——run_detection 检测完后要把
    命中 idx 全部回填偏移，落库/序列化侧用的是全量 K 线列表。"""
    for i, c in enumerate(candles):
        if not _pre_limit_regime(c):
            return i
    return len(candles)  # 整段都在制度前（理论上只出现于纯历史回放）


def _prior_decline_ok(candles, struct_begin_idx: float, params: dict) -> Tuple[bool, float]:
    """「必须出现在一轮下跌之后」（避坑硬约束）。

    结构起点前 prior_decline_window 根内，前高到结构起点的跌幅是否达标。
    返回 (是否通过, 实际跌幅)。
    """
    lo = max(0, int(struct_begin_idx) - params["prior_decline_window"])
    seg = candles[lo:int(struct_begin_idx) + 1]
    if len(seg) < 5:
        return False, 0.0
    prior_high = max(float(c.high) for c in seg)
    base = float(candles[int(struct_begin_idx)].low)
    if prior_high <= 0:
        return False, 0.0
    drop = (prior_high - base) / prior_high
    return drop >= params["prior_decline_pct"], drop


def _in_low_zone(candles, begin_idx: int, end_idx: int, params: dict) -> bool:
    """低位区判定（箱体的「低位」约束）：结构区间价格处于前窗高低区下半部。"""
    return _position_ratio(candles, begin_idx, end_idx,
                           params["prior_decline_window"]) <= params["low_zone_ratio"]


def _low_zone_strength(candles, begin_idx: int, end_idx: int, params: dict) -> float:
    """低位分位强度（0~1，供计分）：位置越低分越高。

    分位 ≤ 0.3（贴底）给满 1.0，分位 ≥ low_zone_ratio（0.6，硬约束边界）
    线性降到 0。硬约束已挡住高位形态，计分层只拉开「底部」与「半山腰」
    的差距——跌得越深、位置越低的形态，反转的想象空间越大。
    """
    r = _position_ratio(candles, begin_idx, end_idx,
                        params["prior_decline_window"])
    return _ramp(1.0 - r, 1.0 - params["low_zone_ratio"], 0.7)


def _position_ratio(candles, begin_idx: int, end_idx: int, window: int) -> float:
    """结构末端收盘价在前窗高低区间中的位置（0=最低，1=最高）。

    前窗数据不足（<5 根）时返回 0.5 中性值：不做位置过滤（避免序列头部
    的形态被误杀，位置约束只在有足够历史时生效）。
    """
    lo = max(0, begin_idx - window)
    seg = candles[lo:end_idx + 1]
    if len(seg) < 5:
        return 0.5
    hi = max(float(c.high) for c in seg)
    lo_p = min(float(c.low) for c in seg)
    if hi <= lo_p:
        return 1.0
    end_close = float(candles[end_idx].close)
    return (end_close - lo_p) / (hi - lo_p)


# ---------------------------------------------------------------------------
# 共用突破确认引擎（任务 1.3，design D2）
# ---------------------------------------------------------------------------

def _vr_with_grace(
    candles, i: int, k: float, win: int, params: dict,
) -> float:
    """突破宽限窗量比：突破日起 grace 根内取最大量比（含突破日的补量）。

    修复背景（sh.000001 2016-07-04 案例）：收盘突破当日量比 1.35（放量
    35% 的长阳）略低于 1.5 阈值，旧逻辑无限向后扫描，17 个交易日后捡到
    一根放量回调大阴线（280 亿恐慌抛售盘）才确认——确认点漂移到形态
    破坏之后，量比还是方向盲的（下跌放量被当突破佐证）。
    突破量能判定必须在突破时点附近：突破后 grace 根内任一天补量达标
    即认可（突破当日未放量、次日放量跟进是常见走法），窗口外不再等待。
    宽限期内收盘跌回参考线 → 假突破，返回 0（由调用方否决/继续扫描）。
    """
    grace = params.get("vol_grace_bars", 3)
    best = 0.0
    for j in range(i, min(i + grace, len(candles))):
        base_vols = [v for v in (_volume(candles[jj]) for jj in range(j - win, j)) if v > 0]
        avg_vol = sum(base_vols) / len(base_vols) if base_vols else 0.0
        if avg_vol <= 0:
            continue
        vr_j = _volume(candles[j]) / avg_vol
        if vr_j > best:
            best = vr_j
    return best


def confirm_breakout(
    candles: Sequence,
    ref_at: Callable[[int], float],
    start_idx: int,
    end_idx: int,
    params: dict,
) -> BreakoutResult:
    """统一突破确认：只认 close（禁 high），量比一票否决，回踩加分，跌回失效。

    ref_at(idx)：参考线在该 K 线下标的价位（支持水平与斜线）。
    扫描 [start_idx, end_idx]：首个「close 站上参考线、且此后 stand_bars-1
    根收盘不跌回」的 K 线为确认点（stand_bars=2 即「收盘站上后需再稳 1
    根」）；量能不足记 no_volume 提示、分数封顶，不否决确认。

    确认点 = **首个收盘站上参考线**的 K 线（形态学定义），量能在其后的
    vol_grace_bars 宽限窗内判定（`_vr_with_grace`）——不再无限向后扫描
    等未来放量（确认点漂移 bug，见该函数 docstring）。
    """
    res = BreakoutResult()
    n = len(candles)
    end_idx = min(end_idx, n - 1)
    k = params["vol_ratio_k"]
    win = params["vol_ma_window"]

    for i in range(max(start_idx, win), end_idx + 1):
        ref = ref_at(i)
        if ref <= 0:
            continue
        close = float(candles[i].close)
        if close <= ref:
            continue
        # 站稳检验：此后连续 stand_bars-1 根收盘不低于参考线。
        # 2026-12-01 修复（买点验证报告结论）：stand_bars 1 → 2。此前 1 使本
        # 检验为空操作，大量单日冲线的假突破直接进入确认统计。修复后首个
        # 收盘站上参考线需再稳 1 根才确认，确认点最多推迟 1 根（形态学
        # 「收盘站稳」语义恢复）；假突破兜底仍由确认后 invalid_window 的
        # 失效判定承担。
        stand_ok = True
        for s in range(1, params["stand_bars"]):
            if i + s > end_idx or float(candles[i + s].close) < ref_at(i + s):
                stand_ok = False
                break
        if not stand_ok:
            continue
        # 确认点 = 首个收盘站上参考线且站稳的 K 线（形态学事实，固定不漂移）。
        # 量比在突破时点附近的宽限窗内判定（_vr_with_grace）：
        #   - 达标 → 正常确认，量比进量能轴计分
        #   - 不足 → 仍然确认（突破是事实），标 no_volume 提示并在计分层
        #     封顶 59（「无量信号可靠性打折」，2026-11-28 已从一票否决
        #     软化为此口径）；继续向后找放量突破只会把确认点漂移到
        #     形态破坏之后（2016-07-27 案例：等到一根放量回调大阴线）
        res.confirmed = True
        res.confirm_idx = i
        vr = _vr_with_grace(candles, i, k, win, params)
        res.volume_ratio = vr
        if vr < k:
            res.veto = "no_volume"
        break

    if not res.confirmed:
        # 从未站上参考线：返回未确认结果（vetoed_attempts 保留用于诊断）
        return res

    # 回踩加分（「回踩不破，缩量，第二次确认」）与失效（「回踩跌破颈线，形态失效」）
    for j in range(res.confirm_idx + 1, min(res.confirm_idx + params["invalid_window"], n)):
        ref = ref_at(j)
        close = float(candles[j].close)
        if close < ref:
            res.invalidated = True
            break
        low = float(candles[j].low)
        if not res.retest and j <= res.confirm_idx + params["retest_window"]:
            # 回踩缩量：触及参考线附近但不收盘跌破，且量能较确认日萎缩
            if low <= ref * 1.02 and close >= ref and _volume(candles[j]) < _volume(candles[res.confirm_idx]):
                res.retest = True
    return res


def confirm_breakdown(
    candles: Sequence,
    ref_at: Callable[[int], float],
    start_idx: int,
    end_idx: int,
    params: dict,
) -> BreakoutResult:
    """统一向下突破确认（顶部形态镜像）：只认 close 跌破支撑线。

    ref_at(idx)：支撑/颈线在该 K 线下标的价位（水平或斜线）。
    确认点 = 首个收盘跌破支撑线的 K 线；量比在宽限窗内判定，放量下跌是
    顶部形态最强佐证（「放量破位」），量能不足记 no_volume 提示不否决。
    与 confirm_breakout 的差异：
      - 方向相反（close < ref 才算破位）
      - 「站稳」改为「失守」：此后 stand_bars 根收盘不得收回线上
      - 回踩加分改为「反抽不过」：触及支撑线附近但收盘仍在下方且量缩
      - 失效（invalidated）由 _sell_invalidated 统一处理（收盘升破形态最高
        价），不在此处判——顶部形态的否证点是「回升到形态顶部之上」，
        不是「收回颈线」（收回颈线属于弱反抽，尚可继续观察）。
    """
    res = BreakoutResult()
    n = len(candles)
    end_idx = min(end_idx, n - 1)
    k = params["vol_ratio_k"]

    for i in range(max(start_idx, params["vol_ma_window"]), end_idx + 1):
        ref = ref_at(i)
        if ref <= 0:
            continue
        close = float(candles[i].close)
        if close >= ref:
            continue
        # 失守检验：此后连续 stand_bars-1 根收盘不再收回线上。
        # 2026-12-01 修复（与买向站稳检验同步，参数 stand_bars 1 → 2）：
        # 此前 1 使本检验为空操作。修复后首个收盘跌破需再失守 1 根才确认，
        # 防单日插针假破位；失效兜底（_sell_invalidated：确认后 20 根内收盘
        # 升破形态最高价 → invalid ×0.7）与反抽不过加分口径不变。
        lost_ok = True
        for s in range(1, params["stand_bars"]):
            if i + s > end_idx or float(candles[i + s].close) > ref_at(i + s):
                lost_ok = False
                break
        if not lost_ok:
            continue
        res.confirmed = True
        res.confirm_idx = i
        vr = _vr_with_grace(candles, i, k, params["vol_ma_window"], params)
        res.volume_ratio = vr
        if vr < k:
            res.veto = "no_volume"
        break

    if not res.confirmed:
        return res

    # 反抽不过（加分）：跌破后 retest_window 内触及支撑线又收回下方，且量缩
    for j in range(res.confirm_idx + 1,
                   min(res.confirm_idx + params["retest_window"], n)):
        ref = ref_at(j)
        close = float(candles[j].close)
        if close >= ref:
            # 收回线上：若在失效窗内且升破形态顶部，交由 _sell_invalidated 判
            continue
        high = float(candles[j].high)
        if (not res.retest and high >= ref * 0.98
                and _volume(candles[j]) < _volume(candles[res.confirm_idx])):
            res.retest = True
    return res


def _score(hit: PatternHit, struct_items, vol_items, confirm_items) -> None:
    """三轴计分（design D6 基础上细化）：items = [(名称, 权重, 强度)]。

    强度支持 bool 或 [0,1] 连续值（量比/缩量幅度/深入程度等按边际
    强度给分），分数不再塌缩成 59/100 两档。分数边界（bsp_grade 教训）
    保留：确认成立保底 _FLOOR_CONFIRMED；缺回踩等加分封顶
    _CAP_PENDING；否决项（无量/高位/周期不足）封顶 _CAP_BLOCKED。
    分数与档位同源：qual 一律由 _qual_of(score) 推导。失效（确认后
    收盘跌回参考线下方）额外 ×0.7 折减——被市场否证的信号必须降分。
    量能轴权重按形态量价依赖度差异化（`_axis_weights`，2026-11-28）。
    """
    struct_axis, vol_axis, confirm_axis = _axis_weights(hit.pattern_type)
    s = _items_ratio(struct_items) * struct_axis \
        + _items_ratio(vol_items) * vol_axis \
        + _items_ratio(confirm_items) * confirm_axis
    score = int(round(s))
    if hit.breakout.veto:
        score = min(score, _CAP_BLOCKED)
    elif hit.breakout.confirmed and not hit.breakout.retest:
        score = min(score, _CAP_PENDING)
    if hit.breakout.confirmed and not hit.breakout.veto:
        score = max(score, _FLOOR_CONFIRMED)
    if hit.breakout.invalidated:
        score = int(round(score * _INVALIDATED_FACTOR))
    hit.score = score
    hit.qual = _qual_of(score)
    hit.veto = hit.breakout.veto
    # 保留检测器事先写进 features 的结构/量能特征（杯柄的杯深、柄根数、
    # 缩量比等），再补评分明细。整体覆盖会让这些特征全部丢失 —— 实测
    # 杯柄 handle_shrink/handle_bars 在落库 detail 里查不到，无法人工核验。
    hit.features = {
        **hit.features,
        "struct": [f"{n}:{_fmt_strength(ok)}" for n, _, ok in struct_items],
        "vol": [f"{n}:{_fmt_strength(ok)}" for n, _, ok in vol_items],
        "confirm": [f"{n}:{_fmt_strength(ok)}" for n, _, ok in confirm_items],
        # 轴配比落进 features：人工核验分数时能看到该形态的量价权重
        "axis_weights": {"struct": struct_axis, "vol": vol_axis,
                         "confirm": confirm_axis},
    }


def _qual_of(score: int) -> str:
    """分数 → 档位（与措辞同源，读取侧不再二次推导）。"""
    if score >= 80:
        return "强"
    if score >= 60:
        return "中"
    if score >= 30:
        return "弱"
    return "否"


def _confirm_items(hit: PatternHit, params: dict) -> list:
    """确认轴（量价语义加权，2026-11-28）：突破放量/回踩缩量是量价关系
    在确认环节的直接体现（价涨量增=真突破、缩量回踩=浮码洗净），权重
    上调到 3/3；站稳与未失效是价格侧证据保持 2/1。"""
    b = hit.breakout
    return [
        ("收盘站稳参考线", 2, b.confirmed),
        ("突破同步放量", 3, _vr_strength(b.volume_ratio, params["vol_ratio_k"]) if b.confirmed else 0.0),
        ("回踩不破缩量", 3, b.retest),
        ("未失效", 1, 0.0 if b.invalidated else (1.0 if b.confirmed else 0.0)),
    ]


# ---------------------------------------------------------------------------
# 通用小工具
# ---------------------------------------------------------------------------

def _pair_tops_bottoms(points: List[SwingPoint]):
    """端点视图拆分：顶点列表与底点列表（按 idx 升序）。"""
    tops = [p for p in points if p.is_high]
    bottoms = [p for p in points if not p.is_high]
    return tops, bottoms


def _ref_from_anchors(idx0: float, p0: float, idx1: float, p1: float) -> Callable[[int], float]:
    """两点定线：返回 idx → 价位 的线性函数（水平线时退化为常量）。"""
    if idx1 == idx0:
        return lambda i: p0
    slope = (p1 - p0) / (idx1 - idx0)
    return lambda i: p0 + slope * (i - idx0)


def _vol_features(candles, begin_idx: int, end_idx: int, params: dict) -> dict:
    """区间量能特征统计（量能轴公共输入）。

    停牌 K 线（volume=0、OHLC 冻结）排除在均值之外——否则停牌段会把
    首/末三段均量拉向 0，「缩量」判据被停牌假数据满足。区间全部停牌
    （罕见）时各均值退化为 0，判据自然不成立。
    """
    # _series()[4] 是量能原始数组（[0] 已改为前缀和，2026-11-29 二次性能修复）
    vols = _series(candles)[4][begin_idx:end_idx + 1]
    nz = [v for v in vols if v > 0] or [0.0]
    n = len(vols)
    first_seg = [v for v in vols[:max(1, n // 3)] if v > 0] or [0.0]
    last_seg = [v for v in vols[-max(1, n // 3):] if v > 0] or [0.0]
    first = sum(first_seg) / len(first_seg)
    last = sum(last_seg) / len(last_seg)
    return {
        "avg_vol": sum(nz) / len(nz),
        "first_third_avg": first,
        "last_third_avg": last,
        "shrink": last < first,               # 末段量 < 首段量
        "min_vol_idx": begin_idx + int(np.argmin(vols)) if vols else begin_idx,
    }


# ---------------------------------------------------------------------------
# 检测器 1：W底（任务 2.1）
# ---------------------------------------------------------------------------

def detect_w_bottom(points: List[SwingPoint], candles, params: dict) -> List[PatternHit]:
    """W底（双重底）：左底→颈线→右底→突破颈线放量。

    判据（文档）：两个低点大致平齐（互相偏离容差 3%），不能大幅创新低；
    中间反弹高点构成颈线；收盘放量突破颈线。
    """
    hits: List[PatternHit] = []
    _, bottoms = _pair_tops_bottoms(points)
    tol = params["w_bottom_tol"]
    min_h = params["w_min_neck_height"]
    max_h = params.get("w_max_neck_height", 0.35)
    for i in range(len(bottoms) - 1):
        l1, l2 = bottoms[i], bottoms[i + 1]
        if l2.idx - l1.idx < params["min_pattern_bars"]:
            continue
        # 跨度上限（2026-12-01 范围形态窗口治理；实测 P90=47 天然健康，
        # 上限只防笔端点稀疏段的双底错认——「两底平齐 + 颈线合理」在几
        # 年间隔的两个低点上也可能碰巧成立）
        if l2.idx - l1.idx > params.get("struct_max_span", 120):
            continue
        # 颈线 = 两底之间的最高顶点
        neck = max((p for p in points if l1.idx < p.idx < l2.idx and p.is_high),
                   key=lambda p: p.price, default=None)
        if neck is None:
            continue
        base = min(l1.price, l2.price)
        if neck.price < base * (1 + min_h):
            continue
        # 「双底平齐」必须【双向】（2026-11-29 修复）：旧判据只挡右底低于
        # 左底 3%（单向容差），右底【高于】左底多大幅度都不管——sh.000001
        # 周线 2000-06-09 的「W底」左底 1064、右底 1341，价差 26% 全部被
        # 单向容差吃掉。两底不在同一价位带就没有「双底」，只剩「大涨→
        # 回调→再涨」。右底高于左底同样最多 tol（两底互相偏离 ≤3%）。
        if abs(l2.price - l1.price) / min(l1.price, l2.price) > tol:
            continue
        # 颈线高度上限（2026-11-29）：颈线比底高 65% 的不是 W 底的中间
        # 反弹峰，是一轮完整主升浪（同案 1064→1756 是 5·19 行情全部涨幅）。
        # 经典 W 底颈线只比底高 5%~15%，超过 35% 视觉上必然缺一侧结构。
        if neck.price > base * (1 + max_h):
            continue
        # 结构需在一段下跌之后（避坑硬约束：高位出现不报）
        decline_ok, drop = _prior_decline_ok(candles, l1.idx, params)
        if not decline_ok:
            continue
        # 低位区硬约束（2026-11-28）：W 底必须出现在下跌后的**低位区**——
        # 右底收盘价在前窗（含结构自身）高低区间的分位须在下半部。
        # 「前置跌幅」单独使用有漏洞：前窗内只要有一根更高的峰，跌幅即可
        # 达标，哪怕结构整体处于半山腰甚至高位——上涨途中的横盘「W」
        # 不是双重底。真 W 底右底收在下跌末端，分位天然贴 0。
        if not _in_low_zone(candles, l1.idx, l2.idx, params):
            continue
        b = confirm_breakout(candles, lambda i: neck.price, l2.idx,
                             l2.idx + params["invalid_window"] + params["retest_window"] + 10, params)
        hit = PatternHit(
            pattern_type="w_bottom",
            struct_begin_idx=l1.idx, struct_end_idx=l2.idx,
            ref_line=(neck.price, neck.price),
            key_points=[
                {"role": "left_bottom", "idx": l1.idx, "price": l1.price},
                {"role": "neck", "idx": neck.idx, "price": neck.price},
                {"role": "right_bottom", "idx": l2.idx, "price": l2.price},
            ],
            breakout=b,
        )
        vf = _vol_features(candles, l1.idx, l2.idx, params)
        _score(
            hit,
            struct_items=[
                # 双底平齐按互相偏离连续打分（两底价差 0~tol 满分线性衰减）
                ("双底平齐", 3, _ramp(1.0 - abs(l2.price - l1.price) / min(l1.price, l2.price) / tol, 0.0, 1.0)),
                ("颈线高度适中", 2, _ramp(1.0 - abs((neck.price / base) - (1 + min_h)) / max_h, 0.0, 1.0)),
                ("右底未大幅破左底", 3, l2.price >= l1.price * (1 - tol)),
                ("前有一轮下跌", 2, decline_ok),
                ("位置处于低位区", 2, _low_zone_strength(candles, l1.idx, l2.idx, params)),
            ],
            vol_items=[
                ("左底恐慌放量", 2, vf["first_third_avg"] > 0),
                ("右底缩量", 3, _shrink_strength(vf["last_third_avg"], vf["first_third_avg"])),
                ("突破放量", 3, _vr_strength(b.volume_ratio, params["vol_ratio_k"]) if b.confirmed else 0.0),
            ],
            confirm_items=_confirm_items(hit, params),
        )
        # MACD 底背离附加分（方向一致才加，满分 20 封顶不破百）
        if hit.breakout.confirm_idx is not None:
            _apply_divergence_bonus(hit, candles, hit.breakout.confirm_idx)
        attach_prediction(hit, candles, params)
        hits.append(hit)
    return hits


# ---------------------------------------------------------------------------
# 检测器 2：头肩底（任务 2.2）
# ---------------------------------------------------------------------------

def detect_head_shoulders(points: List[SwingPoint], candles, params: dict) -> List[PatternHit]:
    """头肩底：左肩→头（最低）→右肩，两峰连线为颈线（允许微斜），突破颈线放量。"""
    hits: List[PatternHit] = []
    _, bottoms = _pair_tops_bottoms(points)
    for i in range(len(bottoms) - 2):
        ls, head, rs = bottoms[i], bottoms[i + 1], bottoms[i + 2]
        if rs.idx - ls.idx < params["min_pattern_bars"] * 2:
            continue
        # 跨度上限（2026-12-01 范围形态窗口治理）：>120 根的头肩属于更高
        # 周期级别的结构（实测超长样本来自笔端点稀疏的长周期段）
        if rs.idx - ls.idx > params.get("struct_max_span", 120):
            continue
        peak1 = max((p for p in points if ls.idx < p.idx < head.idx and p.is_high),
                    key=lambda p: p.price, default=None)
        peak2 = max((p for p in points if head.idx < p.idx < rs.idx and p.is_high),
                    key=lambda p: p.price, default=None)
        if peak1 is None or peak2 is None:
            continue
        # 头部必须低于两肩；右肩不破头部低点
        if not (head.price < ls.price and head.price < rs.price):
            continue
        if rs.price < head.price * (1 + params["hs_min_shoulder_above_head"]):
            continue
        # 颈线：两峰连线；斜率限幅（水平最可靠）
        slope = (peak2.price - peak1.price) / max(1, peak2.idx - peak1.idx) / max(peak1.price, 1e-9)
        if abs(slope) > params["hs_max_neck_slope"]:
            continue
        decline_ok, _ = _prior_decline_ok(candles, ls.idx, params)
        if not decline_ok:
            continue
        # 低位区硬约束（2026-11-28）：头肩底的位置量的是**头部**（结构最低点）
        # 而非右肩——右肩按形态定义就处在窗口中部；底在低位才是头肩底，
        # 头在半山腰的是上涨中继整理，不报。
        if not _in_low_zone(candles, ls.idx, head.idx, params):
            continue
        ref_at = _ref_from_anchors(peak1.idx, peak1.price, peak2.idx, peak2.price)
        b = confirm_breakout(candles, ref_at, rs.idx,
                             rs.idx + params["invalid_window"] + params["retest_window"] + 10, params)
        hit = PatternHit(
            pattern_type="head_shoulders",
            struct_begin_idx=ls.idx, struct_end_idx=rs.idx,
            ref_line=(peak1.price, peak2.price),
            key_points=[
                {"role": "left_shoulder", "idx": ls.idx, "price": ls.price},
                {"role": "peak1", "idx": peak1.idx, "price": peak1.price},
                {"role": "head", "idx": head.idx, "price": head.price},
                {"role": "peak2", "idx": peak2.idx, "price": peak2.price},
                {"role": "right_shoulder", "idx": rs.idx, "price": rs.price},
            ],
            breakout=b,
        )
        vf = _vol_features(candles, head.idx, rs.idx, params)
        _score(
            hit,
            struct_items=[
                ("头低于两肩", 3, head.price < min(ls.price, rs.price)),
                ("右肩不破头", 2, rs.price > head.price),
                ("颈线近水平", 2, abs(slope) <= params["hs_max_neck_slope"] * 0.5),
                ("前有一轮下跌", 2, decline_ok),
                ("位置处于低位区", 2, _low_zone_strength(candles, ls.idx, head.idx, params)),
            ],
            vol_items=[
                ("头部缩量", 3, vf["min_vol_idx"] >= head.idx - 3 and vf["min_vol_idx"] <= rs.idx),
                ("右肩明显缩量", 2, _shrink_strength(vf["last_third_avg"], vf["first_third_avg"])),
                ("突破放量", 3, _vr_strength(b.volume_ratio, params["vol_ratio_k"]) if b.confirmed else 0.0),
            ],
            confirm_items=_confirm_items(hit, params),
        )
        # MACD 底背离附加分（方向一致才加，满分 20 封顶不破百）
        if hit.breakout.confirm_idx is not None:
            _apply_divergence_bonus(hit, candles, hit.breakout.confirm_idx)
        # 斜颈线：预测判定必须与 confirm_breakout 用同一条参考线（ref_at），
        # 用 max(ref_line) 会把颈线抬高 → 预测循环越过真突破点，「提前量」变负数
        attach_prediction(hit, candles, params, ref_at=ref_at)
        hits.append(hit)
    return hits


# ---------------------------------------------------------------------------
# 检测器 3：箱体突破（任务 2.3）
# ---------------------------------------------------------------------------

def detect_box_breakout(points: List[SwingPoint], candles, params: dict) -> List[PatternHit]:
    """箱体突破：上下轨各 ≥2 次触碰，收盘放量站上上轨。"""
    hits: List[PatternHit] = []
    tops, bottoms = _pair_tops_bottoms(points)
    for i in range(len(points) - params["box_min_touches"] * 2):
        win = points[i:i + 8]
        tops_w = [p for p in win if p.is_high]
        bots_w = [p for p in win if not p.is_high]
        if len(tops_w) < params["box_min_touches"] or len(bots_w) < params["box_min_touches"]:
            continue
        if win[-1].idx - win[0].idx < params["box_min_bars"]:
            continue
        # 跨度上限（2026-12-01 范围形态窗口治理）：>100 根的「箱体」在该
        # 级别已失真（实测超长样本全是 90 年代数据稀疏期的笔端点大间隔）
        if win[-1].idx - win[0].idx > params.get("box_max_span", 100):
            continue
        box_high = max(p.price for p in tops_w)
        box_low = min(p.price for p in bots_w)
        height = box_high - box_low
        if height <= 0 or box_low <= 0:
            continue
        if height / box_low < params["box_min_height_pct"]:
            continue
        tol = height * params["box_touch_tol"]
        top_touches = [p for p in tops_w if box_high - p.price <= tol]
        bot_touches = [p for p in bots_w if p.price - box_low <= tol]
        if len(top_touches) < params["box_min_touches"] or len(bot_touches) < params["box_min_touches"]:
            continue
        if not _in_low_zone(candles, win[0].idx, win[-1].idx, params):
            continue  # 「低位箱体向上突破价值高；高位箱体多是出货，突破是诱多」
        last_top = max(tops_w, key=lambda p: p.idx)
        b = confirm_breakout(candles, lambda idx: box_high, last_top.idx,
                             last_top.idx + params["invalid_window"] + params["retest_window"] + 10, params)
        hit = PatternHit(
            pattern_type="box_breakout",
            struct_begin_idx=win[0].idx, struct_end_idx=win[-1].idx,
            ref_line=(box_high, box_high),
            key_points=[
                {"role": "box_high", "idx": max(tops_w, key=lambda p: p.price).idx, "price": box_high},
                {"role": "box_low", "idx": min(bots_w, key=lambda p: p.price).idx, "price": box_low},
                *[{"role": "top_touch", "idx": p.idx, "price": p.price} for p in top_touches],
                # 下轨触点（2026-11-29）：预测分段需要「上一次回落→上一次上攻」
                # 的完整序列；此前只存上轨触点，箱体/三角因此永远算不出分段。
                *[{"role": "bot_touch", "idx": p.idx, "price": p.price} for p in bot_touches],
            ],
            breakout=b,
        )
        vf = _vol_features(candles, win[0].idx, win[-1].idx, params)
        _score(
            hit,
            struct_items=[
                ("上轨≥2次触碰", 3, len(top_touches) >= params["box_min_touches"]),
                ("下轨≥2次触碰", 2, len(bot_touches) >= params["box_min_touches"]),
                ("箱体高度足", 2, height / box_low >= params["box_min_height_pct"]),
                ("低位箱体", 2, True),
            ],
            vol_items=[
                ("箱内量能起伏不大", 2, vf["shrink"] or abs(vf["last_third_avg"] - vf["first_third_avg"]) / max(vf["first_third_avg"], 1e-9) < 0.3),
                ("靠近上轨放量遇阻回落", 2, True),
                ("突破放量", 3, _vr_strength(b.volume_ratio, params["vol_ratio_k"]) if b.confirmed else 0.0),
            ],
            confirm_items=_confirm_items(hit, params),
        )
        # MACD 底背离附加分（方向一致才加，满分 20 封顶不破百）
        if hit.breakout.confirm_idx is not None:
            _apply_divergence_bonus(hit, candles, hit.breakout.confirm_idx)
        attach_prediction(hit, candles, params)
        hits.append(hit)
    return hits


# ---------------------------------------------------------------------------
# 检测器 4：上升三角形（任务 2.4）
# ---------------------------------------------------------------------------

def detect_ascending_triangle(points: List[SwingPoint], candles, params: dict) -> List[PatternHit]:
    """上升三角形：上边高点水平压力 + 下边低点逐级抬升，整理缩量，突破上边放量。"""
    hits: List[PatternHit] = []
    tops, bottoms = _pair_tops_bottoms(points)
    for i in range(len(bottoms) - 1):
        win_bottoms = bottoms[i:i + 3]
        win_tops = [p for p in tops if win_bottoms[0].idx < p.idx < win_bottoms[-1].idx]
        if len(win_bottoms) < 2 or len(win_tops) < 2:
            continue
        begin, end = win_tops[0].idx, win_bottoms[-1].idx
        if end - begin < params["min_pattern_bars"]:
            continue
        # 跨度上限（2026-12-01 范围形态窗口治理；实测 P90=64 健康，拦边缘案例）
        if end - begin > params.get("struct_max_span", 120):
            continue
        top_level = max(p.price for p in win_tops)
        if top_level <= 0:
            continue
        # 上边等高（水平压力线）
        if any(abs(p.price - top_level) / top_level > params["tri_top_tol"] for p in win_tops):
            continue
        # 下边低点逐级抬升（最小二乘斜率 > 阈值）
        xs = np.array([p.idx for p in win_bottoms], dtype=float)
        ys = np.array([p.price for p in win_bottoms], dtype=float)
        slope = float(np.polyfit(xs, ys, 1)[0]) / max(float(ys.mean()), 1e-9)
        if slope < params["tri_min_low_slope"]:
            continue
        # 收敛：末段振幅 < 首段振幅（图形越来越窄）
        first_amp = (max(p.price for p in win_tops[:1]) - win_bottoms[0].price)
        last_amp = (top_level - win_bottoms[-1].price)
        if last_amp >= first_amp:
            continue
        # 低位区硬约束（2026-11-28）：上升三角形是上涨中继，但高位出现的
        # 三角形收敛往往是出货平台而非中继——结构末端收盘价前窗分位须在
        # 下半部（此前是 8 个买向形态中唯一没有任何位置约束的检测器）。
        if not _in_low_zone(candles, begin, end, params):
            continue
        vf = _vol_features(candles, begin, end, params)
        if vf["last_third_avg"] > vf["first_third_avg"] * params["tri_vol_shrink_max"]:
            continue  # 「整理内部成交量逐步萎缩」不满足 → 不报
        b = confirm_breakout(candles, lambda idx: top_level, end,
                             end + params["invalid_window"] + params["retest_window"] + 10, params)
        hit = PatternHit(
            pattern_type="ascending_triangle",
            struct_begin_idx=begin, struct_end_idx=end,
            ref_line=(top_level, top_level),
            key_points=[
                {"role": "top_line", "idx": max(win_tops, key=lambda p: p.idx).idx, "price": top_level},
                *[{"role": "flat_top", "idx": p.idx, "price": p.price} for p in win_tops],
                *[{"role": "rising_low", "idx": p.idx, "price": p.price} for p in win_bottoms],
            ],
            breakout=b,
        )
        _score(
            hit,
            struct_items=[
                ("上边水平压力", 3, True),
                ("下边逐级抬升", 3, slope >= params["tri_min_low_slope"]),
                ("图形收敛", 2, last_amp < first_amp),
                ("整理缩量", 2, vf["shrink"]),
                ("位置处于低位区", 2, _low_zone_strength(candles, begin, end, params)),
            ],
            vol_items=[
                ("整理逐步缩量", 3, _ramp(1 - vf["last_third_avg"] / max(vf["first_third_avg"], 1e-9),
                                         1 - params["tri_vol_shrink_max"], 0.3)),
                ("突破放量", 3, _vr_strength(b.volume_ratio, params["vol_ratio_k"]) if b.confirmed else 0.0),
            ],
            confirm_items=_confirm_items(hit, params),
        )
        # MACD 底背离附加分（方向一致才加，满分 20 封顶不破百）
        if hit.breakout.confirm_idx is not None:
            _apply_divergence_bonus(hit, candles, hit.breakout.confirm_idx)
        attach_prediction(hit, candles, params)
        hits.append(hit)
    return hits


# ---------------------------------------------------------------------------
# 检测器 5：低位旗形（任务 2.5）
# ---------------------------------------------------------------------------

def detect_low_flag(points: List[SwingPoint], candles, params: dict) -> List[PatternHit]:
    """低位旗形：旗杆快速拉升 + 向下倾斜窄幅旗面（缩量）+ 突破旗面上轨放量。"""
    hits: List[PatternHit] = []
    tops, bottoms = _pair_tops_bottoms(points)
    lo_s, hi_s = params["flag_channel_slope"]
    for i in range(len(bottoms)):
        pole_start = bottoms[i]
        # 旗杆顶 = pole_start 之后最近的高点（不能取最后高点，否则旗杆根数超限）
        pole_end = min((p for p in tops if p.idx > pole_start.idx),
                       key=lambda p: p.idx, default=None)
        if pole_end is None:
            continue
        pole_bars = pole_end.idx - pole_start.idx
        gain = (pole_end.price - pole_start.price) / max(pole_start.price, 1e-9)
        if not (gain >= params["flag_pole_min_gain"] and pole_bars <= params["flag_pole_max_bars"]):
            continue
        # 旗面：旗杆顶之后的低点+高点，向下倾斜窄通道
        flag_lows = [p for p in bottoms if p.idx > pole_end.idx]
        flag_highs = [p for p in tops if p.idx > pole_end.idx and p.idx < (flag_lows[-1].idx if flag_lows else pole_end.idx)]
        if len(flag_lows) < 2 or len(flag_highs) < 1:
            continue
        flag_end = flag_lows[-1]
        if flag_end.idx - pole_end.idx < params["min_pattern_bars"]:
            continue
        # 旗面回撤不能吃掉旗杆涨幅大半
        retrace = (pole_end.price - min(p.price for p in flag_lows)) / max(pole_end.price - pole_start.price, 1e-9)
        if retrace > params["flag_max_retrace"]:
            continue
        # 通道斜率：低点最小二乘，向下倾斜且不过陡
        xs = np.array([p.idx for p in flag_lows], dtype=float)
        ys = np.array([p.price for p in flag_lows], dtype=float)
        slope = float(np.polyfit(xs, ys, 1)[0]) / max(float(ys.mean()), 1e-9)
        if not (lo_s <= slope <= hi_s):
            continue
        # 旗面上轨 = 旗面高点连线（用于突破参考）
        hs_x = np.array([p.idx for p in flag_highs], dtype=float)
        hs_y = np.array([p.price for p in flag_highs], dtype=float)
        if len(hs_x) >= 2:
            c_top = np.polyfit(hs_x, hs_y, 1)
            ref_at = lambda idx: float(c_top[0] * idx + c_top[1])
        else:
            top_v = float(hs_y[0])
            ref_at = lambda idx: top_v
        if _position_ratio(candles, pole_start.idx, flag_end.idx,
                           params["prior_decline_window"]) > params["flag_zone_ratio"]:
            continue  # 「低位或上升途中是看涨整理；大幅暴涨后高位出现是危险信号」→ 只排除高位
        vf = _vol_features(candles, pole_end.idx, flag_end.idx, params)
        if vf["last_third_avg"] > vf["first_third_avg"] * params["flag_vol_shrink_max"]:
            continue  # 「旗面整理阶段：持续缩量」不满足 → 不报
        b = confirm_breakout(candles, ref_at, flag_end.idx,
                             flag_end.idx + params["invalid_window"] + params["retest_window"] + 10, params)
        hit = PatternHit(
            pattern_type="low_flag",
            struct_begin_idx=pole_start.idx, struct_end_idx=flag_end.idx,
            ref_line=(float(c_top[1]), float(c_top[0] * flag_end.idx + c_top[1])) if len(hs_x) >= 2 else (top_v, top_v),
            key_points=[
                {"role": "pole_start", "idx": pole_start.idx, "price": pole_start.price},
                {"role": "pole_end", "idx": pole_end.idx, "price": pole_end.price},
                *[{"role": "flag_low", "idx": p.idx, "price": p.price} for p in flag_lows],
            ],
            breakout=b,
        )
        _score(
            hit,
            struct_items=[
                ("旗杆快速放量拉升", 3, gain >= params["flag_pole_min_gain"]),
                ("旗面向下倾斜窄整理", 3, lo_s <= slope <= hi_s),
                ("回撤未吃掉旗杆大半", 2, retrace <= params["flag_max_retrace"]),
                ("低位出现", 2, 1.0 - _ramp(_position_ratio(candles, pole_start.idx, flag_end.idx,
                                                           params["prior_decline_window"]), 0.5, 0.9)),
            ],
            vol_items=[
                ("旗杆放量", 2, _ramp(vf["first_third_avg"] / max(vf["avg_vol"], 1e-9) - 1, 0.0, 0.3)),
                ("旗面持续缩量", 3, _ramp(1 - vf["last_third_avg"] / max(vf["first_third_avg"], 1e-9),
                                         1 - params["flag_vol_shrink_max"], 0.35)),
                ("突破放量", 3, _vr_strength(b.volume_ratio, params["vol_ratio_k"]) if b.confirmed else 0.0),
            ],
            confirm_items=_confirm_items(hit, params),
        )
        # MACD 底背离附加分（方向一致才加，满分 20 封顶不破百）
        if hit.breakout.confirm_idx is not None:
            _apply_divergence_bonus(hit, candles, hit.breakout.confirm_idx)
        # 旗面上轨是斜线：与 confirm_breakout 共用 ref_at
        attach_prediction(hit, candles, params, ref_at=ref_at)
        hits.append(hit)
    return hits


# ---------------------------------------------------------------------------
# 检测器 6：V型反转（任务 2.6）
# ---------------------------------------------------------------------------

def detect_v_reversal(points: List[SwingPoint], candles, params: dict) -> List[PatternHit]:
    """V型反转：急跌（连续大阴/短期大跌）→ 尖底 → 放量长阳快速收复。

    「一旦回踩跌破V尖低点，形态作废」→ 确认后跌破尖底即 invalidated。
    """
    hits: List[PatternHit] = []
    _, bottoms = _pair_tops_bottoms(points)
    for i in range(len(bottoms)):
        v_bottom = bottoms[i]
        # 左侧急跌：v_min_drop_pct 跌幅在 v_drop_max_bars 内
        lo = max(0, v_bottom.idx - params["v_drop_max_bars"])
        if v_bottom.idx - lo < 5:
            continue
        seg = candles[lo:v_bottom.idx + 1]
        drop_start = max(float(c.high) for c in seg)
        drop = (drop_start - v_bottom.price) / max(drop_start, 1e-9)
        if drop < params["v_min_drop_pct"]:
            continue
        # 右侧：v_reclaim_candles 根内放量长阳收复短期跌幅的 50%
        recover_end = min(len(candles) - 1, v_bottom.idx + params["v_reclaim_candles"])
        if recover_end <= v_bottom.idx + 1:
            continue
        seg2 = candles[v_bottom.idx + 1:recover_end + 1]
        recover_high = max(float(c.close) for c in seg2)
        recovered = (recover_high - v_bottom.price) / max(drop_start - v_bottom.price, 1e-9)
        if recovered < 0.5:
            continue
        rec_bar = next(c for c in seg2 if float(c.close) == recover_high)
        base_vols = [v for v in (_volume(candles[j]) for j in range(max(0, rec_bar.idx - params["vol_ma_window"]), rec_bar.idx)) if v > 0]
        avg_vol = sum(base_vols) / len(base_vols) if base_vols else 0.0
        vr = _volume(rec_bar) / avg_vol if avg_vol > 0 else 0.0
        # 「右侧反弹拉升必须放量」→ 一票否决
        veto = "no_volume" if vr < params["vol_ratio_k"] else None
        # 确认位：收复「重要短期压力位」= 急跌起点前高的一半位置
        ref_price = drop_start - (drop_start - v_bottom.price) * 0.5
        b = BreakoutResult(confirmed=True, confirm_idx=rec_bar.idx, volume_ratio=vr)
        if veto:
            b.veto = veto
            b.confirmed = False
        else:
            # 失效检验：收盘跌破 V 尖
            for j in range(rec_bar.idx + 1, min(rec_bar.idx + params["invalid_window"], len(candles))):
                if float(candles[j].close) < v_bottom.price:
                    b.invalidated = True
                    break
                low_j = float(candles[j].low)
                if not b.retest and j <= rec_bar.idx + params["retest_window"] and low_j <= ref_price * 1.02 and float(candles[j].close) >= ref_price:
                    b.retest = True
        hit = PatternHit(
            pattern_type="v_reversal",
            struct_begin_idx=lo, struct_end_idx=v_bottom.idx,
            ref_line=(ref_price, ref_price),
            key_points=[
                {"role": "drop_start", "idx": lo, "price": drop_start},
                {"role": "v_bottom", "idx": v_bottom.idx, "price": v_bottom.price},
                {"role": "reclaim", "idx": rec_bar.idx, "price": recover_high},
            ],
            breakout=b,
        )
        _score(
            hit,
            struct_items=[
                ("左侧急跌达标", 3, drop >= params["v_min_drop_pct"]),
                ("尖底快速见底", 2, v_bottom.idx - lo <= params["v_drop_max_bars"]),
                ("长阳收复过半", 3, recovered >= 0.5),
            ],
            vol_items=[
                ("反弹放量", 3, _vr_strength(vr, params["vol_ratio_k"])),
            ],
            confirm_items=_confirm_items(hit, params),
        )
        # MACD 底背离附加分（方向一致才加，满分 20 封顶不破百）
        if hit.breakout.confirm_idx is not None:
            _apply_divergence_bonus(hit, candles, hit.breakout.confirm_idx)
        attach_prediction(hit, candles, params)
        hits.append(hit)
    return hits


# ---------------------------------------------------------------------------
# 中值序列拟合公共件（圆弧底/杯柄，design D3）
# ---------------------------------------------------------------------------

def _mid_prices(candles, begin_idx: int, end_idx: int) -> np.ndarray:
    """K 线中值序列 (high+low)/2（用户方案：滤影线、保留弧形特征）。"""
    return np.array(
        [(float(c.high) + float(c.low)) / 2 for c in candles[begin_idx:end_idx + 1]],
        dtype=float,
    )


def _parabola_fit(ys: np.ndarray) -> dict:
    """二次拟合检验：返回 (是否通过, 特征字典)。

    判据（design D3）：开口向上（a>0）、顶点在窗口中部、R² 达标、
    曲率在合理带内（排除 V 尖与横盘）。

    **特征字典与 ok 解耦**（2026-11-29 修复圆弧顶恒 0 命中的 bug）：此前
    `a <= 0` 直接返回 `{}`，而圆弧顶检测器需要的就是开口向下（a<0）——
    它拿特征值自行判方向，结果每个窗口都因「空字典」被 `if not fit` 跳过，
    全天库 6276 个窗口无一个开口向下（实际是根本没读到 a）。现在恒返回
    特征，a 的正负由调用方判：买向（圆弧底）用 ok，卖向（圆弧顶）用 fit。
    """
    n = len(ys)
    x = np.arange(n, dtype=float)
    scale = max(float(ys.max() - ys.min()), 1e-9)
    a, b, c = np.polyfit(x, ys, 2)
    y_hat = a * x ** 2 + b * x + c
    ss_res = float(np.sum((ys - y_hat) ** 2))
    ss_tot = float(np.sum((ys - ys.mean()) ** 2))
    r2 = 1 - ss_res / ss_tot if ss_tot > 0 else 0.0
    if a <= 0:
        # 锅底是开口向上（U 型）；开口向下的是锅盖（圆弧顶），交给调用方
        return False, {"a": float(a), "r2": r2,
                       "vertex_pos": float(-b / (2 * a) / (n - 1) if n > 1 and a else 0.5)}
    vertex = -b / (2 * a)
    vert_pos = vertex / (n - 1) if n > 1 else 0.5
    lo, hi = DETECT_PARAMS["arc_vertex_band"]
    # 排除 V 尖与横盘不靠曲率带（纯抛物线归一化曲率恒定，判据无区分度）：
    # V 尖由三段结构检验的底段振幅上限排除，横盘由左段跌幅下限排除。
    ok = r2 >= DETECT_PARAMS["arc_min_r2"] and lo <= vert_pos <= hi
    return ok, {"a": float(a), "r2": r2, "vertex_pos": float(vert_pos)}


def _arc_structure_ok(candles, begin_idx: int, end_idx: int, params: dict) -> Tuple[bool, dict]:
    """圆弧三段结构 + 量能检验（左跌 / 底部收窄地量 / 右升）。"""
    n = end_idx - begin_idx + 1
    if n < params["min_pattern_bars"] * 3:
        return False, {}
    ys = _mid_prices(candles, begin_idx, end_idx)
    vertex_pos = int(np.argmin(ys))
    left = ys[:vertex_pos + 1]
    right = ys[vertex_pos:]
    if len(left) < 5 or len(right) < 5:
        return False, {}
    left_drop = (float(left[0]) - float(left[-1])) / max(float(left[0]), 1e-9)
    if left_drop < params["arc_min_left_drop"]:
        return False, {}
    # 底段：argmin 邻域振幅收窄 + 持续根数
    base_lo = max(0, vertex_pos - params["arc_base_min_bars"] // 2)
    base_hi = min(n - 1, vertex_pos + params["arc_base_min_bars"] // 2)
    base_seg = ys[base_lo:base_hi + 1]
    win_range = float(ys.max() - ys.min())
    base_amp = float(base_seg.max() - base_seg.min()) / max(win_range, 1e-9)
    if (base_hi - base_lo + 1) < params["arc_base_min_bars"] or base_amp > params["arc_base_amp_max"]:
        return False, {}
    right_slope = float(np.polyfit(np.arange(len(right), dtype=float), right, 1)[0]) / max(float(right.mean()), 1e-9)
    if right_slope <= 0:
        return False, {}
    # 量能：底段均量最低、右侧温和放大
    vols = np.array([_volume(c) for c in candles[begin_idx:end_idx + 1]], dtype=float)
    if vols.sum() <= 0:
        return False, {}
    base_vol = float(vols[base_lo:base_hi + 1].mean())
    left_vol = float(vols[:vertex_pos + 1].mean())
    right_vol = float(vols[vertex_pos:].mean())
    vol_ok = base_vol <= left_vol and right_vol >= base_vol
    return vol_ok, {
        "left_drop": left_drop, "base_amp": base_amp,
        "right_slope": right_slope, "vertex_idx": begin_idx + vertex_pos,
        "base_vol_low": bool(base_vol <= left_vol), "right_vol_up": bool(right_vol >= base_vol),
    }


# ---------------------------------------------------------------------------
# 检测器 7：圆弧底（任务 2.7）
# ---------------------------------------------------------------------------

def detect_rounding_bottom(candles, params: dict) -> List[PatternHit]:
    """圆弧底（锅底）：中值序列抛物线拟合 + 三段结构 + 量能 + 突破上沿压力线。"""
    hits: List[PatternHit] = []
    n = len(candles)
    for w in params["arc_windows"]:
        if n < w + params["invalid_window"] + 5:
            continue
        for begin in range(0, n - w - params["invalid_window"], max(5, w // 6)):
            end = begin + w - 1
            ok, fit = _parabola_fit(_mid_prices(candles, begin, end))
            if not ok:
                continue
            ok2, struct = _arc_structure_ok(candles, begin, end, params)
            if not ok2:
                continue
            # 锅沿（rim）语义（2026-11-29 修复）：圆弧底两沿等高，压力线 =
            # **左沿价位**（左起点邻域高点）。旧实现取「右段最高 high」——
            # 右段一旦包含突破后的主升段，压力线被抬高 20%+（实测
            # sz.000026 2025-06：rim=14.87 vs 左沿 10.90，预测点距目标线
            # 20.7%，确认点等价格离开锅底 50% 才触发；全库 58% 的圆弧底
            # rim/左沿 >1.15，最夸张 4.06）。
            # 左沿价位取左起点邻域（±arc_rim_break 邻域）高点而非单根 high，
            # 单根影线会让左沿虚高。
            rim_n = max(3, params["arc_base_min_bars"] // 2)
            left_rim = max(float(c.high) for c in candles[begin:min(begin + rim_n, end + 1)])
            # 结构终点截断：右段价格首次回到左沿（×arc_rim_break_ratio 容差）
            # 即「回锅沿」—— 突破后的主升段不属于圆弧。从 vertex 起向右扫，
            # 首次越界处即为结构终点；越过越界点仍继续的窗口（突破后回落
            # 再起的二次结构）截到越界前一根，保证 struct_end 落在圆弧内。
            v_idx = struct["vertex_idx"]
            rim_break = left_rim * params["arc_rim_break_ratio"]
            end_eff = end
            for i in range(v_idx, end + 1):
                if float(candles[i].high) > rim_break:
                    end_eff = i - 1
                    break
            # 截断后窗口可能不满足三段结构（右段太短）→ 丢弃该窗口
            if end_eff <= v_idx + 4 or end_eff - begin + 1 < params["min_pattern_bars"] * 2:
                continue
            rim = left_rim
            b = confirm_breakout(candles, lambda i: rim, end_eff, end_eff + params["invalid_window"] + params["retest_window"], params)
            hit = PatternHit(
                pattern_type="rounding_bottom",
                struct_begin_idx=begin, struct_end_idx=end_eff,
                ref_line=(rim, rim),
                key_points=[
                    {"role": "left_start", "idx": begin, "price": left_rim},
                    {"role": "arc_bottom", "idx": struct["vertex_idx"], "price": float(candles[struct["vertex_idx"]].low)},
                    {"role": "rim", "idx": end_eff, "price": rim},
                ],
                breakout=b,
                features={**fit, **{f"struct.{k}": v for k, v in struct.items() if isinstance(v, (int, float, bool))}},
            )
            _score(
                hit,
                struct_items=[
                    ("抛物线拟合达标", 3, ok),
                    ("左侧下跌段跌幅足", 2, struct["left_drop"] >= params["arc_min_left_drop"]),
                    ("底部振幅收窄持续足", 3, struct["base_amp"] <= params["arc_base_amp_max"]),
                    ("右侧回升斜率转正", 2, struct["right_slope"] > 0),
                ],
                vol_items=[
                    ("底部量能最低", 3, struct["base_vol_low"]),
                    ("右侧温和放大", 2, struct["right_vol_up"]),
                    ("突破明显放量", 3, _vr_strength(b.volume_ratio, params["vol_ratio_k"]) if b.confirmed else 0.0),
                ],
                confirm_items=_confirm_items(hit, params),
            )
            # MACD 底背离附加分（方向一致才加，满分 20 封顶不破百）
            if hit.breakout.confirm_idx is not None:
                _apply_divergence_bonus(hit, candles, hit.breakout.confirm_idx)
            attach_prediction(hit, candles, params)
            hits.append(hit)
    # 同窗重叠去重：同一确认时间只保留一条（spec「同形态同确认时间去重」）
    return _dedup(hits)


# ---------------------------------------------------------------------------
# 检测器 8：杯柄（任务 2.8；2026-11-29 按图重写）
#
# 用户核验（sh.000852 D 2025-07-24）判定原实现为误判，三条硬伤：
#   1. 杯体不是 U：实际是「2025-04-09 关税缺口三根跌完 + 之后一路主升」，
#      左壁只有 3 根、整段右壁就是主升浪 —— 旧实现拿「触到杯口 98% 的那根」
#      当柄起点，把突破与主升整个包成了柄部（struct_end 落在 2025-08-21）。
#   2. 柄部只有 3 个交易日，且柄部量能是全段最高（图中「柄部放量是危险信号」）。
#   3. 预测点不靠量能：旧口径在「段4 累计量 > 段2」时给点，与用户要的
#      「柄底极致缩量 → 反弹放量底分型」不是一回事（见 _predict_cup_handle）。
#
# 几何定义（严格按 文档/买卖点走势图/买点/八大起涨形态_04_杯柄形态.jpg）：
#
#        L(左沿) ─────────────────── R(右沿) ── H(柄区高点) ─┐
#          \                        /         \            \  ← 放量突破柄部高点
#           \                      /           \           \   （预测点 = 柄底放量底分型）
#            \____________________/             \_________/
#                  B(杯底, U 型居中)               HL(柄底)
#
#   - 杯底 B 是**局部最低点**（cup_pivot_half 邻域最低），不再用滑窗拟合顶点；
#   - 左沿 L：自 B 向前第一个「前期高点」；杯深 (L-B)/L ∈ [15%, 50%]
#     （图中「一般 15~30%，超过 50% 可靠性大幅下降」）；
#   - 右沿 R：自 B 向后第一个「回到左沿 cup_rim_tol 以内」的局部高点 ——
#     这才是杯口。越过 cup_rim_max_above 说明已直接突破，没有柄，整条丢弃；
#   - U 型三检验（用户「拒绝尖锐 V 型」）：
#       ① 左右壁各自 ≥ cup_min_wall_bars 根（几根暴跌拉起来的是 V）
#       ② 杯底处于杯体 cup_vertex_band（0.30~0.70）相对位置
#       ③ 杯体中值序列抛物线 R² ≥ cup_fit_min_r2
#   - 柄：R 之后的**真实回调**（≥ handle_min_pullback），深度 ≤ 杯深 1/3、
#     仍在杯体上半区、根数 ∈ [5, 25]、柄部均量 ≤ 杯体均量 × handle_shrink_max。
#
# 量能（图「成交量变化（量能是关键）」四格）：
#   ① 杯体下跌段量能逐步萎缩（左壁末 1/3 均量 ≤ 首 1/3）
#   ② 杯底成交量阶段最低
#   ③ 柄部极致缩量（放量是危险信号）
#   ④ 突破柄部高点必须放量（>5 日均量）
# ---------------------------------------------------------------------------

def _prior_cup_rally(candles, lip_idx: int, params: dict) -> Tuple[bool, float]:
    """「形态之前最好有一轮上升趋势」（图中「理想前提」+「必须出现在一轮下跌之后」）。

    左杯口之前 prior_decline_window 根内，前低到前高的涨幅是否达标。
    杯柄是中继形态：没有前期涨幅的圆形整理，多半是下跌中继或横盘，不报。
    窗口**不含**杯体本身（左沿起算），否则杯体自身的回升会被误读为前期上涨。
    返回 (是否通过, 实际涨幅)。
    """
    lo = max(0, lip_idx - params["prior_decline_window"])
    seg = candles[lo:lip_idx + 1]
    if len(seg) < 6:
        return False, 0.0
    base = min(float(c.low) for c in seg)
    top = max(float(c.high) for c in seg)
    if base <= 0:
        return False, 0.0
    rally = (top - base) / base
    return rally >= params["cup_prior_rally_pct"], rally


def _cup_is_valley(candles, i: int, half: int) -> bool:
    """i 是否为 [i-half, i+half] 内最低点（并列取最左，避免同一杯底重复报）。"""
    lo = max(0, i - half)
    hi = min(len(candles) - 1, i + half)
    low = float(candles[i].low)
    for j in range(lo, hi + 1):
        if j == i:
            continue
        v = float(candles[j].low)
        if v < low or (v == low and j < i):
            return False
    return True


def _cup_is_peak(candles, i: int, half: int) -> bool:
    """i 是否为 [i-half, i+half] 内最高点。

    并列时取**最右**：平顶/横盘平台（如长期横盘后开始 U 型下跌）上，
    左端会被右侧等高点否掉，只有平台右端算作杯口 —— 取最左会让整段
    平台内的候选全部落空，杯柄在这类走势上恒 0 命中。
    """
    lo = max(0, i - half)
    hi = min(len(candles) - 1, i + half)
    high = float(candles[i].high)
    for j in range(lo, hi + 1):
        if j == i:
            continue
        v = float(candles[j].high)
        if v > high or (v == high and j > i):
            return False
    return True


def _cup_left_rim(candles, bottom_idx: int, params: dict) -> Optional[int]:
    """自杯底向前找左杯口：第一个达到杯深下沿的「前期高点」。

    太近的高点会让左壁退化成几根 K 线（V 型），太远的纵深超过 50% 也不是杯体，
    两者都在扫描中自然排除。返回 None = 该杯底没有合格左沿。
    """
    half = params["cup_pivot_half"]
    d_lo = params["cup_depth_band"][0]
    hard_max = params["cup_depth_hard_max"]
    b_low = float(candles[bottom_idx].low)
    lo = max(half, bottom_idx - params["cup_max_bars"])
    for i in range(bottom_idx - half, lo - 1, -1):
        hi = float(candles[i].high)
        if hi <= b_low:
            continue
        depth = (hi - b_low) / hi
        if depth < d_lo * 0.8:
            continue                      # 还在杯底附近，没爬到杯口高度
        if depth > hard_max:
            continue                      # 这一侧太高，不是杯口
        if _cup_is_peak(candles, i, half):
            return i
    return None


def _cup_right_rim(candles, bottom_idx: int, lip_high: float, cup_low: float,
                   params: dict) -> Optional[int]:
    """自杯底向后找右杯口：回升到杯深 cup_rim_min_recover 以上的第一个局部高点。

    图中「左右杯口大致平齐」是**计分项**（`cup_rim_tol`），不是硬门槛 ——
    「左右杯口不需要完全一模一样，允许不对称，属于不规则杯柄，依然有效」。
    硬门槛只要求「股价回升靠近前期高点」：至少收回杯深的 2/3。

    价格明显越过左沿（cup_rim_max_above）→ 那是主升段不是杯口，返回 None。
    """
    half = params["cup_pivot_half"]
    need = cup_low + (lip_high - cup_low) * params["cup_rim_min_recover"]
    hi_cap = params["cup_rim_max_above"]
    end = min(len(candles) - 1, bottom_idx + params["cup_max_bars"])
    for i in range(bottom_idx + half, end + 1):
        high = float(candles[i].high)
        if (high - lip_high) / max(lip_high, 1e-9) > hi_cap:
            return None
        if high < need:
            continue
        if _cup_is_peak(candles, i, half):
            return i
    return None


def _cup_u_shape(candles, lip_idx: int, bottom_idx: int, rim_idx: int,
                 params: dict) -> Tuple[bool, dict]:
    """U 型三检验：左右壁长度 / 杯底相对位置 / 抛物线拟合（拒绝尖 V）。"""
    lw = bottom_idx - lip_idx
    rw = rim_idx - bottom_idx
    span = rim_idx - lip_idx
    vert = lw / span if span > 0 else 0.5
    ys = _mid_prices(candles, lip_idx, rim_idx)
    _, fit = _parabola_fit(ys)      # 只要特征；ok 由本函数统一判（尖 V 看 R²）
    r2 = float(fit.get("r2") or 0.0)
    a = float(fit.get("a") or 0.0)
    v_lo, v_hi = params["cup_vertex_band"]
    feat = {"wall_l": lw, "wall_r": rw, "cup_vertex_pos": vert,
            "cup_fit_r2": r2, "cup_fit_a": a}
    ok = (lw >= params["cup_min_wall_bars"]
          and rw >= params["cup_min_wall_bars"]
          and v_lo <= vert <= v_hi
          and r2 >= params["cup_fit_min_r2"]
          and a > 0)
    return ok, feat


def _cup_decline_vol(candles, lip_idx: int, bottom_idx: int,
                     params: dict) -> Tuple[bool, dict]:
    """图①「杯体下跌阶段量逐步萎缩」：左壁末 1/3 均量 ≤ 首 1/3 均量。"""
    seg = list(range(lip_idx, bottom_idx + 1))
    if len(seg) < 6:
        return False, {"cup_decline_vol": 1.0}
    third = max(1, len(seg) // 3)

    def _avg(idxs):
        vs = [_volume(candles[i]) for i in idxs]
        vs = [v for v in vs if v > 0]
        return sum(vs) / len(vs) if vs else 0.0

    a1, a3 = _avg(seg[:third]), _avg(seg[-third:])
    if a1 <= 0:
        return False, {"cup_decline_vol": 1.0}
    ratio = a3 / a1
    return ratio <= params["cup_decline_vol_ratio"], {"cup_decline_vol": ratio}


def _find_handle(candles, cup_start: int, rim_idx: int, cup_low: float,
                 cup_high: float, handle_base_vol: float, params: dict):
    """右杯口之后的柄部：小幅回调 → 柄底（极致缩量）。

    cup_high 是**左**杯口价，右杯口可以略高于它（图中「左右杯口不需要完全
    一样，允许不对称」）—— 所以「是否已突破」只能拿柄区自己的高点比，
    不能拿左杯口比，否则右沿稍高一点就会把每一根 K 线都判成已突破。

    返回 (柄区起点=右杯口, 柄区高点价, 柄底下标, 柄底价)；None = 没有合格整理。
    硬约束逐条对应图片：
      - 柄部不再创新高（突破柄区高点即已突破，没有柄）；
      - 至少 handle_min_pullback 的回撤（否则就是直接突破，不叫杯柄）；
      - 柄底仍在杯体上半区（handle_min_position_ratio，「不能跌回杯底区域」）；
      - 柄深 ≤ 杯深 1/3（handle_max_depth_ratio）；
      - 根数 ≥ handle_min_bars（用户：3 个交易日太少）；
      - 柄部均量 ≤ 杯体均量 × handle_shrink_max（「柄部放量是危险信号」）。
    """
    n = len(candles)
    floor_px = cup_low + (cup_high - cup_low) * params["handle_min_position_ratio"]
    cup_depth_px = max(cup_high - cup_low, 1e-9)
    # 柄区跨度上限：既受「柄部 max_bars」约束，也不能超过杯体的 2/5 —— 柄是
    # 「一小段窄幅整理」，占杯体小半以上的整理已经不是柄（实测 sh.600018
    # 2017 年的「柄」跨了 380 天，实际是半年级别下跌）。
    span_cap = int(max(params["handle_min_bars"],
                       min(params["handle_max_bars"],
                           (rim_idx - cup_start) * 2 // 5)))
    hi = min(n - 1, rim_idx + span_cap)
    peak_px = float(candles[rim_idx].high)
    peak_i = rim_idx
    low_px = float(candles[rim_idx].low)
    low_i = rim_idx
    for j in range(rim_idx + 1, hi + 1):
        h = float(candles[j].high)
        low = float(candles[j].low)
        if low < low_px:
            low_px, low_i = low, j
        elif low_i == rim_idx and h > peak_px:
            # 柄区上沿只取「回调开始之前」的最高点：回调起来之后再创新高，
            # 那是反弹/突破，不是整理区的顶（否则突破线被自己抬高，形态作废）
            peak_px, peak_i = h, j
        bars = j - rim_idx + 1
        if bars < params["handle_min_bars"]:
            continue
        if low_i == rim_idx:
            continue                       # 还没出现回调
        pullback = (peak_px - low_px) / max(peak_px, 1e-9)
        if pullback < params["handle_min_pullback"]:
            continue                       # 还在横盘/上行，没开始洗盘
        # 「跌回杯底」/「回调超 1/3」只说明**当前这个**柄底候选不合格 ——
        # 柄底还会继续下移，后面的候选仍可能落在合规区间。这里绝不能
        # return None（早先那样做会把整个杯体一票否决）。
        if low_px < floor_px:
            continue                       # 「错误：跌回杯底区域」
        if (peak_px - low_px) / cup_depth_px > params["handle_max_depth_ratio"]:
            continue                       # 回调超过杯深 1/3
        # 柄底必须已被**右侧确认**：柄底之后至少 handle_recover_bars 根收盘
        # 站回柄底收盘之上（用户：「缩量到极致后出现反弹」才算柄成形）。
        # 拿「当前根收在柄底收盘之上」是不够的——回调途中的小反弹会让柄底
        # 一路右移，最终柄区横跨到突破之后。
        if j < low_i + 1 + params["handle_recover_bars"]:
            continue
        if float(candles[j].close) <= float(candles[low_i].close) * (
                1 + params["handle_recover_pct"]):
            continue
        # 柄部量能：「柄部极缩量」是**柄部内部**的缩量（图中第 ③ 格，
        # 对照的是柄部自己的前段回落量 —— 主力没有出逃、只是浮筹洗盘）。
        # 不能拿杯底地量当基准：杯底是全日振幅最窄处，量能本来就是阶段
        # 地量，要求柄部比地量再低 15% 等于几乎永不成立（实测 sh.000001
        # 10 个几何合格的柄，缩量比全部 ≥1.18）。
        # 统计区间 [右沿, 柄底]，不含柄底之后的反弹放量（否则自己抬高均值）。
        vf = _vol_features(candles, rim_idx, low_i, params)
        handle_vol = vf["avg_vol"]
        ref_vol = handle_base_vol if handle_base_vol > 0 else vf["first_third_avg"]
        if ref_vol > 0 and handle_vol > ref_vol * params["handle_shrink_max"]:
            continue                       # 柄部还在放量，继续等缩量
        # 柄区实际跨度（右杯口 → 柄底）必须够长：用户核验 sh.000852 时指出
        # 「柄部只有 3 个交易日太少」。上面的 bars 是「确认根到右沿」的距离，
        # 包含柄底之后的反弹，不能代表整理本身的长度。
        if low_i - rim_idx + 1 < params["handle_min_bars"]:
            continue
        return rim_idx, peak_px, low_i, low_px
    return None


def _cup_breakout_ok(candles, low_i: int, ref_high: float, params: dict) -> bool:
    """柄底之后是否已出现「收盘站上柄区高点且站稳」的有效突破。

    杯柄是「突破在即」的中继形态（图标题即「突破在即，主升行情的信号」），
    只报形态已走完（放量突破、进入主升）的那一个。未突破的候选由预测
    引擎在形态期内出「-预」点，不单独作为形态信号落库。
    「站稳」= 突破后 invalid_window 根内不收盘跌回柄区高点（假突破丢弃）。
    """
    n = len(candles)
    lo = low_i + 1
    hi = min(n - 1, low_i + params["handle_max_bars"] + params["invalid_window"])
    for i in range(lo, hi + 1):
        if float(candles[i].close) <= ref_high:
            continue
        held = all(float(candles[j].close) >= ref_high
                   for j in range(i + 1, min(n, i + params["invalid_window"])))
        if held:
            return True
        # 这一次突破又跌回（假突破）→ 继续找后面的真突破
    return False


def detect_cup_handle(candles, params: dict) -> List[PatternHit]:
    """杯柄：U 型杯体（真实右杯口）+ 上半区小幅缩量回调成柄 + 放量突破柄区高点。"""
    hits: List[PatternHit] = []
    n = len(candles)
    half = params["cup_pivot_half"]
    probe_lo = params["min_pattern_bars"]
    probe_hi = n - params["handle_min_bars"] - 3
    if probe_hi <= probe_lo:
        return hits

    # 逐根扫描杯底候选。不能按 half 步进跳过：平底 / 双底（连续两根等低点）
    # 的谷判定并列时取最左，步进恰好落在右边那根就会把整个杯体漏掉
    # （实测内存桩 U 型杯底 69/70 并列，步进 3 只到 70 → 恒 0 命中）。
    for b_idx in range(probe_lo, probe_hi + 1):
        if not _cup_is_valley(candles, b_idx, half):
            continue
        lip_idx = _cup_left_rim(candles, b_idx, params)
        if lip_idx is None:
            continue
        # 「前期有一轮上涨」硬前提（图「形态结构」「实战避坑」）：杯柄取自
        # 趋势中途的整理，不是大跌后的超跌反弹。左沿之前 prior_decline_window
        # 根内需有 cup_prior_rally_pct 的涨幅，否则 1990 年代这种单边熊市里
        # 的下跌中继会被当成杯体（实测 sh.000001 早期大量假候选）。
        rally_ok, rally = _prior_cup_rally(candles, lip_idx, params)
        if not rally_ok:
            continue
        lip_high = float(candles[lip_idx].high)
        cup_low = float(candles[b_idx].low)
        depth = (lip_high - cup_low) / max(lip_high, 1e-9)
        d_lo, d_hi = params["cup_depth_band"]
        if not (d_lo <= depth <= params["cup_depth_hard_max"]):
            continue

        rim_idx = _cup_right_rim(candles, b_idx, lip_high, cup_low, params)
        if rim_idx is None:
            continue
        # 杯体总跨度上限（2026-12-01 范围形态窗口治理）：cup_max_bars 限制的是
        # 左/右沿各自距杯底的距离（各 120 → 总跨度可达 240），杯体整体仍须
        # ≤ cup_max_bars——半年的杯子在日线级别才可读，更长的是周线级结构
        # （实测 sh.600004 2015~2016 曾命中 lip→rim=169 根的「杯体」）。
        if rim_idx - lip_idx > params["cup_max_bars"]:
            continue
        u_ok, u_feat = _cup_u_shape(candles, lip_idx, b_idx, rim_idx, params)
        if not u_ok:
            continue
        vol_ok, vol_feat = _cup_decline_vol(candles, lip_idx, b_idx, params)
        if not vol_ok:
            continue

        cup_vf = _vol_features(candles, lip_idx, rim_idx, params)
        # 缩量基准用 0：_find_handle 内部退回「柄部自己前 1/3 段」的量
        # （见该函数内关于杯底地量不可作基准的说明）
        base_vol = 0.0
        handle = _find_handle(candles, lip_idx, rim_idx, cup_low, lip_high,
                              base_vol, params)
        if handle is None:
            continue
        h_begin, h_high, h_low_i, h_low = handle

        # 「有效起涨确认信号」：出现放量突破的杯柄是正式形态信号。
        # 未突破的候选**不再一票丢弃** —— 预测引擎的 -预 点本就该在突破
        # **之前**给出（用户口径：柄底放量底分型形成即预测点）。早先在这里
        # 直接 continue，预测引擎根本没机会跑，结果所有杯柄的 pre_idx 只能
        # 等于 confirm_idx、提前量为 0，预测点退化成确认点的复制品。
        # 现在的收口在下方 attach_prediction 之后：未确认且没预测点的丢弃
        # （与 serializer / run_pattern_detection 的 has_predict 放行口径一致）。
        broken_out = _cup_breakout_ok(candles, h_low_i, h_high, params)

        # 确认线 = 「杯柄区域最高点」（图中「收盘价站稳杯柄区域最高点」），
        # 不是左杯口 —— 柄区上沿才是有效突破位。
        b = confirm_breakout(
            candles, lambda i: h_high, h_low_i + 1,
            min(n - 1, h_low_i + params["handle_max_bars"] + params["invalid_window"]),
            params,
        )
        handle_vf = _vol_features(candles, h_begin, h_low_i, params)
        cup_avg = cup_vf["avg_vol"]
        # 柄区缩量比统一用「柄部均量 / 柄部自己的前段回落量」—— 与
        # _find_handle 的门槛、_predict_cup_handle 的 ② 号证据同一把尺子。
        # 早先这里算的是「/ 杯体均量」，同为 handle_shrink 却与另外两处
        # 不同义（普查里同一个柄 features 报 1.55、预测证据报 0.65），
        # 人工核验与前端白话都会读错。
        handle_ref = handle_vf["first_third_avg"] or cup_avg
        shrink = (handle_vf["avg_vol"] / handle_ref) if handle_ref > 0 else 1.0
        shrink_cup = (handle_vf["avg_vol"] / cup_avg) if cup_avg > 0 else 1.0
        handle_depth = (h_high - h_low) / max(lip_high - cup_low, 1e-9)
        hit = PatternHit(
            pattern_type="cup_handle",
            struct_begin_idx=lip_idx,
            struct_end_idx=h_low_i,
            ref_line=(h_high, h_high),
            key_points=[
                {"role": "cup_lip_left", "idx": lip_idx, "price": lip_high},
                {"role": "cup_bottom", "idx": b_idx, "price": cup_low},
                {"role": "cup_lip_right", "idx": rim_idx,
                 "price": float(candles[rim_idx].high)},
                {"role": "handle_low", "idx": h_low_i, "price": h_low},
            ],
            breakout=b,
            features={
                **u_feat,
                **vol_feat,
                "cup_depth": depth,
                "handle_shrink": shrink,          # 柄部均量 / 柄部前段回落量（与预测口径同）
                "handle_shrink_cup": shrink_cup,  # 柄部均量 / 杯体均量（强弱参考，不作门槛）
                "handle_depth": handle_depth,
                "handle_bars": h_low_i - h_begin + 1,
            },
        )
        _score(
            hit,
            struct_items=[
                ("杯体圆U拟合（非尖V）", 3, _ramp(u_feat["cup_fit_r2"],
                                              params["cup_fit_min_r2"],
                                              params["cup_fit_min_r2"] + 0.25)),
                ("杯深15~30%", 3, 1.0 if d_lo <= depth <= d_hi
                 else _ramp(1 - (depth - d_hi) / max(d_hi, 1e-9), 0.0, 0.5)),
                ("柄部上半区小幅回调", 3, _ramp(
                    params["handle_max_depth_ratio"] - handle_depth,
                    0.0, params["handle_max_depth_ratio"] * 0.7)),
                ("左右杯口大致平齐", 2, _clamp01(
                    1 - abs(float(candles[rim_idx].high) - lip_high)
                    / max(lip_high * params["cup_rim_tol"], 1e-9))),
            ],
            vol_items=[
                ("杯体下跌段量能逐步萎缩", 3,
                 _ramp(1 - vol_feat["cup_decline_vol"], 0.0, 0.5)),
                ("柄部极缩量", 3, _ramp(
                    params["handle_shrink_max"] - shrink, 0.0, 0.3)),
                ("突破柄区高点显著放量", 3,
                 _vr_strength(b.volume_ratio, params["vol_ratio_k"]) if b.confirmed else 0.0),
            ],
            confirm_items=_confirm_items(hit, params),
        )
        if hit.breakout.confirm_idx is not None:
            _apply_divergence_bonus(hit, candles, hit.breakout.confirm_idx)
        attach_prediction(hit, candles, params)
        # 收口：正式形态（已有效突破）照常产出；未突破的候选只有带预测点
        # 才保留 —— 那正是「突破在即」的 -预 信号，与 serializer 的
        # has_predict 放行、run_pattern_detection 的落库过滤同口径。
        # 既没突破也没预测点的丢弃（否则一批 confirm_idx 为空的假候选进库）。
        if not broken_out and hit.pre_idx is None:
            continue
        hits.append(hit)
    return _dedup(hits)


# ---------------------------------------------------------------------------
# 杯柄预测点（-预）：用户口径 = 柄底极致缩量之后「反弹形成的放量底分型」
#
# 与 W 底模版的「两族判据」不同：杯柄预测的唯一触发条件是**量能节奏**——
#   ① 杯体下跌段量能逐步萎缩（左壁末 1/3 ≤ 首 1/3）；
#   ② 柄区均量相对**柄部自己的前段回落量**极致缩量（≤ handle_shrink_max）；
#   ③ 柄底（或柄底之后的任一根）成为三 K 底分型的中间根；
#   ④ 该底分型右根「放量」：量 ≥ cup_pre_vol_k × 柄区均量，且收涨。
#      右根即使已站上柄区高点也算预测点（当根即启动，see 下）。
# 分数由三部分构成：缩量程度、放量倍数、距突破线的距离（越近越有价值）。
# ---------------------------------------------------------------------------

def _predict_cup_handle(hit: PatternHit, candles: Sequence, pp: dict) -> None:
    """杯柄预测点：柄底极致缩量之后「反弹形成的放量底分型」。

    用户原话（2026-11-29 核验 sh.000852）：
      「杯口高点下跌过程一定是量能逐步减少，在杯柄底部缩量到极致后，
        出现反弹时形成底分型（并且成交量是放量结构），当放量底分型形成时，
        就是杯柄预测点的出现。」

    对应四个条件（顺序即量能节奏）：
      ① 杯体下跌段量能逐步萎缩（左壁末段均量 < 首段均量）；
      ② 柄区均量相对**柄部自己的前段回落量**极致缩量（基准不能取杯底地量，
         见 detect_cup_handle 里 _find_handle 的说明）；
      ③ 柄底（或柄底之后的任一根）成为三 K 底分型的中间根；
      ④ 该底分型右根**放量**（量 ≥ cup_pre_vol_k × 柄区均量）且收涨；
         右根即使已站上柄区高点也算预测点 —— 用户口径就是「放量底分型
         形成即预测点」，那一根往往就是突破根本身（实测 sh.600007
         2019-07-10 放量 4 倍站上柄区高点，此前一天是柄底地量）。

    分数 = 缩量程度 45 + 放量倍数 40 + 距突破线距离 15（越近越有价值）。
    """
    n = len(candles)
    kp = {(k.get("role") or ""): k for k in hit.key_points}

    def _i(role):
        v = kp.get(role, {}).get("idx")
        return int(v) if isinstance(v, int) else -1

    lip_r, low_i = _i("cup_lip_right"), _i("handle_low")
    lip_l, bottom_i = _i("cup_lip_left"), _i("cup_bottom")
    if min(lip_r, low_i, lip_l, bottom_i) < 0 or low_i >= n - 1:
        hit.pre_veto = "no_window"
        return
    ref = float(hit.ref_line[0])
    hit.pre_ref_price = ref

    # ② 柄部极致缩量：柄区（右杯口 → 柄底）均量相对**柄部自己的前段回落量**
    # 必须明显更小（图中第 ③ 格）。不能拿杯底段地量当基准 —— 杯底是全日
    # 振幅最窄处，量能天然是阶段地量，要求柄部比它再低 15% 等于永不出点
    # （实测 sh.600007 2019-07 那个标准杯柄：柄底 1.26 亿 / 杯底 2.9 亿，
    # 看似「极致缩量」，但按地量基准算是放大 → 预测被错误否决）。
    handle_vf = _vol_features(candles, lip_r, low_i, pp)
    handle_avg = handle_vf["avg_vol"]
    ref_vol = handle_vf["first_third_avg"] or handle_avg
    if ref_vol <= 0:
        hit.pre_veto = "data"
        return
    shrink = handle_avg / ref_vol
    if shrink > pp["handle_shrink_max"]:
        # 用杯柄专属原因键：no_shrink 的通用文案是 W 底口径（「第二段量能
        # 未收敛」），放到杯柄上会误导 —— 杯柄卡的是「柄部没缩到极致」。
        hit.pre_veto = "handle_no_shrink"
        return
    # ① 杯体下跌段量能逐步减少
    decline_ratio = float(hit.features.get("cup_decline_vol") or 1.0)
    if decline_ratio > pp["cup_decline_vol_ratio"]:
        hit.pre_veto = "cup_no_decline"
        return

    k = pp["cup_pre_vol_k"]
    stop_price = float(candles[low_i].low) * (1.0 - pp["stop_pct"])
    win_end = min(n, low_i + pp["max_wait_bars"])
    best = None
    # 底分型中间根 m 从柄底本身起扫：柄底当中间根的下一根就是「放量反弹」
    # 时（课本级杯柄，柄底一根地量 + 次日放量长阳），此时 j = low_i + 1 就是
    # 预测点。早先从 low_i + 2 起算，把这种最标准的形态整段跳过。
    for j in range(low_i + 1, win_end):
        m = j - 1
        crossed = float(candles[j].close) > ref
        # ③ 三 K 底分型：中间根（m）低点不高于左右两根
        if not (float(candles[m].low) <= float(candles[m - 1].low)
                and float(candles[m].low) <= float(candles[j].low)):
            if crossed:
                break            # 越过突破线且不是底分型 → 后面都属确认后
            continue
        # ④ 右根放量且收涨
        if float(candles[j].close) <= float(candles[m].close):
            if crossed:
                break
            continue
        vr = _volume(candles[j]) / handle_avg
        if vr < k:
            if crossed:
                break
            continue
        dist = (ref - float(candles[j].close)) / max(ref, 1e-9)
        shrink_s = _ramp(pp["handle_shrink_max"] - shrink, 0.0, 0.35)
        vol_s = _ramp(vr, k, k * 2.0)
        struct_s = _ramp(0.25 - dist, 0.0, 0.25)
        score = int(round(shrink_s * 45 + vol_s * 40 + struct_s * 15))
        score = min(pp["max_score"], max(0, score))
        ev = {
            # 量能节奏四步（前端按这四项白话展开）
            "decline_vol_ratio": decline_ratio,   # ① 下跌段量能萎缩比（越小越好）
            "handle_shrink": shrink,              # ② 柄部缩量比（相对柄部前段）
            "handle_vol": handle_avg,             # ② 柄区均量
            "vol_ratio_vs_handle": vr,            # ④ 底分型右根量 / 柄区均量
            "dist_to_ref": dist,                  # 距柄区高点
            "fx_bar": m,                          # 底分型中间那根
            "family": "cup_handle_vol_rhythm",
        }
        if best is None or score > best[0]:
            best = (score, j, ev)
        if crossed or score >= pp["score_min"]:
            break

    if best is None:
        hit.pre_veto = hit.pre_veto or "no_fx"
        return
    score, pre_idx, ev = best
    if score < pp["score_min"]:
        hit.pre_score, hit.pre_evidence, hit.pre_veto = score, ev, "too_weak"
        return

    hit.pre_idx = pre_idx
    hit.pre_price = float(candles[pre_idx].close)
    hit.pre_score = score
    hit.pre_qual = _qual_of(score)
    hit.pre_evidence = ev
    # 三态：站上柄区高点 → confirmed；跌破柄底 → failed。
    # 「预测点当根就站上柄区高点」是杯柄的常态（放量底分型右根往往就是
    # 突破根，如 sh.600007 2019-07-10）：此时 pre_idx == confirm_idx，
    # 语义是「当根确认」——必须把 outcome_idx 也写成 pre_idx，否则读取侧
    # 按「outcome_idx 在预测点之后」的通用假设算提前量会得到负数。
    if float(candles[pre_idx].close) > ref:
        hit.pre_outcome, hit.pre_outcome_idx = "confirmed", pre_idx
        return
    outcome, outcome_idx = "pending", None
    for j in range(pre_idx + 1, n):
        if float(candles[j].close) > ref:
            outcome, outcome_idx = "confirmed", j
            break
        if float(candles[j].close) < stop_price:
            outcome, outcome_idx = "failed", j
            break
        if j - pre_idx >= pp["outcome_timeout_bars"]:
            break
    hit.pre_outcome = outcome
    hit.pre_outcome_idx = outcome_idx


# ---------------------------------------------------------------------------
# 顶部看跌形态共用辅助（chan-pattern-sell-signal，design D4 蜡烛图路径）
# ---------------------------------------------------------------------------

def _prior_rally_ok(candles, idx: int, params: dict) -> Tuple[bool, float]:
    """「必须出现在上涨趋势/上涨末端」（5 张卖点图共同的位置前提硬约束）。

    形态 K 线**之前** prior_decline_window 根内，前低到前高的涨幅是否达标
    （买向 _prior_decline_ok 的高位镜像）。窗口不含形态 K 线自身——长影线
    形态（射击之星/吊颈线）的影线会污染前低/前高，造成横盘误判。
    返回 (是否通过, 实际涨幅)。
    """
    lo = max(0, idx - params["prior_decline_window"])
    seg = candles[lo:idx]
    if len(seg) < 5:
        return False, 0.0
    prior_low = min(float(c.low) for c in seg)
    top = max(float(c.high) for c in seg)
    if prior_low <= 0:
        return False, 0.0
    rally = (top - prior_low) / prior_low
    return rally >= params["prior_rally_pct"], rally


def _in_high_zone(candles, idx: int, params: dict) -> bool:
    """高位区判定：形态 K 线收盘价处于**前窗**（不含自身）高低区间的上部
    （_in_low_zone 镜像）。历史不足时不做「高位」认定（卖向宁可漏报不误报）。

    与 `_high_zone_strength` 的边界关系：恰好压线（强度 0）仍算达标
    （沿用旧布尔语义 close >= line），线上方越高强度越大。"""
    lo = max(0, idx - params["prior_decline_window"])
    seg = candles[lo:idx]
    if len(seg) < 5:
        return False
    hi = max(float(c.high) for c in seg)
    lo_p = min(float(c.low) for c in seg)
    if hi <= lo_p:
        return False
    line = lo_p + (hi - lo_p) * (1 - params["high_zone_ratio"])
    return float(candles[idx].close) >= line


def _high_zone_strength(candles, idx: int, params: dict) -> float:
    """高位分位强度（0~1）：收盘价在前窗高低区间中的分位，经高位线
    （1 - high_zone_ratio）映射到 [0,1]——恰好在线上给 0，贴近前高给 1。
    硬约束（不达标不报）仍走 `_in_high_zone`（强度 ≥ 1.0 恰为旧布尔语义）。"""
    lo = max(0, idx - params["prior_decline_window"])
    seg = candles[lo:idx]
    if len(seg) < 5:
        return 0.0
    hi = max(float(c.high) for c in seg)
    lo_p = min(float(c.low) for c in seg)
    if hi <= lo_p:
        return 0.0
    close = float(candles[idx].close)
    line = lo_p + (hi - lo_p) * (1 - params["high_zone_ratio"])
    if close < line:
        return 0.0
    return _clamp01((close - line) / max(hi - line, 1e-9))


def _near_trend_falling(candles, idx: int, params: dict) -> bool:
    """近期趋势方向判定（吊颈线 vs 锤头线分流，2026-11-28 用户规则）。

    蜡烛图形态学：长下影 + 小实体的同一根 K 线，出现在**上涨末端**是吊颈线
    （看跌），出现在**下跌途中**是锤头线（看涨：放量下探被承接，偏反弹
    止跌）。位置硬约束（_prior_rally_ok + _in_high_zone）看的是 60 根大窗，
    覆盖不了「先涨后回落」的拐点场景——前窗涨幅与高位区仍满足，但近期
    已在下跌途中，此时报吊颈线语义相反。

    判定：形态 K 线前 near_trend_bars 根收盘单调不升（末根 ≤ 首根）视为
    下跌途中。历史不足（前视窗口不满）时不拦截——宁可漏报不误报的卖向
    原则不适用于此处：拦截的目的是防止**语义反向**的误报。
    """
    n = params.get("near_trend_bars", 5)
    lo = max(0, idx - n)
    seg = candles[lo:idx]
    if len(seg) < n:
        return False
    return float(seg[-1].close) <= float(seg[0].close)


def _sell_vol_ratio(candles, idx: int, params: dict) -> float:
    """形态 K 线量比：形态 K 线量 / 前 sell_vol_ma_window 根均量。

    停牌 K 线（volume=0）不计入基期——停牌段会把均量拉到 0，形态日
    量比算出 0.0（与确认引擎同口径，sz.000007 2013-03 停牌实测）。"""
    win = params["sell_vol_ma_window"]
    lo = max(0, idx - win)
    base = [v for v in (_volume(candles[j]) for j in range(lo, idx)) if v > 0]
    avg = sum(base) / len(base) if base else 0.0
    return _volume(candles[idx]) / avg if avg > 0 else 0.0


def _top_divergence_strength(candles, idx: int, vr: float) -> float:
    """顶部量价背离强度（0~1）：形态日创近期新高但量能萎缩。

    Granville 量价理论：价格创新高而量能跟不上（甚至萎缩），说明推动
    上涨的需求已衰竭，是趋势尽头的经典信号。判据强度：
      - 不是新高（价未破前窗高）→ 0（没有背离语境）
      - 新高 + 量比 ≥ 1.3（量价同步，无背离）→ 0
      - 新高 + 量比 ≤ 0.85（明显缩量上攻）→ 1
      - 之间线性过渡
    """
    win = 20
    lo = max(0, idx - win)
    prior_high = max((float(candles[j].high) for j in range(lo, idx)), default=0.0)
    if prior_high <= 0 or float(candles[idx].high) <= prior_high:
        return 0.0  # 未创阶段新高，谈不上「新高缩量」
    if vr >= 1.15:
        return 0.0  # 量价同步创新高，健康上攻（阈值随 sell_vol_ratio_k 同步下调）
    return _ramp(0.85 - vr, 0.0, 0.45)


def _is_doji_bar(c) -> bool:
    """一字板/开收盘同价 K 线（无实体波动，形态失真，spec 一字板剔除）。"""
    return float(c.open) == float(c.close) == float(c.high) == float(c.low)


def _is_limit_down(c, candles, idx: int) -> bool:
    """跌停板粗判：收盘=最低且明显低开（detail 标记用，design D6，非精确涨跌停价）。"""
    if idx <= 0:
        return False
    prev_close = float(candles[idx - 1].close)
    return float(c.close) == float(c.low) and prev_close > 0 and float(c.open) / prev_close < 0.99


def _score_sell(hit: PatternHit, struct_items, vol_items, position_strength) -> None:
    """卖向三轴计分（design D7 基础上细化：连续强度 + 失效折减）。

    - items 三元组第三位支持 bool 或 [0,1] 连续强度（量比/影线比例/
      缩量幅度/高位分位按边际强度给分，分数不再塌缩成 59/100 两档）。
    - 无量软封顶（2026-12-01 用户规则）：卖点要「更大胆卖」，无量信号不
      一票否决也不放任满分——压到 _SELL_CAP_NO_VOLUME（69，比买向的
      _CAP_BLOCKED=59 高 10 分：卖出宁早勿迟，无量证据的折价更小）。
      此前完全不压分，与文档「无量提示压分」的口径不一致。
    - 失效（确认后收盘升破形态最高价）分数 ×0.7 —— 28 个失败样本
      100% 已被 invalidated 标记，该信息必须反映到分数上。
    - 量能轴权重按形态量价依赖度差异化（`_axis_weights`，2026-11-28）：
      吞没/乌云 35、星线 32（几何主导的顶部单 K）。
    """
    struct_axis, vol_axis, pos_axis = _axis_weights(hit.pattern_type)
    score = int(round(_items_ratio(struct_items) * struct_axis
                      + _items_ratio(vol_items) * vol_axis
                      + _clamp01(position_strength) * pos_axis))
    if hit.veto == "no_volume":
        # 无量证据打折：只封顶不否决（veto 键保留，读取侧照常提示）
        score = min(score, _SELL_CAP_NO_VOLUME)
    if hit.breakout.invalidated:
        # 形态被市场否证（20 日内收盘升破形态最高价）：证据折减
        score = int(round(score * _INVALIDATED_FACTOR))
    hit.breakout.confirmed = True
    hit.score = score
    hit.qual = _qual_of(score)
    hit.features = {
        "struct": [f"{n}:{_fmt_strength(ok)}" for n, _, ok in struct_items],
        "vol": [f"{n}:{_fmt_strength(ok)}" for n, _, ok in vol_items],
        "position": [f"高位分位:{_fmt_strength(position_strength)}"],
        "axis_weights": {"struct": struct_axis, "vol": vol_axis,
                         "position": pos_axis},
    }


def _sell_hit_to_breakout(hit: PatternHit, confirm_idx: int, vr: float, invalidated: bool) -> None:
    """卖向命中 → 通用落库/序列化视图（hit_to_row/_serialize_pattern 消费
    breakout.confirm_idx/invalidated/volume_ratio，见 design D4）。"""
    hit.breakout.confirm_idx = confirm_idx
    hit.breakout.volume_ratio = vr
    hit.breakout.invalidated = invalidated


def _sell_invalidated(candles, confirm_idx: int, top_price: float, params: dict) -> bool:
    """形态失效：确认后 sell_invalid_window 根内收盘升破形态最高价。"""
    for j in range(confirm_idx + 1, min(confirm_idx + 1 + params["invalid_window"], len(candles))):
        if float(candles[j].close) > top_price:
            return True
    return False


# ---------------------------------------------------------------------------
# 检测器 9：乌云盖顶（chan-pattern-sell-signal 任务 1.2）
# ---------------------------------------------------------------------------

def detect_dark_cloud_cover(points: List[SwingPoint], candles, params: dict) -> List[PatternHit]:
    """乌云盖顶（PART01）：上涨趋势中 T1 实体阳线，T2 高开低走阴线深入
    前阳线实体 1/3 以上；巨量佐证。确认点 = T2 收盘。"""
    hits: List[PatternHit] = []
    pen = params["dcc_min_penetration"]
    for i in range(1, len(candles)):
        t1, t2 = candles[i - 1], candles[i]
        if _is_doji_bar(t1) or _is_doji_bar(t2):
            continue
        b1 = float(t1.close) - float(t1.open)    # T1 实体
        b2 = float(t2.open) - float(t2.close)    # T2 实体（阴线为正）
        if b1 <= 0 or b2 <= 0:
            continue                             # T1 须阳线、T2 须阴线
        if float(t1.close) / max(float(t1.open), 1e-9) - 1 < params["dcc_min_body_pct"]:
            continue                             # 「先出现一根实体阳线」排除小阳噪声
        if float(t2.open) <= float(t1.close):
            continue                             # 「次日高开」
        t1_body_top = float(t1.close)            # 阳线实体上沿=收盘
        t1_body_bot = float(t1.open)             # 阳线实体下沿=开盘
        depth = (t1_body_top - float(t2.close)) / max(b1, 1e-9)
        if depth < pen:
            continue                             # 「覆盖前阳线实体 1/3 以上」
        rally_ok, rally = _prior_rally_ok(candles, i, params)
        if not rally_ok or not _in_high_zone(candles, i, params):
            continue                             # 位置硬约束：非高位丢弃
        vr = _sell_vol_ratio(candles, i, params)
        # 停牌刚复牌不报（同 star_like：vr≤0 = 基期全停牌，量价佐证失真）
        if vr <= 0:
            continue
        hit = PatternHit(
            pattern_type="dark_cloud_cover", direction="sell",
            struct_begin_idx=i - 1, struct_end_idx=i,
            ref_line=(t1_body_top, t1_body_bot),
            key_points=[
                {"role": "bull_bar", "idx": i - 1, "price": float(t1.close)},
                {"role": "bear_bar", "idx": i, "price": float(t2.close)},
            ],
            veto=None if vr >= params["sell_vol_ratio_k"] else "no_volume",
        )
        _sell_hit_to_breakout(hit, i, vr, _sell_invalidated(candles, i, float(t2.close), params))
        _score_sell(
            hit,
            struct_items=[
                ("高开低走阴线", 3, float(t2.open) > float(t1.close) and b2 > 0),
                (f"深入前实体≥{pen:.0%}", 3, _ramp(depth, pen, pen * 2)),
                ("前阳线实体足", 2, _ramp(b1 / max(float(t1.open), 1e-9),
                                         params["dcc_min_body_pct"], params["dcc_min_body_pct"] * 3)),
                ("前有一轮上涨", 2, _ramp(rally, params["prior_rally_pct"], params["prior_rally_pct"] * 2)),
            ],
            vol_items=[
                ("形态日放量（巨量）", 3, _vr_strength(vr, params["sell_vol_ratio_k"])),
                ("阴线量高于阳线量", 2, _ramp(_volume(t2) / max(_volume(t1), 1e-9), 1.0, 1.5)),
                ("新高缩量（量价背离）", 2, _top_divergence_strength(candles, i, vr)),
            ],
            position_strength=_high_zone_strength(candles, i, params),
        )
        # MACD 顶背离附加分（方向一致才加，满分 20 封顶不破百）
        _apply_divergence_bonus(hit, candles, i)
        hits.append(hit)
    return hits


# ---------------------------------------------------------------------------
# 检测器 10/11：射击之星 & 高位吊颈线（任务 1.3/1.4，镜像共用形态参数）
# ---------------------------------------------------------------------------

def _detect_star_like(candles, params: dict, *, upper: bool, pattern_type: str) -> List[PatternHit]:
    """射击之星（PART02，upper=True）与高位吊颈线（PART03，upper=False）。

    共用判据骨架：小实体（实体 ≤ 全幅 star_max_body_ratio）+ 长影线
    （≥ 实体 star_upper_shadow_ratio 倍）+ 短反向影线（≤ 实体
    star_lower_shadow_max 倍）；爆量/巨量佐证；上涨末端。确认点 = 该 K 线收盘。
    """
    hits: List[PatternHit] = []
    for i in range(1, len(candles)):
        c = candles[i]
        if _is_doji_bar(c):
            continue                             # 一字板剔除（无实体波动）
        o, cl = float(c.open), float(c.close)
        hi, lo = float(c.high), float(c.low)
        body = abs(cl - o)
        full = hi - lo
        if body <= 0 or full <= 0:
            continue
        if body / full > params["star_max_body_ratio"]:
            continue                             # 「K线实体极小」
        up_shadow = hi - max(o, cl)
        low_shadow = min(o, cl) - lo
        long_shadow = up_shadow if upper else low_shadow
        short_shadow = low_shadow if upper else up_shadow
        if long_shadow < body * params["star_upper_shadow_ratio"]:
            continue                             # 「上/下影线极长」
        if short_shadow > body * params["star_lower_shadow_max"]:
            continue                             # 「下/上影线极短」
        rally_ok, rally = _prior_rally_ok(candles, i, params)
        if not rally_ok or not _in_high_zone(candles, i, params):
            continue                             # 位置硬约束：非高位丢弃
        if not upper and _near_trend_falling(candles, i, params):
            continue                             # 吊颈线专属：下跌趋势中的长下影
                                              # 是锤头线（止跌反弹信号），丢弃
        vr = _sell_vol_ratio(candles, i, params)
        # 停牌刚复牌的 K 线不报：量比基期全是停牌 K 线（volume=0），
        # vr 算不出真实量能佐证（复牌首日常伴随巨量补跌，量价判据失真）。
        if vr <= 0:
            continue
        hit = PatternHit(
            pattern_type=pattern_type, direction="sell",
            struct_begin_idx=i, struct_end_idx=i,
            ref_line=(max(o, cl), min(o, cl)),
            key_points=[
                {"role": "long_shadow_tip", "idx": i, "price": hi if upper else lo},
                {"role": "body_close", "idx": i, "price": cl},
            ],
            veto=None if vr >= params["sell_vol_ratio_k"] else "no_volume",
        )
        shadow_name = "上影线" if upper else "下影线"
        k_shadow = params["star_upper_shadow_ratio"]
        _sell_hit_to_breakout(hit, i, vr, _sell_invalidated(candles, i, hi, params))
        _score_sell(
            hit,
            struct_items=[
                # 实体越小越像星线：全幅占比从阈值降到 0 给满
                ("实体极小", 3, _ramp(body / full, params["star_max_body_ratio"], 0.0)),
                (f"{shadow_name}≥实体{k_shadow:.0f}倍", 3,
                 _ramp(long_shadow / max(body, 1e-9), k_shadow, k_shadow * 2)),
                # 反向影线越短越好：0 给满，到上限归零
                ("反向影线极短", 2,
                 _ramp(short_shadow / max(body, 1e-9), params["star_lower_shadow_max"], 0.0)),
                ("前有一轮上涨", 2, _ramp(rally, params["prior_rally_pct"], params["prior_rally_pct"] * 2)),
            ],
            vol_items=[
                ("爆量/巨量（多空分歧顶峰）", 3, _vr_strength(vr, params["sell_vol_ratio_k"])),
                # 量价背离（顶部最经典量价信号）：形态日创阶段新高但量能
                # 明显萎缩 = 上攻衰竭（Granville：价创高量不增是趋势尽头）
                ("新高缩量（量价背离）", 2, _top_divergence_strength(candles, i, vr)),
            ],
            position_strength=_high_zone_strength(candles, i, params),
        )
        # MACD 顶背离附加分（方向一致才加，满分 20 封顶不破百）
        _apply_divergence_bonus(hit, candles, i)
        hits.append(hit)
    return hits


def detect_shooting_star(points: List[SwingPoint], candles, params: dict) -> List[PatternHit]:
    """射击之星：朝天开枪——长上影 + 小实体 + 短下影，冲高是诱多。"""
    return _detect_star_like(candles, params, upper=True, pattern_type="shooting_star")


def detect_hanging_man(points: List[SwingPoint], candles, params: dict) -> List[PatternHit]:
    """高位吊颈线：悬在高位的吊绳——长下影 + 小实体 + 短上影。"""
    return _detect_star_like(candles, params, upper=False, pattern_type="hanging_man")


# ---------------------------------------------------------------------------
# 检测器 12：高位阴包阳 & 穿头破脚（任务 1.5，design D3 共检测器两 pattern_type）
# ---------------------------------------------------------------------------

def detect_bearish_engulfing(points: List[SwingPoint], candles, params: dict) -> List[PatternHit]:
    """阴包阳（PART04）与穿头破脚阴线（PART05）共检测器。

    先判穿头破脚（T2.open > T1.high 且 T2.close < T1.low，更强形态、
    结构轴得分更高），成立产出 high_engulfing_gap；否则判普通吞没产出
    high_engulfing——同一根 K 线只报一种（design D3）。
    """
    hits: List[PatternHit] = []
    for i in range(1, len(candles)):
        t1, t2 = candles[i - 1], candles[i]
        if _is_doji_bar(t1) or _is_doji_bar(t2):
            continue
        o1, c1 = float(t1.open), float(t1.close)
        o2, c2 = float(t2.open), float(t2.close)
        b1 = c1 - o1                             # T1 阳线实体
        b2 = o2 - c2                             # T2 阴线实体
        if b1 <= 0 or b2 <= 0:
            continue                             # 前阳后阴
        if b2 / max(c1, 1e-9) < params["engulf_min_body_pct"]:
            continue                             # 「大阴线」排除勉强包裹的小阴线
        engulfed = o2 >= c1 and c2 <= o1         # 实体完全吞没
        if not engulfed:
            continue
        gap_top = o2 > float(t1.high)            # 穿头：开盘高于前阳最高价
        gap_bottom = c2 < float(t1.low)          # 破脚：收盘低于前阳最低价
        is_gap = gap_top and gap_bottom
        rally_ok, rally = _prior_rally_ok(candles, i, params)
        if not rally_ok or not _in_high_zone(candles, i, params):
            continue                             # 位置硬约束：非高位丢弃
        vr = _sell_vol_ratio(candles, i, params)
        # 停牌刚复牌不报（同 star_like：vr≤0 = 基期全停牌，量价佐证失真）
        if vr <= 0:
            continue
        hit = PatternHit(
            pattern_type="high_engulfing_gap" if is_gap else "high_engulfing",
            direction="sell",
            struct_begin_idx=i - 1, struct_end_idx=i,
            ref_line=(float(t1.high), float(t1.low)),
            key_points=[
                {"role": "bull_bar", "idx": i - 1, "price": c1},
                {"role": "bear_bar", "idx": i, "price": c2},
                {"role": "gap_top", "idx": i, "price": float(t1.high)},
                {"role": "gap_bottom", "idx": i, "price": float(t1.low)},
            ],
            veto=None if vr >= params["sell_vol_ratio_k"] else "no_volume",
        )
        _sell_hit_to_breakout(hit, i, vr, _sell_invalidated(candles, i, float(t2.close), params))
        _score_sell(
            hit,
            struct_items=[
                ("大阴线完全吞没前阳实体", 3, engulfed),
                # 穿头破脚强度：两端超出前阳波动的深度（0 = 恰好吞没，0.5 倍实体给满）
                ("穿头破脚（覆盖前阳全部波动区间）", 3, _ramp(
                    (max(0.0, o2 - float(t1.high)) + max(0.0, float(t1.low) - c2)) / max(b1, 1e-9),
                    0.0, 0.5) if is_gap else 0.0),
                ("阴线实体足（大阴线）", 2, _ramp(b2 / max(c1, 1e-9),
                                                params["engulf_min_body_pct"],
                                                params["engulf_min_body_pct"] * 3)),
                ("前有一轮上涨", 2, _ramp(rally, params["prior_rally_pct"], params["prior_rally_pct"] * 2)),
            ],
            vol_items=[
                ("形态日放量（量越大韭菜馅越多）", 3, _vr_strength(vr, params["sell_vol_ratio_k"])),
                ("阴线量高于阳线量", 2, _ramp(_volume(t2) / max(_volume(t1), 1e-9), 1.0, 1.5)),
                ("新高缩量（量价背离）", 2, _top_divergence_strength(candles, i, vr)),
            ],
            position_strength=_high_zone_strength(candles, i, params),
        )
        # MACD 顶背离附加分（方向一致才加，满分 20 封顶不破百）
        _apply_divergence_bonus(hit, candles, i)
        hits.append(hit)
    return hits


# ===========================================================================
# 十二种顶部逃顶形态扩展（2026-11-29）：新增 8 种
#   结构类（笔端点驱动）：双重顶(M顶) / 三重顶 / 头肩顶 / 圆弧顶 / 矩形顶
#   蜡烛类（K 线组合）：看跌孕线 / 倾盆大雨 / 淡友反攻
# 既有 4 种：看跌吞没(high_engulfing) / 乌云盖顶 / 上吊线 / 射击之星
# ===========================================================================


def _top_tol_ok(a: float, b: float, tol: float) -> bool:
    """两峰/两沿「大致接近」：互相偏离 ≤ tol（双向容差）。"""
    base = min(a, b)
    return base > 0 and abs(a - b) / base <= tol


def detect_double_top(points: List[SwingPoint], candles, params: dict) -> List[PatternHit]:
    """双重顶（M顶）：两个高点大致平齐 → 中间回落低点即颈线 → 跌破颈线。

    判据（图 01）：两个高点接近、走势像 M；颈线 = 两峰间最低点；收盘有效
    跌破颈线确认；第二高点量能不及前高是量价核心佐证。
    """
    hits: List[PatternHit] = []
    tops, _ = _pair_tops_bottoms(points)
    tol = params["top_tol"]
    min_drop = params["top_min_neck_drop"]
    max_drop = params["top_max_neck_drop"]
    for i in range(len(tops) - 1):
        p1, p2 = tops[i], tops[i + 1]
        if p2.idx - p1.idx < params["min_pattern_bars"]:
            continue
        # 跨度上限（2026-12-01 范围形态窗口治理；实测 P90=47 天然健康，防
        # 长间隔两峰碰巧平齐的错认，与 W 底同参数）
        if p2.idx - p1.idx > params.get("struct_max_span", 120):
            continue
        if not _top_tol_ok(p1.price, p2.price, tol):
            continue                                  # 两峰须大致平齐
        # 颈线 = 两峰之间最低点
        neck = min((p for p in points if p1.idx < p.idx < p2.idx and not p.is_high),
                   key=lambda p: p.price, default=None)
        if neck is None:
            continue
        top = max(p1.price, p2.price)
        if top <= 0:
            continue
        drop = (top - neck.price) / top
        if not (min_drop <= drop <= max_drop):
            continue                                  # 颈线深度须在合理带内
        rally_ok, rally = _prior_rally_ok(candles, p1.idx, params)
        if not rally_ok or not _in_high_zone(candles, p2.idx, params):
            continue                                  # 位置硬约束：非高位丢弃
        b = confirm_breakdown(candles, lambda i: neck.price, p2.idx,
                             p2.idx + params["invalid_window"] + params["retest_window"] + 10,
                             params)
        hit = PatternHit(
            pattern_type="double_top", direction="sell",
            struct_begin_idx=p1.idx, struct_end_idx=p2.idx,
            ref_line=(neck.price, neck.price),
            key_points=[
                {"role": "peak1", "idx": p1.idx, "price": p1.price},
                {"role": "neck", "idx": neck.idx, "price": neck.price},
                {"role": "peak2", "idx": p2.idx, "price": p2.price},
            ],
            breakout=b,
        )
        # 两峰量能：第二峰较第一峰缩量 = 上攻衰竭（图 01 量能判据原文）
        seg1 = candles[max(0, p1.idx - 5):p1.idx + 6]
        seg2 = candles[max(0, p2.idx - 5):p2.idx + 6]
        v1 = sum(_volume(c) for c in seg1) / max(1, len(seg1))
        v2 = sum(_volume(c) for c in seg2) / max(1, len(seg2))
        vr = b.volume_ratio
        hit.veto = b.veto
        _score_sell(
            hit,
            struct_items=[
                ("双峰平齐", 3, _ramp(1.0 - abs(p2.price - p1.price) /
                                     max(min(p1.price, p2.price), 1e-9) / tol, 0.0, 1.0)),
                ("颈线深度合理", 2, _ramp(drop, min_drop, min_drop * 2)),
                ("前有一轮上涨", 2, _ramp(rally, params["prior_rally_pct"],
                                          params["prior_rally_pct"] * 2)),
                ("跌破颈线确认", 3, bool(b.confirmed)),
            ],
            vol_items=[
                ("第二峰缩量（量不及前高）", 3, _shrink_strength(v2, v1)),
                ("跌破放量", 3, _vr_strength(vr, params["sell_vol_ratio_k"])
                 if b.confirmed else 0.0),
                ("反抽不过（缩量）", 2, bool(b.retest)),
            ],
            position_strength=_high_zone_strength(candles, p2.idx, params),
        )
        _apply_divergence_bonus(hit, candles, b.confirm_idx or p2.idx)
        hits.append(hit)
    return hits


def detect_triple_top(points: List[SwingPoint], candles, params: dict) -> List[PatternHit]:
    """三重顶：三个高点大致平齐，跌破两个回调低点连线构成的颈线。

    比双重顶更复杂的顶部，后续跌幅往往更大（图 01 原文：「顶部越复杂，
    后续杀跌力越大」）。颈线取两次回调低点的较高者（水平化处理）。
    """
    hits: List[PatternHit] = []
    tops, _ = _pair_tops_bottoms(points)
    tol = params["top_tol"]
    for i in range(len(tops) - 2):
        t1, t2, t3 = tops[i], tops[i + 1], tops[i + 2]
        if t3.idx - t1.idx < params["min_pattern_bars"] * 2:
            continue
        # 跨度上限（2026-12-01 范围形态窗口治理；实测 P90=98 健康，上限只拦
        # 边缘案例——三重顶经典跨度 2~6 个月，更长的是更大级别的结构）
        if t3.idx - t1.idx > params.get("struct_max_span", 120):
            continue
        if not (_top_tol_ok(t1.price, t2.price, tol) and _top_tol_ok(t2.price, t3.price, tol)):
            continue                                  # 三峰须大致平齐
        lows = [p for p in points if t1.idx < p.idx < t3.idx and not p.is_high]
        if len(lows) < 2:
            continue
        neck_price = max(p.price for p in lows)       # 颈线取较高回调低点
        top = max(t1.price, t2.price, t3.price)
        if top <= 0:
            continue
        drop = (top - neck_price) / top
        if not (params["top_min_neck_drop"] <= drop <= params["top_max_neck_drop"]):
            continue
        rally_ok, rally = _prior_rally_ok(candles, t1.idx, params)
        if not rally_ok or not _in_high_zone(candles, t3.idx, params):
            continue
        b = confirm_breakdown(candles, lambda i: neck_price, t3.idx,
                              t3.idx + params["invalid_window"] + params["retest_window"] + 10,
                              params)
        hit = PatternHit(
            pattern_type="triple_top", direction="sell",
            struct_begin_idx=t1.idx, struct_end_idx=t3.idx,
            ref_line=(neck_price, neck_price),
            key_points=[
                {"role": "peak1", "idx": t1.idx, "price": t1.price},
                {"role": "peak2", "idx": t2.idx, "price": t2.price},
                {"role": "peak3", "idx": t3.idx, "price": t3.price},
                {"role": "neck", "idx": lows[-1].idx, "price": neck_price},
            ],
            breakout=b,
        )
        spreads = [abs(t2.price - t1.price) / max(min(t1.price, t2.price), 1e-9),
                   abs(t3.price - t2.price) / max(min(t2.price, t3.price), 1e-9)]
        vr = b.volume_ratio
        hit.veto = b.veto
        _score_sell(
            hit,
            struct_items=[
                ("三峰平齐", 3, _ramp(1.0 - max(spreads) / tol, 0.0, 1.0)),
                ("颈线深度合理", 2, _ramp(drop, params["top_min_neck_drop"],
                                          params["top_min_neck_drop"] * 2)),
                ("前有一轮上涨", 2, _ramp(rally, params["prior_rally_pct"],
                                          params["prior_rally_pct"] * 2)),
                ("跌破颈线确认", 3, bool(b.confirmed)),
            ],
            vol_items=[
                ("第三次冲高量价趋弱", 3, _top_divergence_strength(candles, t3.idx, vr)),
                ("跌破放量", 3, _vr_strength(vr, params["sell_vol_ratio_k"])
                 if b.confirmed else 0.0),
                ("反抽不过（缩量）", 2, bool(b.retest)),
            ],
            position_strength=_high_zone_strength(candles, t3.idx, params),
        )
        _apply_divergence_bonus(hit, candles, b.confirm_idx or t3.idx)
        hits.append(hit)
    return hits


def detect_head_shoulders_top(points: List[SwingPoint], candles, params: dict) -> List[PatternHit]:
    """头肩顶：左肩→头（最高）→右肩，两峰间低点连线为颈线，跌破颈线确认。

    图 03：三个高峰明显、中间头部略高于两肩；颈线 = 两个回落低点连线；
    量能左肩放量、头部量不及左肩、右肩反弹进一步缩量。
    """
    hits: List[PatternHit] = []
    tops, _ = _pair_tops_bottoms(points)
    for i in range(len(tops) - 2):
        ls, head, rs = tops[i], tops[i + 1], tops[i + 2]
        if rs.idx - ls.idx < params["min_pattern_bars"] * 2:
            continue
        # 跨度上限（2026-12-01 范围形态窗口治理，与买向头肩底同参数）
        if rs.idx - ls.idx > params.get("struct_max_span", 120):
            continue
        trough1 = min((p for p in points if ls.idx < p.idx < head.idx and not p.is_high),
                      key=lambda p: p.price, default=None)
        trough2 = min((p for p in points if head.idx < p.idx < rs.idx and not p.is_high),
                      key=lambda p: p.price, default=None)
        if trough1 is None or trough2 is None:
            continue
        # 头部必须高于两肩；右肩不低于头部高度的容差范围
        if not (head.price > ls.price * (1 + params["hs_top_min_head_above"])
                and head.price > rs.price):
            continue
        if rs.price < head.price * (1 - params["top_max_neck_drop"]):
            continue                                  # 右肩塌得太深，不是头肩顶
        # 颈线：两回落低点连线；斜率限幅
        slope = (trough2.price - trough1.price) / max(1, trough2.idx - trough1.idx) \
            / max(trough1.price, 1e-9)
        if abs(slope) > params["hs_max_neck_slope"]:
            continue
        rally_ok, rally = _prior_rally_ok(candles, ls.idx, params)
        if not rally_ok or not _in_high_zone(candles, head.idx, params):
            continue
        ref_at = _ref_from_anchors(trough1.idx, trough1.price, trough2.idx, trough2.price)
        b = confirm_breakdown(candles, ref_at, rs.idx,
                              rs.idx + params["invalid_window"] + params["retest_window"] + 10,
                              params)
        hit = PatternHit(
            pattern_type="head_shoulders_top", direction="sell",
            struct_begin_idx=ls.idx, struct_end_idx=rs.idx,
            ref_line=(trough1.price, trough2.price),
            key_points=[
                {"role": "left_shoulder", "idx": ls.idx, "price": ls.price},
                {"role": "trough1", "idx": trough1.idx, "price": trough1.price},
                {"role": "head", "idx": head.idx, "price": head.price},
                {"role": "trough2", "idx": trough2.idx, "price": trough2.price},
                {"role": "right_shoulder", "idx": rs.idx, "price": rs.price},
            ],
            breakout=b,
        )
        # 左肩放量 → 头部缩量 → 右肩进一步缩量（图 03 量能原文）
        v_ls = sum(_volume(c) for c in candles[max(0, ls.idx - 5):ls.idx + 6]) / 11
        v_head = sum(_volume(c) for c in candles[max(0, head.idx - 5):head.idx + 6]) / 11
        v_rs = sum(_volume(c) for c in candles[max(0, rs.idx - 5):rs.idx + 6]) / 11
        vr = b.volume_ratio
        hit.veto = b.veto
        _score_sell(
            hit,
            struct_items=[
                ("头高于两肩", 3, _ramp((head.price - max(ls.price, rs.price))
                                       / max(head.price, 1e-9),
                                       params["hs_top_min_head_above"],
                                       params["hs_top_min_head_above"] * 3)),
                ("颈线近水平", 2, _ramp(abs(slope), params["hs_max_neck_slope"] * 0.5, 0.0)),
                ("前有一轮上涨", 2, _ramp(rally, params["prior_rally_pct"],
                                          params["prior_rally_pct"] * 2)),
                ("跌破颈线确认", 3, bool(b.confirmed)),
            ],
            vol_items=[
                ("头部量不及左肩", 3, _shrink_strength(v_head, v_ls)),
                ("右肩进一步缩量", 2, _shrink_strength(v_rs, v_head)),
                ("跌破放量", 3, _vr_strength(vr, params["sell_vol_ratio_k"])
                 if b.confirmed else 0.0),
            ],
            position_strength=_high_zone_strength(candles, head.idx, params),
        )
        _apply_divergence_bonus(hit, candles, b.confirm_idx or rs.idx)
        hit.pre_ref_at = ref_at   # 斜颈线：预测需与 confirm_breakdown 共用同一条线
        hits.append(hit)
    return hits


def detect_rounding_top(candles, params: dict) -> List[PatternHit]:
    """圆弧顶：高位由强转弱、弧形下弯（抛物线开口向下），跌破颈线。

    图 03：上涨末期形成弧形顶部，整体如向下月弧；左半弧量能递减，
    右半弧下跌阶段温和放大。实现思路镜像 detect_rounding_bottom：
    多窗口抛物线拟合，取 R² 达标 + 顶点在中部的最大窗口。
    """
    hits: List[PatternHit] = []
    n = len(candles)
    min_r2 = params["arc_top_min_r2"]
    vb_lo, vb_hi = params["arc_top_vertex_band"]
    # 窗序列读 arc_windows（2026-12-01 修复：此处原先硬编码 (60,120,250)，
    # 不随 pattern_meta 的 arc_windows 参数走——参数收紧 (40,60,90) 后卖向
    # 圆弧顶仍在跑 250 档大窗，跨度治理漏了一半。买向圆弧底一直读参数。）
    for win in params.get("arc_windows", (40, 60, 90)):
        if n < win + 10:
            continue
        # 滑动窗步进，避免逐根重拟合（性能与买向圆弧底一致）
        for begin in range(max(0, n - win * 3), n - win - 10, max(5, win // 10)):
            end = begin + win
            ys = _mid_prices(candles, begin, end)
            ok, fit = _parabola_fit(ys)
            # 圆弧顶 = 抛物线开口**向下**（a<0）；_parabola_fit 的 ok 语义
            # 是「锅底 a>0」，此处只取特征值，方向与 R²/顶点位置自行判定。
            if not fit:
                continue
            if fit["a"] >= 0:
                continue                              # 开口必须向下
            if fit["r2"] < min_r2:
                continue
            vpos = fit["vertex_pos"]
            if not (vb_lo <= vpos <= vb_hi):
                continue
            apex_idx = begin + int(round(vpos * (len(ys) - 1)))
            apex_price = max(float(c.high)
                             for c in candles[max(begin, apex_idx - 3):apex_idx + 4])
            # 右半弧语义校验（2026-12-01，用户复核 sh.000001 2026-11-20 误判）：
            # 圆弧顶的右半是「温和有序滑落」——顶点后到窗口右端收盘创新高
            # 的（双头/M 头/顶部宽幅震荡）不是圆弧，R² 压线也拦不住这种结构
            # 错认（实测误判样本顶点后最高 4258.9 超过顶点 4108.4）。与窗口
            # 收紧（arc_windows 上限 250→90）双保险。
            if any(float(candles[j].close) > apex_price for j in range(apex_idx + 1, end)):
                continue
            # 左侧须有上涨（高位前提）
            left_rise = (apex_price - min(float(c.low) for c in candles[begin:apex_idx + 1])) \
                / max(apex_price, 1e-9)
            if left_rise < params["arc_top_min_left_rise"]:
                continue
            if not _in_high_zone(candles, apex_idx, params):
                continue
            # 颈线 = 左侧起点价位（圆弧颈线取平台/起涨位）
            neck_idx = begin
            neck_price = min(float(c.low) for c in candles[begin:begin + 5])
            b = confirm_breakdown(candles, lambda i: neck_price, apex_idx,
                                  min(n - 1, apex_idx + win),
                                  params)
            if not b.confirmed:
                continue
            hit = PatternHit(
                pattern_type="rounding_top", direction="sell",
                struct_begin_idx=begin, struct_end_idx=apex_idx,
                ref_line=(neck_price, neck_price),
                key_points=[
                    {"role": "arc_start", "idx": begin, "price": float(candles[begin].close)},
                    {"role": "arc_top", "idx": apex_idx, "price": apex_price},
                    {"role": "neck", "idx": neck_idx, "price": neck_price},
                ],
                breakout=b,
            )
            vf = _vol_features(candles, begin, apex_idx, params)
            hit.veto = b.veto
            _score_sell(
                hit,
                struct_items=[
                    ("弧顶拟合度高", 2, _ramp(fit["r2"], min_r2, 0.95)),
                    ("左半弧有上涨", 2, _ramp(left_rise, params["arc_top_min_left_rise"],
                                              params["arc_top_min_left_rise"] * 2)),
                    ("顶点居中", 2, _ramp(abs(vpos - 0.5), 0.2, 0.0)),
                    ("跌破颈线确认", 3, bool(b.confirmed)),
                ],
                vol_items=[
                    ("左半弧量能递减", 3, _shrink_strength(vf["last_third_avg"], vf["first_third_avg"])),
                    ("跌破放量", 3, _vr_strength(b.volume_ratio, params["sell_vol_ratio_k"])),
                ],
                position_strength=_high_zone_strength(candles, apex_idx, params),
            )
            _apply_divergence_bonus(hit, candles, b.confirm_idx or apex_idx)
            hits.append(hit)
    return hits


def detect_box_top(points: List[SwingPoint], candles, params: dict) -> List[PatternHit]:
    """矩形顶：高位横向震荡箱体，跌破箱底确认（图 05）。

    判据：箱顶 ≥2 次触碰、箱底 ≥2 次触碰；箱体高度达标；有效跌破下沿；
    最小跌幅至少等于箱体高度。与买向 detect_box_breakout 镜像（向下破位）。
    """
    hits: List[PatternHit] = []
    tops, bottoms = _pair_tops_bottoms(points)
    if len(tops) < 2 or len(bottoms) < 2:
        return hits
    tol = params["box_top_touch_tol"]
    min_touches = params["box_top_min_touches"]
    min_bars = params["box_top_min_bars"]
    # 跨度上限（2026-12-01 范围形态窗口治理）：双循环枚举任意两对触点，
    # 跨数年的两次高点碰巧同价也算箱体（实测 max 6369 根 = 26 年、中位
    # 460 根）。100 根 ≈ 5 个月是日线箱体的合理观察域，更大的「箱体」
    # 属于周线级别的形态。
    max_span = params.get("box_max_span", 100)
    for i in range(len(tops) - 1):
        for j in range(len(bottoms) - 1):
            t1, t2 = tops[i], tops[i + 1]
            b1, b2 = bottoms[j], bottoms[j + 1]
            begin = min(t1.idx, t2.idx, b1.idx, b2.idx)
            end = max(t1.idx, t2.idx, b1.idx, b2.idx)
            if end - begin < min_bars or end - begin > max_span:
                continue
            box_high = max(t1.price, t2.price)
            box_low = min(b1.price, b2.price)
            if box_low <= 0 or (box_high - box_low) / box_low < params["box_top_min_height_pct"]:
                continue
            # 触碰次数：区间内靠近箱顶/箱底（容差内）的端点计数
            touches_top = sum(1 for p in tops if begin <= p.idx <= end
                              and abs(p.price - box_high) / box_high <= tol)
            touches_bot = sum(1 for p in bottoms if begin <= p.idx <= end
                              and abs(p.price - box_low) / box_low <= tol)
            if touches_top < min_touches or touches_bot < min_touches:
                continue
            if not _in_high_zone(candles, end, params):
                continue
            rally_ok, rally = _prior_rally_ok(candles, begin, params)
            if not rally_ok:
                continue
            b = confirm_breakdown(candles, lambda k: box_low, end,
                                  end + params["invalid_window"] + params["retest_window"] + 10,
                                  params)
            hit = PatternHit(
                pattern_type="box_top", direction="sell",
                struct_begin_idx=begin, struct_end_idx=end,
                ref_line=(box_high, box_low),
                key_points=[
                    {"role": "box_high", "idx": t1.idx, "price": box_high},
                    {"role": "box_low", "idx": b1.idx, "price": box_low},
                    {"role": "box_high2", "idx": t2.idx, "price": box_high},
                    {"role": "box_low2", "idx": b2.idx, "price": box_low},
                ],
                breakout=b,
            )
            height_pct = (box_high - box_low) / box_low
            vf = _vol_features(candles, begin, end, params)
            hit.veto = b.veto
            _score_sell(
                hit,
                struct_items=[
                    ("箱顶/箱底各≥2次触碰", 3,
                     min(touches_top, touches_bot) >= min_touches),
                    ("箱体高度达标", 2, _ramp(height_pct, params["box_top_min_height_pct"],
                                              params["box_top_min_height_pct"] * 3)),
                    ("前有一轮上涨", 2, _ramp(rally, params["prior_rally_pct"],
                                              params["prior_rally_pct"] * 2)),
                    ("跌破箱底确认", 3, bool(b.confirmed)),
                ],
                vol_items=[
                    ("箱体反复震荡", 2, _ramp(vf["avg_vol"] > 0, 0.0, 1.0)),
                    ("跌破放量", 3, _vr_strength(b.volume_ratio, params["sell_vol_ratio_k"])
                     if b.confirmed else 0.0),
                    ("反抽不过（缩量）", 2, bool(b.retest)),
                ],
                position_strength=_high_zone_strength(candles, end, params),
            )
            _apply_divergence_bonus(hit, candles, b.confirm_idx or end)
            hits.append(hit)
    return hits


# ---------------------------------------------------------------------------
# 蜡烛类新增 3 种：看跌孕线 / 倾盆大雨 / 淡友反攻
# ---------------------------------------------------------------------------

def detect_bearish_harami(candles, params: dict) -> List[PatternHit]:
    """看跌孕线（图 07）：高位大阳线后，次日小实体完全包含在阳线实体内。

    「孕」= 子实体被母实体包裹。母体是大阳（前一日放量），子体小阴/小阳
    （次日缩量），反映追涨意愿骤降。确认点 = 子 K 线（次日）收盘。
    """
    hits: List[PatternHit] = []
    for i in range(1, len(candles)):
        t1, t2 = candles[i - 1], candles[i]
        if _is_doji_bar(t1) or _is_doji_bar(t2):
            continue
        o1, c1 = float(t1.open), float(t1.close)
        o2, c2 = float(t2.open), float(t2.close)
        mother = c1 - o1                           # 母体阳线实体
        if mother <= 0:
            continue                               # 母体须阳线
        if mother / max(o1, 1e-9) < params["harami_min_mother_body_pct"]:
            continue                               # 排除小阳噪声
        # 子实体（正值，无方向要求——阴孕/阳孕都算孕线，但看跌孕线偏阴）
        child_top = max(o2, c2)
        child_bot = min(o2, c2)
        if not (child_top < c1 and child_bot > o1):
            continue                               # 子实体须完全在母实体内（严格包含）
        if (child_top - child_bot) >= mother:
            continue                               # 子须明显小于母
        rally_ok, rally = _prior_rally_ok(candles, i, params)
        if not rally_ok or not _in_high_zone(candles, i, params):
            continue
        vr = _sell_vol_ratio(candles, i, params)
        if vr <= 0:
            continue
        hit = PatternHit(
            pattern_type="bearish_harami", direction="sell",
            struct_begin_idx=i - 1, struct_end_idx=i,
            ref_line=(c1, o1),
            key_points=[
                {"role": "mother_bar", "idx": i - 1, "price": c1},
                {"role": "child_bar", "idx": i, "price": c2},
            ],
            veto=None if vr >= params["sell_vol_ratio_k"] else "no_volume",
        )
        _sell_hit_to_breakout(hit, i, vr,
                              _sell_invalidated(candles, i, max(c1, c2), params))
        body_ratio = (child_top - child_bot) / max(mother, 1e-9)
        _score_sell(
            hit,
            struct_items=[
                ("子实体完全被母实体包裹", 3, True),
                ("母子实体反差大", 3, _ramp(1.0 - body_ratio, 0.7, 0.0)),
                ("母体阳线实体足", 2, _ramp(mother / max(o1, 1e-9),
                                            params["harami_min_mother_body_pct"],
                                            params["harami_min_mother_body_pct"] * 3)),
                ("前有一轮上涨", 2, _ramp(rally, params["prior_rally_pct"],
                                          params["prior_rally_pct"] * 2)),
            ],
            vol_items=[
                ("首日放量（母体）", 2, _vr_strength(_volume(t1) /
                                                     max(_volume(candles[max(0, i - 6)]), 1e-9),
                                                     params["sell_vol_ratio_k"])),
                ("次日缩量（追涨意愿骤降）", 3, _shrink_strength(vr, 1.0)),
                ("新高缩量（量价背离）", 2, _top_divergence_strength(candles, i, vr)),
            ],
            position_strength=_high_zone_strength(candles, i, params),
        )
        _apply_divergence_bonus(hit, candles, i)
        hits.append(hit)
    return hits


def detect_deluge(candles, params: dict) -> List[PatternHit]:
    """倾盆大雨（图 09）：大阳/中阳后，次日低开低走收中阴/大阴，
    且**收盘价低于前阳线开盘价**——比乌云盖顶更强（直接击穿前阳开盘价）。

    图 09 原文：「倾盆大雨的看跌力度通常强于乌云盖顶，因为阴线直接击穿
    前阳线开盘价，反映市场信心明显崩溃」。
    """
    hits: List[PatternHit] = []
    for i in range(1, len(candles)):
        t1, t2 = candles[i - 1], candles[i]
        if _is_doji_bar(t1) or _is_doji_bar(t2):
            continue
        o1, c1 = float(t1.open), float(t1.close)
        o2, c2 = float(t2.open), float(t2.close)
        b1 = c1 - o1                               # 前阳实体
        b2 = o2 - c2                               # 次日阴线实体
        if b1 <= 0 or b2 <= 0:
            continue                               # 前阳后阴
        if c1 / max(o1, 1e-9) - 1 < params["dcc_min_body_pct"]:
            continue                               # 前阳实体达标
        if o2 > c1 * 1.005:
            continue                               # 次日应低开（或平开），高开不算倾盆大雨
        if c2 >= o1:
            continue                               # 核心判据：收盘必须低于前阳开盘价
        rally_ok, rally = _prior_rally_ok(candles, i, params)
        if not rally_ok or not _in_high_zone(candles, i, params):
            continue
        vr = _sell_vol_ratio(candles, i, params)
        if vr <= 0:
            continue
        hit = PatternHit(
            pattern_type="deluge", direction="sell",
            struct_begin_idx=i - 1, struct_end_idx=i,
            ref_line=(c1, o1),
            key_points=[
                {"role": "bull_bar", "idx": i - 1, "price": c1},
                {"role": "bear_bar", "idx": i, "price": c2},
            ],
            veto=None if vr >= params["sell_vol_ratio_k"] else "no_volume",
        )
        _sell_hit_to_breakout(hit, i, vr, _sell_invalidated(candles, i, max(c1, o2), params))
        # 穿透深度：收盘低于前阳开盘价的幅度（相对前阳实体）
        depth = (o1 - c2) / max(b1, 1e-9)
        _score_sell(
            hit,
            struct_items=[
                ("阴线击穿前阳开盘价", 3, _ramp(depth, 0.0, 0.5)),
                ("次日低开低走", 2, o2 < c1),
                ("前阳实体足", 2, _ramp(b1 / max(o1, 1e-9), params["dcc_min_body_pct"],
                                        params["dcc_min_body_pct"] * 3)),
                ("前有一轮上涨", 2, _ramp(rally, params["prior_rally_pct"],
                                          params["prior_rally_pct"] * 2)),
            ],
            vol_items=[
                ("形态日放量（抛压沉重）", 3, _vr_strength(vr, params["sell_vol_ratio_k"])),
                ("阴线量高于阳线量", 2, _ramp(_volume(t2) / max(_volume(t1), 1e-9), 1.0, 1.5)),
                ("新高缩量（量价背离）", 2, _top_divergence_strength(candles, i, vr)),
            ],
            position_strength=_high_zone_strength(candles, i, params),
        )
        _apply_divergence_bonus(hit, candles, i)
        hits.append(hit)
    return hits


def detect_counter_attack(candles, params: dict) -> List[PatternHit]:
    """淡友反攻（图 10）：大阳/中阳后，次日**跳空高开**后回落收中阴/大阴，
    但**收盘价与前阳线收盘价相同或极为接近**（未深入前阳实体）。

    图 10 原文：「上涨末端先收大阳/中阳线，次日跳空高开后回落收中阴/大阴线，
    且收盘价与前一日阳线收盘价相同或极为接近」。注意是**高开**后回落——
    低开回落且收在前阳收盘附近的是普通回调，不是淡友反攻。

    与乌云盖顶的关键差异：收盘只回到前阳收盘附近，未深入前阳实体 1/3。
    看跌力度弱于乌云盖顶与倾盆大雨（图 10 原文），需结合量能与位置确认。
    """
    hits: List[PatternHit] = []
    tol = params["counter_attack_close_tol"]
    for i in range(1, len(candles)):
        t1, t2 = candles[i - 1], candles[i]
        if _is_doji_bar(t1) or _is_doji_bar(t2):
            continue
        o1, c1 = float(t1.open), float(t1.close)
        o2, c2 = float(t2.open), float(t2.close)
        b1 = c1 - o1
        b2 = o2 - c2
        if b1 <= 0 or b2 <= 0:
            continue                               # 前阳后阴
        if c1 / max(o1, 1e-9) - 1 < params["dcc_min_body_pct"]:
            continue
        if o2 <= c1:
            continue                               # 次日须**跳空高开**（图 10 原文）
        # 核心：收盘回落到前阳收盘附近（相对偏离 ≤ tol）
        if abs(c2 - c1) / max(c1, 1e-9) > tol:
            continue
        # 未深入前阳实体过多（深入超 1/3 就是乌云盖顶，更强的形态）
        if (c1 - c2) / max(b1, 1e-9) > params["dcc_min_penetration"]:
            continue
        rally_ok, rally = _prior_rally_ok(candles, i, params)
        if not rally_ok or not _in_high_zone(candles, i, params):
            continue
        vr = _sell_vol_ratio(candles, i, params)
        if vr <= 0:
            continue
        hit = PatternHit(
            pattern_type="counter_attack", direction="sell",
            struct_begin_idx=i - 1, struct_end_idx=i,
            ref_line=(c1, o1),
            key_points=[
                {"role": "bull_bar", "idx": i - 1, "price": c1},
                {"role": "bear_bar", "idx": i, "price": c2},
            ],
            veto=None if vr >= params["sell_vol_ratio_k"] else "no_volume",
        )
        _sell_hit_to_breakout(hit, i, vr, _sell_invalidated(candles, i, max(c1, o2), params))
        close_gap = abs(c2 - c1) / max(c1, 1e-9)
        _score_sell(
            hit,
            struct_items=[
                ("收盘与前阳收盘极为接近", 3, _ramp(close_gap, tol, 0.0)),
                ("次日跳空高开回落", 2, o2 > c1),
                ("前阳实体足", 2, _ramp(b1 / max(o1, 1e-9), params["dcc_min_body_pct"],
                                        params["dcc_min_body_pct"] * 3)),
                ("前有一轮上涨", 2, _ramp(rally, params["prior_rally_pct"],
                                          params["prior_rally_pct"] * 2)),
            ],
            vol_items=[
                ("形态日放量", 3, _vr_strength(vr, params["sell_vol_ratio_k"])),
                ("冲高回落（上影）", 2, _ramp((float(t2.high) - max(o2, c2)) /
                                             max(b2, 1e-9), 0.0, 1.0)),
                ("新高缩量（量价背离）", 2, _top_divergence_strength(candles, i, vr)),
            ],
            position_strength=_high_zone_strength(candles, i, params),
        )
        _apply_divergence_bonus(hit, candles, i)
        hits.append(hit)
    return hits


def detect_evening_star(candles, params: dict) -> List[PatternHit]:
    """黄昏之星（图 11）：高位三根 K 线 = 长阳 → 小实体星线 → 长阴。

    图 11 原文：「三根 K 线组成，长阳→小实体星线→长阴，长阴深度切入首根
    阳线实体，是经典顶部反转信号」；「该形态必须出现在连续上涨后的高位才
    有效」；「第三根阴线若放量，资金出逃迹象更明显」。

    确认点 = 第三根长阴收盘（形态成型即可减仓，无需等跌破某条线）。
    与「看跌孕线」的差异：孕线是两根、子体在母体内；黄昏之星是三根、中间
    星线在首阳上方（常跳空），第三根长阴深度回切——是更强的顶部反转。
    """
    hits: List[PatternHit] = []
    min_pen = params["evening_star_min_penetration"]
    for i in range(2, len(candles)):
        t1, t2, t3 = candles[i - 2], candles[i - 1], candles[i]
        if _is_doji_bar(t1) or _is_doji_bar(t2) or _is_doji_bar(t3):
            continue                               # 一字板剔除（无实体波动）
        o1, c1 = float(t1.open), float(t1.close)
        o2, c2 = float(t2.open), float(t2.close)
        o3, c3 = float(t3.open), float(t3.close)
        b1 = c1 - o1                               # 首日阳线实体
        b3 = o3 - c3                               # 第三日阴线实体
        if b1 <= 0 or b3 <= 0:
            continue                               # 首日须阳、第三日须阴
        if c1 / max(o1, 1e-9) - 1 < params["dcc_min_body_pct"]:
            continue                               # 首日阳线实体达标（长阳）
        # 星线实体小：相对首日阳线实体的比例（形态辨识度，星线才是「转折点」）
        star_body = abs(c2 - o2)
        if star_body > b1 * params["evening_star_max_star_body_ratio"]:
            continue
        # 星线须抬升到首日阳线收盘之上（真星线，不是首阳内部的小 K）
        if max(o2, c2) <= c1:
            continue
        # 第三日阴线不必高开：开在星线实体内/上方回落均可，但不能开在
        # 星线最低点之下（那样是直接崩盘，缺了「星→阴」的转折节奏）
        if o3 < min(o2, c2):
            continue
        # 核心判据：长阴深度切入首根阳线实体（图 11「深度切入」取一半）
        depth = (c1 - c3) / max(b1, 1e-9)
        if depth < min_pen:
            continue
        rally_ok, rally = _prior_rally_ok(candles, i, params)
        if not rally_ok or not _in_high_zone(candles, i, params):
            continue
        vr = _sell_vol_ratio(candles, i, params)
        if vr <= 0:
            continue
        hit = PatternHit(
            pattern_type="evening_star", direction="sell",
            struct_begin_idx=i - 2, struct_end_idx=i,
            ref_line=(c1, o1),
            key_points=[
                {"role": "bull_bar", "idx": i - 2, "price": c1},
                {"role": "star", "idx": i - 1, "price": float(t2.high)},
                {"role": "bear_bar", "idx": i, "price": c3},
            ],
            veto=None if vr >= params["sell_vol_ratio_k"] else "no_volume",
        )
        _sell_hit_to_breakout(hit, i, vr,
                              _sell_invalidated(candles, i, float(t2.high), params))
        _score_sell(
            hit,
            struct_items=[
                ("长阴深度切入首阳实体", 3, _ramp(depth, min_pen, 0.8)),
                ("星线实体极小（转折点）", 2,
                 _ramp(star_body / max(b1, 1e-9),
                       params["evening_star_max_star_body_ratio"], 0.0)),
                ("首日长阳实体足", 2, _ramp(b1 / max(o1, 1e-9),
                                            params["dcc_min_body_pct"],
                                            params["dcc_min_body_pct"] * 3)),
                ("前有一轮上涨", 2, _ramp(rally, params["prior_rally_pct"],
                                          params["prior_rally_pct"] * 2)),
            ],
            vol_items=[
                ("第三日阴线放量（资金出逃）", 3,
                 _vr_strength(vr, params["sell_vol_ratio_k"])),
                ("阴线量高于首阳量", 2, _ramp(_volume(t3) / max(_volume(t1), 1e-9), 1.0, 1.5)),
                ("新高缩量（量价背离）", 2, _top_divergence_strength(candles, i, vr)),
            ],
            position_strength=_high_zone_strength(candles, i, params),
        )
        _apply_divergence_bonus(hit, candles, i)
        hits.append(hit)
    return hits


# ---------------------------------------------------------------------------
# 形态预测（XXX-预，2026-11-29）
#
# 需求（用户原话归纳）：范围类形态在**突破颈线之前**，借助量价与 MACD 形态
# 提前预判形态是否成立，让投资者更早拿到更低的筹码；「-预」标识即最合理的
# 试仓点（风险高于确认点，须控制仓位）。预测出现后随交易日推移演化为
# 「确认」或「确认失败」，三点都要在 K 线图上标出。
#
# 以 W 底为模版（用户给出的四段划分）：
#   段1 左底下跌段  →  段2 第一次反弹（至颈线）  →  段3 右底下跌段  →  段4 右底反弹段
#   第一族「抛压衰竭」：段3 的量柱求和 ＜ 段1（或 MACD 柱求和更不绿）
#   第二族「承接回归」：段4 的累计量柱求和 ＞ 段2（或 MACD 柱求和更高）
#   两族同时成立且价格仍在颈线下方 → 在段4 的当前 K 线上给出「-预」
#
# 其余 7 个形态按图形语义映射到同样两族（见 PREDICT_AXES / PREDICT_DESC）：
#   头肩底/圆弧底/杯柄：第二段下跌（或整理）缩量 vs 第一段下跌
#   V 反：反弹段量能 vs 急跌段量能（无「两次探底」，第一族退化为急跌段基准）
#   箱体/三角/旗形：最近一次回落 vs 上一次回落；当前上攻 vs 上一次上攻
#
# 设计约束：
#   - 预测点必须 **早于** 现有 confirm_idx（现有确认引擎要求「收盘站上参考线」，
#     站上之后的预测毫无意义 —— 已突破就不叫预测）。
#   - 预测点必须 **晚于** 结构终点（右底/右肩/柄部低点）：这正是「突破前的
#     最后一哆嗦」窗口，用户要的就是这一段的及早进场。
#   - 价格必须仍在参考线下方（离参考线越近越有价值，但不得已站上）。
# ---------------------------------------------------------------------------

_PREDICT_AXES_DEFAULT = (40, 40, 20)

# run_detection(predict=False) 时关闭预测（模块级开关：检测器签名不变，
# 避免为了传参数改动 8 个检测器的调用约定）
_PREDICT_DISABLED = False


def _macd_bars_series(candles: Sequence, lo: int, hi: int) -> List[float]:
    """[lo, hi] 区间的 MACD 柱序列（KLU 优先，缺则整段兜底自算）。

    预测判据要**逐根**做累计求和，不能像背离判定那样只看峰谷；因此区间内
    任何一根缺失都会破坏累加语义 —— 统一走 `_macd_bar`，全缺时退回
    `_fallback_macd_bars`（与背离判定同口径的 12/26/9 EMA 递推）。

    用 `None` 计数代替 `all()/any()`（2026-11-29 性能修复）：区间动辄数十根、
    本函数每次预测被调用数万次，`all/any` 的生成器开销实测占 run_detection
    的 1/4；`list.count(None)` 是 C 层循环。
    """
    if hi < lo:
        return []
    vals = _series(candles)[1][lo:hi + 1]
    if not vals:
        return []
    n_none = vals.count(None)
    if n_none == len(vals):
        fb = _fallback_macd_bars(candles, hi, hi - lo)
        # 兜底序列首值恒为 0（EMA 从首价起算），长度与区间一致
        return fb if len(fb) == len(vals) else [0.0] * len(vals)
    if n_none:
        return []  # 管线断档：不做动能判定（宁可少一条证据，不给错证据）
    return vals


def _vol_sum(candles: Sequence, lo: int, hi: int) -> float:
    """[lo, hi] 区间量柱求和（停牌 K 线 volume=0 自然不计入）。"""
    if hi < lo:
        return 0.0
    pv = _series(candles)[0]
    return float(pv[hi + 1] - pv[lo])


# 逐根量能 / MACD 柱的序列缓存（2026-11-29 性能修复）。
#
# 预测判据会对每根 K 线反复做区间求和（`_vol_sum`/`_macd_sum`）：实测
# sz.000001 日线一次 run_detection 里 `_volume` 被调用 8100 万次、`_macd_bar`
# 6100 万次，每次都要走 `klu.trade_info.metric` / `klu.macd.macd` 的
# getattr 链 —— 单只股票 253 秒，全库 49 只 >2 小时。
# 改为按 candles 列表预取两条数组后切片求和，实测降到秒级。
#
# 只缓存**最近一次**传入的列表：检测是「单股单级别」串行执行，列表在计算
# 期间必然存活；换列表即整表替换，内存不随股票数增长。用 `is` 校验列表
# 身份，防止 id() 回收复用后误命中陈旧数据。
#
# 并发：`/api/klines` 是 async def 内含同步计算（FastAPI 下会阻塞事件循环，
# 实际串行），重算脚本也单线程 —— 单槽缓存不需要锁。仍保留 `is` 身份校验：
# 若未来改成线程池并发，最坏结果是多算一次数组（幂等），不会取到错数据。
_SERIES_CACHE: dict = {}


def _series(candles: Sequence) -> tuple:
    """返回 (量能前缀和, MACD 柱数组, 最高价数组, 最低价数组, 量能原始数组)，按 candles 列表身份缓存。

    - vols 前缀和（第 0 项为 0，长度 n+1）：`_vol_sum(lo,hi) = pv[hi+1]-pv[lo]`
      —— 2026-11-29 二次性能修复：`_vol_sum` 在预测主循环里被调 15 万次/股，
      每次切片求和数十根，改前缀和后 O(1)。
    - highs/lows：预测的失败保护位 stop_price 原来对每个命中做
      `max(c.high for c in candles[lo:hi+1])` 生成器扫描（1900 万次属性访问、
      单独占 run_detection 的 4.5 秒）。切片 max/min 是 C 层循环，一并预取。
    """
    key = (id(candles), len(candles))
    ent = _SERIES_CACHE.get(key)
    if ent is not None and ent[0] is candles:
        return ent[1], ent[2], ent[3], ent[4], ent[5]
    vols = [_volume(c) for c in candles]
    macds = [_macd_bar(c) for c in candles]
    highs = [float(c.high) for c in candles]
    lows = [float(c.low) for c in candles]
    vols_prefix = list(_accumulate(vols, initial=0.0))
    _SERIES_CACHE.clear()
    _SERIES_CACHE[key] = (candles, vols_prefix, macds, highs, lows, vols)
    return vols_prefix, macds, highs, lows, vols


def _vol_sum(candles: Sequence, lo: int, hi: int) -> float:
    """[lo, hi] 区间量柱求和（停牌 K 线 volume=0 自然不计入）。O(1) 前缀和。

    边界保护：买向 _predict_segments 产出的段区间基于全量列表坐标，
    candles 在 _run_detection_impl 里已截断 offset 根 —— 旧实现
    `sum(vols[lo:hi+1])` 超界时切片静默截短，前缀和直接索引会 IndexError。
    lo/hi 钳制到 [0, n-1] 保持与旧切片语义一致。
    """
    if hi < lo:
        return 0.0
    pv = _series(candles)[0]
    n = len(pv) - 1
    if n <= 0:
        return 0.0
    lo = max(0, min(lo, n - 1))
    hi = min(hi, n - 1)
    return float(pv[hi + 1] - pv[lo])


def _macd_sum(candles: Sequence, lo: int, hi: int) -> Optional[float]:
    """[lo, hi] 区间 MACD 柱求和（红正绿负 → 负值越小说明绿柱越重）。"""
    s = _macd_bars_series(candles, lo, hi)
    if not s:
        return None
    return float(sum(s))


def _norm_gain(a: float, b: float) -> float:
    """b 相对 a 的「改善程度」（0~1，用于把两族比较映射成连续强度）。

    a 为基准段（第一段/上一段）的合计，b 为当前段。对量能轴是
    「b 更大」；对抛压轴是「|b| 更小」。统一按 |a| 归一化后截断到 [0,1]：
      gain = clamp((a - b) / |a|)   （用于「越小越好」的比较）
    a=0（例如全程无 MACD 数据/停牌）时退化为 0，不给凭空加分。
    """
    if abs(a) <= 1e-12:
        return 0.0
    g = (a - b) / abs(a)
    return _clamp01(g)


def _macd_gain(a: Optional[float], b: Optional[float]) -> float:
    """MACD 柱求和的「动能收敛程度」（0~1，专用于抛压轴的 MACD 佐证）。

    与 _norm_gain 的关键区别：MACD 柱红正绿负，「改善」= b 比 a **更大**
    （更不绿 / 红柱更多 = 抛压减轻、动能增强），而不是「|b| 更小」。
    早先复用 _norm_gain 时，下跌段（双负区间）方向整体反转：
      段1=-100、段3=-50（绿柱收敛，应改善）→ 旧式算出 0.0
      段1=-100、段3=-150（绿柱更深，应恶化）→ 旧式算出 0.5
    W 底右底下跌段几乎必然在负值区，正式主战场方向反了。
    任一侧缺失（None）时返回 0，不给凭空加分。
    """
    if a is None or b is None or abs(a) <= 1e-12:
        return 0.0
    return _clamp01((b - a) / abs(a))


def _prev_top_before(candles: Sequence, idx: int, window: int) -> int:
    """idx 之前 window 根内的最高收盘价下标（「段1 起点」= 本轮下跌的起跌点）。"""
    lo = max(0, idx - window)
    if lo >= idx:
        return max(0, idx - 1)
    return max(range(lo, idx), key=lambda i: float(candles[i].close))


def _prev_bottom_before(candles: Sequence, idx: int, window: int) -> int:
    """idx 之前 window 根内的最低收盘价下标（卖向镜像：段1 起点=本轮上涨起点）。"""
    lo = max(0, idx - window)
    if lo >= idx:
        return max(0, idx - 1)
    return min(range(lo, idx), key=lambda i: float(candles[i].close))


def _macd_fade(a: Optional[float], b: Optional[float]) -> float:
    """卖向 MACD 动能衰减强度（0~1）：后段红柱比前段**更小/更绿**才算衰减。

    镜像 _macd_gain：顶部形态要的是「上攻动能衰竭」= 后段 MACD 柱求和
    明显低于前段（红柱缩、甚至转绿）。方向是 b 更小 = 改善（衰减成立）。
    """
    if a is None or b is None or abs(a) <= 1e-12:
        return 0.0
    return _clamp01((a - b) / abs(a))


def _predict_segments_sell(hit: PatternHit, candles: Sequence, pp: dict) -> Optional[dict]:
    """卖向形态的四段映射（顶部形态镜像）。

    语义（镜像买向）：
      s1 第一段「上行」（左侧上涨 / 上一次上攻）—— 承接/买盘基准
      s2 第一段「下行」（第一次回落 / 上一次回落）—— 抛压基准
      s3 第二段「上行」（右顶反弹 / 最近一次上攻）—— 与 s1 比谁更弱
      s4 第二段「下行」（顶部确认后的下跌段，**开放区间**到最后一根）—— 与 s2 比谁更强
    返回 None 表示该形态无可用分段。
    """
    kp = {(k.get("role") or ""): k for k in hit.key_points}

    def _i(role: str) -> int:
        v = kp.get(role, {}).get("idx")
        return int(v) if isinstance(v, int) else -1

    n = len(candles)
    win = pp["prior_decline_window"]
    t = hit.pattern_type

    if t == "double_top":
        p1, neck, p2 = _i("peak1"), _i("neck"), _i("peak2")
        if min(p1, neck, p2) < 0 or not (p1 < neck < p2):
            return None
        return {
            "s1": (_prev_bottom_before(candles, p1, win), p1),
            "s2": (p1, neck), "s3": (neck, p2), "s4": (p2, n - 1),
            "struct_end": p2,
        }

    if t == "triple_top":
        p1, p2, p3 = _i("peak1"), _i("peak2"), _i("peak3")
        needle = _i("neck")
        if min(p1, p2, p3) < 0 or not (p1 < p2 < p3):
            return None
        top = p3
        return {
            "s1": (_prev_bottom_before(candles, p1, win), p1),
            "s2": (p1, p2), "s3": (p2, p3), "s4": (p3, n - 1),
            "struct_end": top,
        }

    if t == "head_shoulders_top":
        ls, t1, head, t2, rs = (_i("left_shoulder"), _i("trough1"),
                                _i("head"), _i("trough2"), _i("right_shoulder"))
        if min(ls, t1, head, t2, rs) < 0 or not (ls < t1 < head < t2 < rs):
            return None
        return {
            "s1": (_prev_bottom_before(candles, ls, win), ls),
            "s2": (ls, t1), "s3": (t2, rs), "s4": (rs, n - 1),
            "struct_end": rs,
        }

    if t == "rounding_top":
        start, apex = _i("arc_start"), _i("arc_top")
        if min(start, apex) < 0 or start >= apex:
            return None
        # 四段语义（2026-12-01 修正）：
        #   s1 上攻基准 = 左半弧（弧的早段主升）
        #   s2 回落基准 = 顶前右半弧（弧顶滞涨段——抛压的第一次显现）
        #   s3 比谁更弱 = 顶前右半弧（与 s2 同段：末段爬升 vs 左半弧主升的
        #                  衰减比较由 fam1 的 s1/s3 承担；圆弧顶没有两次
        #                  独立上冲，s2/s3 共用是弧形结构的固有形态）
        #   s4 比谁更狠 = 顶点之后（开放区间）
        # 旧口径 s2 = 左半弧（主升段），fam2 变成「顶后下跌 vs 主升段」，
        # 主升段天然放量，基准系统性偏严且方向语义不符。
        pre_top_lo = start + (apex - start) // 2
        return {
            "s1": (start, pre_top_lo), "s2": (pre_top_lo, apex),
            "s3": (pre_top_lo, apex), "s4": (apex, n - 1), "struct_end": apex,
        }

    if t == "box_top":
        highs = sorted(int(k["idx"]) for k in hit.key_points
                       if (k.get("role") or "").startswith("box_high")
                       and isinstance(k.get("idx"), int))
        lows = sorted(int(k["idx"]) for k in hit.key_points
                      if (k.get("role") or "").startswith("box_low")
                      and isinstance(k.get("idx"), int))
        if len(highs) < 2 or len(lows) < 2:
            return None
        h_last = highs[-1]
        l_last = max((x for x in lows if x > h_last), default=lows[-1])
        l_prev = max((x for x in lows if x < h_last), default=lows[-2])
        h_prev = max((x for x in highs if x < l_prev), default=highs[-2])
        # 四段语义对齐结构类模版（2026-12-01 修正）：
        #   s1 上攻基准 = 前次完整上冲（前前次下沿 → 前次触顶 h_prev；
        #                  触点不足时从 h_prev 往前 win 根的最低点起算）
        #   s2 回落基准 = 前次下探（h_prev → l_prev）
        #   s3 比谁更弱 = 最后一次上冲（l_prev → h_last）
        #   s4 比谁更狠 = 最后触顶之后（h_last 起，含最后下探与破位）
        # 旧口径把「上次上冲段」当回落基准（s2 = l_prev→h_last 是上涨段）、
        # s3 取触顶后的下探段，两族方向语义双双错位。
        s1_lo = max((x for x in lows if x < h_prev), default=-1)
        if s1_lo < 0:
            s1_lo = _prev_bottom_before(candles, h_prev, win)
        seg = {"s1": (s1_lo, h_prev), "s2": (h_prev, l_prev),
               "s3": (l_prev, h_last), "s4": (h_last, n - 1),
               "struct_end": h_last}
        return _normalize_segments(seg)

    # 蜡烛类（单/双/三 K）：形态就是信号本身，没有「突破前窗口」。
    # 卖向预测的语义取「下一段下跌的提前离场」：形态日出现后，价格往往还在
    # 形态日最低价（支撑）之上；预判「支撑将被跌破」就是提前逃顶点。
    #   s1 = 形态前的上涨段（承接基准）
    #   s2 = 形态前的回落段（抛压基准）
    #   s3 = 形态前最后一次上攻（判定上攻是否已衰减）
    #   s4 = 形态日之后（判定下跌是否已放量展开）
    # struct_end = e（形态日），预测窗口从 e+1 开始；pre_idx > confirm_idx
    # 对这类形态是正常语义（确认点是形态日，预测点是「破位前」）。
    if t in ("bearish_harami", "deluge", "counter_attack", "evening_star",
             "high_engulfing", "high_engulfing_gap", "dark_cloud_cover",
             "shooting_star", "hanging_man"):
        b, e = hit.struct_begin_idx, hit.struct_end_idx
        base_lo = max(0, b - win)
        base_hi = max(0, b - 1)
        if base_hi - base_lo < 6:
            return None
        mid = base_lo + (base_hi - base_lo) // 2
        return {
            "s1": (base_lo, base_hi), "s2": (base_lo, mid),
            "s3": (mid, base_hi), "s4": (e, n - 1),
            "struct_end": e,
        }

    return None


def _predict_segments(hit: PatternHit, candles: Sequence, pp: dict) -> Optional[dict]:
    """把形态映射成预测所需的 4 段（全局下标闭区间）。

    语义与 W 底四段一致：
      s1 第一段「下行」（左侧下跌 / 上一次回落）—— 抛压/买盘基准
      s2 第一段「上行」（第一次反弹 / 上一次上攻）—— 承接基准
      s3 第二段「下行」（右底下跌 / 最近一次回落）—— 与 s1 比谁更轻
      s4 第二段「上行」（右底反弹段，**开放区间**到最后一根）—— 与 s2 比谁更强
    返回 None 表示该形态暂无可用分段（预测跳过）。

    W 底的 s1 起点必须追溯到左底之前的起跌点（`_prev_top_before`）——
    用「结构起点」当 s1 起点会把下跌段量能算少，缩量判据虚高。
    """
    kp = {(k.get("role") or ""): k for k in hit.key_points}

    def _i(role: str) -> int:
        v = kp.get(role, {}).get("idx")
        return int(v) if isinstance(v, int) else -1

    n = len(candles)
    win = pp["prior_decline_window"]
    t = hit.pattern_type

    if t == "w_bottom":
        lb, neck, rb = _i("left_bottom"), _i("neck"), _i("right_bottom")
        if min(lb, neck, rb) < 0 or not (lb < neck < rb):
            return None
        return {
            "s1": (_prev_top_before(candles, lb, win), lb),
            "s2": (lb, neck), "s3": (neck, rb), "s4": (rb, n - 1),
            "struct_end": rb,
        }

    if t == "head_shoulders":
        ls, p1, head, p2, rs = (_i("left_shoulder"), _i("peak1"),
                                _i("head"), _i("peak2"), _i("right_shoulder"))
        if min(ls, p1, head, p2, rs) < 0 or not (ls < p1 < head < p2 < rs):
            return None
        # s3 = 头部到右肩前的下跌（右肩本身），s2 = 左肩后的第一波反弹
        return {
            "s1": (_prev_top_before(candles, ls, win), ls),
            "s2": (ls, p1), "s3": (p2, rs), "s4": (rs, n - 1),
            "struct_end": rs,
        }

    if t == "v_reversal":
        vs, vb = _i("drop_start"), _i("v_bottom")
        if min(vs, vb) < 0 or vs >= vb or vb - vs < 4:
            return None
        # V 反没有「两次探底」。用急跌段自身切两半：
        #   s1 = 急跌前半（初段抛压），s3 = 急跌后半（末端抛压）→ 族1 判「杀跌是否衰竭」
        #   s2 = 急跌前半（作为承接基准），s4 = V 尖之后的反弹 → 族2 判「反弹承接是否回归」
        mid = vs + (vb - vs) // 2
        # V 反的图上判据是「右侧反弹拉升必须放量」——族2 的基准应该是
        # **整个急跌段**（恐慌抛售的量），而不是急跌前半（前半量小，反弹
        # 几乎必然超过它，判据失去意义）。
        #   s1/s3 = 急跌前半 / 后半 → 族1 判「末端杀跌是否衰竭」
        #   s2    = 整个急跌段     → 族2 判「反弹承接是否回到恐慌量级」
        # struct_end 取中点：V 尖之后 1~2 根就长阳突破，预测窗口必须前置。
        return {"s1": (vs, mid), "s2": (vs, vb), "s3": (mid, vb),
                "s4": (mid, n - 1), "struct_end": mid}

    if t in ("box_breakout", "ascending_triangle"):
        tops = sorted(int(k["idx"]) for k in hit.key_points
                      if (k.get("role") or "") in ("top_touch", "flat_top", "top_line")
                      and isinstance(k.get("idx"), int))
        bots = sorted(int(k["idx"]) for k in hit.key_points
                      if (k.get("role") or "") in ("rising_low", "bot_touch")
                      and isinstance(k.get("idx"), int))
        if len(tops) < 2 or len(bots) < 2:
            if len(bots) >= 2 and tops:
                t_last = tops[-1]
                seg = {"s1": (bots[-2], bots[-2]), "s2": (bots[-2], t_last),
                       "s3": (t_last, bots[-1]), "s4": (bots[-1], n - 1),
                       "struct_end": bots[-1]}
                return _normalize_segments(seg)
            return None
        # 突破类按触点时间序切分：最后一次「上攻」= 最后的顶→底（回落之前），
        # 当前段从最后一次回落低点起算。
        #   段3（最近回落）= 最后顶 → 最后低点
        #   段2（上次上攻）= 倒数第二低点 → 最后顶
        #   段1（上次回落）= 倒数第二顶 → 倒数第二低点
        # 触点下标不保证严格递增（笔端点与窗口滑动的产物），必须排序后取
        # 时间上「最近」的两个，不能直接拿列表尾位 —— 早先直接用 tops[-1]
        # 会拿到时间上更早的高点，s1/s3 出现 (1778, 1749) 这种倒序区间，
        # 采样为空 → 箱体 10 个信号只出 1 个预测。
        t_last = tops[-1]
        b_last = max((b for b in bots if b > t_last), default=bots[-1])
        b_prev = max((b for b in bots if b < t_last), default=bots[-2])
        t_prev = max((tt for tt in tops if tt < b_prev), default=tops[-2])
        seg = {"s1": (t_prev, b_prev), "s2": (b_prev, t_last),
               "s3": (t_last, b_last), "s4": (b_last, n - 1), "struct_end": b_last}
        return _normalize_segments(seg)

    if t == "low_flag":
        ps, pe = _i("pole_start"), _i("pole_end")
        flag_lows = sorted(int(k["idx"]) for k in hit.key_points
                           if (k.get("role") or "") == "flag_low"
                           and isinstance(k.get("idx"), int))
        if pe < 0 or not flag_lows:
            return None
        b_start = ps if ps >= 0 else max(0, pe - pp["flag_pole_max_bars"])
        f_lo = max(flag_lows)
        # 旗杆拉升为基准「上攻」；旗面回落为「下行」；旗面末端回升为当前段
        return {"s1": (b_start, pe), "s2": (b_start, pe),
                "s3": (pe, f_lo), "s4": (f_lo, n - 1),
                "struct_end": f_lo}

    if t == "rounding_bottom":
        b = _i("arc_bottom")
        if b < 0:
            return None
        # 分段必须在**结构窗口内**定义，不能拿全列表长度 n 推算（2026-11-29
        # 修复：`w = max(6, (n - b) // 2)` 对 5921 根的列表算出 w≈1603，
        # s2 从弧底一路延伸到 +1603 根、s4 开到列表末尾 —— 「回落段」与
        # 「当前段」的统计口径完全失真，量能第二族判据必挂。实测
        # sz.000006 2009-05-04 / sh.600026 2021-09-28 都因此 pre_veto=
        # no_resupply，圆弧底预测率只有 57%）。
        #
        # 语义（弧形锅，镜像 W 底四段）：
        #   s1 左沿下跌段（锅左壁）        —— 抛压基准
        #   s2 弧底到右沿（锅右壁回升）    —— 承接基准
        #   s3 弧底邻近窗口（地量区）      —— 与 s1 比缩量
        #   s4 右沿之后到列表末（突破后）  —— 与 s2 比承接强度
        # struct_end 取「弧底 + base_win」贴弧底侧：hit.struct_end_idx 现在是
        # 「回锅沿前一根」，预测窗口起点会落在已站上 rim 的位置（见下方
        # _attach_prediction_impl 的 crossed() 即刻 break）。
        struct_end_idx = hit.struct_end_idx
        base_win = max(5, min(10, (b - hit.struct_begin_idx) // 3 or 5))
        s1_lo = hit.struct_begin_idx
        s1_hi = max(0, b - base_win)
        # 右沿终点：结构终点（回锅沿处），兜底不低于弧底后 base_win 根
        rim_idx = max(b + base_win, min(struct_end_idx, n - 1))
        return {"s1": (s1_lo, s1_hi),
                "s2": (b, rim_idx), "s3": (max(0, b - base_win), b),
                "s4": (rim_idx, n - 1),
                "struct_end": min(n - 1, max(b + 1, b + base_win))}

    if t == "cup_handle":
        cb, hl = _i("cup_bottom"), _i("handle_low")
        if cb < 0:
            return None
        hl = hl if hl >= 0 else hit.struct_end_idx
        base_win = max(5, min(10, (cb - hit.struct_begin_idx) // 3 or 5))
        return {"s1": (hit.struct_begin_idx, max(0, cb - base_win)),
                "s2": (cb, hl), "s3": (max(0, cb - base_win), cb),
                "s4": (hl, n - 1), "struct_end": hl}

    return None


def _normalize_segments(seg: dict) -> Optional[dict]:
    """分区间的下标顺序与边界（触点可能倒序 / 越界，采样前必须归一）。"""
    out = dict(seg)
    for key in ("s1", "s2", "s3", "s4"):
        lo, hi = out[key]
        if lo > hi:
            lo, hi = hi, lo
        if lo < 0:
            lo = 0
        out[key] = (lo, hi)
    return out


def _predict_axes(pattern_type: str) -> tuple:
    from .pattern_meta import PREDICT_AXES

    return PREDICT_AXES.get(pattern_type, _PREDICT_AXES_DEFAULT)


# 突破类的承接门槛放宽：整理形态内部「缩量」，段2（上一次上攻）是箱顶/
# 压力位附近的一次冲击，均量天然高于整理段与突破前段；沿用反转类的
# up_vol_ratio_min=1.0 会把突破类预测全部卡死（实测箱体 10 选 1）。
_BREAKOUT_TYPES = {"box_breakout", "ascending_triangle", "low_flag"}


def _predict_thresholds(pp: dict, pattern_type: str) -> dict:
    """按形态族覆盖预测门槛（不改全局 PREDICT_PARAMS，保留可解释性）。"""
    out = dict(pp)
    if pattern_type in _BREAKOUT_TYPES:
        # 承接比 0.8：整理段均量本就低，反弹到上一段八成即算资金回归
        out["up_vol_ratio_min"] = min(pp["up_vol_ratio_min"], 0.8)
        # 缩量门槛放宽：突破类段3 是「最近一次回落」，常只有几根，
        # 相对段1 整段缩量幅度天然很大，不再额外加码
        out["shrink_min"] = 0.0
    return out


def attach_prediction(
    hit: PatternHit, candles: Sequence, params: dict,
    ref_at: Optional[Callable[[int], float]] = None,
) -> None:
    """为单个形态命中计算预测点与三态结果（原地写回 hit 的 pre_* 字段）。

    调用时机：各检测器 `_score()` 之后（此时 key_points / ref_line / breakout
    均已就绪）。纯只读计算，失败静默（预测是附加信息，不能拖垮形态检测）。

    ref_at：参考线在该 K 线下标的价位。水平颈线/上轨可省略（默认取
    max(ref_line)）；**斜线形态（头肩底两峰连线、旗面上轨）必须传入**
    —— 与 confirm_breakout 共用同一条线，否则「是否已突破」的判定与确认
    引擎不一致，预测点会落到确认点之后。
    """
    from .pattern_meta import PREDICT_PARAMS

    if _PREDICT_DISABLED:
        return
    try:
        _attach_prediction_impl(hit, candles, {**PREDICT_PARAMS, **params}, ref_at)
    except Exception:
        log.exception("形态预测失败（不影响形态检测）: %s", hit.pattern_type)


def _arc_angle_at(candles: Sequence, b_idx: int, b_px: float,
                  rim: float, end_idx: int, j: int) -> Optional[float]:
    """圆弧底 C 点张角 ∠D_j C B（度）。2026-11-29 用户方案。

    几何定义（以横向锅沿为 180°基准）：

        A(左沿, rim) ───────────────── 锅沿
                     │
                     C = (B.x, rim)   ← 过 B 作垂线与锅沿的交点
                     │
                     B(锅底) ────────┘

    D_j 为 B 之后第 j 根 K 线。∠D_j C B 从 0°（D 在 B 点）张开到 90°
    （D 到 A 正上方）。归一化方式：两轴都映射到 [0,1] 才能跨股票比较
    （原始「元 vs 天」量纲不可比，实测三个合格圆弧底只有 0.8~2.3°）：

        X = (j - B.x) / (end_idx - B.x)     # 横向进度
        Y = (close_j - B.px) / (rim - B.px) # 纵向恢复度，钳制 [0,1]

        ∠D C B = 90° - atan((1 - Y) / X)    （X>0 时）

    X→0（刚离开锅底）→ 0°；X→1 且 Y→1（到达 A 正上方）→ 90°。
    返回 None 表示无法计算（X<=0 或锅深 <=0）。
    """
    span = end_idx - b_idx
    depth = rim - b_px
    if span <= 0 or depth <= 0:
        return None
    x = (j - b_idx) / span
    if x <= 0:
        return None
    y = (float(candles[j].close) - b_px) / depth
    y = max(0.0, min(1.0, y))
    return 90.0 - math.degrees(math.atan((1.0 - y) / x))


def _arc_tier_points(hit: PatternHit, candles: Sequence,
                     tiers: Sequence[float]) -> List[Tuple[float, int]]:
    """圆弧底三档张角各自的触发 K 线下标（只算位置，不算判据）。

    返回 [(角度, 触发下标), ...]，按角度升序；未达到的档位不出现在结果里。
    扫描区间 = 弧底 → 结构终点（回锅沿那根），不使用全列表长度。
    越界保护：`run_detection` 的涨跌停年代过滤会截断 candles，key_points
    里存的是全量坐标 —— 两端都钳制到 [1, len-1]，越界则整档不可算。
    """
    kp = {k.get("role"): k for k in hit.key_points}
    b = kp.get("arc_bottom") or {}
    rim_kp = kp.get("rim") or {}
    if not isinstance(b.get("idx"), int) or not isinstance(rim_kp.get("idx"), int):
        return []
    n = len(candles)
    b_idx = int(b["idx"])
    b_px = float(b["price"])
    rim = float(rim_kp["price"])
    if n <= 1 or b_idx >= n - 1 or rim_kp["idx"] >= n:
        return []
    end_idx = max(b_idx + 1, min(int(rim_kp["idx"]), n - 1))
    b_idx = max(0, b_idx)

    out: List[Tuple[float, int]] = []
    for ang in tiers:
        for j in range(b_idx + 1, end_idx + 1):
            a = _arc_angle_at(candles, b_idx, b_px, rim, end_idx, j)
            if a is not None and a >= ang:
                out.append((float(ang), j))
                break
    return out


def _predict_at_window(
    hit: PatternHit,
    candles: Sequence,
    pp: dict,
    ref_at: Callable[[int], float],
    is_sell: bool,
    *,
    acc_start: int,
    start: int,
    win_end: int,
    ctx: dict,
    stop_price: float,
    axes: Tuple[float, float, float],
    is_candle_pred: bool,
) -> dict:
    """在 [start, win_end) 里逐根找第一个成立的预测点，并推进三态。

    acc_start 是段4 的量能/MACD **累计起点**，start 是**评估起点**。两者相同
    即常规单档用法。圆弧底不走这条路径（它用 `_arc_predict_tier` 的对称窗
    判据），保留该分离是为了将来分档形态复用同一累计口径。

    返回 dict（pre_idx=None 表示本窗口无预测点）：
        pre_idx / pre_price / pre_score / pre_qual / pre_evidence /
        pre_outcome / pre_outcome_idx / pre_veto
    """
    n = len(candles)
    out = {
        "pre_idx": None, "pre_price": 0.0, "pre_score": 0, "pre_qual": "",
        "pre_outcome": "pending", "pre_outcome_idx": None,
        "pre_evidence": {}, "pre_veto": None,
    }
    if n == 0 or start >= n or start >= win_end:
        out["pre_veto"] = "no_window"
        return out

    v_s1, v_s2, v_s3 = ctx["v_s1"], ctx["v_s2"], ctx["v_s3"]
    s1_bars = ctx.get("s1_bars", 0)
    s2_bars = ctx["s2_bars"]
    m_s1, m_s2, m_s3 = ctx["m_s1"], ctx["m_s2"], ctx["m_s3"]
    struct_axis, vol_axis, macd_axis = axes

    def crossed(i: int) -> bool:
        """该根 K 线是否已越过参考线（与确认引擎同判据：只用 close）。

        买向 = 站上（close > ref）；卖向 = 跌破（close < ref）。
        """
        c = float(candles[i].close)
        r = ref_at(i)
        return c < r if is_sell else c > r

    # 段4 累计：acc_start → start-1 先预置，start 起逐根推进（分档共用口径）
    vols_seq, macd_seq = _series(candles)[4], _series(candles)[1]
    run_v4 = 0.0
    run_m4 = 0.0
    m4_ok = bool(m_s1 is not None)
    for j in range(max(0, acc_start), min(start, n)):
        run_v4 += vols_seq[j]
        mj = macd_seq[j]
        if mj is None:
            m4_ok = False
        else:
            run_m4 += float(mj)

    hi = min(start + pp["max_wait_bars"], win_end, n)
    best = None  # (score, idx, evidence, veto) —— 窗口内最接近成立的一根
    for j in range(start, hi):
        run_v4 += vols_seq[j]
        mj = macd_seq[j]
        if mj is None:
            m4_ok = False
        else:
            run_m4 += float(mj)
        up_bars = j - acc_start + 1
        # 已越过参考线 → 轮到确认引擎出手，预测窗口结束。
        # 这个判断必须在 min_up_bars 之前：否则「已突破但段太短」的 K 线被
        # continue 跳过，循环会越过真突破点继续找预测，预测点反而落到确认
        # 点之后（V 反 / 箱体实测：pre_idx > confirm_idx，被硬约束整条丢弃）
        if crossed(j):
            break
        if up_bars < pp["min_up_bars"]:
            continue
        ev, score, veto = _predict_score(
            pp, float(candles[j].close), ref_at(j), struct_axis, vol_axis, macd_axis,
            v_s1, v_s2, v_s3, s1_bars, s2_bars, m_s1, m_s2, m_s3,
            run_v4, run_m4, m4_ok, up_bars, is_sell=is_sell,
            is_candle_pred=is_candle_pred,
        )
        if best is None or score > best[0]:
            best = (score, j, ev, veto)
        if veto is None and score >= pp["score_min"]:
            out["pre_evidence"] = ev
            out["pre_score"] = score
            out["pre_qual"] = _qual_of(score)
            out["pre_idx"] = j
            out["pre_price"] = float(candles[j].close)
            break

    if out["pre_idx"] is None:
        # 无预测点：记录最接近成立的一根的证据 + 原因键，供人工核验
        if best is not None:
            _, _, ev, veto = best
            out["pre_evidence"] = ev
            out["pre_score"] = best[0]
            out["pre_qual"] = _qual_of(best[0])
            out["pre_veto"] = veto or "too_weak"
        else:
            out["pre_veto"] = out["pre_veto"] or "stalled"
        return out

    # ---- 硬约束：预测点必须早于确认点 -----------------------------------
    # 确认引擎的确认点 = 首个「收盘越过参考线且站稳/失守 stand_bars 根」的 K 线。
    # 预测循环已在越过参考线时 break，正常不会越过它；但 stand_bars 会让确认
    # 点再往后挪几根 —— 仍要保证 pre_idx < confirm_idx，否则「预测」名不副实。
    #
    # 判断「是否越过」必须用**确认价**（确认 K 线的收盘），不能用 ref_line：
    # V 反的 ref_line 是「收复跌幅一半」的价位，而它的确认价是「收复点」，
    # 两者相差一大截 —— 拿 ref_line 当尺子会把合法的左侧预测全判成「已突破」。
    #
    # 蜡烛类例外：单/双/三 K 形态的确认点就是形态 K 线本身（confirm_idx =
    # 形态日），而它的「预测」语义是「形态日之后、支撑破位之前」的提前离场
    # —— pre_idx > confirm_idx 是这类形态的正常语义，不能按「预点必须早于
    # 确认点」拦截。改为校验「预点必须早于真实跌破支撑那一根」。
    if not is_candle_pred:
        if hit.breakout.confirm_idx is not None and out["pre_idx"] >= hit.breakout.confirm_idx:
            out["pre_veto"] = "no_window"
            out["pre_idx"] = None
            out["pre_price"] = 0.0
            return out
        if hit.breakout.confirm_idx is not None:
            confirm_price = float(candles[min(hit.breakout.confirm_idx, n - 1)].close)
            # 买向：预测价须低于确认价（更便宜）；卖向：预测价须高于确认价（更早出逃）
            worse = (out["pre_price"] <= confirm_price) if is_sell \
                else (out["pre_price"] >= confirm_price)
            if worse and hit.pattern_type != "v_reversal":
                out["pre_veto"] = "no_window"
                out["pre_idx"] = None
                out["pre_price"] = 0.0
                return out
    else:
        # 蜡烛类：预点必须严格晚于形态日（否则就是形态本身），且必须早于
        # 真实跌破支撑的首根（否则「预测」已兑现，无提前量）。
        e = hit.struct_end_idx
        if out["pre_idx"] <= e:
            out["pre_veto"] = "no_window"
            out["pre_idx"] = None
            out["pre_price"] = 0.0
            return out
        out["pre_price"] = float(candles[out["pre_idx"]].close)   # 资金成本=预测日收盘

    outcome, outcome_idx = _evolve_outcome(
        hit, candles, pp, crossed, stop_price, is_sell,
        out["pre_idx"], is_candle_pred)
    out["pre_outcome"] = outcome
    out["pre_outcome_idx"] = outcome_idx
    return out


def _evolve_outcome(
    hit: PatternHit, candles: Sequence, pp: dict,
    crossed: Callable[[int], bool], stop_price: float, is_sell: bool,
    pre_idx: int, is_candle_pred: bool,
) -> Tuple[str, Optional[int]]:
    """预测点之后的三态演化：返回 (pending/confirmed/failed, 判定 K 线下标)。

    limit 的取舍：结构/突破类形态的确认点在预点之后，超过它就没有「预测」
    可言，因此按 confirm_idx+1 截断；蜡烛类（单/双/三 K）的确认点就是形态
    日本身、恒在预点之前，必须放到列表末尾，靠 crossed() 判「跌破支撑」。
    """
    n = len(candles)
    confirm_idx = hit.breakout.confirm_idx
    outcome = "pending"
    outcome_idx: Optional[int] = None
    if is_candle_pred:
        limit = n
    else:
        limit = n if confirm_idx is None else min(n, max(confirm_idx + 1, pre_idx + 1))
    for j in range(pre_idx + 1, limit):
        if crossed(j):
            outcome, outcome_idx = "confirmed", j
            break
        blown = (float(candles[j].close) > stop_price) if is_sell \
            else (float(candles[j].close) < stop_price)
        if blown:
            outcome, outcome_idx = "failed", j
            break
        if j - pre_idx >= pp["outcome_timeout_bars"]:
            break
    # 形态本身已被确认引擎坐实 → 预测自然转为 confirmed（确认引擎的确认点
    # 与这里的「越过参考线」同一判据；确认点在预点之后才算验证成功）。
    if (not is_candle_pred and outcome == "pending" and hit.breakout.confirmed
            and confirm_idx is not None and confirm_idx > pre_idx):
        outcome, outcome_idx = "confirmed", confirm_idx
    return outcome, outcome_idx


def _arc_predict_tier(
    hit: PatternHit,
    candles: Sequence,
    pp: dict,
    ref_at: Callable[[int], float],
    b_idx: int,
    b_px: float,
    tiers: Sequence[float],
    stop_price: float,
    axes: Tuple[float, float, float],
) -> List[dict]:
    """圆弧底分档预测（2026-11-29 用户方案，买向）。

    用户方案原文：
      1. 锅沿压力线为横向轴（180° 基准），过锅底 B 作垂线交锅沿于 C；
      2. 右侧 D 与 C 的连线和 CB 的夹角刚越过 30° / 60° 时，各触发一次预测；
      3. 记 D 与 B 的交易天数 T1、D 左侧 T1 天的 MACD 柱求和与成交量求和，
         若**D 右侧的 MACD 或成交量大于左侧**，则出「圆弧底-预」标识；
      4. 各档独立计算，直到出现最后确认点。

    第 3 条是 W 底两族判据的对称窗版本：右侧 T1 天是「弧内左侧同长度的
    镜像段」，右侧更强 = 承接回归。三轴换成弧内专属口径：
      结构轴 = 弧内纵向恢复度 Y（0=锅底 / 1=回锅沿），不用突破类的「离参考线
               ≤15% 才给满」——30° 档必然离锅沿还远，那样早档永远 0 分；
      量能轴 = 承接比 volUp（右侧均量 / 左侧均量）；
      动能轴 = 均 MACD 是否更强（二值）。
    分数只表达强度，**不当门槛**：门槛就是用户规则本身。
    """
    n = len(candles)
    out: List[dict] = []
    pts = _arc_tier_points(hit, candles, tiers)
    if not pts:
        return out
    struct_axis, vol_axis, macd_axis = axes
    is_candle_pred = False   # 圆弧底是结构类（预点恒早于确认点）

    for ang, d_idx in pts:
        j = max(0, min(int(d_idx), n - 1))
        t1 = j - b_idx
        # 用户方案「记 D 与 B 的交易天数 T1，D 往左 T1 天内求和」：以 D 为
        # 界取两个相邻的 T1 天窗口
        #   right = [B, D]          弧的右半（锅底一路回升到 D）
        #   left  = [B-T1, B-1]     D 往左 T1 天（弧底左侧下跌段）
        # 注意 left 不能写成 [D-2T1, D-T1-1]：D 与 B 的间隔本身等于 T1，
        # 那样左窗必然退化成空区间（实测 volUp 恒为 0）。
        right_lo, right_hi = b_idx, j
        left_hi = b_idx - 1
        left_lo = max(0, b_idx - t1)
        right_bars = max(0, right_hi - right_lo + 1)
        left_bars = max(0, left_hi - left_lo + 1)
        right_v = _vol_sum(candles, right_lo, right_hi)
        left_v = _vol_sum(candles, left_lo, left_hi)
        right_m = _macd_sum(candles, right_lo, right_hi)
        left_m = _macd_sum(candles, left_lo, left_hi)

        vol_left_avg = left_v / left_bars if left_bars else 0.0
        vol_right_avg = right_v / right_bars if right_bars else 0.0
        vol_up = (vol_right_avg / vol_left_avg) if vol_left_avg > 0 else 0.0
        macd_ok = (left_m is not None and right_m is not None
                   and left_bars > 0 and right_bars > 0
                   and (right_m / right_bars) > (left_m / left_bars))
        fam_vol_ok = vol_up >= pp["arc_vol_up_min"]

        # 结构轴 = 弧内纵向恢复度 Y（0=锅底，1=回到锅沿）。不能用「离锅沿
        # 距离 ≤15% 才给满」的那套（那是突破类口径）：30° 档必然离锅沿还远，
        # 用距离口径会让早档永远 0 分、永远出不来。
        rim_px = float(max(hit.ref_line))
        depth = rim_px - b_px
        close = float(candles[j].close)
        y_rec = _clamp01((close - b_px) / depth) if depth > 0 else 0.0
        struct_s = y_rec
        vol_s = _clamp01(vol_up / max(1e-9, pp["arc_vol_up_min"] * 1.5))
        macd_s = 1.0 if macd_ok else 0.0
        score = int(struct_s * struct_axis + vol_s * vol_axis
                    + macd_s * macd_axis + 0.5)
        score = min(pp["max_score"], max(0, score))
        dist = (rim_px - close) / max(rim_px, 1e-9)
        evidence = {
            "left_vol": left_v, "right_vol": right_v,
            "vol_up": vol_up, "left_bars": left_bars, "right_bars": right_bars,
            "macd_left": left_m, "macd_right": right_m,
            "dist_to_ref": dist, "angle": float(ang), "up_bars": t1,
            "recover": y_rec,
            "fam1_ok": True,          # 圆弧底的结构本身已是第一族（弧形成立）
            "fam2_ok": bool(fam_vol_ok or macd_ok),
        }
        # 门槛只按用户规则：右侧量能或动能强于左侧即出预测点。分数用于
        # 排序与展示，不再当门槛（弧内早档恢复度天然低，用 score_min 卡会
        # 把 30° 档系统性卡死）。
        veto = None
        if not fam_vol_ok and not macd_ok:
            veto = "no_resupply"
        tier = {
            "tier": float(ang), "pre_idx": None, "pre_price": 0.0,
            "pre_score": score, "pre_qual": _qual_of(score),
            "pre_outcome": "pending", "pre_outcome_idx": None,
            "pre_evidence": evidence, "pre_veto": veto,
        }
        if veto is None:
            tier["pre_idx"] = j
            tier["pre_price"] = close
            if hit.breakout.confirm_idx is not None and j >= hit.breakout.confirm_idx:
                tier["pre_idx"] = None      # 越过确认点：不算预测
                tier["pre_veto"] = "no_window"
            else:
                outcome, oi = _evolve_outcome(
                    hit, candles, pp,
                    lambda k: (float(candles[k].close) < ref_at(k)),  # 买向：站上参考线
                    stop_price, False, j, is_candle_pred)
                tier["pre_outcome"] = outcome
                tier["pre_outcome_idx"] = oi
        out.append(tier)
    return out


def _attach_prediction_impl(
    hit: PatternHit, candles: Sequence, pp: dict,
    ref_at: Optional[Callable[[int], float]] = None,
) -> None:
    """预测实现主体（两族判据 + 三态演化），见 attach_prediction 的说明。

    买向（direction='buy'）：预测「将向上突破参考线」——收盘站上参考线即确认。
    卖向（direction='sell'）：预测「将向下跌破参考线」——收盘跌破参考线即确认。
    两族判据同构镜像，仅在比较方向与确认判定上取反。

    圆弧底（rounding_bottom）走**分档**路径（2026-11-29 用户方案）：以锅沿
    水平线为 180° 基准、过锅底作垂线得 C 点，右侧 D 点与 C 点的张角
    ∠D C B 刚越过 arc_predict_tiers 的每一档（30° / 60°）各算一次预测点。
    每档独立评估两族判据、独立推进三态，结果写进 hit.pre_tiers；其中
    **首个成立档**同时回填 pre_* 作为主预测点（向后兼容单档读取侧）。
    """
    pp = _predict_thresholds(pp, hit.pattern_type)
    is_sell = hit.direction == "sell"
    # 杯柄走**独立的量能节奏口径**（2026-11-29 用户方案）：预测点 = 柄底极致
    # 缩量之后「反弹形成的放量底分型」。它与 W 底模版的两族判据（段3 vs 段1、
    # 段4 累计 vs 段2）不是一回事——杯柄的柄部本身就极短，用累计量比较会把
    # 「柄底一根放量」淹没在段均量里。此处提前分流，不再进四段映射。
    if hit.pattern_type == "cup_handle":
        _predict_cup_handle(hit, candles, pp)
        return
    seg = (_predict_segments_sell(hit, candles, pp) if is_sell
           else _predict_segments(hit, candles, pp))
    n = len(candles)
    if seg is None or n == 0:
        hit.pre_veto = "data"
        return
    s3_end = min(seg["s3"][1], n - 1)
    start = max(s3_end + 1, seg["struct_end"] + 1)
    if start >= n and hit.pattern_type != "rounding_bottom":
        # 结构终点已在最后一根：没有「突破前」的观察窗（形态刚成形，尚无后续 K 线）。
        # 圆弧底例外 —— 它的档位窗口落在**弧内**（弧底→回锅沿），不依赖结构
        # 终点之后还有 K 线，由下面的分档分支自行判断。
        hit.pre_veto = "no_window"
        return

    s1_lo, s1_hi = seg["s1"]
    s2_lo, s2_hi = seg["s2"]
    s3_lo, s3_hi = seg["s3"]
    s1_bars = max(1, s1_hi - s1_lo + 1)
    s2_bars = max(1, s2_hi - s2_lo + 1)
    v_s1 = _vol_sum(candles, s1_lo, s1_hi)
    v_s2 = _vol_sum(candles, s2_lo, s2_hi)
    v_s3 = _vol_sum(candles, s3_lo, s3_hi)
    m_s1 = _macd_sum(candles, s1_lo, s1_hi)
    m_s2 = _macd_sum(candles, s2_lo, s2_hi)
    m_s3 = _macd_sum(candles, s3_lo, s3_hi)
    if ref_at is None:
        # 买向参考线取上沿（突破线）；卖向参考线取下沿（跌破线）。
        # 蜡烛类（单/双/三 K）的 ref_line 是「前阳实体上下沿」，形态日就已
        # 跌破——用它当预测线会让窗口第一根即判「已跌破」。这类形态的预测
        # 参考线应取**形态 K 线最低价**（真正的支撑位，跌破它才是下一段下跌）。
        _is_candle = hit.pattern_type in (
            "bearish_harami", "deluge", "counter_attack", "evening_star",
            "high_engulfing", "high_engulfing_gap", "dark_cloud_cover",
            "shooting_star", "hanging_man",
        )
        if is_sell and _is_candle:
            e = hit.struct_end_idx
            sup = float(candles[e].low) if 0 <= e < n else float(candles[-1].low)
            ref_at = lambda _i: sup   # noqa: E731
            hit.pre_ref_price = sup
        elif is_sell:
            ref_at = lambda _i: float(min(hit.ref_line))   # noqa: E731
            hit.pre_ref_price = float(min(hit.ref_line))
        else:
            ref_at = lambda _i: ref_of(hit)   # noqa: E731
            hit.pre_ref_price = ref_of(hit)

    # 失败保护位（镜像）：买向取结构低点下方，卖向取结构高点上方。
    # 2026-11-29 二次性能修复：预取 highs/lows 后用切片 max/min（C 层），
    # 原来对每个命中做 `max(c.high for c in ...)` 生成器扫描 —— 8200 命中
    # × 数十根区间 = 1900 万次属性访问，单独占 run_detection 的 4.5 秒。
    guard_lo = min(seg["struct_end"], s3_end)
    guard_hi = max(seg["struct_end"], s3_end)
    guard_lo = max(0, min(guard_lo, n - 1))
    guard_hi = max(0, min(guard_hi, n - 1))
    _, _, highs_seq, lows_seq = _series(candles)[:4]
    if is_sell:
        stop_price = max(highs_seq[guard_lo:guard_hi + 1]) * (1.0 + pp["stop_pct"])
    else:
        stop_price = min(lows_seq[guard_lo:guard_hi + 1]) * (1.0 - pp["stop_pct"])

    axes = _predict_axes(hit.pattern_type)
    _is_candle_pred = hit.pattern_type in (
        "bearish_harami", "deluge", "counter_attack", "evening_star",
        "high_engulfing", "high_engulfing_gap", "dark_cloud_cover",
        "shooting_star", "hanging_man",
    )
    ctx = {
        "v_s1": v_s1, "v_s2": v_s2, "v_s3": v_s3, "s1_bars": s1_bars, "s2_bars": s2_bars,
        "m_s1": m_s1, "m_s2": m_s2, "m_s3": m_s3,
    }

    def _run(acc_start: int, win_start: int, win_end: int) -> dict:
        return _predict_at_window(
            hit, candles, pp, ref_at, is_sell,
            acc_start=acc_start, start=win_start, win_end=win_end,
            ctx=ctx, stop_price=stop_price, axes=axes,
            is_candle_pred=_is_candle_pred,
        )

    # 单档（默认）：观察窗从结构终点之后一直开到 max_wait_bars。
    # 圆弧底的分档窗口如果整段都没走到档位，用它兜底 —— 至少不会比改造前
    # 给出更少的预测点。
    single = _run(start, start, min(start + pp["max_wait_bars"], n))
    if hit.pattern_type != "rounding_bottom":
        _apply_window_result(hit, single, ref_at)
        return

    # ---- 圆弧底分档（30° / 60°）-----------------------------------------
    # 语义与单档完全不同：单档的观察窗在**结构终点之后**、判据用四段量能对比；
    # 圆弧底的档位按定义落在**弧内**（弧底 → 回锅沿那根），越角点恒早于
    # 结构终点 —— 套用单档会被硬约束判成 no_window。分档走 `_arc_predict_tier`
    # 的对称窗判据（D 左侧 T1 天 vs 弧底→D 的均量/均动能）。
    # 下面这个单档结果只作兜底（右侧还没张开到 30° 时至少不比改造前更少）。
    tiers = pp.get("arc_predict_tiers") or ()
    kp = {k.get("role"): k for k in hit.key_points}
    b_kp = kp.get("arc_bottom") or {}
    b_idx = int(b_kp.get("idx")) if isinstance(b_kp.get("idx"), int) else -1
    pts = _arc_tier_points(hit, candles, tiers) if tiers else []
    hit.pre_tiers = []
    if not pts or not (0 <= b_idx < n - 1):
        # 本轮没走到任何档位（右侧还没张开到 30°）：保留单档结果兜底，
        # 至少不会比改造前更少预测点。
        _apply_window_result(hit, single, ref_at)
        return
    hit.pre_tiers = _arc_predict_tier(
        hit, candles, pp, ref_at, b_idx, float(b_kp.get("price") or candles[b_idx].low),
        tiers, stop_price, axes)

    primary: Optional[dict] = None
    best_tier: Optional[dict] = None
    for tier in hit.pre_tiers:
        if tier.get("pre_idx") is not None:
            if primary is None:
                primary = tier
        elif best_tier is None or (tier.get("pre_score") or 0) > (best_tier.get("pre_score") or 0):
            best_tier = tier

    if primary is not None:
        _apply_window_result(hit, primary, ref_at)
        return
    # 各档全部未成立：主预测点留在「最接近成立」的那一档（证据供人工核验），
    # 与单档「无预测点也记录 best 证据」的语义一致。
    if best_tier is not None:
        _apply_window_result(hit, best_tier, ref_at, force_veto=True)
    else:
        _apply_window_result(hit, single, ref_at)


def _apply_window_result(hit: PatternHit, r: dict,
                         ref_at: Optional[Callable[[int], float]] = None,
                         force_veto: bool = False) -> None:
    """把单窗口结果写回 hit 的 pre_* 主预测点字段。"""
    hit.pre_score = int(r.get("pre_score") or 0)
    hit.pre_qual = r.get("pre_qual") or ""
    hit.pre_evidence = dict(r.get("pre_evidence") or {})
    if r.get("pre_idx") is not None:
        hit.pre_idx = int(r["pre_idx"])
        hit.pre_price = float(r.get("pre_price") or 0.0)
        hit.pre_outcome = r.get("pre_outcome") or "pending"
        hit.pre_outcome_idx = r.get("pre_outcome_idx")
        hit.pre_veto = r.get("pre_veto")
        # 参考价兜底：调用方传了斜线 ref_at（头肩底两峰连线）时，上面的默认
        # 分支没跑，参考价取预测 K 线处的线值。
        if hit.pre_ref_price is None:
            hit.pre_ref_price = (float(ref_at(hit.pre_idx)) if ref_at is not None
                                 else float(min(hit.ref_line)))
        return
    # 无预测点：只留证据与原因键，pre_idx 保持 None（读取侧显示「无预测」）
    hit.pre_idx = None
    hit.pre_price = 0.0
    veto = r.get("pre_veto")
    if force_veto and not veto:
        veto = "too_weak"
    hit.pre_veto = veto or (hit.pre_veto or "stalled")

def ref_of(hit: PatternHit) -> float:
    """形态参考线（颈线 / 上轨价）取高边（突破判定用上沿）。"""
    return float(max(hit.ref_line))


def _predict_score(
    pp, close, ref, struct_axis, vol_axis, macd_axis,
    v_s1, v_s2, v_s3, s1_bars, s2_bars, m_s1, m_s2, m_s3, run_v4, run_m4, m4_ok, up_bars,
    is_sell: bool = False, is_candle_pred: bool = False,
):
    """两族判据 → (证据字典, 预测可信度, 否决原因键)。

    买向（is_sell=False）：
      第一族「抛压衰竭」（段3 vs 段1）：
        量能：shrink = (v_s1 - v_s3) / v_s1  ≥ shrink_min
        动能：macd_gain = (m_s3 - m_s1) / |m_s1| ≥ macd_gain_min
      第二族「承接回归」（段4 累计 vs 段2）：
        量能：段4 均量 / 段2 均量 ≥ up_vol_ratio_min
        动能：run_m4 > m_s2

    卖向（is_sell=True，全判据镜像）：
      第一族「上攻衰减」（段3 上攻 vs 段1 上攻）：
        量能：段3 量能 < 段1 量能（上攻逐次缩量）
        动能：MACD 红柱缩（后段 < 前段）
      第二族「抛压增强」（段4 下跌段 vs 段2 回落段）：
        量能：段4 均量 ≥ 段2 均量 × up_vol_ratio_min（放量下跌）
        动能：run_m4 < m_s2（绿柱加深）

    is_candle_pred=True（卖向蜡烛类，s1 ⊃ s3 的半窗/整窗口径）：
      第一族改为**均量**比较（s3 均量 < s1 均量）—— s3 是 s1 的子区间，
      总量比较恒成立（98.2% 通过率，等于空判据），均量才是「后半窗比
      前半窗冷」的有效口径；同时 MACD 求和同样退化为子区间比较，一并无
      效，fam1 的 MACD 佐证对该族禁用（只做量能均量比较）。

    两族均不成立 → veto='no_shrink' / 'no_resupply'（卖向文案经
    PREDICT_VETO_TEXT 现算）；仅一族成立 → veto='too_weak'。
    """
    # 蜡烛类半窗均量口径：s1 整窗均量（前半窗 s2 + 后半窗 s3 的合并）
    v1_avg = (v_s1 / s1_bars) if is_candle_pred and s1_bars else (v_s1 if not is_candle_pred else 0.0)
    v3_avg = (v_s3 / max(1, s1_bars // 2)) if is_candle_pred else v_s3
    if is_sell:
        # ---- 卖向镜像 ----
        if is_candle_pred:
            # 半窗均量比较：后半窗（最近一次上攻）均量比整窗均量更低 = 上攻衰减
            shrink = _norm_gain(v3_avg, v1_avg) if v1_avg > 0 else 0.0
            fam1_ok = shrink >= pp["shrink_min"] and v3_avg < v1_avg
            fam1_macd_ok = False   # s3 ⊂ s1 的 MACD 求和同为无效比较，禁用
            m_fade = 0.0
        else:
            shrink = _norm_gain(v_s3, v_s1) if v_s1 > 0 else 0.0   # 段3 比段1 少
            m_fade = _macd_fade(m_s1, m_s3)                        # 红柱缩/转绿
            fam1_ok = shrink >= pp["shrink_min"] and (v_s1 <= 0 or v_s3 < v_s1)
            fam1_macd_ok = (m_s1 is not None and m_s3 is not None
                            and m_fade >= pp["macd_gain_min"])

        v4_avg = run_v4 / max(1, up_bars)
        v2_avg = v_s2 / s2_bars if s2_bars else 0.0
        vol_down = (v4_avg / v2_avg) if v2_avg > 0 else 0.0
        fam2_ok = vol_down >= pp["up_vol_ratio_min"]
        fam2_macd_ok = m4_ok and (m_s2 is not None) and (run_m4 < m_s2)

        # 结构轴：价格已逼近参考线下方（跌破线之上越近越好）
        dist = (close - ref) / max(ref, 1e-9)
        struct_s = _ramp(0.15 - dist, 0.0, 0.15) if dist > 0 else 0.0

        vol_s = (0.5 * _ramp(shrink, pp["shrink_min"], pp["shrink_min"] + 0.30)
                 + 0.5 * _ramp(vol_down, pp["up_vol_ratio_min"],
                               pp["up_vol_ratio_min"] + 0.5))
        macd_s = (0.5 * _ramp(m_fade, pp["macd_gain_min"], pp["macd_gain_min"] + 0.5)
                  + (0.5 if fam2_macd_ok else 0.0))

        score = int(struct_s * struct_axis + vol_s * vol_axis + macd_s * macd_axis + 0.5)
        score = min(pp["max_score"], max(0, score))
        # evidence 数值不在这里 round（2026-11-29 二次性能修复）：本函数在
        # 逐根推进循环里被调用 26.7 万次/股，15 个 round = 370 万次调用，
        # 单独占 run_detection ~2.5 秒。前端 formatPredictEvidence 自带
        # toFixed，展示精度由前端控制；落库侧 JSONB 存原值即可。
        evidence = {
            "s1_vol": v_s1, "s2_vol": v_s2, "s3_vol": v_s3,
            "shrink": shrink,
            "v4_avg": v4_avg, "v2_avg": v2_avg,
            "vol_up": vol_down,
            "macd_s1": m_s1,
            "macd_s3": m_s3,
            "macd_gain": m_fade,
            "macd_v4": run_m4 if m4_ok else None,
            "macd_v2": m_s2,
            "dist_to_ref": dist,
            "up_bars": up_bars,
            "fam1_ok": bool(fam1_ok or fam1_macd_ok),
            "fam2_ok": bool(fam2_ok or fam2_macd_ok),
            "direction": "sell",
        }
        if not (fam1_ok or fam1_macd_ok):
            return evidence, score, "no_shrink"
        if not (fam2_ok or fam2_macd_ok):
            return evidence, score, "no_resupply"
        if not (fam1_ok or fam2_ok):
            return evidence, score, "too_weak"
        return evidence, score, None

    shrink = _norm_gain(v_s1, v_s3) if v_s1 > 0 else 0.0
    m_gain = _macd_gain(m_s1, m_s3)
    fam1_ok = shrink >= pp["shrink_min"] and (v_s1 <= 0 or v_s3 < v_s1)
    fam1_macd_ok = (m_s1 is not None and m_s3 is not None and m_gain >= pp["macd_gain_min"])

    v4_avg = run_v4 / max(1, up_bars)
    v2_avg = v_s2 / s2_bars if s2_bars else 0.0
    vol_up = (v4_avg / v2_avg) if v2_avg > 0 else 0.0
    fam2_ok = vol_up >= pp["up_vol_ratio_min"]
    fam2_macd_ok = m4_ok and (m_s2 is not None) and (run_m4 > m_s2)

    # 结构轴：价格已逼近参考线（距离参考线 ≤15% 给满，越远越低）
    dist = (ref - close) / max(ref, 1e-9)
    struct_s = _ramp(0.15 - dist, 0.0, 0.15)

    # 量能轴：第一族缩量强度 + 第二族承接强度（各半）
    vol_s = 0.5 * _ramp(shrink, pp["shrink_min"], pp["shrink_min"] + 0.30)         + 0.5 * _ramp(vol_up, pp["up_vol_ratio_min"], pp["up_vol_ratio_min"] + 0.5)
    # 动能轴：两族 MACD 判据的达成强度（各半）；数据缺失时该轴给 0
    macd_s = 0.5 * _ramp(m_gain, pp["macd_gain_min"], pp["macd_gain_min"] + 0.5)         + (0.5 if fam2_macd_ok else 0.0)

    score = int(struct_s * struct_axis + vol_s * vol_axis + macd_s * macd_axis + 0.5)
    score = min(pp["max_score"], max(0, score))

    # evidence 不 round，理由见卖向分支内的同名注释
    evidence = {
        "s1_vol": v_s1, "s2_vol": v_s2, "s3_vol": v_s3,
        "shrink": shrink,
        "v4_avg": v4_avg, "v2_avg": v2_avg,
        "vol_up": vol_up,
        "macd_s1": m_s1,
        "macd_s3": m_s3,
        "macd_gain": m_gain,
        "macd_v4": run_m4 if m4_ok else None,
        "macd_v2": m_s2,
        "dist_to_ref": dist,
        "up_bars": up_bars,
        "fam1_ok": bool(fam1_ok or fam1_macd_ok),
        "fam2_ok": bool(fam2_ok or fam2_macd_ok),
    }
    if not (fam1_ok or fam1_macd_ok):
        return evidence, score, "no_shrink"
    if not (fam2_ok or fam2_macd_ok):
        return evidence, score, "no_resupply"
    if not (fam1_ok or fam2_ok):
        return evidence, score, "too_weak"  # 仅有 MACD 佐证，量能两族都未成立
    return evidence, score, None


def _dedup(hits: List[PatternHit]) -> List[PatternHit]:
    """形态去重（spec「同形态同确认时间去重」+ 调参 6.2 发现的窗口重叠问题）。

    两层：
    1. 精确去重：同形态同确认 K 线只留分数最高者。
    2. 结构重叠去重：同一弧形结构因滑窗步进/突破点不同被重复报告
       （实测 sz.000001 同一锅底 gap 15~23 根连报 3 次）→ 同形态
       struct 区间重叠超过一半者视为同一结构，保留分高者。
    """
    best: dict = {}
    for h in hits:
        key = (h.pattern_type, h.breakout.confirm_idx)
        if key not in best or h.score > best[key].score:
            best[key] = h
    ordered = sorted(best.values(), key=lambda h: (-h.score, h.struct_begin_idx))
    kept: List[PatternHit] = []
    for h in ordered:
        action = None      # None=保留 h；-1=丢弃 h；>=0=用 h 替换 kept[i]
        for i, k in enumerate(kept):
            if k.pattern_type != h.pattern_type:
                continue
            lo = max(k.struct_begin_idx, h.struct_begin_idx)
            hi = min(k.struct_end_idx, h.struct_end_idx)
            if hi <= lo:
                continue
            overlap = hi - lo
            shorter = min(k.struct_end_idx - k.struct_begin_idx,
                          h.struct_end_idx - h.struct_begin_idx)
            if shorter <= 0 or overlap / shorter <= 0.5:
                continue
            # 同结构一条有预测点、一条没有 → 保留有预测点的（预测是用户的
            # 左侧试仓依据，不能因去重被丢掉）
            if k.pre_idx is None and h.pre_idx is not None:
                action = i
            else:
                action = -1
            break
        if action is None:
            kept.append(h)
        elif action >= 0:
            kept[action] = h

    # 跨形态压制（2026-11-28 用户规则）：高位穿头破脚阴线强于乌云盖顶——
    # 同一确认 K 线上两者同时成立时（穿头破脚的深入幅度必然满足乌云盖顶的
    # 「深入前阳实体 ≥1/3」判据，两检测器各自独立报）只保留穿头破脚，
    # K 线页不再双重打标。
    gap_confirms = {h.breakout.confirm_idx for h in kept
                    if h.pattern_type == "high_engulfing_gap"}
    if gap_confirms:
        kept = [h for h in kept
                if h.pattern_type != "dark_cloud_cover"
                or h.breakout.confirm_idx not in gap_confirms]

    # 跨形态压制（2026-11-29 十二种逃顶扩展后新增）：同一根 T2 阴线上，更强的
    # 形态吸收更弱的形态——K 线页一根 K 线打三四个卖点标签毫无可读性
    # （实测 sz.000001 有 67 天同时报 2~3 个卖向形态，最多三标签叠一起）。
    # 保留强度序：穿头破脚 > 倾盆大雨 > 黄昏之星 > 阴包阳 > 乌云盖顶。
    # 依据是判据的严格包含关系（倾盆大雨的「击穿前阳开盘」强于阴包阳的
    # 「吞没前阳实体」，后者又强于乌云盖顶的「深入 1/3」）；黄昏之星虽是
    # 「切入首阳 50%」（弱于吞没整根），但它是三根节奏、识别信息量最大，
    # 用户点开要看的就是它，排在阴包阳之上。
    _STRENGTH = {
        "high_engulfing_gap": 5,
        "deluge": 4,
        "evening_star": 3,
        "high_engulfing": 2,
        "dark_cloud_cover": 1,
    }
    by_confirm: dict = {}
    for h in kept:
        r = _STRENGTH.get(h.pattern_type)
        if r is None:
            continue
        cur = by_confirm.get(h.breakout.confirm_idx)
        if cur is None or r > _STRENGTH[cur.pattern_type] or (
            r == _STRENGTH[cur.pattern_type] and h.score > cur.score
        ):
            by_confirm[h.breakout.confirm_idx] = h
    kept = [h for h in kept
            if h.pattern_type not in _STRENGTH
            or by_confirm.get(h.breakout.confirm_idx) is h]

    # 同一确认 K 线兜底压制（2026-11-29）：上一段只覆盖 5 个双 K 组合之间的
    # 强弱关系。实测仍有「M顶 + 三重顶 + 头肩顶」在同一确认点各报一次——
    # 三者是对**同一段顶部结构**的三种读法，struct 区间几乎完全重合
    # （如 sz.000001 confirm=8474：三重顶 [8433,8474] ⊃ 头肩顶 [8433,8474]
    # ⊃ M顶 [8453,8474]）。一根 K 线挂三个卖点标签在图上就是一堵墙。
    # 规则：同确认点的全部卖向形态只留分数最高者；分数相同时取结构更长
    # （更完整的那一次读法）。
    # 未确认的结构形态（confirm_idx is None）不参与——它们不是「同一天」，
    # 按 None 分组会把相隔上千根的两个结构压成一个。
    def _rank(h: PatternHit):
        return (-h.score, h.struct_begin_idx)

    best_by_confirm: dict = {}
    for h in kept:
        if h.direction != "sell" or h.breakout.confirm_idx is None:
            continue
        ci = h.breakout.confirm_idx
        cur = best_by_confirm.get(ci)
        if cur is None or _rank(h) < _rank(cur):
            best_by_confirm[ci] = h
    kept = [h for h in kept
            if h.direction != "sell" or h.breakout.confirm_idx is None
            or best_by_confirm.get(h.breakout.confirm_idx) is h]
    return kept


# ---------------------------------------------------------------------------
# 入口：run_pattern_detection（design D8）
# ---------------------------------------------------------------------------

_DETECTORS_BI = [
    ("w_bottom", detect_w_bottom),
    ("head_shoulders", detect_head_shoulders),
    ("box_breakout", detect_box_breakout),
    ("ascending_triangle", detect_ascending_triangle),
    ("low_flag", detect_low_flag),
    ("v_reversal", detect_v_reversal),
]
_DETECTORS_CANDLE = [
    ("rounding_bottom", detect_rounding_bottom),
    ("cup_handle", detect_cup_handle),
]
# 顶部看跌形态（chan-pattern-sell-signal）：输入接口与买向一致（points 供
# 未来扩展），检测内部只走蜡烛图路径（design D4）
_DETECTORS_SELL = [
    ("dark_cloud_cover", detect_dark_cloud_cover),
    ("shooting_star", detect_shooting_star),
    ("hanging_man", detect_hanging_man),
    ("bearish_engulfing", detect_bearish_engulfing),
]

# 十二种顶部逃顶形态扩展（2026-11-29）：结构类走笔端点，蜡烛类走 K 线序列
_DETECTORS_SELL_STRUCT = [
    ("double_top", detect_double_top),
    ("triple_top", detect_triple_top),
    ("head_shoulders_top", detect_head_shoulders_top),
    ("box_top", detect_box_top),
]
_DETECTORS_SELL_CANDLE = [
    ("rounding_top", detect_rounding_top),
    ("bearish_harami", detect_bearish_harami),
    ("deluge", detect_deluge),
    ("counter_attack", detect_counter_attack),
    ("evening_star", detect_evening_star),
]

# 卖向参数补充键（DETECT_PARAMS 单一出口在 pattern_meta，run_detection 合并）
_SELL_PARAM_KEYS = (
    "prior_rally_pct", "high_zone_ratio", "sell_vol_ratio_k", "sell_vol_ma_window",
    "dcc_min_penetration", "dcc_min_body_pct",
    "star_upper_shadow_ratio", "star_lower_shadow_max", "star_max_body_ratio",
    "near_trend_bars", "engulf_min_body_pct",
    # 十二种顶部形态扩展
    "top_tol", "top_min_neck_drop", "top_max_neck_drop", "hs_top_min_head_above",
    "box_top_touch_tol", "box_top_min_touches", "box_top_min_height_pct",
    "box_top_min_bars", "arc_top_min_r2", "arc_top_vertex_band",
    "arc_top_min_left_rise", "harami_min_mother_body_pct",
    "counter_attack_close_tol", "evening_star_max_star_body_ratio",
    "evening_star_min_penetration",
)

# 落库行字段序（pattern_store 对齐）：(pattern_type, pattern_date, confirm_time_key,
#   price, ref_line_high, ref_line_low, score, qual, invalid, veto, detail_json,
#   direction)
ROW_FIELDS = (
    "pattern_type", "pattern_date", "confirm_time_key", "price",
    "ref_line_high", "ref_line_low", "score", "qual", "invalid", "veto", "detail",
    "direction",
)


def _set_klu_idx(c, idx: int) -> None:
    """设置 K 线 idx（兼容无 set_idx 方法的测试桩对象）。"""
    if hasattr(c, "set_idx"):
        c.set_idx(idx)
    else:
        c.idx = idx


def run_detection(
    bi_list, kl, *, predict: bool = True, recent_bars: Optional[int] = None
) -> List[PatternHit]:
    """对已最终化的 (bi_list, K线容器) 跑全部 8 买向 + 5 卖向（4 检测器）形态检测。

    predict=False 关闭预测计算（回测/对拍场景下不需要，省一次全段量能/MACD
    扫描）；默认开启，预测点是附加信息，计算失败只记日志不中断检测。
    recent_bars 指定时仅对最近 N 根 K 线执行检测，命中 idx 仍回填到全量坐标系；
    默认 None 表示全量检测（增量/日终落库链路保持不变）。
    """
    if not predict:
        global _PREDICT_DISABLED
        _PREDICT_DISABLED = True
    try:
        return _run_detection_impl(bi_list, kl, recent_bars=recent_bars)
    finally:
        _PREDICT_DISABLED = False


def _run_detection_impl(
    bi_list, kl, *, recent_bars: Optional[int] = None
) -> List[PatternHit]:
    """run_detection 的主体（predict 开关通过模块级标志透传到 _score 之后）。"""
    from .pattern_meta import DETECT_PARAMS as _P  # 参数单一出口

    params = {**_P}
    all_candles = _klus(kl)
    if len(all_candles) < params["min_pattern_bars"] * 2:
        return []
    # 年代过滤：涨跌停制度实施前的 K 线不参与检测（idx 语义见下方偏移回填）
    offset = _pre_limit_start_offset(all_candles)
    # 尾部窗口截取（如 Kline 页面仅检测最近 N 根）：与制度日偏移取较晚者
    if recent_bars is not None and recent_bars > 0:
        offset = max(offset, len(all_candles) - recent_bars)
    candles = all_candles[offset:]
    if len(candles) < params["min_pattern_bars"] * 2:
        return []

    # 笔端点视图：必须在任何 set_idx 修改之前按【原始全量坐标】提取并过滤！
    # 若先对截断后的 candles 重设 idx 再按 p.idx < len(candles) 过滤，
    # offset > len(candles) 时最早历史区间 [0, len(candles)) 的原始端点会被误放行。
    points = extract_swing_points(bi_list)
    if offset and points:
        n_all = len(all_candles)
        points = [
            SwingPoint(
                idx=p.idx - offset,
                price=p.price,
                is_high=p.is_high,
                time_key=p.time_key,
                klu=p.klu,
            )
            for p in points
            if offset <= p.idx < n_all
        ]

    hits: List[PatternHit] = []
    # KLU.idx 在 CChan 装载时对齐【全量列表】位置（try_set_klu_idx），
    # 截断后列表位置与 klu.idx 脱钩，检测器里 candles[klu.idx] 会越界
    # （v_reversal 的 rec_bar.idx 用法）。临时对齐截断后列表，结束后恢复以免污染原对象。
    saved_idxs: Optional[List[int]] = None
    if offset:
        saved_idxs = [c.idx for c in candles]
        for j, c in enumerate(candles):
            _set_klu_idx(c, j)
    try:
        for _, fn in _DETECTORS_BI:
            try:
                hits.extend(fn(points, candles, params))
            except Exception:
                log.exception("形态检测失败: %s", fn.__name__)
        for _, fn in _DETECTORS_CANDLE:
            try:
                hits.extend(fn(candles, params))
            except Exception:
                log.exception("形态检测失败: %s", fn.__name__)
        for _, fn in _DETECTORS_SELL:
            try:
                hits.extend(fn(points, candles, params))
            except Exception:
                log.exception("顶部形态检测失败: %s", fn.__name__)
        # 十二种逃顶形态扩展（2026-11-29）：结构类走笔端点，蜡烛类走 K 线序列
        for _, fn in _DETECTORS_SELL_STRUCT:
            try:
                hits.extend(fn(points, candles, params))
            except Exception:
                log.exception("顶部结构形态检测失败: %s", fn.__name__)
        for _, fn in _DETECTORS_SELL_CANDLE:
            try:
                hits.extend(fn(candles, params))
            except Exception:
                log.exception("顶部蜡烛形态检测失败: %s", fn.__name__)

        # 卖向预测（XXX-预）：顶部形态在跌破颈线/支撑**之前**给出「-预」试仓点。
        # 统一在此补算（不在各检测器内逐个调）——卖向检测器数量多、收尾点分散，
        # 集中处理保证漏改风险最低，且 pre_idx 仍处于「截断坐标」阶段，随下方
        # offset 回填一并校正。
        if not _PREDICT_DISABLED:
            for h in hits:
                if h.direction == "sell" and h.pre_idx is None:
                    try:
                        attach_prediction(h, candles, params,
                                          ref_at=getattr(h, "pre_ref_at", None))
                    except Exception:
                        log.exception("卖向预测失败（不影响检测）: %s", h.pattern_type)
    finally:
        if saved_idxs is not None:
            for c, old_idx in zip(candles, saved_idxs):
                _set_klu_idx(c, old_idx)
    # 索引回填：检测器产出的 idx 全部基于截断后列表，落库/序列化侧
    # 用全量列表索引 —— 不回填会整体左移 offset 根，日期全部错位。
    if offset:
        for h in hits:
            h.struct_begin_idx += offset
            h.struct_end_idx += offset
            if h.breakout.confirm_idx is not None:
                h.breakout.confirm_idx += offset
            for kp in h.key_points:
                kp["idx"] = kp["idx"] + offset if isinstance(kp.get("idx"), int) else kp.get("idx")
            # 预测三态同样基于截断坐标：漏回填会让预测点整体左移 offset 根
            # （实测 sz.000001 日线 W 底：结构在 7700 附近，预测点被画到 3300，
            # 「平均提前量」算出 1400 根这种荒谬值）
            if h.pre_idx is not None:
                h.pre_idx += offset
            if h.pre_outcome_idx is not None:
                h.pre_outcome_idx += offset
            # 分档预测点同理（2026-11-29）：漏了会整体左移 offset 根 ——
            # 实测 sz.000001 日线 2006 年的圆弧底，60° 档被画到 2000-10-10。
            for t in getattr(h, "pre_tiers", None) or []:
                if t.get("pre_idx") is not None:
                    t["pre_idx"] += offset
                if t.get("pre_outcome_idx") is not None:
                    t["pre_outcome_idx"] += offset
    return _dedup(hits)


def hit_to_row(hit: PatternHit, code: str, kl_type: str, autype: str, candles) -> tuple:
    """PatternHit → pattern_signal 行（只落稳定字段，detail 存关键点/量比，不落文案）。"""
    import json

    ci = hit.breakout.confirm_idx
    # 行锚定 K 线：确认了用确认 K 线；未确认但有预测点（pending 行）用**预测
    # K 线**—— 此前统一兜底 candles[-1] 会把这类行钉在末根上（confirm_time=
    # 最新一天、vr=0.0、结构区间却在数年前的「幽灵行」，正是 11-28 修掉的
    # 问题），预测行的语义事件就是预测点本身。
    if ci is not None and 0 <= ci < len(candles):
        anchor = candles[ci]
    elif hit.pre_idx is not None and 0 <= hit.pre_idx < len(candles):
        anchor = candles[hit.pre_idx]
    else:
        anchor = candles[-1]
    confirm_klu = anchor
    detail = {
        "key_points": hit.key_points,
        "struct_begin_idx": hit.struct_begin_idx,
        "struct_end_idx": hit.struct_end_idx,
        "volume_ratio": hit.breakout.volume_ratio,
        "retest": hit.breakout.retest,
        "features": {k: v for k, v in hit.features.items() if isinstance(v, (int, float, bool, str, list))},
        # pending 行标志（2026-11-29）：False = 未确认、仅有预测点的行，此时
        # confirm_time_key / price 落的是**预测 K 线**的锚定值。读取侧（列表页）
        # 用它区分「已确认形态」与「预测中候选」，前端列表可给出不同徽标。
        # 存量行缺该键 = 已确认（本变更前的行全部是确认行）。
        "confirmed": bool(hit.breakout.confirmed and hit.breakout.confirm_idx is not None),
    }
    # 预测三态（XXX-预）：只在产出预测点后落库，未产出保持旧行语义（键缺失
    # = 本变更前的存量行 / 该形态无可预测窗口，读取侧显示「无预测」不猜）
    if hit.pre_idx is not None:
        pi = hit.pre_idx
        pre_klu = candles[pi] if 0 <= pi < len(candles) else candles[-1]
        oi = hit.pre_outcome_idx
        out_klu = candles[oi] if (oi is not None and 0 <= oi < len(candles)) else None
        detail["predict"] = {
            "pre_idx": pi,
            "pre_time_key": _klu_time_key(pre_klu),
            "pre_date": pre_klu.time.toDateStr("-"),
            "pre_price": hit.pre_price,
            # 目标位（趋势/跌破参考价）：结构类=颈线下沿、蜡烛类=形态日最低价。
            # 前端画竖向目标线要用它——不能用 ref_line_high/low 反推
            # （蜡烛类的 ref_line 是前阳实体上下沿，差一整段实体高度）。
            "pre_ref_price": (hit.pre_ref_price
                              if hit.pre_ref_price is not None
                              else float(min(hit.ref_line))),
            "pre_score": hit.pre_score,
            "pre_qual": hit.pre_qual,
            "outcome": hit.pre_outcome,
            "outcome_time_key": _klu_time_key(out_klu) if out_klu is not None else None,
            "evidence": hit.pre_evidence,
        }
        # 圆弧底分档预测（2026-11-29）：每档一条独立记录，含自己的预测 K 线、
        # 分数、三态。非圆弧底形态该键不出现（读取侧按单预测点处理）。
        if hit.pre_tiers:
            tiers = []
            for t in hit.pre_tiers:
                ti = t.get("pre_idx")
                if ti is None or not (0 <= ti < len(candles)):
                    continue
                toi = t.get("pre_outcome_idx")
                tiers.append({
                    "tier": t.get("tier"),
                    "pre_idx": ti,
                    "pre_time_key": _klu_time_key(candles[ti]),
                    "pre_date": candles[ti].time.toDateStr("-"),
                    "pre_price": t.get("pre_price"),
                    "pre_score": t.get("pre_score"),
                    "pre_qual": t.get("pre_qual"),
                    "outcome": t.get("pre_outcome"),
                    "outcome_time_key": (_klu_time_key(candles[toi])
                                         if toi is not None and 0 <= toi < len(candles)
                                         else None),
                    "evidence": t.get("pre_evidence") or {},
                })
            if tiers:
                detail["predict"]["tiers"] = tiers
    return (
        hit.pattern_type,
        confirm_klu.time.toDateStr("-"),
        _klu_time_key(confirm_klu),
        float(confirm_klu.close),
        float(max(hit.ref_line)),
        float(min(hit.ref_line)),
        hit.score,
        hit.qual,
        bool(hit.breakout.invalidated),
        hit.veto,
        json.dumps(detail, ensure_ascii=False),
        hit.direction,
    )


def run_pattern_detection(chan, kl_type: str) -> List[tuple]:
    """增量引擎入口（design D8）：批量最终化后对单级别全量检测，返回落库行。

    买向与卖向命中都返回（direction 列区分，design D1 同表共存）；
    买向行为与 chan-pattern-buy-signal 时期完全一致。
    """
    kl = chan[kl_type]
    hits = run_detection(kl.bi_list, kl)
    candles = _klus(kl)
    # 未确认的候选不落库（与 serializer._serialize_pattern 的过滤同口径，
    # spec：确认信号才提示）。此前未过滤时，confirm_idx=None 的候选经
    # hit_to_row 的 candles[-1] 兜底被钉在末根 K 线上落库 —— 表现为
    # confirm_time=最新一天、vr=0.0、结构区间却是数年前的幽灵行。
    #
    # 例外（2026-11-29 用户确认）：**有预测点的候选放行落库** —— pending
    # 三态「预测中」只存在于形态尚未确认的候选上（确认后 outcome 已收敛为
    # confirmed/failed），不放行则「预测标识点」永远落不了库、上不了图。
    # 幽灵行问题由 hit_to_row 的锚定策略解决（未确认行锚在预测 K 线）。
    #
    # 低分过滤（2026-12-01 买点验证报告结论）：已确认但置信分 < 45 的信号
    # 不落库 —— 验证显示该段 20 根胜率 21%，低于随机买入基线，对用户是
    # 负信息。45 = PREDICT_PARAMS["score_min"] 的确认侧对偶值，取整分段
    # 与前端「弱信号」标识（45-59）口径一致。
    hits = [h for h in hits
            if ((h.breakout.confirmed and h.breakout.confirm_idx is not None
                 and (h.score or 0) >= _MIN_DISPLAY_SCORE)
                or (h.pre_idx is not None and not h.breakout.invalidated))]
    return [hit_to_row(h, chan.code, kl_type, getattr(chan, "autype", "QFQ"), candles) for h in hits]
