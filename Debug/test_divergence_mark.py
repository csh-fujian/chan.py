# -*- coding: utf-8 -*-
"""chan-recent-divergence-mark 任务 1.1 验证：背驰判定辅助函数四分支单测。

mock CBi 序列（不跑完整 CChan，只验证判定逻辑）：
  1. 正常判定（背驰成立 / 不成立）
  2. inf 阈值 → None
  3. 力度不可比（前值为 0 / 缺失）→ None
  4. 多指标 AND（一项不背驰 → False）
  5. 段级量能类回退 peak（不抛 unsupport macd_algo）
"""
import sys
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from ChanAnalyse.Common.CEnum import MACD_ALGO  # noqa: E402
from WebAPI.serializer import cal_last_divergence  # noqa: E402


class FakeBi:
    """最小 CBi 桩：方向 + cal_macd_metric 查表。"""

    def __init__(self, is_down, metrics):
        self._down = is_down
        self._metrics = metrics  # {MACD_ALGO: value}

    def is_down(self):
        return self._down

    def cal_macd_metric(self, algo, is_reverse):
        return self._metrics.get(algo)


class FakeSeg(FakeBi):
    """段桩：带 start_bi 属性（is_seg 判定依据）。"""

    def __init__(self, is_down, metrics):
        super().__init__(is_down, metrics)
        self.start_bi = SimpleNamespace()


class FakeConf:
    def __init__(self, rate, algos):
        self.divergence_rate = rate
        self.macd_algos = algos


def test_normal():
    # 序列 UP, DOWN, UP；末尾 UP 力度 5 vs 相邻同向前一 UP（items[-3]）力度 10
    # → 5 <= 0.9*10 背驰。注意中间 DOWN 笔的力度不参与比较。
    lst = [FakeBi(False, {MACD_ALGO.PEAK: 10}),
           FakeBi(True, {MACD_ALGO.PEAK: 999}),  # 中间反向笔，力度应被忽略
           FakeBi(False, {MACD_ALGO.PEAK: 5})]
    assert cal_last_divergence(lst, FakeConf(0.9, [MACD_ALGO.PEAK])) is True
    # 力度 9.5 > 0.9*10 → 不背驰
    lst[2]._metrics[MACD_ALGO.PEAK] = 9.5
    assert cal_last_divergence(lst, FakeConf(0.9, [MACD_ALGO.PEAK])) is False
    # 阈值 1.0：5 <= 10 背驰
    lst[2]._metrics[MACD_ALGO.PEAK] = 5
    assert cal_last_divergence(lst, FakeConf(1.0, [MACD_ALGO.PEAK])) is True
    print("[OK] 正常判定")


def test_inf():
    lst = [FakeBi(False, {MACD_ALGO.PEAK: 10}),
           FakeBi(True, {MACD_ALGO.PEAK: 8}),
           FakeBi(False, {MACD_ALGO.PEAK: 5})]
    assert cal_last_divergence(lst, FakeConf(float("inf"), [MACD_ALGO.PEAK])) is None
    print("[OK] inf 阈值 → None")


def test_incomparable():
    # 前值 0 → None
    lst = [FakeBi(False, {MACD_ALGO.PEAK: 0}),
           FakeBi(True, {MACD_ALGO.PEAK: 8}),
           FakeBi(False, {MACD_ALGO.PEAK: 5})]
    assert cal_last_divergence(lst, FakeConf(0.9, [MACD_ALGO.PEAK])) is None
    # 缺失 → None
    lst[0]._metrics.pop(MACD_ALGO.PEAK)
    assert cal_last_divergence(lst, FakeConf(0.9, [MACD_ALGO.PEAK])) is None
    # 负力度（如 DIF 零轴下）→ None
    lst[0]._metrics[MACD_ALGO.PEAK] = -3
    assert cal_last_divergence(lst, FakeConf(0.9, [MACD_ALGO.PEAK])) is None
    # 不足 3 条 → None
    assert cal_last_divergence(lst[:2], FakeConf(0.9, [MACD_ALGO.PEAK])) is None
    # 同向相邻异常形态（末尾与 items[-3] 不同向）→ None
    bad = [FakeBi(False, {}), FakeBi(False, {}), FakeBi(True, {})]
    assert cal_last_divergence(bad, FakeConf(0.9, [MACD_ALGO.PEAK])) is None
    print("[OK] 不可比 → None")


