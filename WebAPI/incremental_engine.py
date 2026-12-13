# -*- coding: utf-8 -*-
"""
买卖点补算引擎 — 方案 C：水位驱动的幂等补算（bsp-page-change design D2/D3/D4）。

职责：
- 首次接入（D3）：DuckDB 全量 K 线 → CChan(trigger_step=True) 全量计算 →
  已确认结构落 chan_structure、买卖点落 bsp_index、pickle 快照落 chan_snapshot。
- 增量续算（D3）：读 chan_snapshot → chan_load_pickle → trigger_load(新 K 线) →
  只算未确认尾部 → 落库并更新快照；快照缺失/损坏/续算异常时回退该股票全量重算。
- 水位补算（D2）：DuckDB max(time_key)（源水位）vs recompute_cursor（处理水位），
  src > cur 才补算，否则跳过——电平触发，任意入口漏发下一次触发自动补上。
- 整套替换写入（D4）：每 (code,kl_type,autype) 事务内 DELETE→INSERT 当前买卖点全集
  → upsert 结构/快照 → 同事务推进 recompute_cursor（游标与数据同生共死）。

入口（均可重入、幂等）：
  - 服务启动 / 定时 tick / 日终调度：见 WebAPI/app.py 的 _bsp_scheduler
  - 手动 API：POST /api/bsp/catch-up（WebAPI/routers/bsp.py）
  - CLI（cron/首次全市场接入/日终兜底）：
        PYTHONPATH=. python -m WebAPI.incremental_engine --catch-up [--codes sz.000001,...]
                                                      [--periods D,60m] [--day 2026-10-01]
                                                      [--limit N] [--force]
        PYTHONPATH=. python -m WebAPI.incremental_engine --eod [--day 2026-10-01]

绝不做的事：不在灌数进程内计算（灌数持 DuckDB 单写锁）；计算侧只读 DuckDB、只写 PG。
周期词表（D1）：bsp_index/chan_structure/chan_snapshot 的 kl_type 存 bsp 词表（D/W/M/60m/30m），
DuckDB 枚举名（K_DAY…）只在 recompute_cursor 与 DuckDB 边界出现，桥接统一走 chan_service。
"""

import argparse
import logging
import os
import sys
import tempfile
from datetime import date, datetime, timedelta
from typing import Any, Optional

import psycopg2

from ChanAnalyse.Chan import CChan
from ChanAnalyse.ChanConfig import CChanConfig
from ChanAnalyse.Common.CEnum import AUTYPE, KL_TYPE, autype_for
from ChanAnalyse.DataAPI.DuckDBAPI import CDuckDB
from ChanAnalyse.DataAPI import sector_code
from ChanAnalyse.DataAPI.KLineStore import KLineStore, ctime_to_str
from ChanAnalyse.DataAPI.RecomputeCursor import RecomputeCursor

from .bsp_store import get_snapshot, get_snapshot_fingerprint, persist_full_set
from .bsp_context import compute_context_score
from .bsp_grade import grade_from_feature
from .bsp_ladder import cal_ladder
from .bsp_sure import bsp_is_sure
from .chan_service import period_of_db_name, resolve_period, resolve_sub_level
from .config import DUCKDB_PATH, PG_DSN
from .config_fingerprint import config_fingerprint
from .serializer import _serialize_bi, _serialize_seg, _serialize_zs

log = logging.getLogger("incremental_engine")

# ---- 日终完成时刻（进程内存态）----
# 企微收盘推送的「等日终」用它判断当日 EOD 流水线是否已成功；由
# app.py::_bsp_eod_loop 在 run_eod_pipeline 成功后 mark_eod_ok() 写入。
# 仅内存态、不落库：重启后为 None，收盘推送会按水位/截止时间自行兜底。
_last_eod_ok_at: Optional[datetime] = None


def get_last_eod_ok_at() -> Optional[datetime]:
    """最近一次日终流水线成功完成时间（本地 naive datetime）；未跑过为 None。"""
    return _last_eod_ok_at


def mark_eod_ok(dt: Optional[datetime] = None) -> None:
    """记录日终流水线成功完成；测试可注入 dt。"""
    global _last_eod_ok_at
    _last_eod_ok_at = dt or datetime.now()


# 复权口径不再写死：分钟级只有不复权数据，日线及以上前复权——
# 统一由 `CEnum.autype_for(kl_type)` 决定（见 `_default_autype`）。
# 调用方可以显式传 autype（如重算存量 QFQ 键），缺省时按级别解析。


def _default_autype(kl_type) -> str:
    """该级别缺省复权口径（枚举名，如 "NONE"/"QFQ"）。"""
    return autype_for(kl_type).name


# ---- L1 落库开关（bsp-ladder-change design D3 修订）----
# 落库链路是否计算子级别共振（L1）。默认开启——买卖点页读 PG 落库值，
# L1 必须随整套替换写入，与 /api/klines 实时链路同口径。
# 全市场批量场景性能吃紧时可置 0（未确认行统一落 L2，与旧 D3 行为一致）。
BSP_L1_PERSIST = os.environ.get("BSP_L1_PERSIST", "1") not in ("0", "false", "False")


# ----------------------------------------------------------------------
# 词表桥接（D1）
# ----------------------------------------------------------------------

def _period_vocab(period: str) -> tuple[str, Any, str]:
    """任意周期词表 → (canonical, KL_TYPE, kl_type_db)。

    canonical 进 bsp_index/chan_structure/chan_snapshot；kl_type_db（K_DAY…）
    只进 recompute_cursor / DuckDB。
    """
    return resolve_period(period)


# ----------------------------------------------------------------------
# DuckDB 读取（只读，短连接 + 锁重试，见 KLineStore）
# ----------------------------------------------------------------------

def _duckdb_path() -> str:
    return DUCKDB_PATH if os.path.exists(DUCKDB_PATH) else "Data/kl_store.duckdb"


def _load_klus(code: str, kl_type, autype: str, begin: str | None = None):
    """从 DuckDB 读取 CKLine_Unit 列表（升序）。begin 为 time_key 字符串（含）。"""
    api = CDuckDB(code, k_type=kl_type, begin_date=begin, autype=AUTYPE[autype])
    api.db_path = _duckdb_path()
    return list(api.get_kl_data())


