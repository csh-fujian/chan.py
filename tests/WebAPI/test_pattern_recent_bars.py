# -*- coding: utf-8 -*-
"""Kline 页面形态检测最近 N=500 根窗口截断与坐标回填单元测试。"""

from __future__ import annotations

import inspect
from datetime import date, timedelta
from types import SimpleNamespace

import pytest

from WebAPI.pattern_detector import _klus, run_detection
from WebAPI.serializer import PATTERN_RECENT_BARS, _serialize_pattern


class _FakeTime:
    def __init__(self, d: date):
        self.year = d.year
        self.month = d.month
        self.day = d.day
        self._s = d.strftime("%Y-%m-%d")

    def toDateStr(self, sep: str = "-") -> str:
        return self._s.replace("-", sep)

    def toTimeStr(self, sep: str = ":") -> str:
        return f"00{sep}00{sep}00"

    def __str__(self) -> str:
        return f"{self._s} 00:00:00"


class _FakeBar:
    def __init__(self, idx: int, d: date, o: float, h: float, lo: float, c: float, v: float = 1000.0):
        self.idx = idx
        self.time = _FakeTime(d)
        self.open = o
        self.high = h
        self.low = lo
        self.close = c
        self.trade_info = SimpleNamespace(metric={"volume": v})

    def set_idx(self, idx: int) -> None:
        self.idx = idx


class _FakeBi:
    def __init__(self, b_bar: _FakeBar, e_bar: _FakeBar, up: bool):
        self._b = b_bar
        self._e = e_bar
        self._up = up

    def is_up(self) -> bool:
        return self._up

    def get_begin_val(self) -> float:
        return self._b.low if self._up else self._b.high

    def get_end_val(self) -> float:
        return self._e.high if self._up else self._e.low

    def get_begin_klu(self) -> _FakeBar:
        return self._b

    def get_end_klu(self) -> _FakeBar:
        return self._e


class _FakeKL:
    def __init__(self, bars: list[_FakeBar], bi_list: list[_FakeBi] | None = None):
        self._bars = bars
        self.bi_list = bi_list if bi_list is not None else []

    def __iter__(self):
        return iter(self._bars)


def _append_rally_and_dark_cloud(bars: list[_FakeBar], start_date: date) -> int:
    """在 bars 末尾追加一段上涨 + 放量乌云盖顶，返回信号确认 bar 下标。"""
    idx = len(bars)
    for k in range(30):
        p = 10.0 + k * 0.1
        bars.append(_FakeBar(idx + k, start_date + timedelta(days=idx + k), p - 0.05, p + 0.08, p - 0.08, p, 1000.0))
    idx = len(bars)
    bars.append(_FakeBar(idx, start_date + timedelta(days=idx), 12.9, 13.2, 12.8, 13.1, 1000.0))
    idx += 1
    bars.append(_FakeBar(idx, start_date + timedelta(days=idx), 13.25, 13.3, 12.2, 12.3, 3000.0))
    return idx


def _build_flat_bars(n: int, start_date: date, price: float = 10.0, offset: int = 0) -> list[_FakeBar]:
    return [
        _FakeBar(
            offset + k,
            start_date + timedelta(days=offset + k),
            price,
            price + 0.01,
            price - 0.01,
            price,
            1000.0,
        )
        for k in range(n)
    ]


def test_defaults_and_signature_contract():
    assert PATTERN_RECENT_BARS == 500
    assert inspect.signature(run_detection).parameters["recent_bars"].default is None
    assert inspect.signature(_serialize_pattern).parameters["recent_bars"].default == 500


def test_serialize_pattern_passes_default_recent_bars(monkeypatch):
    import WebAPI.pattern_detector as pd

    captured = {}

    def _fake_run_detection(bi_list, kl, *, predict=True, recent_bars=None):
        captured["recent_bars"] = recent_bars
        return []

    monkeypatch.setattr(pd, "run_detection", _fake_run_detection)
    bars = _build_flat_bars(30, date(2020, 1, 1))
    kl = _FakeKL(bars)
    assert _serialize_pattern(kl) == []
    assert captured["recent_bars"] == 500


def test_recent_bars_truncates_and_backfills_indices():
    start = date(2020, 1, 1)
    bars: list[_FakeBar] = []
    # 头部（< 200）放一个顶部形态
    bars.extend(_build_flat_bars(50, start))
    head_sig_idx = _append_rally_and_dark_cloud(bars, start)
    # 中间平盘凑到总长 > 1100
    bars.extend(_build_flat_bars(1050, start, price=12.3, offset=len(bars)))
    # 尾部（最后 200 根内）放另一个顶部形态
    tail_sig_idx = _append_rally_and_dark_cloud(bars, start)
    bars.extend(_build_flat_bars(20, start, price=12.0, offset=len(bars)))

    total = len(bars)
    assert total > 1100
    assert head_sig_idx < 200
    assert tail_sig_idx >= total - 500

    kl = _FakeKL(bars)
    full_hits = run_detection(kl.bi_list, kl)
    recent_hits = run_detection(kl.bi_list, kl, recent_bars=500)

    # 全量应同时看到头部和尾部信号
    full_tail = [h for h in full_hits if h.direction == "sell" and h.breakout.confirm_idx == tail_sig_idx]
    full_head = [h for h in full_hits if h.direction == "sell" and h.breakout.confirm_idx == head_sig_idx]
    assert full_head, "全量检测应命中头部形态"
    assert full_tail, "全量检测应命中尾部形态"

    # recent_bars=500 仅保留尾部窗口内信号，且全部索引已回填到全量坐标系
    assert recent_hits, "recent_bars=500 应命中尾部形态"
    window_lo = total - 500
    for h in recent_hits:
        assert window_lo <= h.struct_begin_idx < total
        assert window_lo <= h.struct_end_idx < total
        if h.breakout.confirm_idx is not None:
            assert window_lo <= h.breakout.confirm_idx < total
        for kp in h.key_points:
            if isinstance(kp.get("idx"), int):
                assert window_lo <= kp["idx"] < total
        if h.pre_idx is not None:
            assert window_lo <= h.pre_idx < total
        if h.pre_outcome_idx is not None:
            assert window_lo <= h.pre_outcome_idx < total

    recent_tail = [h for h in recent_hits if h.direction == "sell" and h.breakout.confirm_idx == tail_sig_idx]
    assert recent_tail, f"尾部确认坐标应精确回填为 {tail_sig_idx}"
    assert not [h for h in recent_hits if h.breakout.confirm_idx == head_sig_idx]

    # klu.idx 不应被污染
    assert [b.idx for b in bars] == list(range(total))


