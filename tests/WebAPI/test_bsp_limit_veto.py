# -*- coding: utf-8 -*-
"""涨跌停封板否决（bsp_grade / incremental_engine / serializer）单元测试。"""

from __future__ import annotations

from types import SimpleNamespace

from ChanAnalyse.Common.CEnum import BSP_TYPE, KL_TYPE
from WebAPI import bsp_grade, incremental_engine, serializer


class _FakeTime:
    def __init__(self, date_str: str, time_str: str, ts: int = 1797600000):
        self._d = date_str
        self._t = time_str
        self.ts = ts
        parts = date_str.split("-")
        self.year = int(parts[0])
        self.month = int(parts[1])
        self.day = int(parts[2])
        if " " in time_str:
            hh, mm = time_str.split(" ", 1)[1].split(":")[:2]
            self.hour, self.minute, self.second = int(hh), int(mm), 0
        else:
            self.hour, self.minute, self.second = 0, 0, 0

    def toDateStr(self, sep: str = "-") -> str:
        return self._d.replace("-", sep)

    def __str__(self) -> str:
        return self._t


class _FakeKlu:
    def __init__(self, idx: int, close: float, date_str: str, time_str: str, low: float | None = None, high: float | None = None):
        self.idx = idx
        self.close = close
        self.low = close if low is None else low
        self.high = close if high is None else high
        self.time = _FakeTime(date_str, time_str)


class _FakeKlList:
    def __init__(self, klus):
        self._klus = klus
        self.bi_list = []

    def klu_iter(self):
        return iter(self._klus)


def test_is_bsp_at_limit_boards_and_index_bypass():
    # 主板 10%：福星股份 sz.000926 连续跌停 1.24 -> 1.12, 0.96 -> 0.86
    assert bsp_grade.is_bsp_at_limit("sz.000926", SimpleNamespace(close=1.12), 1.24, is_buy=True) is True
    assert bsp_grade.is_bsp_at_limit("sz.000926", SimpleNamespace(close=0.86), 0.96, is_buy=True) is True
    assert bsp_grade.is_bsp_at_limit("sz.000926", SimpleNamespace(close=0.88), 0.96, is_buy=True) is False
    # 主板涨停卖点
    assert bsp_grade.is_bsp_at_limit("sz.000926", SimpleNamespace(close=11.00), 10.00, is_buy=False) is True
    assert bsp_grade.is_bsp_at_limit("sz.000926", SimpleNamespace(close=10.80), 10.00, is_buy=False) is False
    # 创业板/科创板 20%
    assert bsp_grade.is_bsp_at_limit("sz.300750", SimpleNamespace(close=9.00), 10.00, is_buy=True) is False
    assert bsp_grade.is_bsp_at_limit("sz.300750", SimpleNamespace(close=8.00), 10.00, is_buy=True) is True
    assert bsp_grade.is_bsp_at_limit("sh.688187", SimpleNamespace(close=12.00), 10.00, is_buy=False) is True
    # 北交所 30%
    assert bsp_grade.is_bsp_at_limit("bj.430047", SimpleNamespace(close=7.00), 10.00, is_buy=True) is True
    assert bsp_grade.is_bsp_at_limit("bj.430047", SimpleNamespace(close=8.00), 10.00, is_buy=True) is False
    # ST 5%
    assert bsp_grade.is_bsp_at_limit("sz.000001", SimpleNamespace(close=9.50), 10.00, is_buy=True, name="*ST样例") is True
    # 指数跳过
    assert bsp_grade.is_bsp_at_limit("sh.000001", SimpleNamespace(close=2500.0), 3000.0, is_buy=True) is False


def test_build_prev_close_map_day_minute_and_week():
    day_klus = [
        _FakeKlu(0, 1.07, "2026-12-16", "2026/12/16"),
        _FakeKlu(1, 0.96, "2026-12-17", "2026/12/17"),
        _FakeKlu(2, 0.86, "2026-12-18", "2026/12/18"),
    ]
    day_map = bsp_grade.build_prev_close_map(_FakeKlList(day_klus), KL_TYPE.K_DAY)
    assert day_map == {1: 1.07, 2: 0.96}

    min_klus = [
        _FakeKlu(0, 1.08, "2026-12-16", "2026/12/16 14:30"),
        _FakeKlu(1, 1.07, "2026-12-16", "2026/12/16 15:00"),
        _FakeKlu(2, 0.96, "2026-12-17", "2026/12/17 10:00"),
        _FakeKlu(3, 0.96, "2026-12-17", "2026/12/17 15:00"),
        _FakeKlu(4, 0.86, "2026-12-18", "2026/12/18 10:00"),
    ]
    min_map = bsp_grade.build_prev_close_map(_FakeKlList(min_klus), KL_TYPE.K_30M)
    assert min_map == {2: 1.07, 3: 1.07, 4: 0.96}

    # 周线不适用单日涨跌停
    assert bsp_grade.build_prev_close_map(_FakeKlList(day_klus), KL_TYPE.K_WEEK) == {}


