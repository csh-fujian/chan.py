# -*- coding: utf-8 -*-
"""
BSP DAO — chan_structure / bsp_index / chan_snapshot 表的 PG 持久化。
"""

import json
import logging
import math
import os
import threading
import time
from datetime import date as _date
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

import psycopg2

from ChanAnalyse.Common.CEnum import autype_for

from .chan_service import PERIOD_MAP
from .config import PG_DSN
from .stock_store import ST_EXCLUDE_SQL

log = logging.getLogger("bsp_store")

# ---- 方向化标签 → (原始枚举集合, is_buy) ----
# 与前端 utils/bsp.ts 的 TYPE_MAP 同构。原始枚举: '1','2','2s','3a','3b','1p'
#
# 放在 store 层而非 router：方向化标签有两个消费方——`/api/bsp` 的查询参数，
# 以及 `scope_type='bsp_query'` 的任务范围固化（`strategy_store`）。若只在
# router 解析，任务固化会拿标签去匹配原始枚举列，类型筛选被静默忽略。
DIRECTIONAL_LABELS: dict[str, tuple[list[str], bool]] = {
    "1B": (["1"], True),
    "1S": (["1"], False),
    "2B": (["2"], True),
    "2S": (["2"], False),
    "L2B": (["2s"], True),
    "L2S": (["2s"], False),
    # 三买/三卖自 chan-standard-bsp 起语义分叉，标签必须可区分：
    # 3a = 中枢在「下一条线段」内，3b = 中枢在「当前线段」内。
    # 保留合并标签 3B/3S 作为「两类都要」的快捷筛选，避免老书签/老任务失效。
    "3B": (["3a", "3b"], True),
    "3S": (["3a", "3b"], False),
    "3B(后)": (["3a"], True),
    "3B(内)": (["3b"], True),
    "3S(后)": (["3a"], False),
    "3S(内)": (["3b"], False),
    "PZ-B": (["1p"], True),
    "PZ-S": (["1p"], False),
}

# 介入点伪类型（chan-entry-point-candidate D-展示）：不新增 bsp_type 枚举，
# 翻译为 `entry_point=TRUE`（+ 按家族的 primary_type IN）。bsp_type 列仍是
# 原始 primary_type（按笔去重 D22 不加行），「类型包含」由伪类型筛选表达。
ENTRY_PSEUDO_TYPES: dict[str, list[str]] = {
    "entry": [],        # 全部介入点（不限家族）
    "entry1": ["1", "1p"],
    "entry2": ["2", "2s"],
    "entry3": ["3a", "3b"],
}

# ---- 证据强度定性白名单与多条件排序白名单 ----
VALID_GRADE_QUALS: tuple[str, ...] = ("很强", "较强", "一般", "偏弱", "很弱")

_BEIJING_TZ = timezone(timedelta(hours=8))


def _env_positive_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None:
        return int(default)
    try:
        val = int(str(raw).strip())
    except (TypeError, ValueError):
        return int(default)
    return val if val > 0 else int(default)


# bsp_index 滚动保留窗口（自然日，默认近 1 年 = 365 天）
BSP_RETENTION_DAYS = _env_positive_int("BSP_RETENTION_DAYS", 365)


def _norm_date_str(value: Any) -> str:
    """将 date / datetime / YYYY-MM-DD 字符串统一规范为 'YYYY-MM-DD'。"""
    if hasattr(value, "isoformat"):
        return value.isoformat()[:10]
    return str(value)[:10]


def _norm_json_obj(value: Any) -> Any:
    """将 jsonb 读取值或 JSON 字符串规范化为 Python 对象，便于精确 diff。"""
    if isinstance(value, str):
        try:
            return json.loads(value)
        except (TypeError, ValueError):
            return value
    return value


def bsp_retention_cutoff(
    as_of: Optional[_date | datetime | str] = None,
    *,
    days: Optional[int] = None,
) -> _date:
    """计算 bsp_index 保留窗口的起始日期（含），早于此日期视为过期。"""
    effective_days = BSP_RETENTION_DAYS if days is None else int(days)
    if effective_days < 1:
        raise ValueError("days 必须 >= 1")
    if as_of is None:
        ref_date = datetime.now(_BEIJING_TZ).date()
    elif isinstance(as_of, datetime):
        ref_date = as_of.date()
    elif isinstance(as_of, _date):
        ref_date = as_of
    else:
        ref_date = _date.fromisoformat(str(as_of)[:10])
    return ref_date - timedelta(days=effective_days)


def get_recent_trading_days(
    days: int = 2,
    *,
    as_of: Optional[_date] = None,
    calendar=None,
) -> dict[str, Any]:
    """返回最近 ``days`` 个 A 股交易日及对应时间范围。

    优先使用项目统一日历入口 ``ChanAnalyse.DataAPI.IngestUtil.get_calendar()``
    （PG ``trade_calendar`` 麦蕊日历 → ``exchange_calendars`` XSHG）；
    当日历不可用或未覆盖 ``as_of`` 时，回退到跳过周末的工作日近似。
    """
    if days < 1:
        raise ValueError("days 必须 >= 1")

    if as_of is None:
        ref_date = datetime.now(_BEIJING_TZ).date()
    elif isinstance(as_of, datetime):
        ref_date = as_of.date()
    else:
        ref_date = as_of

    cal = calendar
    try:
        if cal is None:
            from ChanAnalyse.DataAPI.IngestUtil import get_calendar

            cal = get_calendar()
        if cal is not None:
            import pandas as pd

            sessions = pd.DatetimeIndex(cal.sessions)
            if sessions.tz is not None:
                sessions = sessions.tz_localize(None)
            sessions = sessions.normalize()

            last_session = pd.Timestamp(cal.last_session)
            if last_session.tzinfo is not None:
                last_session = last_session.tz_localize(None)
            last_session = last_session.normalize()

            ref_ts = pd.Timestamp(ref_date)
            if ref_ts <= last_session:
                eligible = sessions[sessions <= ref_ts]
                if len(eligible) >= days:
                    picked = [pd.Timestamp(d).strftime("%Y-%m-%d") for d in eligible[-days:]]
                    source = (
                        "trade_calendar"
                        if type(cal).__name__ == "MairuiCalendar"
                        else "exchange_calendars"
                    )
                    return {
                        "days": picked,
                        "date_from": picked[0],
                        "date_to": picked[-1],
                        "time_from": f"{picked[0]} 00:00:00",
                        "time_to": f"{picked[-1]} 23:59:59",
                        "source": source,
                    }
    except Exception as e:
        log.warning("获取 A 股交易日历失败，回退工作日近似: %s", e)

    picked_dates: list[str] = []
    cur = ref_date
    while len(picked_dates) < days:
        if cur.weekday() < 5:
            picked_dates.append(cur.isoformat())
        cur -= timedelta(days=1)
    picked_dates.reverse()
    return {
        "days": picked_dates,
        "date_from": picked_dates[0],
        "date_to": picked_dates[-1],
        "time_from": f"{picked_dates[0]} 00:00:00",
        "time_to": f"{picked_dates[-1]} 23:59:59",
        "source": "weekday_fallback",
    }

BSP_SORT_FIELDS: dict[str, str] = {
    "grade_score": "b.grade_score",
    "bsp_time": "b.time_key",
    "change_pct": "COALESCE(px.change_pct, 0.0)",
    "current_price": "COALESCE(px.current_price, 0.0)",
    "bsp_price": "b.price",
    "code": "b.code",
}
_PRICE_SORT_FIELDS = frozenset({"change_pct", "current_price"})
_BSP_PERIOD_CANONICAL: tuple[str, ...] = ("D", "W", "M", "60m", "30m", "15m", "5m")