def source_watermark(code: str, kl_type_db: str, autype: str | None = None) -> str | None:
    """源水位 = DuckDB max(time_key)。无数据返回 None。

    autype 缺省时按 kl_type_db 解析（分钟级 NONE、日线及以上 QFQ）。
    """
    if autype is None:
        autype = _default_autype(KL_TYPE[kl_type_db])
    with KLineStore(_duckdb_path(), read_only=True) as store:
        return store.max_time_key(code, kl_type_db, autype)


# ----------------------------------------------------------------------
# pickle 快照 <-> BYTEA（复用 CChan.chan_dump_pickle/chan_load_pickle，经临时文件）
# ----------------------------------------------------------------------

def _dump_pickle_bytes(chan: CChan) -> bytes:
    fd, path = tempfile.mkstemp(suffix=".chanpkl")
    os.close(fd)
    try:
        chan.chan_dump_pickle(path)
        with open(path, "rb") as f:
            return f.read()
    finally:
        os.remove(path)


def _load_pickle_chan(data: bytes) -> CChan:
    fd, path = tempfile.mkstemp(suffix=".chanpkl")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        return CChan.chan_load_pickle(path)
    finally:
        os.remove(path)


# ----------------------------------------------------------------------
# 计算（D3：trigger_step=True，全量与续算同一机制）
# ----------------------------------------------------------------------

def _make_chan_config() -> CChanConfig:
    """构造落库链路使用的 CChanConfig。

    单独抽出以便上层计算买卖点配置指纹——指纹必须来自**同一个**配置对象，
    否则指纹校验与实际计算可能用到不同口径。

    口径来源（design D1 三层优先级，由 `chan_config_store.build_conf()` 统一落地）：
        内核默认  →  `bsp_preset` 档位展开  →  用户 overrides（配置抽屉保存）

    本入口只负责叠加自己的运行模式键（`trigger_step=True` 步进模式，
    全量与增量续算同一机制、`kl_data_check=False`）；买卖点与结构参数一律
    来自用户配置。配置变更会导致指纹变化 → `recompute_stock` 自动转全量重算。
    """
    from .chan_config_store import build_conf

    return CChanConfig(build_conf({"trigger_step": True, "kl_data_check": False}))


def _make_chan(code: str, kl_type, autype: str) -> CChan:
    """trigger_step=True 的空 CChan（外部推送模式；构造时不做全量 load）。"""
    return CChan(
        code=code,
        data_src="custom:DuckDBAPI.CDuckDB",
        lv_list=[kl_type],
        config=_make_chan_config(),
        autype=AUTYPE[autype],
    )


def _compute_full(code: str, kl_type, autype: str) -> CChan | None:
    """首次接入/回退路径：全量 K 线一次性 trigger_load 全量计算。"""
    klus = _load_klus(code, kl_type, autype)
    if not klus:
        return None
    chan = _make_chan(code, kl_type, autype)
    chan.trigger_load({kl_type: klus})
    return chan


def _compute_incremental(
    code: str, kl_type, autype: str, cursor: str, snapshot_bytes: bytes
) -> CChan:
    """续算路径：pickle 恢复 → trigger_load(严格晚于 cursor 的新 K 线) → 只算未确认尾部。

    快照损坏/续算异常由调用方捕获并回退全量（D3）。
    """
    chan = _load_pickle_chan(snapshot_bytes)
    new_klus = [k for k in _load_klus(code, kl_type, autype, begin=cursor) if ctime_to_str(k.time) > cursor]
    if new_klus:
        chan.trigger_load({kl_type: new_klus})
    return chan


# ----------------------------------------------------------------------
# 结果抽取
# ----------------------------------------------------------------------

def _ctx_num(value):
    """上下文取数的数值归一：非法/NaN/Inf → None（缺失不写 0）。"""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number or number in (float("inf"), float("-inf")):
        return None
    return number