def test_and():
    # 两指标都背驰 → True；一项不背驰 → False
    m_all = {MACD_ALGO.PEAK: 5, MACD_ALGO.SLOPE: 4}
    m_prev = {MACD_ALGO.PEAK: 10, MACD_ALGO.SLOPE: 8}
    lst = [FakeBi(False, dict(m_prev)),
           FakeBi(True, dict(m_prev)),
           FakeBi(False, dict(m_all))]
    assert cal_last_divergence(lst, FakeConf(0.9, [MACD_ALGO.PEAK, MACD_ALGO.SLOPE])) is True
    lst[2]._metrics[MACD_ALGO.SLOPE] = 7.5  # 7.5 > 0.9*8 不背驰
    assert cal_last_divergence(lst, FakeConf(0.9, [MACD_ALGO.PEAK, MACD_ALGO.SLOPE])) is False
    print("[OK] 多指标 AND")


class FakePriceBi(FakeBi):
    """带价格端点、中枢引用与确认状态的 CBi 桩。"""

    def __init__(self, is_down, begin_val, end_val, metrics, is_sure=True):
        super().__init__(is_down, metrics)
        self._begin_val = begin_val
        self._end_val = end_val
        self.is_sure = is_sure

    def get_begin_val(self):
        return self._begin_val

    def get_end_val(self):
        return self._end_val


def test_seg_fallback():
    # 段级量能类 VOLUMN：桩不实现它 → 回退 PEAK（不抛异常）
    m = {MACD_ALGO.VOLUMN: 999, MACD_ALGO.PEAK: 5}
    lst = [FakeSeg(False, {MACD_ALGO.PEAK: 10}),
           FakeSeg(True, {MACD_ALGO.PEAK: 8}),
           FakeSeg(False, m)]
    # VOLUMN 桩返回 999（证明走的是回退：如果直接用 VOLUMN 会判 999>9 不背驰）
    assert cal_last_divergence(lst, FakeConf(0.9, [MACD_ALGO.VOLUMN])) is True
    print("[OK] 段级量能回退 peak")


def test_price_extremum_and_structure():
    # 底背驰未创新低 → False（模拟 sh.600410 30m/60m: 30.11->20.78 vs 18.40->15.59）
    no_new_low = [
        FakePriceBi(True, 18.40, 15.59, {MACD_ALGO.FULL_AREA: 1.85}),
        FakePriceBi(False, 15.59, 30.11, {}),
        FakePriceBi(True, 30.11, 20.78, {MACD_ALGO.FULL_AREA: 0.50}),
    ]
    assert cal_last_divergence(no_new_low, FakeConf(0.9, [MACD_ALGO.FULL_AREA])) is False
    # inf 配置优先级高于价格结构校验 → 仍返回 None
    assert cal_last_divergence(no_new_low, FakeConf(float("inf"), [MACD_ALGO.FULL_AREA])) is None

    # 顶背驰未创新高 → False
    no_new_high = [
        FakePriceBi(False, 10.0, 15.0, {MACD_ALGO.FULL_AREA: 5.0}),
        FakePriceBi(True, 15.0, 12.0, {}),
        FakePriceBi(False, 12.0, 14.5, {MACD_ALGO.FULL_AREA: 2.0}),
    ]
    assert cal_last_divergence(no_new_high, FakeConf(0.9, [MACD_ALGO.FULL_AREA])) is False

    # 三笔结构破坏（下降笔起点 >= 前下降笔起点）→ False
    broken_struct = [
        FakePriceBi(True, 18.0, 15.0, {MACD_ALGO.FULL_AREA: 5.0}),
        FakePriceBi(False, 15.0, 19.0, {}),
        FakePriceBi(True, 19.0, 14.5, {MACD_ALGO.FULL_AREA: 2.0}),
    ]
    assert cal_last_divergence(broken_struct, FakeConf(0.9, [MACD_ALGO.FULL_AREA])) is False

    # 合法底背驰（创新低 + 起点更低 + 力度缩小）→ True
    valid_bottom = [
        FakePriceBi(True, 18.0, 15.0, {MACD_ALGO.FULL_AREA: 5.0}),
        FakePriceBi(False, 15.0, 17.0, {}),
        FakePriceBi(True, 17.0, 14.5, {MACD_ALGO.FULL_AREA: 2.0}),
    ]
    assert cal_last_divergence(valid_bottom, FakeConf(0.9, [MACD_ALGO.FULL_AREA])) is True
    print("[OK] 价格极值与结构校验")