_PRICE_SNAPSHOT_TTL_SECONDS = 60.0
_PRICE_SNAPSHOT_LOCK = threading.Lock()
# (db_path, db_mtime, kl_scope) -> (loaded_at_monotonic, {(code, period): (cur_close, change_pct)})
_PRICE_SNAPSHOT_CACHE: dict[
    tuple[str, float, str], tuple[float, dict[tuple[str, str], tuple[float, float]]]
] = {}


def parse_bsp_sort(sort_str: str) -> list[tuple[str, str]]:
    """解析多条件组合排序参数，如 ``grade_score:desc,change_pct:desc,bsp_time:desc``。

    - 支持省略方向（``code`` 默认 ``asc``，其余默认 ``desc``）；
    - 同字段重复出现时保留首个（高优先级）；
    - 遇到未知字段或非法方向抛出 ``ValueError``。
    """
    raw = (sort_str or "").strip()
    if not raw:
        return []
    specs: list[tuple[str, str]] = []
    seen: set[str] = set()
    for part in raw.split(","):
        token = part.strip()
        if not token:
            continue
        if ":" in token:
            field_raw, dir_raw = token.split(":", 1)
            field = field_raw.strip()
            direction = dir_raw.strip().lower()
        else:
            field = token
            direction = "asc" if field == "code" else "desc"
        if field not in BSP_SORT_FIELDS:
            raise ValueError(f"不支持的排序字段: {field}")
        if direction not in ("asc", "desc"):
            raise ValueError(f"不支持的排序方向: {direction}")
        if field in seen:
            continue
        seen.add(field)
        specs.append((field, direction))
    return specs


# 买卖点页默认不展示的细级别周期（用户约定：/api/bsp 列表在未指定 kl_type 时
# 默认排除 5 分钟与 15 分钟；显式传 kl_type=5m/15m 时仍可查）。
MINOR_KL_TYPES: tuple[str, ...] = ("5m", "15m")


def resolve_bsp_type(bsp_type: str) -> tuple[list[str], Optional[bool]]:
    """bsp_type 查询参数 → (原始枚举集合, is_buy 约束)。

    方向化标签（2B/3S/3B(后)...）→ 枚举集合 + 方向约束（design D11，修复选标签
    查不到记录的既有 bug）；原始枚举直传（如 '2'）→ 仅类型匹配、无方向约束。

    介入点伪类型（entry/entry1/entry2/entry3，chan-entry-point-candidate）→
    枚举集合语义不同：entry_point=TRUE 的额外过滤由调用方（query_bsp）追加，
    本函数返回该伪类型的家族类型集（entry 返回空列表=不限类型）。伪类型不
    承载方向约束（介入点买卖镜像各按自身 is_buy 落行）。
    """
    if bsp_type in DIRECTIONAL_LABELS:
        types, is_buy = DIRECTIONAL_LABELS[bsp_type]
        return list(types), is_buy
    if bsp_type in ENTRY_PSEUDO_TYPES:
        return list(ENTRY_PSEUDO_TYPES[bsp_type]), None
    return [bsp_type], None


def _get_pg_conn():
    """获取 PG 连接，PG_DSN 未配置或 PG 不可达时返回 None（降级为无数据库模式）。"""
    global _pg_down
    if not PG_DSN:
        return None

    try:
        conn = psycopg2.connect(PG_DSN)
    except psycopg2.OperationalError as e:
        if not _pg_down:
            log.warning("PG 不可达，降级为无数据库模式: %s", e)
            _pg_down = True
        return None
    if _pg_down:
        log.info("PG 连接已恢复")
        _pg_down = False
    return conn


# PG 连接失败降级状态（仅状态翻转时记一次日志，防止每个请求刷屏）
_pg_down = False