def _ctx_int(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _ctx_day(value) -> str:
    return str(value or "")[:10]


class _ContextData:
    """一次 ``_extract_bsp_rows`` 的三轴取数缓存（按 code 批量）。

    逐个买卖点取数会为每个点各开一次 DuckDB/PG 连接；同一只股票的几百个
    买卖点会放大成几千次连接。本类在第一次取数时把整段数据各取一次：

    - ``money_flow_daily``：该 code 从最早买卖点前 10 天到最新买卖点的序列；
    - ``sector_daily``：同区间全部板块（算当日强度分位需要全截面）；
    - ``prediction_event``：``sector_mainline`` / ``market_sentiment`` 台账；
    - ``stock_industry`` 的 sector_map 归属与 ``sector_structure`` 结构行。

    每轴独立失败开放：某轴读取异常只让该轴为 ``None``，不影响其余轴。
    """

    STALE_DAYS = 10

    def __init__(self, code: str, dates: list[str]):
        self.code = str(code)
        self.dates = sorted({_ctx_day(day) for day in dates if _ctx_day(day)})
        self.start = self._shift(self.dates[0], -self.STALE_DAYS) if self.dates else ""
        self.end = self.dates[-1] if self.dates else ""
        self._loaded = False
        self._money: list[dict] = []
        self._sector_by_code: dict[str, dict[str, dict]] = {}
        self._sector_by_name: dict[str, dict[str, dict]] = {}
        self._sector_rank: dict[str, dict[str, float]] = {}
        self._mainline: dict[str, dict[str, str]] = {}
        self._sentiment: dict[str, dict] = {}
        self._memberships: list[dict] = []
        self._industries: list[str] = []
        self._structures: dict[tuple[str, str], dict] = {}
        self._structure_tried: set[str] = set()

    @staticmethod
    def _shift(day: str, offset: int) -> str:
        try:
            return (date.fromisoformat(day) + timedelta(days=offset)).isoformat()
        except (TypeError, ValueError):
            return day

    @staticmethod
    def _age_days(day: str, other: str) -> int | None:
        try:
            return (date.fromisoformat(day) - date.fromisoformat(other)).days
        except (TypeError, ValueError):
            return None

    def _load(self) -> None:
        if self._loaded or not self.dates:
            return
        self._loaded = True

        from .signals import kl_reader

        try:
            self._money = kl_reader.money_flow_range(
                self.code, self.start, self.end
            ) or []
        except Exception:
            log.warning("上下文资金序列读取失败（资金轴缺失）: %s", self.code)
            self._money = []

        try:
            rows = kl_reader.sector_daily_range(self.start, self.end) or []
        except Exception:
            log.warning("上下文板块序列读取失败（板块轴缺失）: %s", self.code)
            rows = []
        for row in rows:
            day = _ctx_day(row.get("trade_date"))
            sector_code = str(row.get("sector_code") or "")
            sector_name = str(row.get("sector_name") or "")
            if not day:
                continue
            if sector_code:
                self._sector_by_code.setdefault(sector_code, {})[day] = row
            if sector_name:
                self._sector_by_name.setdefault(sector_name, {})[day] = row
        by_date: dict[str, list[dict]] = {}
        for row in rows:
            day = _ctx_day(row.get("trade_date"))
            if day:
                by_date.setdefault(day, []).append(row)
        self._sector_rank = {
            day: self._rank(day_rows) for day, day_rows in by_date.items()
        }

        try:
            from .stock_store import list_sector_memberships

            self._memberships = (
                list_sector_memberships([self.code], limit=3).get(self.code) or []
            )
        except Exception:
            log.warning("上下文板块归属读取失败（板块轴缺失）: %s", self.code)
            self._memberships = []

        # 没有 sector_map（Phase 2 未同步）时回退 akshare 旧行业名，按
        # sector_daily.sector_name 匹配；两种口径不混用，只做 fallback。
        if not self._memberships:
            try:
                from .bsp_store import get_industries_for_codes

                self._industries = (
                    get_industries_for_codes([self.code], limit=3).get(self.code)
                    or []
                )
            except Exception:
                log.warning("上下文行业名读取失败（板块轴缺失）: %s", self.code)
                self._industries = []

        self._mainline = self._load_mainline()
        self._sentiment = self._load_sentiment()
        self._structures = self._load_structures()

    @staticmethod
    def _rank(rows: list[dict]) -> dict[str, float]:
        def strength(row: dict) -> float:
            net = _ctx_num(row.get("net_inflow"))
            return net if net is not None else (_ctx_num(row.get("change_pct")) or 0.0)

        ordered = [row for row in rows if row.get("sector_code")]
        ordered.sort(key=strength, reverse=True)
        denominator = len(ordered) - 1
        return {
            str(row.get("sector_code")): (
                (index / denominator) if denominator > 0 else 0.0
            )
            for index, row in enumerate(ordered)
        }

    def _events(self, kind: str) -> list[dict]:
        from .predictions import prediction_store

        items: list[dict] = []
        page = 1
        while page <= 20:
            result = prediction_store.list_events(
                kind=kind,
                date_from=self.start,
                date_to=self.end,
                page=page,
                page_size=500,
            ) or {}
            batch = result.get("items") or []
            items.extend(batch)
            total = result.get("total") or 0
            if not batch or len(batch) < 500 or len(items) >= total:
                break
            page += 1
        return items

    def _load_mainline(self) -> dict[str, dict[str, str]]:
        out: dict[str, dict[str, str]] = {}
        try:
            events = self._events("sector_mainline")
        except Exception:
            log.warning("上下文主线台账读取失败（主线缺失）: %s", self.code)
            return out
        for event in events:
            day = _ctx_day(event.get("trade_date"))
            key = str(event.get("target_key") or "")
            if day and key:
                out.setdefault(day, {})[key] = str(event.get("verdict") or "")
        return out

    def _load_sentiment(self) -> dict[str, dict]:
        out: dict[str, dict] = {}
        try:
            events = self._events("market_sentiment")
        except Exception:
            log.warning("上下文情绪台账读取失败（情绪缺失）: %s", self.code)
            return out
        for event in events:
            day = _ctx_day(event.get("trade_date"))
            if day:
                out[day] = event
        return out

    def _load_structures(self) -> dict[tuple[str, str], dict]:
        codes = [
            str(item.get("sector_code"))
            for item in self._memberships
            if item.get("sector_code")
        ]
        if not codes:
            return {}
        try:
            from .sector_structure_store import list_structures

            rows = list_structures(codes, self.start, self.end) or []
        except Exception:
            log.warning("上下文板块结构读取失败（同向轴缺失）: %s", self.code)
            return {}
        out: dict[tuple[str, str], dict] = {}
        for row in rows:
            day = _ctx_day(row.get("trade_date"))
            sector_code = str(row.get("sector_code") or "")
            if not day or not sector_code:
                continue
            key = (sector_code, day)
            current = out.get(key)
            if current is None or (
                row.get("kl_type") == "K_DAY"
                and current.get("kl_type") != "K_DAY"
            ):
                out[key] = row
        return out

    def _money_flow(self, day: str):
        rows = [
            row
            for row in self._money
            if _ctx_day(row.get("trade_date")) <= day
        ]
        if not rows:
            return None
        row = rows[-1]
        row_day = _ctx_day(row.get("trade_date"))
        age = self._age_days(day, row_day)
        if age is None or age > self.STALE_DAYS:
            return None

        main_net = _ctx_num(row.get("main_net_inflow"))
        rate = _ctx_num(row.get("main_net_inflow_rate"))
        streak = _ctx_int(row.get("main_streak_days"))
        if streak is None:
            streak = self._streak(rows)
        retail = _ctx_num(row.get("retail_net_inflow"))
        if main_net is None and rate is None and streak is None and retail is None:
            return None
        return {
            "main_net": main_net,
            # 表内是百分数（11.55 = 11.55%），契约要有符号小数。
            "main_net_ratio": None if rate is None else rate / 100.0,
            "consecutive_days": streak,
            "retail_net": retail,
        }

    @staticmethod
    def _streak(rows: list[dict]) -> int | None:
        net = _ctx_num(rows[-1].get("main_net_inflow"))
        if net is None or net == 0:
            return None
        sign = 1 if net > 0 else -1
        count = 0
        for row in reversed(rows):
            value = _ctx_num(row.get("main_net_inflow"))
            if value is None or value * sign <= 0:
                break
            count += 1
        return sign * count

    def _sector_row(self, sector_code: str, day: str):
        series = self._sector_by_code.get(sector_code) or {}
        eligible = [value for value in series if value <= day]
        if not eligible:
            return None, None
        row_day = max(eligible)
        age = self._age_days(day, row_day)
        if age is None or age > self.STALE_DAYS:
            return None, None
        return series[row_day], row_day

    def _name_row(self, name: str, day: str):
        series = self._sector_by_name.get(name) or {}
        eligible = [value for value in series if value <= day]
        if not eligible:
            return None, None
        row_day = max(eligible)
        age = self._age_days(day, row_day)
        if age is None or age > self.STALE_DAYS:
            return None, None
        return series[row_day], row_day

    def _add_structures(self, rows: list[dict]) -> None:
        for row in rows:
            day = _ctx_day(row.get("trade_date"))
            sector_code = str(row.get("sector_code") or "")
            if not day or not sector_code:
                continue
            key = (sector_code, day)
            current = self._structures.get(key)
            if current is None or (
                row.get("kl_type") == "K_DAY"
                and current.get("kl_type") != "K_DAY"
            ):
                self._structures[key] = row

    def _ensure_sector_structures(self, sector_code: str) -> None:
        # 无论是否查到行都只尝试一次：没有结构表时不能每个买卖点都重连 PG。
        if sector_code in self._structure_tried:
            return
        self._structure_tried.add(sector_code)
        try:
            from .sector_structure_store import list_structures

            self._add_structures(
                list_structures([sector_code], self.start, self.end) or []
            )
        except Exception:
            log.warning(
                "上下文板块结构读取失败（同向轴缺失）: %s %s",
                self.code,
                sector_code,
            )

    def _structure_row(self, sector_code: str, day: str):
        self._ensure_sector_structures(sector_code)
        eligible = [
            value
            for code, value in self._structures
            if code == sector_code and value <= day
        ]
        if not eligible:
            return None
        row_day = max(eligible)
        age = self._age_days(day, row_day)
        if age is None or age > self.STALE_DAYS:
            return None
        return self._structures[(sector_code, row_day)]

    def _trend_aligned(self, sector_code: str, day: str, is_buy: bool):
        row = self._structure_row(sector_code, day)
        if row is None:
            return None
        if not row.get("has_bsp"):
            return False
        sector_is_buy = row.get("bsp_is_buy")
        if sector_is_buy is None:
            return None
        if row.get("bsp_is_sure") is False:
            return False
        bsp_day = _ctx_day(row.get("bsp_date"))
        if bsp_day:
            age = self._age_days(day, bsp_day)
            if age is not None and age > self.STALE_DAYS:
                return False
        return bool(sector_is_buy) is bool(is_buy)

    def _sector(self, day: str, is_buy: bool):
        chosen = None
        for member in self._memberships:
            sector_code = str(member.get("sector_code") or "")
            if not sector_code:
                continue
            row, row_day = self._sector_row(sector_code, day)
            if row is not None:
                chosen = (sector_code, row_day)
                break
        if chosen is None:
            # sector_map 未同步时按 akshare 旧行业名匹配 sector_daily。
            for name in self._industries:
                row, row_day = self._name_row(name, day)
                if row is not None:
                    chosen = (str(row.get("sector_code") or ""), row_day)
                    break
        if chosen is None or not chosen[0]:
            return None
        sector_code, row_day = chosen
        rank_pct = (self._sector_rank.get(row_day) or {}).get(sector_code)
        verdict = self._mainline.get(day, {}).get(sector_code)
        is_mainline = (verdict == "主线") if verdict is not None else None
        trend_aligned = self._trend_aligned(sector_code, day, is_buy)
        if is_mainline is None and trend_aligned is None and rank_pct is None:
            return None
        return {
            "is_mainline": is_mainline,
            "trend_aligned": trend_aligned,
            "rank_pct": rank_pct,
        }

    def _sentiment_for(self, day: str):
        event = self._sentiment.get(day)
        if not event:
            return None
        axes = event.get("axes_json")
        axes = axes if isinstance(axes, dict) else {}
        cycle = event.get("verdict") or axes.get("cycle")
        broken = _ctx_num(axes.get("broken_rate"))
        if cycle is None and broken is None:
            return None
        return {"cycle": cycle, "broken_ratio": broken}

    def inputs(self, bsp_date, is_buy: bool):
        day = _ctx_day(bsp_date)
        if not day:
            return None, None, None
        self._load()
        return (
            self._money_flow(day),
            self._sector(day, bool(is_buy)),
            self._sentiment_for(day),
        )


def _context_inputs(code, bsp_date, is_buy, data: "_ContextData | None" = None):
    """上下文三轴取数（Phase 5 Task 5.5 的唯一接线点）。

    三轴全部来自已落库数据，**不联网**：

    - ``money_flow``：``money_flow_daily`` 序列（主力净额/占比/连续天数/散户）；
    - ``sector``：``stock_industry`` 的 sector_map 归属 + ``sector_daily`` 强度
      分位 + ``prediction_event(kind='sector_mainline')`` 主线判定 +
      ``sector_structure`` 板块缠论同向；
    - ``sentiment``：``prediction_event(kind='market_sentiment')`` 的情绪周期
      与炸板率。

    任一轴缺失 → 该轴 ``None``，最终 ``context_score`` 落 NULL（不写 0）。
    ``data`` 是一次 ``_extract_bsp_rows`` 共享的批量缓存；单点调用时自动新建。
    """
    if not code:
        return None, None, None
    if not isinstance(data, _ContextData):
        data = _ContextData(str(code), [str(bsp_date)])
    return data.inputs(bsp_date, bool(is_buy))


def _context_columns(code, bsp_date, is_buy, data: "_ContextData | None" = None):
    """独立算两列 ``(context_score, context_json)``；异常只影响这两列。

    与 ``grade_score`` 完全解耦：上下文取数/评分失败时返回
    ``(None, {"error": ...})``，同一买卖点的 ``grade_score`` 照常落库，
    不阻断主链路。
    """
    try:
        money_flow, sector, sentiment = _context_inputs(
            code, bsp_date, is_buy, data=data
        )
    except Exception:
        log.exception("上下文三轴取数失败（context 两列落 NULL）: %s %s",
                      code, bsp_date)
        return None, {
            "code": None if code is None else str(code),
            "bsp_date": str(bsp_date),
            "is_buy": bool(is_buy),
            "error": "context_inputs_failed",
        }
    try:
        return compute_context_score(
            code, bsp_date, is_buy,
            money_flow=money_flow, sector=sector, sentiment=sentiment,
        )
    except Exception:
        log.exception("上下文评分失败（context 两列落 NULL）: %s %s",
                      code, bsp_date)
        return None, {
            "code": None if code is None else str(code),
            "bsp_date": str(bsp_date),
            "is_buy": bool(is_buy),
            "error": "context_score_failed",
        }


def _context_write_enabled() -> bool:
    """在线链路是否写 ``context_score``（默认开启，``BSP_CONTEXT_WRITE=0`` 关闭）。

    Task 5.6 守门在本机数据上判为「无法判定」（历史 BSP 无板块/情绪数据），
    按计划字面应停止写入；但关闭写入会让上下文样本永远无法积累，形成死锁。
    因此保留默认写入（只积累、不做证据/不展示），需要严格按计划停写时设
    ``BSP_CONTEXT_WRITE=0``。回填脚本不受此开关影响。
    """
    raw = os.environ.get("BSP_CONTEXT_WRITE")
    if raw is None:
        return True
    return str(raw).strip().lower() not in {"0", "false", "no", "off"}


def _context_columns_live(code, bsp_date, is_buy, data=None):
    """在线链路入口：受 ``BSP_CONTEXT_WRITE`` 开关控制。"""
    if not _context_write_enabled():
        return None, {"disabled": "BSP_CONTEXT_WRITE=0"}
    return _context_columns(code, bsp_date, is_buy, data=data)


def _extract_bsp_rows(chan: CChan, kl_type, sub_result=None,
                      code: Optional[str] = None) -> list[tuple]:
    """bs_point_lst 当前全集 → bsp_index 行 (bsp_date, bsp_type, is_buy, price, time_key, is_sure, ladder, entry_point, entry_method, entry_level, grade_score, grade_qual, context_score, context_json)。

    **按笔去重**（chan-standard-bsp D22）：一个位置可以同时属于多个类型
    （如二买与三买B 落在同一笔），历史实现按类型展开成多行，导致绩效统计的
    分母被放大。现在每笔只写一行，`bsp_type` 取 `bsp.primary_type`——
    一个按「信号强度」固定的确定性选择。`bsp.type` 列表本身不变，仍可读全部类型。

    代价：按次要类型过滤（如按 `3b` 查一个主类型为 `2` 的点）不再命中。
    这是口径的显式取舍，已记入 bsp-index 规范的「同笔多类型按笔去重」Scenario。

    price：买点取 klu.low、卖点取 klu.high（chan-stock-manage D4 语义）。
    is_sure：确认状态推导（bsp-sure-annotation D1，水位线口径，bsp_sure.bsp_is_sure）。
    ladder：三轴阶梯（chan-bsp-ladder-change D1/D3）——sub_result 为
    (sub_bsps, sub_bs_point_lst, sub_kl) 时计算佐证轴；None = 子级别不可用
    （无子级周期 / 数据缺失 / 计算失败 / BSP_L1_PERSIST=0），佐证轴缺席。
    entry_*：介入点候选三列（chan-entry-point-candidate D6）——**WebAPI 侧调用
    共享核心**（`ChanAnalyse.BuySellPoint.BSPointList.entry_point_result`，任务 2.1
    提取的模块级函数，与内核 `_annotate_entry_point` 双链路同源），输入
    `sub_result` 的 `sub_bs_point_lst`。子级不可用时 (False, None, None)
    ——介入判定的必要条件本来就只在未确认段候选上成立，无子级即无候选。
    context_*：独立上下文轴（Phase 5 Task 5.5）——在 `grade_from_feature`
    **之后独立**计算，异常只影响这两列（`_context_columns` 内部兜底），
    同行的 `grade_score` / 三道边界不受影响。三轴取数见 `_context_inputs`
    （已接 Phase 2/3/4 落库数据）；`BSP_CONTEXT_WRITE=0` 可停写。
    """
    from ChanAnalyse.BuySellPoint.BSPointList import entry_point_result

    kl = chan[kl_type]
    bi_list = kl.bi_list
    sub_bsps, sub_bs_point_lst, sub_kl = sub_result if sub_result else (None, None, None)
    sub_kl_type = resolve_sub_level(kl_type)  # 保留：佐证轴窗口映射的级别对照
    if code is None:
        code = getattr(chan, "code", None)
    rows: list[tuple] = []
    bsp_list = kl.bs_point_lst.getSortedBspList()
    # 同一 code 的几百个买卖点共享一份三轴取数缓存，避免逐点开库连接。
    context_data = None
    if code and bsp_list:
        context_data = _ContextData(
            str(code),
            [bsp.klu.time.toDateStr("-") for bsp in bsp_list],
        )
    for bsp in bsp_list:
        klu = bsp.klu
        price = float(klu.low if bsp.is_buy else klu.high)
        time_key = ctime_to_str(klu.time)
        bsp_date = klu.time.toDateStr("-")
        is_sure = bsp_is_sure(bsp, kl.bs_point_lst)
        ladder = cal_ladder(
            bsp, kl.bs_point_lst,
            bi_list=bi_list, sub_bsps=sub_bsps,
            kl_type=kl_type, sub_kl_type=sub_kl_type,
            sub_bs_point_lst=sub_bs_point_lst,
            sub_kl=sub_kl,
            # T2 五轴（chan-standard-bsp2-change D1/D3）：确认轴/时间轴需要
            # 本级别笔列表，窗口与阈值配置取买/卖侧（与判据同侧规则一致）
            bi_list_ref=bi_list,
            cfg=kl.bs_point_lst.config.GetBSConfig(bool(bsp.is_buy)),
        )
        # 介入点候选（D6 双链路共用核心）：conf 取买/卖侧（与判据同侧规则
        # 一致），水位用本容器（量纲一致）。开全部 12 键开关时才可能命中；
        # 关闭时共享核心直接返回 (False, None, 0)，零额外成本。
        try:
            entry_hit, entry_method, entry_level = entry_point_result(
                bsp, sub_bs_point_lst,
                kl.bs_point_lst.config.GetBSConfig(bool(bsp.is_buy)),
                parent_lst=kl.bs_point_lst,
            )
        except Exception:
            log.exception("介入点判定失败（行落 NULL）: %s %s",
                          getattr(chan, "code", "?"), time_key)
            entry_hit, entry_method, entry_level = False, None, None
        # 用户可读分级（chan-bsp-grading）：只落稳定的分数与定性档位。
        # `advice` / `blocked_by` 是会随文案调整的句子，落库会让存量行与新
        # 文案并存，故由读取侧按当前口径现算（`bsp_grade.grade_from_feature`）。
        try:
            g = grade_from_feature(
                dict(bsp.features.items()), ladder, bool(bsp.is_buy), is_sure)
            grade_score, grade_qual = g["score"], g["grade"]
        except Exception:
            log.exception("分级推导失败（行落 NULL）: %s %s",
                          getattr(chan, "code", "?"), time_key)
            grade_score, grade_qual = None, None
        # 独立上下文轴（Phase 5 Task 5.5）：在 grade 之后算，内部自带异常
        # 兜底，失败只让本行 context 两列为 NULL，不影响上面的 grade_score。
        context_score, context_json = _context_columns_live(
            code, bsp_date, bool(bsp.is_buy), data=context_data)
        rows.append((bsp_date, bsp.primary_type.value, bool(bsp.is_buy),
                     price, time_key, is_sure, ladder,
                     bool(entry_hit), entry_method, entry_level,
                     grade_score, grade_qual,
                     context_score, context_json))
    return rows


def _extract_structure(chan: CChan, kl_type) -> dict:
    """已确认 bi/seg/zs 序列化几何 → chan_structure.structure JSONB（契约对齐 chan-web-viewer D2）。"""
    kl = chan[kl_type]
    return {
        "bi": _serialize_bi([bi for bi in kl.bi_list if bi.is_sure]),
        "seg": _serialize_seg([seg for seg in kl.seg_list if seg.is_sure]),
        "zs": _serialize_zs([zs for zs in kl.zs_list if zs.is_sure]),
        "seg_zs": _serialize_zs([zs for zs in kl.segzs_list if zs.is_sure]),
    }


def _compute_sub_for_l1(code: str, kl_type, autype: str, canonical: str):
    """阶梯佐证轴的子级别计算（chan-bsp-ladder-change D3）。

    对有子级别的周期（30m/60m→5m、D→30m / W→D / M→W）额外计算子级别买卖点，
    供 `_extract_bsp_rows` 的佐证轴判定（L2-3 / L2-2 / L2-1）。失败（无子级 /
    DuckDB 无数据 / 计算异常 / BSP_L1_PERSIST=0）返回 None → 调用方降级不做
    佐证轴，不阻断主级别落库。

    返回 (sub_bsps, sub_bs_point_lst, sub_kl)：买卖点列表 + 子级别 CBSPointList
    + 子级别 CKLine_List（L2-1 分型档的数据源）。

    计算复用主级别的快照续算机制：优先从 chan_snapshot 恢复（快照在 PG，
    子级别该股票若有独立快照则续算，否则全量）；**只读不落库、不推游标**——
    子级别快照/游标归其自身的 recompute 周期管，佐证判定只借结果。

    子级别复权口径独立解析（D→30m 时父级 QFQ、子级 NONE），参数 ``autype``
    仅为兼容既有调用方保留，不再参与子级别读写。
    """
    if not BSP_L1_PERSIST:
        return None
    sub_kl_type = resolve_sub_level(kl_type)
    if sub_kl_type is None:
        return None
    # 子级别有自己的复权口径（D→30m：父级 QFQ，子级 NONE），不能沿用父级
    # autype，否则迁移后子级别分钟线（NONE）一条都读不到，L1 佐证轴静默失效。
    sub_autype = _default_autype(sub_kl_type)
    try:
        sub_canonical = period_of_db_name(sub_kl_type.name)
        src = source_watermark(code, sub_kl_type.name, sub_autype)
        if src is None:
            return None  # DuckDB 无子级别 K 线 → 不计算佐证轴
        sub_cursor = _get_cursor(code, sub_kl_type.name, sub_autype)
        snapshot = None
        if sub_cursor is not None:
            snapshot = get_snapshot(code, sub_canonical, sub_autype)
        chan = None
        if snapshot and sub_cursor is not None:
            try:
                chan = _compute_incremental(code, sub_kl_type, sub_autype, sub_cursor, snapshot)
            except Exception:
                log.debug("子级别续算失败回退全量: %s %s", code, sub_canonical)
                chan = None
        if chan is None:
            chan = _compute_full(code, sub_kl_type, sub_autype)
        if chan is None:
            return None
        sub_kl = chan[sub_kl_type]
        sub_bs_point_lst = sub_kl.bs_point_lst
        return list(sub_bs_point_lst.getSortedBspList()), sub_bs_point_lst, sub_kl
    except Exception:
        log.exception("子级别计算失败: %s %s -> %s", code, canonical, sub_kl_type)
        return None


# ----------------------------------------------------------------------
# 单只补算（D3/D4）
# ----------------------------------------------------------------------

def _get_cursor(code: str, kl_type_db: str, autype_db: str) -> str | None:
    if not PG_DSN:
        return None
    try:
        return RecomputeCursor(PG_DSN).get(code, kl_type_db, autype_db)
    except psycopg2.Error:
        return None


def recompute_stock(
    code: str,
    period: str,
    autype: Optional[str] = None,
    force_full: bool = False,
) -> Optional[dict]:
    """补算单只 (code, kl_type, autype) 并整套替换落库。

    不做水位判断（那是 catch_up 的职责）——调用即计算+写入；force_full=True 强制
    全量重算（快照异常回退、索引被外部篡改后的收敛都走这条）。
    autype 缺省时按级别解析（分钟级 NONE、日线及以上 QFQ），不再写死 QFQ。
    返回 summary dict；该股票在 DuckDB 无数据时返回 None。
    """
    canonical, kl_type, kl_type_db = _period_vocab(period)
    if autype is None:
        autype = _default_autype(kl_type)

    if not PG_DSN:
        raise RuntimeError("PG_DSN 未配置，补算引擎需要 PostgreSQL")

    autype_db = AUTYPE[autype].name

    # 整分支 review C-1：分钟级只允许不复权（麦蕊分钟线只有 ``n``）。若 DuckDB
    # 的分钟线仍是迁移前的 ``QFQ``，键会被原样送到这里；不拦就会把
    # bsp_index/chan_structure/chan_snapshot/recompute_cursor/pattern_signal
    # 的分钟级 QFQ 行重新写回 PG，静默撤销 T12 的清理。这里让「迁移前误跑」
    # 变成可见告警而不是静默写回（上层的 list_stale_keys 也会先过滤掉这些键）。
    if kl_type.value < KL_TYPE.K_DAY.value and autype_db != AUTYPE.NONE.name:
        log.error(
            "拒绝分钟级非不复权补算：%s %s autype=%s（分钟级只允许 NONE；"
            "若分钟线仍为旧口径，请先运行 Script/migrate_minute_autype.py）",
            code,
            canonical,
            autype_db,
        )
        return None

    # exclude-st-stocks D6：入口处判定 ST（最低层兜底，单只 catch-up 与 CLI 也经此）。
    # 名称来源不可用抛 StockNameSourceUnavailable（失败关闭，不写入任何结果）。
    from . import stock_store

    if stock_store.is_st_name(stock_store.get_stock_name(code)):
        log.info("skip %s %s: ST 股票已排除", code, period)
        return None

    src = source_watermark(code, kl_type_db, autype_db)
    if src is None:
        log.info("skip %s %s: DuckDB 无 K 线", code, canonical)
        return None

    cursor = _get_cursor(code, kl_type_db, autype_db)
    # 配置指纹校验（chan-standard-bsp D11/D12）：快照只重算未确认尾部，
    # 已确认前缀里的旧口径买卖点会原样保留。切档位后必须强制全量重算，
    # 否则新旧口径会混在同一份 bsp_index 里——这是最难排查的故障形态。
    # 存量行没有指纹（None）同样视为不匹配：其口径未知，不能假定属于当前档位。
    fp = config_fingerprint(_make_chan_config())
    if not force_full and cursor is not None and get_snapshot_fingerprint(code, canonical, autype) != fp:
        log.info("配置指纹不匹配，强制全量重算: %s %s", code, canonical)
        force_full = True
    snapshot = None
    if not force_full and cursor is not None:
        snapshot = get_snapshot(code, canonical, autype)

    mode = "full"
    chan = None
    if snapshot and cursor is not None:
        try:
            chan = _compute_incremental(code, kl_type, autype, cursor, snapshot)
            mode = "incremental"
        except Exception:
            log.exception("续算失败，回退全量重算: %s %s", code, canonical)
            chan = None
    if chan is None:
        chan = _compute_full(code, kl_type, autype)
        mode = "full"

    if chan is None:
        log.info("skip %s %s: 计算无数据", code, canonical)
        return None

    # 阶梯佐证轴（chan-bsp-ladder-change D3）：主级别计算完成后，额外计算子级别
    # 买卖点全集（只读，不落库不推游标），供 ladder 落库判定共振。
    sub_result = _compute_sub_for_l1(code, kl_type, autype, canonical)

    bsp_rows = _extract_bsp_rows(chan, kl_type, sub_result=sub_result, code=code)
    structure = _extract_structure(chan, kl_type)
    pickle_bytes = _dump_pickle_bytes(chan)

    # 事务：DELETE→INSERT 全集 + 结构/快照 upsert + 推进游标（D4 层 2+3）
    conn = psycopg2.connect(PG_DSN)
    try:
        inserted = persist_full_set(
            conn,
            code=code,
            kl_type=canonical,
            autype=autype,
            bsp_rows=bsp_rows,
            structure=structure,
            pickle_bytes=pickle_bytes,
            config_fingerprint=fp,
            last_processed_time=src,
            kl_type_db=kl_type_db,
            autype_db=autype_db,
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

    # 形态信号检测（chan-pattern-buy-signal D8）：批量最终化后对全量 bi_list
    # 跑 8 形态检测并落库。失败只记日志不中断主链路（形态是附加信号层）。
    # 步进模式（trigger_step）不在此列——recompute_stock 只服务批量最终化。
    try:
        from .pattern_detector import run_pattern_detection
        from .pattern_store import upsert_pattern_rows

        pattern_rows = run_pattern_detection(chan, kl_type)
        upsert_pattern_rows(code, canonical, autype, pattern_rows)
    except Exception:
        log.exception("形态检测落库失败（不影响主链路）: %s %s", code, canonical)

    log.info(
        "recompute %s %s mode=%s bsp_rows=%d cursor->%s",
        code, canonical, mode, inserted, src,
    )
    return {
        "code": code,
        "kl_type": canonical,
        "autype": autype,
        "mode": mode,
        "bsp_rows": inserted,
        "cursor": src,
    }


# ----------------------------------------------------------------------
# 水位补算入口（D2）：catch_up / 日终流水线（D2 日终为主）
# ----------------------------------------------------------------------

def _load_cursor_map() -> dict[tuple[str, str, str], str]:
    """一次性读回全部处理水位 {(code, kl_type_db, autype_db): last_processed_time}。"""
    if not PG_DSN:
        return {}
    conn = psycopg2.connect(PG_DSN)
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT code, kl_type, autype, last_processed_time FROM recompute_cursor")
            rows = cur.fetchall()
    finally:
        conn.close()
    return {(c, k, a): t for c, k, a, t in rows}


def _is_minute_kl_name(kl_type_db: str) -> bool:
    """DuckDB 级别名是否分钟级（含秒级）；未知名字按非分钟级处理。"""
    try:
        return KL_TYPE[kl_type_db].value < KL_TYPE.K_DAY.value
    except KeyError:
        return False


def _exclude_st_keys(
    keys: list[tuple[str, str, str]],
) -> list[tuple[str, str, str]]:
    """从待补算键中剔除 ST 股票（exclude-st-stocks D6）。

    PG 不可用抛 StockNameSourceUnavailable（失败关闭——catch_up 据此不写入任何结果）。
    """
    from . import stock_store

    codes = list({code for code, _, _ in keys})
    non_st = set(stock_store.exclude_st_codes(codes))
    return [k for k in keys if k[0] in non_st]


def list_stale_keys(
    codes: Optional[list[str]] = None,
    periods: Optional[list[str]] = None,
    day: str | None = None,
    limit: int = 0,
    force: bool = False,
) -> list[tuple[str, str, str]]:
    """列出待补算键 (code, period, autype_db)。

    - 默认水位门（D2）：源水位 > 处理水位（或游标缺失）才列出；force=True 无视水位
      （范围内全部键，用于索引被篡改后的整套收敛）。
    - codes/periods：范围过滤（periods 为 bsp 词表值，D/W/M/60m/30m）
    - day：仅保留源水位日期等于该日的键（日终「当日有新增 K 线」语义）
    - limit：>0 时截断（分批跑，游标天然断点可续）
    """
    kl_filter = None
    if periods:
        kl_filter = {resolve_period(p)[2] for p in periods}

    params: list[Any] = []
    # 板块行（bk.*）与个股同表：不排除会让 catch_up 给板块跑个股补算，
    # 把板块买卖点写进 bsp_index（Phase 7 计划明令禁止）。
    where = [sector_code.exclude_sectors_sql()]
    if codes:
        ph = ", ".join(["?"] * len(codes))
        where.append(f"code IN ({ph})")
        params.extend(codes)
    if kl_filter:
        ph = ", ".join(["?"] * len(kl_filter))
        where.append(f"kl_type IN ({ph})")
        params.extend(sorted(kl_filter))
    where_sql = ("WHERE " + " AND ".join(where)) if where else ""

    with KLineStore(_duckdb_path(), read_only=True) as store:
        rows = store.execute(
            f"SELECT code, kl_type, autype, max(time_key) FROM kline {where_sql} GROUP BY 1, 2, 3",
            params,
        )

    cursors = _load_cursor_map()
    stale: list[tuple[str, str, str]] = []
    rejected: list[tuple[str, str, str]] = []
    for code, kl_type_db, autype_db, src in rows:
        if day and not str(src).startswith(day):
            continue
        cur = cursors.get((code, kl_type_db, autype_db))
        if not force and cur is not None and str(src) <= str(cur):
            continue  # src <= cur：数据无变化，跳过（重复触发幂等）
        entry = (code, period_of_db_name(kl_type_db) or kl_type_db, autype_db)
        # C-1：分钟级只允许不复权。DuckDB 分钟线若仍是迁移前的 QFQ，这些键
        # 一旦进入 catch_up 就会把分钟级 QFQ 结论写回 PG（撤销 T12）。这里
        # 先剔除并给出显式 error，让「迁移前误跑」可见而不是静默写回。
        if _is_minute_kl_name(kl_type_db) and autype_db != AUTYPE.NONE.name:
            rejected.append(entry)
            continue
        stale.append(entry)

    if rejected:
        log.error(
            "跳过 %d 个分钟级非不复权键（分钟级只允许 %s；若 DuckDB 分钟线仍为旧口径，"
            "请先运行 Script/migrate_minute_autype.py）：示例 %s",
            len(rejected),
            AUTYPE.NONE.name,
            rejected[:5],
        )

    # exclude-st-stocks D6：limit 截断之前过滤 ST（保证 limit 语义是「有效键数」；
    # PG 不可用抛 StockNameSourceUnavailable，catch_up 据此失败关闭不写入任何结果）。
    stale = _exclude_st_keys(stale)
    stale.sort()
    if limit and limit > 0:
        stale = stale[:limit]
    return stale


def catch_up(
    codes: Optional[list[str]] = None,
    periods: Optional[list[str]] = None,
    day: str | None = None,
    limit: int = 0,
    force: bool = False,
    progress_cb: Optional[Any] = None,
) -> dict:
    """水位补算：对 src > cur 的键逐只补算（D2，幂等可重入）。

    force=True 跳过水位门，范围内全部键整套重写（重算路径不变：有快照仍续算/异常
    回退全量；写入恒为 DELETE→INSERT 当前全集，因此即使数据无变化也收敛回全集）。

    progress_cb（chan-config-panel D8）：可选进度回调 `cb(total, done, failed)`，
    每处理完一个键调用一次。缺省 None 时行为与改造前完全一致 —— 现有调用方
    （调度、CLI、bsp router）无需改动。
    """
    if not PG_DSN:
        raise RuntimeError("PG_DSN 未配置，补算引擎需要 PostgreSQL")

    keys = list_stale_keys(codes=codes, periods=periods, day=day, limit=limit, force=force)

    done, failed = [], []
    total = len(keys)
    for code, period, autype_db in keys:
        # 键里的 autype_db 来自 DuckDB kline.autype；不是合法枚举名时交给
        # recompute_stock 按级别解析（不写死 QFQ）。
        autype = autype_db if autype_db in AUTYPE.__members__ else None
        try:
            summary = recompute_stock(code, period, autype=autype)
            if summary is not None:
                done.append(summary)
        except Exception as e:
            log.exception("catch_up 失败: %s %s", code, period)
            failed.append({"code": code, "kl_type": period, "error": str(e)})
        if progress_cb is not None:
            try:
                progress_cb(total, len(done), len(failed))
            except Exception:
                # 进度上报失败不得影响同步本身
                log.exception("进度回调失败: %s %s", code, period)

    return {
        "scanned": len(keys),
        "updated": len(done),
        "failed": failed,
        "results": done,
    }


def run_eod_pipeline(day: str | None = None, codes: Optional[list[str]] = None, limit: int = 0) -> dict:
    """日终流水线（D2：日终为主、盘中预留）：扫描当日有新增 K 线的股票执行 catch_up。

    入口选择（bsp-page-change 3.7）：服务内日终调度为主（app.py _bsp_scheduler 每日
    BSP_EOD_AT 触发），本函数同时是 CLI 入口（`python -m WebAPI.incremental_engine --eod`），
    便于 cron 兜底与离线验证；两入口共用同一实现，天然幂等。
    """
    import datetime as _dt

    if not day:
        day = _dt.datetime.now().strftime("%Y-%m-%d")
    log.info("eod pipeline start day=%s", day)
    result = catch_up(codes=codes, day=day, limit=limit)
    log.info("eod pipeline done day=%s updated=%d", day, result["updated"])
    return result


# ----------------------------------------------------------------------
# CLI
# ----------------------------------------------------------------------

def _parse_args(argv):
    p = argparse.ArgumentParser(description="买卖点补算引擎（方案 C 水位驱动）")
    p.add_argument("--catch-up", action="store_true", help="水位补算（src>cur 的键）")
    p.add_argument("--eod", action="store_true", help="日终流水线（当日新增 K 线股票的 catch_up）")
    p.add_argument("--codes", default="", help="逗号分隔股票代码（默认全部）")
    p.add_argument("--periods", default="", help="逗号分隔周期（D,W,M,60m,30m；默认全部）")
    p.add_argument("--day", default="", help="YYYY-MM-DD（--eod 默认今天；--catch-up 作过滤）")
    p.add_argument("--limit", type=int, default=0, help="本批最多处理键数（0=不限）")
    p.add_argument("--force", action="store_true", help="跳过水位门，范围内全部整套重写")
    return p.parse_args(argv)


def main(argv=None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    args = _parse_args(argv if argv is not None else sys.argv[1:])
    codes = [c.strip() for c in args.codes.split(",") if c.strip()] or None
    periods = [s.strip() for s in args.periods.split(",") if s.strip()] or None
    day = args.day or None

    if args.eod:
        result = run_eod_pipeline(day=day, codes=codes, limit=args.limit)
    elif args.catch_up:
        result = catch_up(codes=codes, periods=periods, day=day, limit=args.limit, force=args.force)
    else:
        print("需指定 --catch-up 或 --eod（--help 查看用法）")
        return 2

    print(f"scanned={result['scanned']} updated={result['updated']} failed={len(result['failed'])}")
    for r in result["results"]:
        print(f"  {r['code']} {r['kl_type']} mode={r['mode']} rows={r['bsp_rows']} cursor={r['cursor']}")
    for f in result["failed"]:
        print(f"  FAILED {f['code']} {f['kl_type']}: {f['error']}")
    return 0 if not result["failed"] else 1


if __name__ == "__main__":
    sys.exit(main())