def test_early_bi_endpoints_do_not_leak_into_recent_window():
    """回归测试：offset > len(candles) 时，[0, 500) 的旧笔端点不得泄漏进尾部窗口。"""
    start = date(2020, 1, 1)
    total = 1200
    bars = _build_flat_bars(total, start, price=10.0)

    # 在 [20, 120] 构造一组足够清晰的 W 底价格与笔端点（原始 idx 全部 < 500）
    for k in range(20, 41):
        p = 10.0 - 3.0 * (k - 20) / 20.0
        bars[k].open = bars[k].close = p
        bars[k].high = p * 1.01
        bars[k].low = p * 0.99
    for k in range(41, 56):
        p = 7.0 + 1.5 * (k - 40) / 15.0
        bars[k].open = bars[k].close = p
        bars[k].high = p * 1.01
        bars[k].low = p * 0.99
    for k in range(56, 70):
        p = 8.5 - 1.4 * (k - 55) / 14.0
        bars[k].open = bars[k].close = p
        bars[k].high = p * 1.01
        bars[k].low = p * 0.99
    for k in range(70, 86):
        p = 7.1 + 2.9 * (k - 69) / 15.0
        bars[k].open = bars[k].close = p
        bars[k].high = p * 1.01
        bars[k].low = p * 0.99
        bars[k].trade_info.metric["volume"] = 3000.0

    bis = [
        _FakeBi(bars[20], bars[40], up=False),
        _FakeBi(bars[40], bars[55], up=True),
        _FakeBi(bars[55], bars[69], up=False),
        _FakeBi(bars[69], bars[85], up=True),
    ]
    kl = _FakeKL(bars, bi_list=bis)

    recent_hits = run_detection(kl.bi_list, kl, recent_bars=500)
    assert recent_hits == [], f"尾部完全平盘且旧端点在 [0, 500)，不应泄漏命中：{recent_hits}"
    assert [b.idx for b in bars] == list(range(total))


def test_real_duckdb_parity_with_full_detection():
    from ChanAnalyse.Common.CEnum import KL_TYPE
    from ChanAnalyse.DataAPI.KLineStore import DEFAULT_DB_PATH, path_available
    from WebAPI.chan_service import _compute_chan, _resolve_data_src, kline_available

    if not path_available(DEFAULT_DB_PATH):
        pytest.skip("DuckDB 不存在，跳过真实数据一致性测试")
    ok, bar_cnt = kline_available("sz.000001", KL_TYPE.K_DAY, min_bars=200)
    if not ok or bar_cnt < 200:
        pytest.skip(f"sz.000001 日线数据不足（{bar_cnt} 行），跳过真实数据一致性测试")

    chan = _compute_chan("sz.000001", KL_TYPE.K_DAY, _resolve_data_src("1d"))
    kl_list = chan[KL_TYPE.K_DAY]
    candles = _klus(kl_list)
    n = len(candles)
    orig_idxs = [c.idx for c in candles]

    items = _serialize_pattern(kl_list)
    assert [c.idx for c in candles] == orig_idxs, "_serialize_pattern 不得污染 klu.idx"

    window_lo = max(0, n - PATTERN_RECENT_BARS)
    for it in items:
        assert it["struct_begin_idx"] >= window_lo
        assert it["confirm_idx"] >= window_lo
        assert it["confirm_time"] == candles[it["confirm_idx"]].time.toDateStr("-")

    # 与全量 run_detection 在尾部安全区（struct_begin_idx & confirm_idx >= n - 250）对比
    safe_lo = max(0, n - 250)
    full_hits = run_detection(kl_list.bi_list, kl_list)
    full_safe = {
        (h.pattern_type, h.direction, h.breakout.confirm_idx, h.score)
        for h in full_hits
        if h.breakout.confirmed
        and h.breakout.confirm_idx is not None
        and (h.score or 0) >= 45
        and h.pre_outcome != "failed"
        and h.struct_begin_idx >= safe_lo
        and h.breakout.confirm_idx >= safe_lo
    }
    recent_safe = {
        (it["type"], it["direction"], it["confirm_idx"], it["score"])
        for it in items
        if it["confirmed"]
        and it["struct_begin_idx"] >= safe_lo
        and it["confirm_idx"] >= safe_lo
    }
    assert recent_safe == full_safe