def _ensure_tables():
    """惰性建表（CREATE TABLE IF NOT EXISTS）。"""
    conn = _get_pg_conn()
    if conn is None:
        return
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS chan_structure (
                    code       VARCHAR NOT NULL,
                    kl_type    VARCHAR NOT NULL,
                    autype     VARCHAR NOT NULL DEFAULT 'QFQ',
                    structure  JSONB NOT NULL DEFAULT '{}',
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    PRIMARY KEY (code, kl_type, autype)
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS bsp_index (
                    code         VARCHAR NOT NULL,
                    kl_type      VARCHAR NOT NULL,
                    autype       VARCHAR NOT NULL DEFAULT 'QFQ',
                    bsp_date     DATE NOT NULL,
                    bsp_type     VARCHAR NOT NULL,
                    is_buy       BOOLEAN NOT NULL,
                    price        DOUBLE PRECISION NOT NULL,
                    time_key     VARCHAR NOT NULL,
                    is_sure      BOOLEAN NOT NULL DEFAULT TRUE,
                    ladder       VARCHAR(32),
                    entry_point  BOOLEAN NOT NULL DEFAULT FALSE,
                    entry_method VARCHAR(8),
                    entry_level  INTEGER,
                    UNIQUE (code, kl_type, autype, bsp_date, bsp_type, is_buy, time_key)
                )
                """
            )
            # 由 WebAPI/init.sql 预建（或历史库遗留）的 bsp_index 没有这两列：
            # 只靠上面的 CREATE TABLE IF NOT EXISTS 补不上，首次 catch-up 写
            # is_sure 会报 "column is_sure does not exist"。这里惰性补列。
            cur.execute(
                "ALTER TABLE bsp_index ADD COLUMN IF NOT EXISTS is_sure BOOLEAN NOT NULL DEFAULT TRUE"
            )
            cur.execute(
                "ALTER TABLE bsp_index ADD COLUMN IF NOT EXISTS ladder VARCHAR(32)"
            )
            # 介入点候选三列（chan-entry-point-candidate）：惰性补列，幂等。
            # `entry_point` 标记介入点成立（暂存时点语义，随重算可翻转），
            # `entry_method`（'qjt' 区间套 / 'aux' 辅助确认）、`entry_level`
            # （方法1 实际递归层数）为诊断信息。老库旧行默认 FALSE/NULL。
            cur.execute(
                "ALTER TABLE bsp_index ADD COLUMN IF NOT EXISTS entry_point BOOLEAN NOT NULL DEFAULT FALSE"
            )
            cur.execute(
                "ALTER TABLE bsp_index ADD COLUMN IF NOT EXISTS entry_method VARCHAR(8)"
            )
            cur.execute(
                "ALTER TABLE bsp_index ADD COLUMN IF NOT EXISTS entry_level INTEGER"
            )
            # 用户可读分级（chan-bsp-grading）：强度分 0~100 与强弱定性。
            # 存成整数/短字符串而不是整段 JSON —— `advice` / `blocked_by` 的
            # 文案随时可能调整，落库会让存量行与新文案并存；分数与定性档位
            # 是稳定的，文案由读取侧按当前口径现算（`bsp_grade.grade_bsp`）。
            cur.execute(
                "ALTER TABLE bsp_index ADD COLUMN IF NOT EXISTS grade_score SMALLINT"
            )
            cur.execute(
                "ALTER TABLE bsp_index ADD COLUMN IF NOT EXISTS grade_qual VARCHAR(8)"
            )
            # 独立上下文轴（Phase 5 Task 5.5）：资金 15 + 板块 10 + 情绪 5 = 0~30。
            # 与 `grade_score` 完全独立，不参与三道边界，也不进配置指纹。
            # NULL = 未评估（存量行 / 当次外部数据缺失），不是 0。
            # `context_json` 记录三轴明细与 missing 轴名，便于回测与排查。
            cur.execute(
                "ALTER TABLE bsp_index ADD COLUMN IF NOT EXISTS context_score SMALLINT"
            )
            cur.execute(
                "ALTER TABLE bsp_index ADD COLUMN IF NOT EXISTS context_json JSONB"
            )
            # 阶梯列宽扩容（chan-bsp-ladder-change D5）：三轴组合值如
            # `L2|L2-3|L3-3`（13 字符）超出旧 VARCHAR(2)。幂等：仅当当前宽度
            # 不足时 ALTER，重复执行不报错（information_schema 查当前定义）。
            cur.execute(
                """
                DO $$
                DECLARE cur_len INT;
                BEGIN
                    SELECT character_maximum_length INTO cur_len
                    FROM information_schema.columns
                    WHERE table_name = 'bsp_index' AND column_name = 'ladder';
                    IF cur_len IS NOT NULL AND cur_len < 16 THEN
                        ALTER TABLE bsp_index ALTER COLUMN ladder TYPE VARCHAR(16);
                    END IF;
                END $$;
                """
            )
            # 五轴组合扩容（chan-standard-bsp2-change D6）：T2 五轴组合如
            # `P1|S3|C2|K3|T1`（14 字符），取 32 留余量。幂等同上。
            cur.execute(
                """
                DO $$
                DECLARE cur_len INT;
                BEGIN
                    SELECT character_maximum_length INTO cur_len
                    FROM information_schema.columns
                    WHERE table_name = 'bsp_index' AND column_name = 'ladder';
                    IF cur_len IS NOT NULL AND cur_len < 32 THEN
                        ALTER TABLE bsp_index ALTER COLUMN ladder TYPE VARCHAR(32);
                    END IF;
                END $$;
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS chan_snapshot (
                    code       VARCHAR NOT NULL,
                    kl_type    VARCHAR NOT NULL,
                    autype     VARCHAR NOT NULL DEFAULT 'QFQ',
                    pickle     BYTEA NOT NULL,
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    PRIMARY KEY (code, kl_type, autype)
                )
                """
            )
            # 配置指纹（chan-standard-bsp D11）：快照续算只重算未确认尾部，
            # 已确认前缀里的旧口径买卖点会原样保留。切档位后必须靠指纹识别
            # 并强制全量重算，否则新旧口径会混在同一份 bsp_index 里。
            cur.execute(
                "ALTER TABLE chan_snapshot ADD COLUMN IF NOT EXISTS config_fingerprint VARCHAR"
            )
        conn.commit()
    finally:
        conn.close()


def upsert_chan_structure(code: str, kl_type: str, autype: str, structure: dict) -> None:
    """写入或更新缠论结构 JSONB。"""
    _ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        return
    try:
        with conn.cursor() as cur:
            cur.execute(
                """INSERT INTO chan_structure (code, kl_type, autype, structure)
                   VALUES (%s, %s, %s, %s::jsonb)
                   ON CONFLICT (code, kl_type, autype) DO UPDATE SET
                     structure  = EXCLUDED.structure,
                     updated_at = NOW()""",
                (code, kl_type, autype, json.dumps(structure, ensure_ascii=False)),
            )
        conn.commit()
    finally:
        conn.close()


def get_chan_structure(code: str, kl_type: str, autype: str = "QFQ") -> Optional[dict]:
    """获取缠论结构。"""
    _ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        return None
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT structure FROM chan_structure WHERE code=%s AND kl_type=%s AND autype=%s",
                (code, kl_type, autype),
            )
            row = cur.fetchone()
    finally:
        conn.close()
    if row:
        raw = row[0]
        if isinstance(raw, str):
            return json.loads(raw)
        return raw
    return None


def upsert_bsp_index(
    code: str,
    kl_type: str,
    autype: str,
    bsp_date: str,
    bsp_type: str,
    is_buy: bool,
    price: float,
    time_key: str,
) -> None:
    """写入买卖点索引（INSERT ON CONFLICT DO NOTHING）。

    is_sure 走列默认值 TRUE（bsp-sure-annotation D2：该遗留单行写路径不携带
    确认推导，保守按已确认写入；主链路 persist_full_set 全集替换携带准确值）。
    """
    if _norm_date_str(bsp_date) < bsp_retention_cutoff().isoformat():
        return
    _ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        return
    try:
        with conn.cursor() as cur:
            cur.execute(
                """INSERT INTO bsp_index (code, kl_type, autype, bsp_date, bsp_type, is_buy, price, time_key)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                   ON CONFLICT (code, kl_type, autype, bsp_date, bsp_type, is_buy, time_key) DO NOTHING""",
                (code, kl_type, autype, bsp_date, bsp_type, is_buy, price, time_key),
            )
        conn.commit()
    finally:
        conn.close()


def _date_range_conditions(
    date_from: str, date_to: str, conditions: list[str], params: list[Any]
) -> None:
    """日期范围条件追加（bsp-page-change 2.6/D5/D7）：半开区间 `[date_from, date_to + 1)`。

    只传一端单边过滤、双空不过滤；date_to 含当日（闭区间语义），实现为
    Python 侧 `date.fromisoformat(date_to) + 1 day` 后与 bsp_date（DATE 列）比较。
    """
    if date_from:
        conditions.append("b.bsp_date >= %s")
        params.append(_date.fromisoformat(date_from))
    if date_to:
        conditions.append("b.bsp_date < %s")
        params.append(_date.fromisoformat(date_to) + timedelta(days=1))


def query_bsp(
    kl_type: str = "",
    date_from: str = "",
    date_to: str = "",
    bsp_types: Optional[list[str]] = None,
    is_buy: Optional[bool] = None,
    keyword: str = "",
    page: int = 1,
    page_size: int = 20,
    is_sure: Optional[bool] = None,
    ladder: str = "",
    entry_only: bool = False,
    exclude_minor: bool = False,
    grade_quals: Optional[list[str]] = None,
    grade_score_min: Optional[int] = None,
    grade_score_max: Optional[int] = None,
    time_from: str = "",
    time_to: str = "",
    change_pct_min: Optional[float] = None,
    change_pct_max: Optional[float] = None,
    sort_specs: Optional[list[tuple[str, str]]] = None,
) -> dict:
    """条件查询买卖点，返回 {items, total, page, page_size}。

    bsp-page-change 2.3/2.6：keyword（code/name/name_py ILIKE）与
    kl_type/is_buy/date_from~date_to（半开区间范围，D7）全部下推进
    同一 WHERE，COUNT 与分页共用该条件，total = 过滤后总数；无命中返回
    list=[] 且 total=0。行业信息不再逐行查询（N+1），由 router 层按页批量取。

    bsp_types（design D11）：原始枚举集合（如 ['2'] 或 ['3a','3b']），IN 匹配；
    方向语义由 is_buy 承载（router 层从方向化标签解析）。空列表不过滤。

    is_sure（bsp-sure-annotation D3）：确认状态三态过滤——True 只回已确认行、
    False 只回未确认行、None 不过滤；与 keyword 等条件下推同一 WHERE，
    COUNT 与分页共用。响应每行携带 is_sure。

    entry_only（chan-entry-point-candidate 4.3）：介入点伪类型过滤——
    True 时追加 `entry_point = TRUE`（router 层从 entry/entry1/entry2/entry3
    伪类型解析；bsp_types 已带家族约束，如 entry1 → ['1','1p']）。
    响应每行携带 entry_point/entry_method/entry_level（伪类型筛选与
    列表「类型包含」展示共用）。

    **ST 过滤（exclude-st-stocks D6 读侧补齐）**：ST 排除只作用于写入侧（重算
    入口 return None），存量 ST 行仍在 bsp_index 里。读侧必须同样过滤，否则
    买卖点页、区间套与行业聚合仍会展示已停止分析的 ST 标的。谓词复用
    `stock_store.ST_EXCLUDE_SQL`（单一判定来源），因此 FROM 必须 LEFT JOIN
    stock——本函数原已有该 join，仅补谓词。

    exclude_minor：买卖点页列表默认不展示细级别（5m / 15m）。只在未显式指定
    kl_type 时生效（追加 `b.kl_type NOT IN ('5m', '15m')`）；显式传 kl_type=5m/15m
    时按明确条件查询，不排除。默认 False 以兼容信号台账、企微推送、任务范围
    固化等内部调用方（它们需要全量周期）。

    新增过滤与多条件组合排序：
    - grade_quals / grade_score_min / grade_score_max：证据强度定性档位与分数区间
    - time_from / time_to：买卖点精确时间区间（YYYY-MM-DD HH:MM:SS，同时附加 bsp_date 条件走索引）
    - change_pct_min / change_pct_max：按 DuckDB 最新两根 K 线计算的涨跌幅区间（通过 unnest CTE 联查）
    - sort_specs：白名单多字段排序 ``[(field, 'asc'|'desc'), ...]``
    """
    _ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        return {"items": [], "total": 0, "page": page, "page_size": page_size}

    conditions = [ST_EXCLUDE_SQL]
    params: list[Any] = []

    if kl_type:
        conditions.append("b.kl_type = %s")
        params.append(kl_type)
    elif exclude_minor:
        ph = ", ".join(["%s"] * len(MINOR_KL_TYPES))
        conditions.append(f"b.kl_type NOT IN ({ph})")
        params.extend(MINOR_KL_TYPES)
    _date_range_conditions(date_from, date_to, conditions, params)
    if time_from:
        conditions.append("b.bsp_date >= %s")
        params.append(_date.fromisoformat(time_from[:10]))
        conditions.append("b.time_key >= %s")
        params.append(time_from)
    if time_to:
        conditions.append("b.bsp_date < %s")
        params.append(_date.fromisoformat(time_to[:10]) + timedelta(days=1))
        conditions.append("b.time_key <= %s")
        params.append(time_to)
    if bsp_types:
        ph = ", ".join(["%s"] * len(bsp_types))
        conditions.append(f"b.bsp_type IN ({ph})")
        params.extend(bsp_types)
    if is_buy is not None:
        conditions.append("b.is_buy = %s")
        params.append(is_buy)
    if is_sure is not None:
        conditions.append("b.is_sure = %s")
        params.append(is_sure)
    if ladder:
        # 存量行 ladder 为 NULL → 按 is_sure 兜底映射后匹配（同 ladder_of_legacy）：
        # L4 与 L2 能命中存量行，L1/L3 不命中（存量数据无该信息，值域只有 L4/L2）
        conditions.append(
            "COALESCE(b.ladder, CASE WHEN b.is_sure THEN 'L4' ELSE 'L2' END) = %s"
        )
        params.append(ladder)
    if entry_only:
        conditions.append("b.entry_point = TRUE")
    if grade_quals:
        ph = ", ".join(["%s"] * len(grade_quals))
        conditions.append(f"b.grade_qual IN ({ph})")
        params.extend(grade_quals)
    if grade_score_min is not None:
        conditions.append("b.grade_score >= %s")
        params.append(int(grade_score_min))
    if grade_score_max is not None:
        conditions.append("b.grade_score <= %s")
        params.append(int(grade_score_max))
    if keyword:
        kw = f"%{keyword}%"
        conditions.append("(b.code ILIKE %s OR s.name ILIKE %s OR s.name_py ILIKE %s)")
        params.extend([kw, kw, kw])

    needs_price_join = (
        change_pct_min is not None
        or change_pct_max is not None
        or any(f in _PRICE_SORT_FIELDS for f, _ in (sort_specs or []))
    )

    cte_sql = ""
    cte_params: list[Any] = []
    px_join_sql = ""
    px_select_sql = ""
    if needs_price_join:
        price_map = fetch_all_current_prices(kl_type=kl_type)
        px_codes: list[str] = []
        px_kls: list[str] = []
        px_prices: list[float] = []
        px_pcts: list[float] = []
        for (c_val, p_val), (cur_p, chg_p) in price_map.items():
            px_codes.append(c_val)
            px_kls.append(p_val)
            px_prices.append(float(cur_p))
            px_pcts.append(float(chg_p))
        cte_sql = (
            "WITH px AS ("
            " SELECT * FROM unnest(%s::text[], %s::text[], %s::double precision[], %s::double precision[])"
            " AS t(code, kl_type, current_price, change_pct)"
            ") "
        )
        cte_params = [px_codes, px_kls, px_prices, px_pcts]
        px_join_sql = "LEFT JOIN px ON b.code = px.code AND b.kl_type = px.kl_type"
        px_select_sql = ", COALESCE(px.current_price, 0.0), COALESCE(px.change_pct, 0.0)"
        if change_pct_min is not None:
            conditions.append("COALESCE(px.change_pct, 0.0) >= %s")
            params.append(float(change_pct_min))
        if change_pct_max is not None:
            conditions.append("COALESCE(px.change_pct, 0.0) <= %s")
            params.append(float(change_pct_max))

    where_clause = ""
    if conditions:
        where_clause = "WHERE " + " AND ".join(conditions)

    order_parts: list[str] = []
    if sort_specs:
        for field, direction in sort_specs:
            expr = BSP_SORT_FIELDS[field]
            dir_sql = "ASC" if direction == "asc" else "DESC"
            nulls = " NULLS LAST" if field == "grade_score" else ""
            order_parts.append(f"{expr} {dir_sql}{nulls}")
    order_parts.append(
        "b.bsp_date DESC, b.time_key DESC, b.code, b.kl_type, b.bsp_type, b.is_buy, b.autype"
    )
    order_by_sql = ", ".join(order_parts)

    try:
        with conn.cursor() as cur:
            # COUNT 与分页共用同一 WHERE（keyword 依赖 stock join，涨跌幅依赖 px join）
            cur.execute(
                f"""
                {cte_sql}SELECT COUNT(*)
                FROM bsp_index b
                LEFT JOIN stock s ON b.code = s.code
                {px_join_sql}
                {where_clause}
                """,
                cte_params + params,
            )
            total = cur.fetchone()[0]

            offset = (page - 1) * page_size
            cur.execute(
                f"""
                {cte_sql}SELECT b.code, b.kl_type, b.autype, b.bsp_date, b.bsp_type,
                       b.is_buy, b.price, b.time_key,
                       COALESCE(s.name, b.code) AS stock_name,
                       b.is_sure, b.ladder,
                       b.entry_point, b.entry_method, b.entry_level,
                       b.grade_score, b.grade_qual,
                       b.context_score, b.context_json{px_select_sql}
                FROM bsp_index b
                LEFT JOIN stock s ON b.code = s.code
                {px_join_sql}
                {where_clause}
                ORDER BY {order_by_sql}
                LIMIT %s OFFSET %s
                """,
                cte_params + params + [page_size, offset],
            )
            rows = cur.fetchall()
    finally:
        conn.close()

    items = []
    for row in rows:
        if needs_price_join:
            (code_val, kt, at, bd, bt, ib, price, tk, stock_name, sure, ladder_raw,
             entry_pt, entry_m, entry_lv, grade_score, grade_qual,
             context_score, context_json, cur_px, chg_pct) = row
        else:
            (code_val, kt, at, bd, bt, ib, price, tk, stock_name, sure, ladder_raw,
             entry_pt, entry_m, entry_lv, grade_score, grade_qual,
             context_score, context_json) = row
            cur_px, chg_pct = None, None
        item: dict[str, Any] = {
            "code": code_val,
            "name": stock_name,
            "kl_type": kt,
            "autype": at,
            "bsp_date": bd.isoformat() if hasattr(bd, "isoformat") else str(bd),
            "bsp_type": bt,
            "is_buy": ib,
            "price": price,
            "time_key": tk,
            "is_sure": sure,
            "ladder": ladder_raw,
            "entry_point": entry_pt,
            "entry_method": entry_m,
            "entry_level": entry_lv,
            "grade_score": grade_score,
            "grade_qual": grade_qual,
            "context_score": context_score,
            "context_json": context_json,
        }
        if needs_price_join:
            item["current_price"] = float(cur_px or 0.0)
            item["change_pct"] = float(chg_pct or 0.0)
        items.append(item)

    return {"items": items, "total": total, "page": page, "page_size": page_size}


def query_bsp_aggregate(
    kl_type: str = "",
    date_from: str = "",
    date_to: str = "",
    bsp_type: str = "",
    is_buy: Optional[bool] = None,
    exclude_minor: bool = False,
) -> list[dict]:
    """GROUP BY 主行业聚合买卖点。

    bsp-page-change 2.6：date 参数连带升级为 date_from/date_to（半开区间
    `[date_from, date_to + 1)`），与主查询 query_bsp 语义保持一致，避免契约漂移。

    **ST 过滤**：与 query_bsp 同口径（`ST_EXCLUDE_SQL`），故补 LEFT JOIN stock。
    缺失该过滤会让行业聚合把已排除分析的 ST 标的计入行业信号密度。

    exclude_minor：与 query_bsp 同口径——未指定 kl_type 且为 True 时排除
    5m / 15m（买卖点页板块聚合默认不含细级别）。
    """
    _ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        return []

    # 仅取 akshare 旧行的主行业（sector_type IS NULL）：sector_map 行的 rank 也是 0，
    # 不过滤会让同一只股按 sw1/sw2/gn/csrc/region 各贡献一次，行业计数放大 5–30 倍。
    conditions = ["si.rank = 0", "si.sector_type IS NULL", ST_EXCLUDE_SQL]
    params: list[Any] = []

    if kl_type:
        conditions.append("b.kl_type = %s")
        params.append(kl_type)
    elif exclude_minor:
        ph = ", ".join(["%s"] * len(MINOR_KL_TYPES))
        conditions.append(f"b.kl_type NOT IN ({ph})")
        params.extend(MINOR_KL_TYPES)
    _date_range_conditions(date_from, date_to, conditions, params)
    if bsp_type:
        conditions.append("b.bsp_type = %s")
        params.append(bsp_type)
    if is_buy is not None:
        conditions.append("b.is_buy = %s")
        params.append(is_buy)

    where_clause = "WHERE " + " AND ".join(conditions)

    try:
        with conn.cursor() as cur:
            cur.execute(
                f"""
                SELECT si.industry_name, COUNT(*) AS cnt
                FROM bsp_index b
                JOIN stock_industry si ON b.code = si.code
                LEFT JOIN stock s ON b.code = s.code
                {where_clause}
                GROUP BY si.industry_name
                ORDER BY cnt DESC
                """,
                params,
            )
            rows = cur.fetchall()
    finally:
        conn.close()

    return [{"industry": r[0], "count": r[1]} for r in rows]


def get_bsp_by_code(code: str, kl_types: Optional[list[str]] = None) -> list[dict]:
    """获取指定股票的多级别买卖点（区间套）。

    bsp-page-change 2.5：kl_types IN 改为参数化占位符，消除字符串拼接注入面。

    **ST 过滤**：与 query_bsp 同口径（`ST_EXCLUDE_SQL`）。ST 标的返回空列表
    ——其买卖点已不再维护，返回存量行会让区间套展示过期结论。
    """
    _ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        return []

    if kl_types:
        placeholders = ", ".join(["%s"] * len(kl_types))
        sql = f"""
            SELECT b.code, b.kl_type, b.autype, b.bsp_date, b.bsp_type,
                   b.is_buy, b.price, b.time_key, b.is_sure, b.ladder,
                   b.entry_point, b.entry_method, b.entry_level
            FROM bsp_index b
            LEFT JOIN stock s ON b.code = s.code
            WHERE b.code = %s AND b.kl_type IN ({placeholders})
              AND {ST_EXCLUDE_SQL}
            ORDER BY b.bsp_date DESC, b.kl_type
        """
        params: tuple = (code, *kl_types)
    else:
        sql = f"""
            SELECT b.code, b.kl_type, b.autype, b.bsp_date, b.bsp_type,
                   b.is_buy, b.price, b.time_key, b.is_sure, b.ladder,
                   b.entry_point, b.entry_method, b.entry_level
            FROM bsp_index b
            LEFT JOIN stock s ON b.code = s.code
            WHERE b.code = %s AND {ST_EXCLUDE_SQL}
            ORDER BY b.bsp_date DESC, b.kl_type
        """
        params = (code,)

    try:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            rows = cur.fetchall()
    finally:
        conn.close()

    return [
        {
            "code": r[0],
            "kl_type": r[1],
            "autype": r[2],
            "bsp_date": r[3].isoformat() if hasattr(r[3], "isoformat") else str(r[3]),
            "bsp_type": r[4],
            "is_buy": r[5],
            "price": r[6],
            "time_key": r[7],
            "is_sure": r[8],
            # ladder 原样返回（NULL = 未定级，见上方 query_bsp 的同口径说明）
            "ladder": r[9],
            # 介入点候选（chan-entry-point-candidate 4.3）：区间套行同样携带
            "entry_point": r[10],
            "entry_method": r[11],
            "entry_level": r[12],
        }
        for r in rows
    ]


def save_snapshot(code: str, kl_type: str, autype: str, pickle_bytes: bytes,
                  fingerprint: Optional[str] = None) -> None:
    """保存 CChan pickle 快照（连同买卖点配置指纹）。"""
    _ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        return
    try:
        with conn.cursor() as cur:
            cur.execute(
                """INSERT INTO chan_snapshot (code, kl_type, autype, pickle, config_fingerprint)
                   VALUES (%s, %s, %s, %s, %s)
                   ON CONFLICT (code, kl_type, autype) DO UPDATE SET
                     pickle     = EXCLUDED.pickle,
                     config_fingerprint = EXCLUDED.config_fingerprint,
                     updated_at = NOW()""",
                (code, kl_type, autype, psycopg2.Binary(pickle_bytes), fingerprint),
            )
        conn.commit()
    finally:
        conn.close()


def get_snapshot(code: str, kl_type: str, autype: str = "QFQ") -> Optional[bytes]:
    """获取 CChan pickle 快照。"""
    _ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        return None
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT pickle FROM chan_snapshot WHERE code=%s AND kl_type=%s AND autype=%s",
                (code, kl_type, autype),
            )
            row = cur.fetchone()
    finally:
        conn.close()
    if row and row[0]:
        return bytes(row[0])
    return None


def get_snapshot_fingerprint(code: str, kl_type: str, autype: str = "QFQ") -> Optional[str]:
    """获取快照记录的买卖点配置指纹。

    Returns:
        指纹字符串；快照不存在或该行未记录指纹（改造前的存量行）时返回 None。
        调用方应把 ``None`` 视为「不匹配」，即强制全量重算——
        存量行的口径未知，不能假定它属于当前档位。
    """
    _ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        return None
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT config_fingerprint FROM chan_snapshot "
                "WHERE code=%s AND kl_type=%s AND autype=%s",
                (code, kl_type, autype),
            )
            row = cur.fetchone()
    finally:
        conn.close()
    return row[0] if row else None


def get_industries_for_codes(codes: list[str], limit: int = 3) -> dict[str, list[str]]:
    """按页批量获取股票行业名（rank 升序取前 limit 个，bsp-page-change 2.4）。

    单条 SQL 替代逐行 N+1 查询；返回 {code: [industry_name, ...]}，未命中行业不出现。
    优先取旧 akshare 行（sector_type IS NULL）；某股票无旧行时回退麦蕊行业短名（sw1/sw2/csrc）。
    """
    if not codes:
        return {}
    conn = _get_pg_conn()
    if conn is None:
        return {}
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT code, industry_name
                FROM stock_industry
                WHERE code = ANY(%s) AND rank < %s AND sector_type IS NULL
                ORDER BY code, rank, industry_name
                """,
                (codes, limit),
            )
            rows = cur.fetchall()
            result: dict[str, list[str]] = {}
            for code_val, name in rows:
                result.setdefault(code_val, []).append(name)

            missing = [c for c in codes if c not in result]
            if missing:
                from .stock_store import sector_short_name

                cur.execute(
                    """
                    SELECT code, industry_name, short_name, sector_type
                    FROM stock_industry
                    WHERE code = ANY(%s) AND sector_type IN ('sw1', 'sw2', 'csrc')
                    ORDER BY code,
                             CASE sector_type WHEN 'sw1' THEN 1 WHEN 'sw2' THEN 2 ELSE 3 END,
                             rank,
                             industry_name
                    """,
                    (missing,),
                )
                for code_val, full_name, short_name, stype in cur.fetchall():
                    label = (short_name or "").strip() or sector_short_name(full_name, stype)
                    if not label:
                        continue
                    bucket = result.setdefault(code_val, [])
                    if label not in bucket and len(bucket) < limit:
                        bucket.append(label)
    finally:
        conn.close()

    return result