def test_area_remapped_to_full_area():
    # AREA 误报 0.003 vs 1.647，而真实 FULL_AREA 为 24.971 vs 0.257 → 必须按 FULL_AREA 判 False
    lst = [
        FakeBi(True, {MACD_ALGO.AREA: 1.647, MACD_ALGO.FULL_AREA: 0.257}),
        FakeBi(False, {}),
        FakeBi(True, {MACD_ALGO.AREA: 0.003, MACD_ALGO.FULL_AREA: 24.971}),
    ]
    assert cal_last_divergence(lst, FakeConf(0.9, [MACD_ALGO.AREA])) is False
    print("[OK] AREA 自动重映射为 FULL_AREA")


def test_diff_peak_signed_and_zero_axis():
    # 下降笔：prev DIF < 0 且 cur DIF > prev DIF → True
    lst_ok = [
        FakeBi(True, {MACD_ALGO.DIFF_PEAK: -0.96}),
        FakeBi(False, {}),
        FakeBi(True, {MACD_ALGO.DIFF_PEAK: -0.32}),
    ]
    assert cal_last_divergence(lst_ok, FakeConf(0.9, [MACD_ALGO.DIFF_PEAK])) is True
    # 下降笔：DIF 创新低 → False
    lst_new_low = [
        FakeBi(True, {MACD_ALGO.DIFF_PEAK: -0.32}),
        FakeBi(False, {}),
        FakeBi(True, {MACD_ALGO.DIFF_PEAK: -0.96}),
    ]
    assert cal_last_divergence(lst_new_low, FakeConf(0.9, [MACD_ALGO.DIFF_PEAK])) is False
    # 下降笔：prev DIF >= 0（未处零轴下方）→ False
    lst_wrong_side = [
        FakeBi(True, {MACD_ALGO.DIFF_PEAK: 0.38}),
        FakeBi(False, {}),
        FakeBi(True, {MACD_ALGO.DIFF_PEAK: 0.50}),
    ]
    assert cal_last_divergence(lst_wrong_side, FakeConf(0.9, [MACD_ALGO.DIFF_PEAK])) is False
    print("[OK] DIFF_PEAK 有符号比较与零轴校验")


def test_zs_pair_priority():
    # 中枢离开段优先对比 zs.bi_in（力度 10.0）而非 bi[-3]（力度 1.0）
    bi_in = FakePriceBi(True, 20.0, 15.0, {MACD_ALGO.FULL_AREA: 10.0})
    bi_small_in_zs = FakePriceBi(True, 17.0, 15.2, {MACD_ALGO.FULL_AREA: 1.0})
    bi_mid = FakePriceBi(False, 15.2, 16.8, {})
    bi_out = FakePriceBi(True, 16.8, 14.5, {MACD_ALGO.FULL_AREA: 4.0})
    zs = SimpleNamespace(bi_in=bi_in, bi_out=bi_out, low=15.2, high=17.0)
    lst = [bi_in, FakePriceBi(False, 15.0, 17.0, {}), bi_small_in_zs, bi_mid, bi_out]
    # 无 zs_list：对比 bi_small_in_zs(1.0) vs bi_out(4.0) → False
    assert cal_last_divergence(lst, FakeConf(0.9, [MACD_ALGO.FULL_AREA])) is False
    # 有 zs_list：对比 bi_in(10.0) vs bi_out(4.0) 且 14.5 < zs.low(15.2) → True
    assert cal_last_divergence(lst, FakeConf(0.9, [MACD_ALGO.FULL_AREA]), zs_list=[zs]) is True
    print("[OK] 中枢离开段优先对比进入段")


if __name__ == "__main__":
    test_normal()
    test_inf()
    test_incomparable()
    test_and()
    test_seg_fallback()
    test_price_extremum_and_structure()
    test_area_remapped_to_full_area()
    test_diff_peak_signed_and_zero_axis()
    test_zs_pair_priority()
    print("全部通过")