def test_apply_limit_veto_unconfirmed_vs_confirmed():
    base_grade = {"score": 79, "grade": "较强", "advice": "结构成立，等最后确认再动手", "blocked_by": None, "confirmed": False}
    # 未确认买点跌停 → 封顶 25、撤销 ·介
    g, hit, method, level = bsp_grade.apply_limit_veto(
        base_grade, True, "qjt", 1, is_buy=True, is_sure=False, at_limit=True
    )
    assert g["score"] == bsp_grade.LIMIT_VETO_SCORE_CAP
    assert g["grade"] == "偏弱"
    assert "跌停封板" in g["blocked_by"]
    assert (hit, method, level) == (False, None, 0)

    # 未确认卖点涨停 → 封顶 25、撤销 ·介
    g_s, hit_s, method_s, level_s = bsp_grade.apply_limit_veto(
        base_grade, True, "qjt", 1, is_buy=False, is_sure=False, at_limit=True
    )
    assert g_s["score"] == bsp_grade.LIMIT_VETO_SCORE_CAP
    assert "涨停封板" in g_s["blocked_by"]
    assert (hit_s, method_s, level_s) == (False, None, 0)

    # 已确认买卖点不受封板否决影响
    g_ok, hit_ok, method_ok, level_ok = bsp_grade.apply_limit_veto(
        {"score": 100, "grade": "很强", "confirmed": True},
        True, "qjt", 1, is_buy=True, is_sure=True, at_limit=True,
    )
    assert g_ok["score"] == 100
    assert (hit_ok, method_ok, level_ok) == (True, "qjt", 1)


def test_serialize_bsp_and_extract_rows_apply_limit_veto(monkeypatch):
    klu_prev = _FakeKlu(0, 0.96, "2026-12-17", "2026/12/17")
    klu_curr = _FakeKlu(1, 0.86, "2026-12-18", "2026/12/18")
    bi = SimpleNamespace(get_end_klu=lambda: klu_curr, is_sure=False)
    bsp = SimpleNamespace(
        klu=klu_curr,
        bi=bi,
        is_buy=True,
        type=[BSP_TYPE.T1],
        primary_type=BSP_TYPE.T1,
        features={
            "bsp1_standard_reason": None,
            "entry_hit": True,
            "entry_method": "qjt",
            "entry_level": 1,
        },
    )
    bs_lst = SimpleNamespace(
        last_sure_pos=0,
        config=SimpleNamespace(GetBSConfig=lambda is_buy: None),
        getSortedBspList=lambda: [bsp],
    )
    kl_list = _FakeKlList([klu_prev, klu_curr])
    kl_list.bs_point_lst = bs_lst

    # 1) serializer 路径
    monkeypatch.setattr("WebAPI.bsp_ladder.cal_ladder", lambda *a, **kw: "L2|L2-3")
    monkeypatch.setattr("WebAPI.bsp_sure.bsp_is_sure", lambda *a, **kw: False)
    ser = serializer._serialize_bsp(bs_lst, kl_list=kl_list, kl_type=KL_TYPE.K_DAY, code="sz.000926")
    assert len(ser) == 1
    assert ser[0]["entry"] is False
    assert ser[0]["entry_method"] is None
    assert ser[0]["grade"]["score"] <= bsp_grade.LIMIT_VETO_SCORE_CAP
    assert "跌停封板" in ser[0]["grade"]["blocked_by"]

    # 2) incremental_engine._extract_bsp_rows 路径
    from ChanAnalyse.BuySellPoint import BSPointList as bsp_mod

    monkeypatch.setattr(bsp_mod, "entry_point_result", lambda *a, **kw: (True, "qjt", 1))
    monkeypatch.setattr(incremental_engine, "cal_ladder", lambda *a, **kw: "L2|L2-3")
    monkeypatch.setattr(incremental_engine, "bsp_is_sure", lambda *a, **kw: False)
    monkeypatch.setattr(incremental_engine, "_context_columns_live", lambda *a, **kw: (None, None))
    fake_chan = {KL_TYPE.K_DAY: kl_list}
    rows = incremental_engine._extract_bsp_rows(fake_chan, KL_TYPE.K_DAY, sub_result=None, code="sz.000926")
    assert len(rows) == 1
    # tuple index: 7=entry_point, 8=entry_method, 9=entry_level, 10=grade_score, 11=grade_qual
    assert rows[0][7] is False
    assert rows[0][8] is None
    assert rows[0][9] == 0
    assert rows[0][10] <= bsp_grade.LIMIT_VETO_SCORE_CAP
    assert rows[0][11] == "偏弱"