def fetch_current_prices(keys: list[tuple[str, str]]) -> dict[tuple[str, str], tuple[float, float]]:
    """按页批量取股票最新两根 K 线收盘价 → 现价/涨跌幅（bsp-page-change 2.4）。

    keys 为 (code, kl_type) 列表（kl_type 用 bsp 词表值，如 "D"），按 (code, kl_type)
    覆盖整页（≤ page_size 只）；按 (code, kl_type) 分区取最新两根，current_price =
    最新收盘价，change_pct = (最新 - 前收) / 前收 * 100（无前收时为 0）。

    复权口径按级别决定（分钟级只有不复权、日线及以上前复权，见 `autype_for`）：
    一页可能混有分钟与日线键，因此按 autype 分组查询，不能整页写死 QFQ。

    DuckDB 被灌数锁住/不可用时降级返回空映射（调用方给 0，列表照常渲染，不阻塞）。
    """
    if not keys:
        return {}
    # bsp 词表 -> DuckDB 枚举名（D1 桥接）；未知词表的行跳过
    pairs: list[tuple[str, str, str, str]] = []  # (code, period, kl_type_db, autype_db)
    for code, period in keys:
        kl_type = PERIOD_MAP.get(period)
        if kl_type is None:
            continue
        pairs.append((code, period, kl_type.name, autype_for(kl_type).name))
    if not pairs:
        return {}

    closes: dict[tuple[str, str], dict[int, float]] = {}
    try:
        from ChanAnalyse.DataAPI.KLineStore import DEFAULT_DB_PATH, KLineStore, path_available

        from .config import DUCKDB_PATH

        db_path = DUCKDB_PATH if path_available(DUCKDB_PATH) else DEFAULT_DB_PATH
        with KLineStore(db_path, read_only=True) as store:
            for autype_db in sorted({a for _, _, _, a in pairs}):
                group = [(c, k) for c, _, k, a in pairs if a == autype_db]
                codes = sorted({c for c, _ in group})
                kl_names = sorted({k for _, k in group})
                code_ph = ", ".join(["?"] * len(codes))
                kl_ph = ", ".join(["?"] * len(kl_names))
                rows = store.execute(
                    f"""
                    SELECT code, kl_type, close, rn FROM (
                        SELECT code, kl_type, close,
                               ROW_NUMBER() OVER (PARTITION BY code, kl_type ORDER BY time_key DESC) AS rn
                        FROM kline
                        WHERE code IN ({code_ph}) AND kl_type IN ({kl_ph}) AND autype = ?
                    ) t WHERE rn <= 2
                    """,
                    codes + kl_names + [autype_db],
                )
                for code_val, kl_name, close, rn in rows:
                    closes.setdefault((code_val, kl_name), {})[int(rn)] = float(close)
    except Exception as e:  # 锁冲突/文件缺失等：降级为 0，不阻塞列表
        log.warning("DuckDB 现价批量查询失败，降级为 0: %s", e)
        return {}

    result: dict[tuple[str, str], tuple[float, float]] = {}
    for code, period, kl_name, _autype_db in pairs:
        two = closes.get((code, kl_name), {})
        cur_close = two.get(1)
        if cur_close is None:
            continue
        prev_close = two.get(2)
        if prev_close:
            change_pct = (cur_close - prev_close) / prev_close * 100.0
        else:
            change_pct = 0.0
        result[(code, period)] = (cur_close, round(change_pct, 2))
    return result


