# -*- coding: utf-8 -*-
"""
板块结构 DAO — `sector_structure` 表的 PG 持久化（Phase 7 Task 7.6）。

为什么是**独立表**而不是 `bsp_index`：
    `bsp_index` 是**个股**买卖点索引，Phase 5 的守门统计会把它当个股信号算
    胜率。板块买卖点混进去会污染分母（板块不是可交易标的，也没有个股的
    涨跌停/停牌语义）。因此板块结构单独落 `sector_structure`，Phase 4 的
    结构轴（`WebAPI/predictions/sector_structure.py`）只读本表。

表契约（与 Phase 4 Task 4.4 一致，字段语义见计划文档）：
    sector_code / kl_type / trade_date  主键（同一结构快照一日一行）
    has_bsp / bsp_types / bsp_is_buy    最近买卖点及其方向
    last_zs_high / last_zs_low / price  最近中枢上下沿与现价
    structure_json                      笔/段/中枢摘要（LLM 与证据链）

    `sector_code` 是**裸码**（`BK0995`），与 `sector_daily.sector_code` 同一码
    空间；`bk.` 前缀只存在于 DuckDB 的 `kline.code`。

PG 不可用（`PG_DSN` 为空 / 连不上 / 执行失败）时**失败开放**：写入返回
False、读取返回 None，不向上抛异常——板块结构是加分项，不能阻断主线判定
与批算脚本其余部分。
"""

import json
import logging
from datetime import date as _date
from datetime import datetime
from typing import Any, Optional

import psycopg2

from .config import PG_DSN

log = logging.getLogger("sector_structure_store")

# PG 连接失败降级状态（仅状态翻转时记一次日志，防止每个请求刷屏）
_pg_down = False


def _get_pg_conn():
    """获取 PG 连接，PG_DSN 未配置或 PG 不可达时返回 None（无数据库模式）。"""
    global _pg_down
    if not PG_DSN:
        return None

    try:
        conn = psycopg2.connect(PG_DSN)
    except psycopg2.Error as e:
        # 不只 OperationalError：畸形 DSN 抛 ProgrammingError/InterfaceError，
        # 若不在这里接住，「失败开放」的承诺会被击穿（第二轮 review M4）。
        if not _pg_down:
            log.warning("PG 不可达，板块结构落库降级为无数据库模式: %s", e)
            _pg_down = True
        return None
    if _pg_down:
        log.info("PG 连接已恢复")
        _pg_down = False
    return conn


# DDL 唯一来源：`_ensure_tables` 与 `WebAPI/update-win.sql` 末尾的变更记录
# 必须一致（测试会核对列名）。主键 (sector_code, kl_type, trade_date) 同时
# 服务 Phase 4 的按码按日点查；额外索引服务「某交易日全板块」扫描。
_CREATE_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS sector_structure (
    sector_code    VARCHAR NOT NULL,
    kl_type        VARCHAR NOT NULL,
    trade_date     DATE NOT NULL,
    has_bsp        BOOLEAN NOT NULL DEFAULT FALSE,
    bsp_types      VARCHAR,
    bsp_is_buy     BOOLEAN,
    -- 最后一个买卖点的日期与「笔是否确认」：Phase 4 需要按新鲜度/确认度过滤。
    -- 只有 has_bsp/bsp_is_buy 时，消费方无法区分「三年前的买点」与「今天的」。
    bsp_date       DATE,
    bsp_is_sure    BOOLEAN,
    last_zs_high   DOUBLE PRECISION,
    last_zs_low    DOUBLE PRECISION,
    price          DOUBLE PRECISION,
    structure_json JSONB NOT NULL DEFAULT '{}',
    updated_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (sector_code, kl_type, trade_date)
)
"""

_CREATE_INDEX_SQLS = (
    "CREATE INDEX IF NOT EXISTS idx_sector_structure_date "
    "ON sector_structure (trade_date DESC)",
    "CREATE INDEX IF NOT EXISTS idx_sector_structure_kl_date "
    "ON sector_structure (kl_type, trade_date DESC)",
)

# upsert 的列（顺序即 INSERT 参数顺序）
_FIELDS = (
    "sector_code",
    "kl_type",
    "trade_date",
    "has_bsp",
    "bsp_types",
    "bsp_is_buy",
    "bsp_date",
    "bsp_is_sure",
    "last_zs_high",
    "last_zs_low",
    "price",
    "structure_json",
)

_UPSERT_SQL = f"""
    INSERT INTO sector_structure ({", ".join(_FIELDS)})
    VALUES ({", ".join(["%s"] * (len(_FIELDS) - 1) + ["%s::jsonb"])})
    ON CONFLICT (sector_code, kl_type, trade_date) DO UPDATE SET
        has_bsp        = EXCLUDED.has_bsp,
        bsp_types      = EXCLUDED.bsp_types,
        bsp_is_buy     = EXCLUDED.bsp_is_buy,
        bsp_date       = EXCLUDED.bsp_date,
        bsp_is_sure    = EXCLUDED.bsp_is_sure,
        last_zs_high   = EXCLUDED.last_zs_high,
        last_zs_low    = EXCLUDED.last_zs_low,
        price          = EXCLUDED.price,
        structure_json = EXCLUDED.structure_json,
        updated_at     = NOW()