def fetch_all_current_prices(
    kl_type: str = "",
) -> dict[tuple[str, str], tuple[float, float]]:
    """按周期批量取 DuckDB 全市场最新两根 K 线收盘价 → ``{(code, bsp_period): (cur_close, change_pct)}``。

    带 60s 进程内缓存（key 含 DuckDB 文件 mtime，灌数更新后自动失效），供涨跌幅筛选与排序使用。
    """
    from ChanAnalyse.DataAPI.KLineStore import DEFAULT_DB_PATH, KLineStore, path_available

    from .config import DUCKDB_PATH

    if kl_type and kl_type in PERIOD_MAP:
        target_periods = [kl_type]
        kl_scope = kl_type
    else:
        target_periods = list(_BSP_PERIOD_CANONICAL)
        kl_scope = "ALL"

    pairs: list[tuple[str, str, str]] = []  # (period, kl_name, autype_name)
    for period in target_periods:
        kt_enum = PERIOD_MAP.get(period)
        if kt_enum is None:
            continue
        pairs.append((period, kt_enum.name, autype_for(kt_enum).name))
    if not pairs:
        return {}

    db_path = DUCKDB_PATH if path_available(DUCKDB_PATH) else DEFAULT_DB_PATH
    try:
        db_mtime = os.path.getmtime(db_path) if path_available(db_path) else 0.0
    except OSError:
        db_mtime = 0.0

    cache_key = (db_path, db_mtime, kl_scope)
    now_mono = time.monotonic()
    with _PRICE_SNAPSHOT_LOCK:
        cached = _PRICE_SNAPSHOT_CACHE.get(cache_key)
        if cached and (now_mono - cached[0]) < _PRICE_SNAPSHOT_TTL_SECONDS:
            return cached[1]

    rev_map = {kl_name: period for period, kl_name, _ in pairs}
    where_parts = ["(kl_type = ? AND autype = ?)" for _ in pairs]
    sql_params: list[Any] = []
    for _, kl_name, autype_name in pairs:
        sql_params.extend([kl_name, autype_name])

    closes: dict[tuple[str, str], dict[int, float]] = {}
    try:
        with KLineStore(db_path, read_only=True) as store:
            rows = store.execute(
                f"""
                SELECT code, kl_type, close, rn FROM (
                    SELECT code, kl_type, close,
                           ROW_NUMBER() OVER (PARTITION BY code, kl_type, autype ORDER BY time_key DESC) AS rn
                    FROM kline
                    WHERE {' OR '.join(where_parts)}
                ) t WHERE rn <= 2
                """,
                sql_params,
            )
            for code_val, kl_name, close, rn in rows:
                period = rev_map.get(kl_name)
                if period is not None:
                    closes.setdefault((code_val, period), {})[int(rn)] = float(close)
    except Exception as e:  # noqa: BLE001
        log.warning("DuckDB 全量现价快照查询失败，降级为空映射: %s", e)
        return {}

    snapshot: dict[tuple[str, str], tuple[float, float]] = {}
    for (code_val, period), two in closes.items():
        cur_close = two.get(1)
        if cur_close is None:
            continue
        prev_close = two.get(2)
        change_pct = ((cur_close - prev_close) / prev_close * 100.0) if prev_close else 0.0
        snapshot[(code_val, period)] = (cur_close, round(change_pct, 2))

    with _PRICE_SNAPSHOT_LOCK:
        # 清理过期或旧 mtime 项，防止缓存随灌数无限增长
        stale_keys = [
            k for k, (ts, _) in _PRICE_SNAPSHOT_CACHE.items()
            if (now_mono - ts) >= _PRICE_SNAPSHOT_TTL_SECONDS or (k[0] == db_path and k[1] != db_mtime)
        ]
        for k in stale_keys:
            _PRICE_SNAPSHOT_CACHE.pop(k, None)
        _PRICE_SNAPSHOT_CACHE[cache_key] = (now_mono, snapshot)
    return snapshot


def get_price_at(code: str, kl_type: str, time_key: str) -> Optional[dict]:
    """取该股票指定周期上不晚于 time_key 的最近一根 K 线收盘价（bsp-page-change D12）。

    监控弹窗价格联动用：加入监控即加入「所选时间点的价格」。kl_type 为 bsp 词表值
    （D/W/M/30m/60m），经 PERIOD_MAP 桥接为 DuckDB 枚举名。无数据返回 None（调用方 404）。
    """
    from ChanAnalyse.DataAPI.KLineStore import DEFAULT_DB_PATH, KLineStore, path_available

    from .config import DUCKDB_PATH

    kl_name = PERIOD_MAP.get(kl_type)
    if kl_name is None:
        return None
    db_path = DUCKDB_PATH if path_available(DUCKDB_PATH) else DEFAULT_DB_PATH
    try:
        with KLineStore(db_path, read_only=True) as store:
            rows = store.execute(
                """
                SELECT time_key, close FROM kline
                WHERE code = ? AND kl_type = ? AND autype = ? AND time_key <= ?
                ORDER BY time_key DESC LIMIT 1
                """,
                [code, kl_name.name, autype_for(kl_name).name, time_key],
            )
    except Exception as e:  # 锁冲突/文件缺失：与 fetch_current_prices 同口径降级
        log.warning("price-at 查询失败: %s %s %s: %s", code, kl_type, time_key, e)
        return None
    if not rows:
        return None
    tk, close = rows[0]
    return {"price": float(close), "time_key": str(tk)}