"""


#: 存量库补列（CREATE TABLE IF NOT EXISTS 不会给已存在的表加列）。
_COLUMN_ALTERS = (
    "ALTER TABLE sector_structure ADD COLUMN IF NOT EXISTS bsp_date DATE",
    "ALTER TABLE sector_structure ADD COLUMN IF NOT EXISTS bsp_is_sure BOOLEAN",
)


def _ensure_tables() -> None:
    """惰性建表 + 补列（全部 IF NOT EXISTS，幂等）。"""
    conn = _get_pg_conn()
    if conn is None:
        return
    try:
        with conn.cursor() as cur:
            cur.execute(_CREATE_TABLE_SQL)
            for sql in _COLUMN_ALTERS:
                cur.execute(sql)
            for sql in _CREATE_INDEX_SQLS:
                cur.execute(sql)
        conn.commit()
    except psycopg2.Error as e:
        conn.rollback()
        log.warning("sector_structure 建表失败（失败开放）: %s", e)
    finally:
        conn.close()


def _trade_date_str(value) -> str:
    """把 date/datetime/字符串统一成 ``YYYY-MM-DD``（DATE 列可接受该字符串）。"""
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, _date):
        return value.isoformat()
    return str(value).strip()[:10]


def _row_params(row: dict) -> tuple:
    """契约行 → INSERT 参数元组（缺键按 None，JSONB 序列化为文本）。"""
    structure = row.get("structure_json")
    if structure is None:
        structure = {}
    if not isinstance(structure, str):
        structure = json.dumps(structure, ensure_ascii=False)
    return (
        row["sector_code"],
        row["kl_type"],
        _trade_date_str(row["trade_date"]),
        bool(row.get("has_bsp", False)),
        row.get("bsp_types"),
        row.get("bsp_is_buy"),
        row.get("bsp_date"),
        row.get("bsp_is_sure"),
        row.get("last_zs_high"),
        row.get("last_zs_low"),
        row.get("price"),
        structure,
    )


def upsert_sector_structure(row: dict) -> bool:
    """写入/更新一条板块结构快照（同主键幂等）。

    返回是否真正落库：PG 不可用或执行失败返回 False（失败开放），不抛异常。
    """
    return bulk_upsert_sector_structures([row]) == 1


def bulk_upsert_sector_structures(rows: list[dict]) -> int:
    """单事务批量 upsert，返回提交的行数；PG 不可用/失败返回 0（失败开放）。"""
    rows = list(rows)
    if not rows:
        return 0
    _ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        return 0
    try:
        with conn.cursor() as cur:
            cur.executemany(_UPSERT_SQL, [_row_params(r) for r in rows])
        conn.commit()
        return len(rows)
    except psycopg2.Error as e:
        conn.rollback()
        log.warning("sector_structure 批量写入失败（失败开放，%d 行）: %s", len(rows), e)
        return 0
    finally:
        conn.close()


def get_sector_structure(
    sector_code: str,
    kl_type: str,
    trade_date,
) -> Optional[dict[str, Any]]:
    """按主键读一条结构快照；表不存在/无行/PG 不可用均返回 None（失败开放）。"""
    _ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        return None
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT {', '.join(_FIELDS)} FROM sector_structure "
                "WHERE sector_code=%s AND kl_type=%s AND trade_date=%s",
                (sector_code, kl_type, _trade_date_str(trade_date)),
            )
            row = cur.fetchone()
    except psycopg2.Error as e:
        if not _pg_down:
            log.warning("sector_structure 读取失败（失败开放）: %s", e)
        return None
    finally:
        conn.close()

    if row is None:
        return None
    out = dict(zip(_FIELDS, row))
    if out.get("trade_date") is not None and not isinstance(out["trade_date"], str):
        out["trade_date"] = out["trade_date"].isoformat()
    structure = out.get("structure_json")
    if isinstance(structure, str):
        try:
            out["structure_json"] = json.loads(structure)
        except ValueError:
            pass
    return out


def list_structures(
    sector_codes: list[str], start, end
) -> list[dict[str, Any]]:
    """批量读一段时间的结构快照（Phase 5.5 上下文轴按 code 一次取）。

    返回按 ``sector_code, trade_date, kl_type`` 升序的行列表；表不存在/
    PG 不可用/无行均返回 ``[]``（失败开放）。调用方按需优先 ``K_DAY``。
    """
    codes = [str(code) for code in (sector_codes or []) if code]
    if not codes:
        return []
    _ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        return []
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT {', '.join(_FIELDS)} FROM sector_structure "
                "WHERE sector_code = ANY(%s) AND trade_date BETWEEN %s AND %s "
                "ORDER BY sector_code, trade_date, kl_type",
                (codes, _trade_date_str(start), _trade_date_str(end)),
            )
            rows = cur.fetchall()
    except psycopg2.Error as e:
        if not _pg_down:
            log.warning("sector_structure 批量读取失败（失败开放）: %s", e)
        return []
    finally:
        conn.close()

    out: list[dict[str, Any]] = []
    for row in rows:
        item = dict(zip(_FIELDS, row))
        if item.get("trade_date") is not None and not isinstance(
            item["trade_date"], str
        ):
            item["trade_date"] = item["trade_date"].isoformat()
        out.append(item)
    return out