# ---- 近 1 年窗口内增量差异同步 + 过期数据分批清理 ----


def _delete_bsp_keys(
    cur, code: str, kl_type: str, autype: str, keys: list[tuple]
) -> int:
    """按精确唯一键删除窗口内已失效/位移的少量行。"""
    if not keys:
        return 0
    cur.executemany(
        """DELETE FROM bsp_index
            WHERE code=%s AND kl_type=%s AND autype=%s
              AND bsp_date=%s AND bsp_type=%s AND is_buy=%s AND time_key=%s""",
        [(code, kl_type, autype, bd, bt, ib, tk) for (bd, bt, ib, tk) in keys],
    )
    return cur.rowcount


def _update_bsp_rows(
    cur, code: str, kl_type: str, autype: str, rows: list[tuple]
) -> int:
    """按精确唯一键更新发生属性变更的少量行。"""
    if not rows:
        return 0
    cur.executemany(
        """UPDATE bsp_index
              SET price=%s, is_sure=%s, ladder=%s,
                  entry_point=%s, entry_method=%s, entry_level=%s,
                  grade_score=%s, grade_qual=%s,
                  context_score=%s, context_json=%s::jsonb
            WHERE code=%s AND kl_type=%s AND autype=%s
              AND bsp_date=%s AND bsp_type=%s AND is_buy=%s AND time_key=%s""",
        [
            (
                pr,
                su,
                ld,
                ep,
                em,
                el,
                gs,
                gq,
                cs,
                None if cj is None else json.dumps(cj, ensure_ascii=False),
                code,
                kl_type,
                autype,
                bd,
                bt,
                ib,
                tk,
            )
            for (bd, bt, ib, pr, tk, su, ld, ep, em, el, gs, gq, cs, cj) in rows
        ],
    )
    return cur.rowcount


def _bsp_vals_equal(existing_vals: tuple, desired_vals: tuple) -> bool:
    """比较同一唯一键下存量行与目标行的 10 个非键属性列是否完全一致。

    列序: (price, is_sure, ladder, entry_point, entry_method, entry_level,
           grade_score, grade_qual, context_score, context_json)
    """
    e_pr, e_su, e_ld, e_ep, e_em, e_el, e_gs, e_gq, e_cs, e_cj = existing_vals
    d_pr, d_su, d_ld, d_ep, d_em, d_el, d_gs, d_gq, d_cs, d_cj = desired_vals
    if not math.isclose(float(e_pr), float(d_pr), rel_tol=1e-9, abs_tol=1e-9):
        return False
    if bool(e_su) != bool(d_su) or bool(e_ep) != bool(d_ep):
        return False
    if (e_ld, e_em, e_el, e_gs, e_gq, e_cs) != (d_ld, d_em, d_el, d_gs, d_gq, d_cs):
        return False
    return _norm_json_obj(e_cj) == _norm_json_obj(d_cj)


def _insert_bsp_rows(cur, code: str, kl_type: str, autype: str, bsp_rows) -> int:
    """层 1 幂等：唯一键 + ON CONFLICT DO NOTHING（防并发/集合内重复写）。

    bsp_rows 为 14 元行 (bsp_date, bsp_type, is_buy, price, time_key, is_sure,
    ladder, entry_point, entry_method, entry_level, grade_score, grade_qual,
    context_score, context_json)
    （is_sure 由 bsp-sure-annotation D1/D5、ladder 由 bsp-ladder-change D1、
    介入点三列由 chan-entry-point-candidate D6、分级两列由 chan-bsp-grading
    均由 incremental_engine 推导后传入；context 两列由 Phase 5 Task 5.5
    **独立**推导——context_json 为可 JSON 序列化的 dict，None = 未评估）。
    """
    if not bsp_rows:
        return 0
    cur.executemany(
        """INSERT INTO bsp_index (code, kl_type, autype, bsp_date, bsp_type, is_buy, price, time_key, is_sure, ladder, entry_point, entry_method, entry_level, grade_score, grade_qual, context_score, context_json)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb)
           ON CONFLICT (code, kl_type, autype, bsp_date, bsp_type, is_buy, time_key) DO NOTHING""",
        [(code, kl_type, autype, bd, bt, ib, pr, tk, su, ld, ep, em, el, gs, gq,
          cs, None if cj is None else json.dumps(cj, ensure_ascii=False))
         for (bd, bt, ib, pr, tk, su, ld, ep, em, el, gs, gq, cs, cj) in bsp_rows],
    )
    return cur.rowcount


def _sync_bsp_rows(
    cur,
    code: str,
    kl_type: str,
    autype: str,
    bsp_rows,
    *,
    cutoff_date: Optional[_date | datetime | str] = None,
) -> dict[str, int]:
    """近 1 年窗口内差异同步 bsp_index：禁止全删再插。

    - 早于 cutoff_date 的过期行既不写入，也不在本函数内删除（由日终清理任务统一清理）；
    - 未变化的存量行零写入/零更新/零删除；
    - 新增行增量 INSERT；属性变更行按唯一键精确 UPDATE；
      窗口内已消失（如未确认尾点位移/失效）的行按唯一键精确 DELETE。
    """
    if cutoff_date is None:
        cutoff = bsp_retention_cutoff()
    elif isinstance(cutoff_date, datetime):
        cutoff = cutoff_date.date()
    elif isinstance(cutoff_date, _date):
        cutoff = cutoff_date
    else:
        cutoff = _date.fromisoformat(str(cutoff_date)[:10])
    cutoff_str = cutoff.isoformat()

    desired: dict[tuple, tuple] = {}
    for row in bsp_rows or []:
        bd, bt, ib, pr, tk, su, ld, ep, em, el, gs, gq, cs, cj = row
        bd_str = _norm_date_str(bd)
        if bd_str < cutoff_str:
            continue
        key = (bd_str, str(bt), bool(ib), str(tk))
        if key in desired:
            continue  # 同键首次优先，与 ON CONFLICT DO NOTHING 口径一致
        desired[key] = (bd_str, str(bt), bool(ib), pr, str(tk), su, ld, ep, em, el, gs, gq, cs, cj)

    cur.execute(
        """SELECT bsp_date, bsp_type, is_buy, time_key,
                  price, is_sure, ladder, entry_point, entry_method, entry_level,
                  grade_score, grade_qual, context_score, context_json
             FROM bsp_index
            WHERE code=%s AND kl_type=%s AND autype=%s
              AND bsp_date >= %s""",
        (code, kl_type, autype, cutoff_str),
    )
    existing: dict[tuple, tuple] = {}
    for r in cur.fetchall() or []:
        key = (_norm_date_str(r[0]), str(r[1]), bool(r[2]), str(r[3]))
        existing[key] = tuple(r[4:])

    to_delete_keys = [k for k in existing if k not in desired]
    to_insert_rows: list[tuple] = []
    to_update_rows: list[tuple] = []
    unchanged = 0
    for key, d_row in desired.items():
        if key not in existing:
            to_insert_rows.append(d_row)
            continue
        _, _, _, pr, _, su, ld, ep, em, el, gs, gq, cs, cj = d_row
        desired_vals = (pr, su, ld, ep, em, el, gs, gq, cs, cj)
        if _bsp_vals_equal(existing[key], desired_vals):
            unchanged += 1
        else:
            to_update_rows.append(d_row)

    deleted = _delete_bsp_keys(cur, code, kl_type, autype, to_delete_keys) if to_delete_keys else 0
    updated = _update_bsp_rows(cur, code, kl_type, autype, to_update_rows) if to_update_rows else 0
    inserted = _insert_bsp_rows(cur, code, kl_type, autype, to_insert_rows) if to_insert_rows else 0
    return {
        "total": len(desired),
        "inserted": inserted,
        "updated": updated,
        "deleted": deleted,
        "unchanged": unchanged,
    }


def _upsert_structure(cur, code: str, kl_type: str, autype: str, structure: dict) -> None:
    cur.execute(
        """INSERT INTO chan_structure (code, kl_type, autype, structure)
           VALUES (%s, %s, %s, %s::jsonb)
           ON CONFLICT (code, kl_type, autype) DO UPDATE SET
             structure  = EXCLUDED.structure,
             updated_at = NOW()""",
        (code, kl_type, autype, json.dumps(structure, ensure_ascii=False)),
    )


def _upsert_snapshot(cur, code: str, kl_type: str, autype: str, pickle_bytes: bytes,
                     fingerprint: Optional[str] = None) -> None:
    cur.execute(
        """INSERT INTO chan_snapshot (code, kl_type, autype, pickle, config_fingerprint)
           VALUES (%s, %s, %s, %s, %s)
           ON CONFLICT (code, kl_type, autype) DO UPDATE SET
             pickle     = EXCLUDED.pickle,
             config_fingerprint = EXCLUDED.config_fingerprint,
             updated_at = NOW()""",
        (code, kl_type, autype, psycopg2.Binary(pickle_bytes), fingerprint),
    )


def _advance_cursor(cur, code: str, kl_type_db: str, autype_db: str, last_processed_time: str) -> None:
    """同事务推进 recompute_cursor（游标与数据同生共死，D4 层 3）。

    注意：这里必须走调用方的事务连接，不能用 RecomputeCursor.set()（自连接自提交）。
    """
    cur.execute(
        """
        INSERT INTO recompute_cursor (code, kl_type, autype, last_processed_time)
        VALUES (%s, %s, %s, %s)
        ON CONFLICT (code, kl_type, autype)
        DO UPDATE SET last_processed_time = EXCLUDED.last_processed_time
        """,
        (code, kl_type_db, autype_db, last_processed_time),
    )


def persist_full_set(
    conn,
    code: str,
    kl_type: str,
    autype: str,
    bsp_rows,
    structure: dict,
    pickle_bytes: bytes,
    last_processed_time: str,
    kl_type_db: str,
    autype_db: str,
    config_fingerprint: Optional[str] = None,
    cutoff_date: Optional[_date | datetime | str] = None,
) -> int:
    """近 1 年窗口内增量差异同步（幂等）——在调用方已开启的事务内执行，不 commit。

    不执行全量 DELETE：仅同步 [cutoff_date, ∞) 窗口内新增/变更/位移的行，
    过期行统一由日终全部定时任务完成后的清理任务（prune_expired_bsp_index）删除。
    随后同事务 upsert chan_structure / chan_snapshot 并推进 recompute_cursor。

    kl_type/autype 用 bsp 词表值（如 "D"/"QFQ"）；kl_type_db/autype_db 用 DuckDB
    枚举名（如 "K_DAY"），只出现在 recompute_cursor 边界（D1）。

    返回窗口内有效买卖点行数。
    """
    with conn.cursor() as cur:
        stats = _sync_bsp_rows(
            cur, code, kl_type, autype, bsp_rows, cutoff_date=cutoff_date
        )
        _upsert_structure(cur, code, kl_type, autype, structure)
        _upsert_snapshot(cur, code, kl_type, autype, pickle_bytes, config_fingerprint)
        _advance_cursor(cur, code, kl_type_db, autype_db, last_processed_time)
    return stats["total"]


def prune_expired_bsp_index(
    as_of: Optional[_date | datetime | str] = None,
    *,
    days: Optional[int] = None,
    batch_size: int = 50000,
    conn=None,
) -> dict[str, Any]:
    """分批删除 bsp_index 中早于近 1 年保留窗口（bsp_date < cutoff_date）的过期数据。

    每批提交一次以控制事务体积与锁持有时间；传入 conn 时由调用方管理连接关闭。
    """
    cutoff = bsp_retention_cutoff(as_of, days=days)
    cutoff_str = cutoff.isoformat()
    effective_batch = max(1, int(batch_size))

    owns_conn = conn is None
    if owns_conn:
        conn = _get_pg_conn()
    if conn is None:
        return {
            "cutoff_date": cutoff_str,
            "deleted": 0,
            "batches": 0,
            "skipped": "pg_unavailable",
        }

    total_deleted = 0
    batches = 0
    try:
        while True:
            with conn.cursor() as cur:
                cur.execute(
                    """DELETE FROM bsp_index
                        WHERE ctid IN (
                            SELECT ctid
                              FROM bsp_index
                             WHERE bsp_date < %s
                             LIMIT %s
                        )""",
                    (cutoff_str, effective_batch),
                )
                deleted = int(cur.rowcount or 0)
            if owns_conn:
                conn.commit()
            if deleted <= 0:
                break
            total_deleted += deleted
            batches += 1
        return {
            "cutoff_date": cutoff_str,
            "deleted": total_deleted,
            "batches": batches,
        }
    finally:
        if owns_conn:
            conn.close()


# 模块加载时自动建表
_ensure_tables()
