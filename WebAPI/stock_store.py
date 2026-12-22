# -*- coding: utf-8 -*-
"""
Stock DAO — stock / stock_industry / stock_financial_report / stock_holder_num
四表 + sync_watermark / sync_job 运维表的 PG 持久化。

字段所有权（stock-metadata-sync）：
- 身份（同步）：code / name / exchange / ipo_date / board / industry_l1
- 用户（保护）：enabled（仅名单缺失分支可改）/ kl_types / autypes / tags / notes
- 档案（同步）：巨潮 16 列
- 快照（同步）：8 列
- 基础信息（同步）：麦蕊 up_price/dp_price/is_suspended/limit_flag/float_shares/
  total_shares/instrument_at（ipo_date 仅 NULL 时写）
静态字段（ipo_date / found_date）首次写入后不再覆盖（IS NULL 才写）。
"""

import json
import logging
import re
import threading

from datetime import datetime, timezone
from typing import Any, Optional

# 指数判定的单一真源在 ChanAnalyse/Common/func_util：灌数脚本（Data/download_kl.py）
# 需要在无 PG 依赖下剔除指数的分钟级任务，而 WebAPI → ChanAnalyse 是既有依赖方向
# （反向会成环）。这里只做转出，保持 `from WebAPI.stock_store import is_index_code` 可用。
from ChanAnalyse.Common.func_util import is_index_code  # noqa: F401  (对外 API，勿删)

from .config import DUCKDB_PATH, PG_DSN

log = logging.getLogger("stock_store")


def _get_pg_conn():
    """获取 PG 连接，PG_DSN 未配置或 PG 不可达时返回 None（降级为无数据库模式）。"""
    global _pg_down
    if not PG_DSN:
        return None
    import psycopg2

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


# ---------------------------------------------------------------------------
# ST 股票排除（exclude-st-stocks）：名称派生判定，单一来源，不新增存储列
# ---------------------------------------------------------------------------

class StockNameSourceUnavailable(RuntimeError):
    """股票名称来源（PG stock 表）不可用，无法判定 ST 状态。

    批量入口（灌数配置导出、策略扫描、买卖点补算）据此失败关闭：
    宁可不输出集合，也不输出未经过滤的集合。
    """


_ST_NAME_RE = re.compile(r"^\*?ST", re.IGNORECASE)


def is_st_name(name: Optional[str]) -> bool:
    """名称前缀判定 ST/*ST（大小写不敏感，忽略首尾空白）。

    名称缺失（None/空串）不算 ST —— 与 ST_EXCLUDE_SQL 的 COALESCE 语义一致。
    """
    return _ST_NAME_RE.match((name or "").strip()) is not None


# COALESCE 必须有：name 为 NULL 时 NOT LIKE 结果为 NULL，会把无名股票误排除。
# 用 LEFT() 前缀比较而非 LIKE 'ST%'：本片段被拼进「带参数」的 execute()
# （list_stocks / list_pool_codes 传 params 列表），psycopg2 会对整条 SQL 做
# % 格式化，字面量 % 会被当作占位符 → IndexError: list index out of range。
# 故本片段必须**不含 %**（既不需要 %% 转义，无参数调用点也安全）。
ST_EXCLUDE_SQL = (
    "LEFT(UPPER(TRIM(COALESCE(s.name, ''))), 2) <> 'ST' "
    "AND LEFT(UPPER(TRIM(COALESCE(s.name, ''))), 3) <> '*ST'"
)


def exclude_st_codes(codes: list[str]) -> list[str]:
    """从 codes 中剔除 ST 股票，保持输入顺序。

    不在 stock 表中或名称为空/为 NULL 的代码保留（「名称缺失不算 ST」规则）。
    PG 不可用时抛 StockNameSourceUnavailable（失败关闭）。
    """
    if not codes:
        return []
    conn = _get_pg_conn()
    if conn is None:
        raise StockNameSourceUnavailable("PG 不可用，无法读取股票名称以排除 ST")
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT code, name FROM stock WHERE code = ANY(%s)", (list(codes),))
            names = {r[0]: r[1] for r in cur.fetchall()}
    finally:
        conn.close()
    return [c for c in codes if not is_st_name(names.get(c))]


def get_stock_name(code: str) -> Optional[str]:
    """按代码取股票名称；行不存在返回 None。

    PG 不可用时抛 StockNameSourceUnavailable，由调用方决定降级策略。
    """
    conn = _get_pg_conn()
    if conn is None:
        raise StockNameSourceUnavailable("PG 不可用，无法读取股票名称")
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT name FROM stock WHERE code=%s", (code,))
            row = cur.fetchone()
            return row[0] if row else None
    finally:
        conn.close()


def gen_name_py(name: str) -> str:
    """生成股票名称的拼音首字母串（小写），如「平安银行」→ payh。

    非中文字符原样拼入后小写（「ST昌鱼」→ stcy）；空串过滤后拼接。
    pypinyin 为懒加载依赖：未安装时返回 ""（不炸服务）。
    """
    if not name:
        return ""
    try:
        from pypinyin import Style, lazy_pinyin
    except ImportError:
        return ""
    try:
        letters = lazy_pinyin(name, style=Style.FIRST_LETTER)
    except Exception:
        return ""
    return "".join(s.lower() for s in letters if s)


# 进程级一次性 name_py 存量回填标志（见 _backfill_name_py）
_name_py_backfilled = False


def _backfill_name_py(conn) -> None:
    """存量回填 name_py：SELECT name_py='' AND name<>'' 后批量 UPDATE。

    条件 name_py='' 天然幂等（漏生成的新写入口重启即自愈）；模块级 flag 保证每进程至多执行一次。
    pypinyin 不可用时跳过并打日志（不置空值）。首次建表/补列成功后由 _ensure_tables 调用。
    """
    global _name_py_backfilled
    if _name_py_backfilled:
        return
    try:
        import pypinyin  # noqa: F401  # 可用性探测
    except ImportError:
        log.warning("name_py 存量回填跳过：pypinyin 未安装")
        _name_py_backfilled = True
        return
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT code, name FROM stock WHERE name_py = '' AND name <> ''"
            )
            rows = cur.fetchall()
            if rows:
                cur.executemany(
                    "UPDATE stock SET name_py = %s WHERE code = %s",
                    [(gen_name_py(name), code) for code, name in rows],
                )
        conn.commit()
        _name_py_backfilled = True
        if rows:
            log.info("name_py 存量回填完成：%d 行", len(rows))
    except Exception:
        # DB 异常：跳过不炸服务（条件幂等，下次调用/进程启动重试）
        log.exception("name_py 存量回填失败（稍后重试）")


def _ensure_tables() -> bool:
    """惰性建表 + 幂等演进（CREATE IF NOT EXISTS + ALTER ADD COLUMN IF NOT EXISTS）。

    与 WebAPI/init.sql 保持一致：新库直建全列，存量库自动补齐缺失列/子表。
    返回 True 表示已连通 PG 并完成建表/补列，False 表示 PG 不可用。
    """
    conn = _get_pg_conn()
    if conn is None:
        return False
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS stock (
                    code            VARCHAR PRIMARY KEY,
                    name            VARCHAR NOT NULL DEFAULT '',
                    name_py         VARCHAR NOT NULL DEFAULT '',
                    exchange        VARCHAR NOT NULL DEFAULT '',
                    ipo_date        DATE,
                    board           VARCHAR NOT NULL DEFAULT '',
                    industry_l1     VARCHAR NOT NULL DEFAULT '',
                    region          VARCHAR NOT NULL DEFAULT '',
                    enabled         BOOLEAN NOT NULL DEFAULT TRUE,
                    kl_types        VARCHAR[] NOT NULL DEFAULT '{}',
                    autypes         VARCHAR[] NOT NULL DEFAULT '{}',
                    tags            VARCHAR[] NOT NULL DEFAULT '{}',
                    notes           TEXT NOT NULL DEFAULT '',
                    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    full_name       VARCHAR NOT NULL DEFAULT '',
                    en_name         VARCHAR NOT NULL DEFAULT '',
                    former_names    TEXT NOT NULL DEFAULT '',
                    legal_person    VARCHAR NOT NULL DEFAULT '',
                    reg_capital     VARCHAR NOT NULL DEFAULT '',
                    found_date      DATE,
                    website         VARCHAR NOT NULL DEFAULT '',
                    email           VARCHAR NOT NULL DEFAULT '',
                    phone           VARCHAR NOT NULL DEFAULT '',
                    fax             VARCHAR NOT NULL DEFAULT '',
                    reg_addr        TEXT NOT NULL DEFAULT '',
                    office_addr     TEXT NOT NULL DEFAULT '',
                    postal_code     VARCHAR NOT NULL DEFAULT '',
                    main_business   TEXT NOT NULL DEFAULT '',
                    business_scope  TEXT NOT NULL DEFAULT '',
                    intro           TEXT NOT NULL DEFAULT '',
                    price           NUMERIC(12,4),
                    total_mv        NUMERIC(18,4),
                    float_mv        NUMERIC(18,4),
                    pe_ttm          NUMERIC(14,4),
                    pb              NUMERIC(14,4),
                    turnover_rate   NUMERIC(10,4),
                    main_net_inflow NUMERIC(18,4),
                    snapshot_at     TIMESTAMPTZ,
                    up_price        NUMERIC(12,4),
                    dp_price        NUMERIC(12,4),
                    is_suspended    BOOLEAN,
                    -- 取值域：0=正常 1=涨停 -1=跌停 2=停牌（停牌用 2 见 _STOCK_COLUMN_ALTERS 注释）
                    limit_flag      SMALLINT NOT NULL DEFAULT 0,
                    float_shares    BIGINT,
                    total_shares    BIGINT,
                    instrument_at   TIMESTAMPTZ
                )
                """
            )
            # 存量库补列（幂等，DDL 与 init.sql 完全一致）
            for stmt in _STOCK_COLUMN_ALTERS:
                cur.execute(stmt)
            # 多类型板块归属（sector_map）：新库直接按新形态建表（_SI_CREATE_DDL），
            # 存量库补列 + 主键迁移（均幂等，见 _SI_COLUMN_ALTERS / _SI_SECTOR_MAP_DDL）
            cur.execute(_SI_CREATE_DDL)
            for stmt in _SI_COLUMN_ALTERS:
                cur.execute(stmt)
            cur.execute(_SI_SECTOR_MAP_DDL)
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_si_type ON stock_industry (sector_type, sector_code)"
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_si_code_type ON stock_industry (code, sector_type, rank)"
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS stock_financial_report (
                    code VARCHAR NOT NULL REFERENCES stock(code) ON DELETE CASCADE,
                    statement_type VARCHAR NOT NULL,
                    report_date DATE NOT NULL,
                    report_type VARCHAR NOT NULL DEFAULT '',
                    report_name VARCHAR NOT NULL DEFAULT '',
                    notice_date DATE,
                    data JSONB NOT NULL DEFAULT '{}',
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    PRIMARY KEY (code, statement_type, report_date)
                )
                """
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_sfr_code ON stock_financial_report (code)"
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS stock_holder_num (
                    code VARCHAR NOT NULL REFERENCES stock(code) ON DELETE CASCADE,
                    stat_date DATE NOT NULL,
                    notice_date DATE,
                    holder_num BIGINT,
                    prev_holder_num BIGINT,
                    holder_num_change BIGINT,
                    holder_num_change_pct NUMERIC(12,4),
                    avg_hold_mv NUMERIC(18,4),
                    avg_hold_shares NUMERIC(18,4),
                    total_share NUMERIC(18,4),
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    PRIMARY KEY (code, stat_date)
                )
                """
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_shn_code ON stock_holder_num (code)"
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS sync_watermark (
                    code VARCHAR NOT NULL,
                    domain VARCHAR NOT NULL,
                    synced_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    PRIMARY KEY (code, domain)
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS sync_job (
                    id SERIAL PRIMARY KEY,
                    domains TEXT[] NOT NULL DEFAULT '{}',
                    scope VARCHAR NOT NULL DEFAULT 'market',
                    force BOOLEAN NOT NULL DEFAULT TRUE,
                    status VARCHAR NOT NULL DEFAULT 'running',
                    started_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    finished_at TIMESTAMPTZ,
                    summary JSONB,
                    CONSTRAINT chk_sync_job_status CHECK (status IN ('running','interrupted','done','failed'))
                )
                """
            )
            # updated_at 触发器收敛为仅响应用户列变更（与 init.sql 一致，幂等）
            cur.execute(
                """
                CREATE OR REPLACE FUNCTION update_updated_at_column()
                RETURNS TRIGGER AS $$
                BEGIN
                    NEW.updated_at = NOW();
                    RETURN NEW;
                END;
                $$ LANGUAGE plpgsql
                """
            )
            cur.execute("DROP TRIGGER IF EXISTS trg_stock_updated_at ON stock")
            cur.execute(
                """
                CREATE TRIGGER trg_stock_updated_at BEFORE UPDATE ON stock FOR EACH ROW
                WHEN (OLD.enabled IS DISTINCT FROM NEW.enabled
                   OR OLD.kl_types IS DISTINCT FROM NEW.kl_types
                   OR OLD.autypes IS DISTINCT FROM NEW.autypes
                   OR OLD.tags IS DISTINCT FROM NEW.tags
                   OR OLD.notes IS DISTINCT FROM NEW.notes)
                EXECUTE FUNCTION update_updated_at_column()
                """
            )
        conn.commit()
        # 存量 name_py 一次性回填（进程级 flag，条件幂等）
        _backfill_name_py(conn)
        return True
    finally:
        conn.close()


_tables_ensured_lock = threading.Lock()
_tables_ensured_key: Optional[tuple] = None


def _ensure_tables_once() -> None:
    """运行期仅执行一次幂等 DDL，避免高频 DAO 调用反复对 stock 表申请排他锁。

    key 绑定 (_get_pg_conn, _ensure_tables, PG_DSN)，既兼容测试 monkeypatch，
    也能在 PG 断线恢复后（_ensure_tables 返回 False 时不写入 key）自动重试。
    """
    global _tables_ensured_key
    key = (_get_pg_conn, _ensure_tables, PG_DSN)
    if _tables_ensured_key == key:
        return
    with _tables_ensured_lock:
        if _tables_ensured_key == key:
            return
        if _ensure_tables():
            _tables_ensured_key = key


# stock 表幂等补列（顺序与 init.sql 一致）
#
# limit_flag 取值域（stock 级标记，非 K 线级）：0=正常 1=涨停 -1=跌停 2=停牌。
# 为什么停牌用 2 而不是 0/±1：麦蕊 /hsstock/instrument 只给前收价 pc 与当日
# 涨跌停价 up/dp，没有当日成交价，无法判定当日是否涨停/跌停；唯一可确定的是
# 停牌状态 is=1。为不篡改 0/±1 与 CKLine_Unit.limit_flag 一致的既有语义，
# 停牌另用 2 表示（详见 ChanAnalyse/DataAPI/mairui_basics.py）。
_STOCK_COLUMN_ALTERS = [
    "ALTER TABLE stock ADD COLUMN IF NOT EXISTS ipo_date DATE",
    "ALTER TABLE stock ADD COLUMN IF NOT EXISTS board VARCHAR NOT NULL DEFAULT ''",
    "ALTER TABLE stock ADD COLUMN IF NOT EXISTS industry_l1 VARCHAR NOT NULL DEFAULT ''",
    "ALTER TABLE stock ADD COLUMN IF NOT EXISTS region VARCHAR NOT NULL DEFAULT ''",
    "ALTER TABLE stock ADD COLUMN IF NOT EXISTS full_name VARCHAR NOT NULL DEFAULT ''",
    "ALTER TABLE stock ADD COLUMN IF NOT EXISTS en_name VARCHAR NOT NULL DEFAULT ''",
    "ALTER TABLE stock ADD COLUMN IF NOT EXISTS former_names TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE stock ADD COLUMN IF NOT EXISTS legal_person VARCHAR NOT NULL DEFAULT ''",
    "ALTER TABLE stock ADD COLUMN IF NOT EXISTS reg_capital VARCHAR NOT NULL DEFAULT ''",
    "ALTER TABLE stock ADD COLUMN IF NOT EXISTS found_date DATE",
    "ALTER TABLE stock ADD COLUMN IF NOT EXISTS website VARCHAR NOT NULL DEFAULT ''",
    "ALTER TABLE stock ADD COLUMN IF NOT EXISTS email VARCHAR NOT NULL DEFAULT ''",
    "ALTER TABLE stock ADD COLUMN IF NOT EXISTS phone VARCHAR NOT NULL DEFAULT ''",
    "ALTER TABLE stock ADD COLUMN IF NOT EXISTS fax VARCHAR NOT NULL DEFAULT ''",
    "ALTER TABLE stock ADD COLUMN IF NOT EXISTS reg_addr TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE stock ADD COLUMN IF NOT EXISTS office_addr TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE stock ADD COLUMN IF NOT EXISTS postal_code VARCHAR NOT NULL DEFAULT ''",
    "ALTER TABLE stock ADD COLUMN IF NOT EXISTS main_business TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE stock ADD COLUMN IF NOT EXISTS business_scope TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE stock ADD COLUMN IF NOT EXISTS intro TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE stock ADD COLUMN IF NOT EXISTS price NUMERIC(12,4)",
    "ALTER TABLE stock ADD COLUMN IF NOT EXISTS total_mv NUMERIC(18,4)",
    "ALTER TABLE stock ADD COLUMN IF NOT EXISTS float_mv NUMERIC(18,4)",
    "ALTER TABLE stock ADD COLUMN IF NOT EXISTS pe_ttm NUMERIC(14,4)",
    "ALTER TABLE stock ADD COLUMN IF NOT EXISTS pb NUMERIC(14,4)",
    "ALTER TABLE stock ADD COLUMN IF NOT EXISTS turnover_rate NUMERIC(10,4)",
    "ALTER TABLE stock ADD COLUMN IF NOT EXISTS main_net_inflow NUMERIC(18,4)",
    "ALTER TABLE stock ADD COLUMN IF NOT EXISTS snapshot_at TIMESTAMPTZ",
    "ALTER TABLE stock ADD COLUMN IF NOT EXISTS name_py VARCHAR NOT NULL DEFAULT ''",
    # 麦蕊基础信息（/hsstock/instrument）：涨跌停价、停牌状态、股本、快照时间
    "ALTER TABLE stock ADD COLUMN IF NOT EXISTS up_price NUMERIC(12,4)",
    "ALTER TABLE stock ADD COLUMN IF NOT EXISTS dp_price NUMERIC(12,4)",
    "ALTER TABLE stock ADD COLUMN IF NOT EXISTS is_suspended BOOLEAN",
    "ALTER TABLE stock ADD COLUMN IF NOT EXISTS limit_flag SMALLINT NOT NULL DEFAULT 0",
    "ALTER TABLE stock ADD COLUMN IF NOT EXISTS float_shares BIGINT",
    "ALTER TABLE stock ADD COLUMN IF NOT EXISTS total_shares BIGINT",
    "ALTER TABLE stock ADD COLUMN IF NOT EXISTS instrument_at TIMESTAMPTZ",
]


# stock_industry 多类型归属补列（sector_map，Phase 2 Task 2.5）
#
# 旧表主键 (code, industry_name) 不含类型：申万一级/二级/概念/证监会行业/地域
# 同时写入时会互相覆盖。新增列均可空，保证存量行（akshare 行业路径写入的旧行）
# 保持 sector_type IS NULL，语义不变。
_SI_COLUMN_ALTERS = [
    "ALTER TABLE stock_industry ADD COLUMN IF NOT EXISTS sector_type VARCHAR",
    "ALTER TABLE stock_industry ADD COLUMN IF NOT EXISTS sector_code VARCHAR",
    "ALTER TABLE stock_industry ADD COLUMN IF NOT EXISTS source VARCHAR",
    "ALTER TABLE stock_industry ADD COLUMN IF NOT EXISTS updated_at TIMESTAMPTZ",
    "ALTER TABLE stock_industry ADD COLUMN IF NOT EXISTS short_name VARCHAR",
]


# 新建库的表形态：直接用「新主键」，不经过「先建旧 PK 再 DROP」——否则每次
# 首建都要拿一次 ACCESS EXCLUSIVE 锁。约束名必须与 _SI_SECTOR_MAP_DDL 里的
# 迁移约束同名，否则新建库会被 DO 块再补一条等价的 UNIQUE。
_SI_CREATE_DDL = """
CREATE TABLE IF NOT EXISTS stock_industry (
    code          VARCHAR NOT NULL REFERENCES stock(code) ON DELETE CASCADE,
    industry_name VARCHAR NOT NULL,
    short_name    VARCHAR,
    rank          INT NOT NULL DEFAULT 0,
    is_primary    BOOLEAN NOT NULL DEFAULT FALSE,
    sector_type   VARCHAR,
    sector_code   VARCHAR,
    source        VARCHAR,
    updated_at    TIMESTAMPTZ,
    CONSTRAINT uq_stock_industry_code_type_name
        UNIQUE (code, sector_type, industry_name)
)
"""

# 存量库迁移：DROP 旧 PRIMARY KEY (code, industry_name) → 新增
# UNIQUE (code, sector_type, industry_name)。用 DO 块 + information_schema 判断，
# 重复执行安全；UNIQUE 允许 NULL，因此旧路径的 sector_type IS NULL 行仍可写入。
# 新建库（_SI_CREATE_DDL）已带同名约束，DO 块对它两个分支都不动作。
_SI_SECTOR_MAP_DDL = """
DO $$
DECLARE
    pk_name text;
    uq_exists boolean;
BEGIN
    SELECT tc.constraint_name INTO pk_name
    FROM information_schema.table_constraints tc
    WHERE tc.table_schema = current_schema()
      AND tc.table_name = 'stock_industry'
      AND tc.constraint_type = 'PRIMARY KEY';

    IF pk_name IS NOT NULL THEN
        EXECUTE 'ALTER TABLE stock_industry DROP CONSTRAINT ' || quote_ident(pk_name);
    END IF;

    SELECT EXISTS (
        SELECT 1
        FROM information_schema.table_constraints tc
        WHERE tc.table_schema = current_schema()
          AND tc.table_name = 'stock_industry'
          AND tc.constraint_type = 'UNIQUE'
          AND tc.constraint_name = 'uq_stock_industry_code_type_name'
    ) INTO uq_exists;

    IF NOT uq_exists THEN
        ALTER TABLE stock_industry
            ADD CONSTRAINT uq_stock_industry_code_type_name
            UNIQUE (code, sector_type, industry_name);
    END IF;
END $$;
"""


def upsert_stock(
    code: str,
    name: str = "",
    exchange: str = "",
    enabled: bool = True,
    kl_types: Optional[list[str]] = None,
    autypes: Optional[list[str]] = None,
    tags: Optional[list[str]] = None,
    notes: str = "",
) -> dict:
    """INSERT ON CONFLICT UPDATE，返回写入后的 dict。"""
    _ensure_tables_once()
    conn = _get_pg_conn()
    if conn is None:
        return _fallback_stock(code, name, exchange, enabled)
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO stock (code, name, name_py, exchange, enabled, kl_types, autypes, tags, notes)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (code) DO UPDATE SET
                    name     = EXCLUDED.name,
                    name_py  = EXCLUDED.name_py,
                    exchange = EXCLUDED.exchange,
                    enabled  = EXCLUDED.enabled,
                    kl_types = EXCLUDED.kl_types,
                    autypes  = EXCLUDED.autypes,
                    tags     = EXCLUDED.tags,
                    notes    = EXCLUDED.notes,
                    updated_at = NOW()
                """,
                (
                    code,
                    name,
                    gen_name_py(name),
                    exchange,
                    enabled,
                    kl_types or [],
                    autypes or [],
                    tags or [],
                    notes,
                ),
            )
        conn.commit()
        return get_stock(code)
    finally:
        conn.close()


def list_stocks(
    q: str = "",
    exchange: str = "",
    industry: str = "",
    enabled: Optional[bool] = None,
    page: int = 1,
    page_size: int = 20,
) -> dict:
    """筛选分页查询股票列表，返回 {items, total, page, page_size}。"""
    _ensure_tables_once()
    conn = _get_pg_conn()
    if conn is None:
        # 无名称来源即无法排除 ST：失败关闭，不返回未过滤列表（spec: 名称来源不可用 → 503）
        raise StockNameSourceUnavailable("PG 不可用，无法读取股票名称以排除 ST")

    conditions = [ST_EXCLUDE_SQL]
    params: list[Any] = []

    if q:
        conditions.append("(s.code ILIKE %s OR s.name ILIKE %s OR s.name_py ILIKE %s)")
        params.extend([f"%{q}%", f"%{q}%", f"%{q}%"])
    if exchange:
        conditions.append("s.exchange = %s")
        params.append(exchange)
    if enabled is not None:
        conditions.append("s.enabled = %s")
        params.append(enabled)

    where_clause = ""
    join_clause = ""
    if industry:
        # 兼容旧 akshare 行（sector_type IS NULL）与麦蕊板块行（sw1/sw2/csrc 短名/全名），
        # 用 EXISTS 避免 JOIN 多行导致 COUNT(*) 虚高或分页重复。
        conditions.append(
            "EXISTS (SELECT 1 FROM stock_industry si WHERE si.code = s.code AND ("
            "(si.sector_type IS NULL AND si.industry_name = %s) OR "
            "(si.sector_type IN ('sw1', 'sw2', 'csrc') AND (si.short_name = %s OR si.industry_name = %s))"
            "))"
        )
        params.extend([industry, industry, industry])
        where_clause = "WHERE " + " AND ".join(conditions)
    elif conditions:
        where_clause = "WHERE " + " AND ".join(conditions)

    try:
        with conn.cursor() as cur:
            # count
            # 用 DISTINCT 计数：JOIN 多行时 COUNT(*) 会把同一只股算多次。
            cur.execute(
                f"SELECT COUNT(DISTINCT s.code) FROM stock s {join_clause} {where_clause}",
                params,
            )
            total = cur.fetchone()[0]

            # items
            offset = (page - 1) * page_size
            cur.execute(
                f"""
                SELECT s.code, s.name, s.exchange, s.enabled,
                       s.kl_types, s.autypes, s.tags, s.notes,
                       s.created_at, s.updated_at
                FROM stock s {join_clause}
                {where_clause}
                ORDER BY s.code
                LIMIT %s OFFSET %s
                """,
                params + [page_size, offset],
            )
            rows = cur.fetchall()
    finally:
        conn.close()

    items = []
    for row in rows:
        code_val, name_val, ex, en, klts, ats, tgs, nts, c_at, u_at = row
        industries = _get_industries_for_code(code_val)
        items.append(
            {
                "code": code_val,
                "name": name_val,
                "exchange": ex,
                "enabled": en,
                "kl_types": klts or [],
                "autypes": ats or [],
                "tags": tgs or [],
                "notes": nts,
                "industries": [{"name": i["name"], "rank": i["rank"], "is_primary": i["is_primary"]} for i in industries],
                "created_at": c_at.isoformat() if c_at else None,
                "updated_at": u_at.isoformat() if u_at else None,
            }
        )

    return {"items": items, "total": total, "page": page, "page_size": page_size}


def get_codes_by_industry_names(
    names: list[str], sector_type: str | None = None
) -> dict[str, list[str]]:
    """按行业/板块名批量取成分股代码（Phase 3.4 主力散户背离用）。

    - ``sector_type`` 给定时优先只用该类型的行；该名下**没有**该类型行时回退到
      历史 akshare 行（``sector_type IS NULL``），这样 ``gn``/``csrc`` 尚未同步的
      库也能算出部分板块的背离（覆盖率写进 evidence，不假装全覆盖）。
    - 返回 ``{name: [code, ...]}``；PG 不可用/查询失败返回 ``{}``（失败开放）。
    - 名字必须精确匹配：东财板块名与 ``stock_industry.industry_name`` 不是同一
      套编码，只能按名字对齐（``gn_*``/``hangye_*`` 与 ``BK####`` 互不相通）。
    """
    wanted = [str(name).strip() for name in names or [] if str(name or "").strip()]
    if not wanted:
        return {}
    wanted_set = set(wanted)
    # mairui 的 ``industry_name`` 是**完整路径**（``A股-概念板块-3D打印``），
    # 不是叶子名；所以既按全名匹配，也按「最后一个 - 之后」的叶子名匹配。
    # 通配只用于取候选，最终由 Python 的叶子名精确比较过滤（``_``/``%`` 不会
    # 造成误收）。
    patterns = ["%-" + name for name in wanted]
    conn = _get_pg_conn()
    if conn is None:
        return {}
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT industry_name, code, sector_type FROM stock_industry "
                "WHERE industry_name = ANY(%s) OR industry_name LIKE ANY(%s)",
                (wanted, patterns),
            )
            rows = cur.fetchall()
    except Exception as e:  # noqa: BLE001 - 板块判定不能因映射失败而中断
        log.warning("按行业名取成分股失败（按空处理）: %s", type(e).__name__)
        return {}
    finally:
        conn.close()

    typed: dict[str, list[str]] = {}
    legacy: dict[str, list[str]] = {}
    for industry_name, code, row_type in rows:
        value = str(code or "").strip()
        if not value:
            continue
        full = str(industry_name or "").strip()
        leaf = full.rsplit("-", 1)[-1].strip()
        if full in wanted_set:
            leaf = full  # 全名精确命中优先按全名归组
        elif leaf not in wanted_set:
            continue
        if sector_type and row_type == sector_type:
            typed.setdefault(leaf, []).append(value)
        elif row_type is None:
            # 只把历史 akshare 行当补充；别的类型（sw1/region…）不能冒充。
            legacy.setdefault(leaf, []).append(value)
    # 类型化行在前、历史行补充（同名合并而不是覆盖）：两套分类体系都只是
    # 名字近似对齐，合并只会提高覆盖率；去重避免同一只股票算两遍。
    result: dict[str, list[str]] = {}
    for name in set(typed) | set(legacy):
        merged: list[str] = []
        seen: set[str] = set()
        for code in (typed.get(name) or []) + (legacy.get(name) or []):
            if code not in seen:
                seen.add(code)
                merged.append(code)
        result[name] = merged
    return result


def _get_industries_for_code(code: str) -> list[dict]:
    """获取指定股票的行业列表（优先旧 akshare 行，无则回退麦蕊行业短名）。"""
    conn = _get_pg_conn()
    if conn is None:
        return []
    try:
        with conn.cursor() as cur:
            cur.execute(
                # 优先取 akshare 旧行（sector_type IS NULL），新旧共存时不混入导致列表膨胀。
                "SELECT industry_name, rank, is_primary FROM stock_industry "
                "WHERE code=%s AND sector_type IS NULL ORDER BY rank",
                (code,),
            )
            rows = cur.fetchall()
            if not rows:
                cur.execute(
                    "SELECT industry_name, short_name, rank, is_primary, sector_type "
                    "FROM stock_industry "
                    "WHERE code=%s AND sector_type IN ('sw1', 'sw2', 'csrc') "
                    "ORDER BY CASE sector_type WHEN 'sw1' THEN 1 WHEN 'sw2' THEN 2 ELSE 3 END, "
                    "rank, industry_name",
                    (code,),
                )
                mairui_rows = cur.fetchall()
                seen: set[str] = set()
                out: list[dict] = []
                for full_name, short_name, rank, is_primary, stype in mairui_rows:
                    label = (short_name or "").strip() or sector_short_name(full_name, stype)
                    if not label or label in seen:
                        continue
                    seen.add(label)
                    out.append({"name": label, "rank": rank, "is_primary": is_primary})
                return out
    finally:
        conn.close()
    return [{"name": r[0], "rank": r[1], "is_primary": r[2]} for r in rows]


def get_stock(code: str) -> Optional[dict]:
    """获取单条股票 + 行业列表。"""
    _ensure_tables_once()
    conn = _get_pg_conn()
    if conn is None:
        return _fallback_stock(code, code)
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT code, name, exchange, enabled, kl_types, autypes, tags, notes, created_at, updated_at FROM stock WHERE code=%s",
                (code,),
            )
            row = cur.fetchone()
            if not row:
                return None
            (
                code_val,
                name_val,
                exchange,
                enabled,
                kl_types,
                autypes,
                tags,
                notes,
                created_at,
                updated_at,
            ) = row
    finally:
        conn.close()

    industries = _get_industries_for_code(code_val)
    return {
        "code": code_val,
        "name": name_val,
        "exchange": exchange,
        "enabled": enabled,
        "kl_types": kl_types or [],
        "autypes": autypes or [],
        "tags": tags or [],
        "notes": notes,
        "industries": [
            {"name": i["name"], "rank": i["rank"], "is_primary": i["is_primary"]}
            for i in industries
        ],
        "created_at": created_at.isoformat() if created_at else None,
        "updated_at": updated_at.isoformat() if updated_at else None,
    }


def _meta_str(v) -> str:
    """元数据字符串字段：空值 → ""，日期/时间 → isoformat 字符串。"""
    if v is None:
        return ""
    if hasattr(v, "isoformat"):
        return v.isoformat()
    return v if isinstance(v, str) else str(v)


def _meta_num(v):
    """元数据数值字段：NUMERIC(Decimal) → float，空值 → None。"""
    return float(v) if v is not None else None


def get_stock_meta(code: str) -> Optional[dict]:
    """获取单只股票元数据（K 线页「股票信息」tab 专用聚合）。

    一次请求内读 stock 单行（档案 16 列 + 快照 8 列 + 身份补充 exchange/ipo_date/board
    + code/name/tags/notes）与 stock_holder_num 近 1 年股东户数序列（stat_date 升序，
    形如 [{stat_date, holder_num}, ...]）。

    键恒定存在：无值时字符串 ""、数值 None、序列为 []；股票不存在返回 None。
    """
    _ensure_tables_once()
    conn = _get_pg_conn()
    if conn is None:
        return None
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT code, name, exchange, ipo_date, board,
                       full_name, en_name, former_names, legal_person, reg_capital,
                       found_date, website, email, phone, fax,
                       reg_addr, office_addr, postal_code, main_business, business_scope,
                       intro,
                       price, total_mv, float_mv, pe_ttm, pb, turnover_rate,
                       main_net_inflow, snapshot_at,
                       tags, notes
                FROM stock WHERE code=%s
                """,
                (code,),
            )
            row = cur.fetchone()
            if not row:
                return None
            cur.execute(
                """
                SELECT stat_date, holder_num
                FROM stock_holder_num
                WHERE code=%s AND stat_date >= CURRENT_DATE - INTERVAL '1 year'
                ORDER BY stat_date ASC
                """,
                (code,),
            )
            holder_rows = cur.fetchall()
    finally:
        conn.close()

    (
        code_val,
        name_val,
        exchange,
        ipo_date,
        board,
        full_name,
        en_name,
        former_names,
        legal_person,
        reg_capital,
        found_date,
        website,
        email,
        phone,
        fax,
        reg_addr,
        office_addr,
        postal_code,
        main_business,
        business_scope,
        intro,
        price,
        total_mv,
        float_mv,
        pe_ttm,
        pb,
        turnover_rate,
        main_net_inflow,
        snapshot_at,
        tags,
        notes,
    ) = row

    return {
        "code": code_val,
        "name": _meta_str(name_val),
        # A 公司档案 16 列
        "full_name": _meta_str(full_name),
        "en_name": _meta_str(en_name),
        "former_names": _meta_str(former_names),
        "legal_person": _meta_str(legal_person),
        "reg_capital": _meta_str(reg_capital),
        "found_date": _meta_str(found_date),
        "website": _meta_str(website),
        "email": _meta_str(email),
        "phone": _meta_str(phone),
        "fax": _meta_str(fax),
        "reg_addr": _meta_str(reg_addr),
        "office_addr": _meta_str(office_addr),
        "postal_code": _meta_str(postal_code),
        "main_business": _meta_str(main_business),
        "business_scope": _meta_str(business_scope),
        "intro": _meta_str(intro),
        # D 行情快照 8 列（来自同步落库的估值快照，非 K 线推导）
        "price": _meta_num(price),
        "total_mv": _meta_num(total_mv),
        "float_mv": _meta_num(float_mv),
        "pe_ttm": _meta_num(pe_ttm),
        "pb": _meta_num(pb),
        "turnover_rate": _meta_num(turnover_rate),
        "main_net_inflow": _meta_num(main_net_inflow),
        "snapshot_at": _meta_str(snapshot_at),
        # 身份补充
        "exchange": _meta_str(exchange),
        "ipo_date": _meta_str(ipo_date),
        "board": _meta_str(board),
        # 用户列
        "tags": list(tags or []),
        "notes": _meta_str(notes),
        # 股东户数近 1 年序列（stat_date 升序）
        "holders": [
            {
                "stat_date": d.isoformat() if d is not None else "",
                "holder_num": int(n) if n is not None else None,
            }
            for d, n in holder_rows
        ],
    }


def delete_stock(code: str) -> bool:
    """删除股票，返回是否成功删除。"""
    _ensure_tables_once()
    conn = _get_pg_conn()
    if conn is None:
        return False
    try:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM stock WHERE code=%s", (code,))
            deleted = cur.rowcount > 0
        conn.commit()
        return deleted
    finally:
        conn.close()


def upsert_industries(code: str, industries: list[dict]) -> None:
    """批量 upsert 行业（先删后插策略，仅作用于 sector_type IS NULL 的旧行）。

    兼容说明（sector_map 主键迁移后）：本函数是 akshare 行业同步路径
    （``WebAPI/routers/stocks.py`` 的 POST /stocks）的既有入口，语义保持
    「整 code 替换」。删除条件收窄到 ``sector_type IS NULL``，因此不会误删
    ``upsert_sector_map`` 写入的申万/概念/证监会等行业归属行。
    """
    _ensure_tables_once()
    conn = _get_pg_conn()
    if conn is None:
        return
    try:
        with conn.cursor() as cur:
            cur.execute(
                "DELETE FROM stock_industry WHERE code=%s AND sector_type IS NULL",
                (code,),
            )
            # 旧行的 sector_type 是 NULL，而 PostgreSQL 的 UNIQUE 认为 NULL 互不
            # 相等 —— 下面的 ON CONFLICT 对旧路径**永远不会触发**。为保证与迁移前
            # 一致（同一次输入里的重名行业只落一行），在 Python 侧按行业名去重；
            # 且必须**后到覆盖**：迁移前是「第二条 INSERT 触发 ON CONFLICT DO
            # UPDATE」，取的是最后一条的 rank/is_primary。
            by_name: dict[str, dict] = {}
            for ind in industries:
                name = ind.get("name", ind.get("industry_name", ""))
                by_name[name] = ind
            for name, ind in by_name.items():
                cur.execute(
                    """INSERT INTO stock_industry (code, industry_name, rank, is_primary)
                       VALUES (%s, %s, %s, %s)
                       ON CONFLICT (code, sector_type, industry_name) DO UPDATE SET
                         rank = EXCLUDED.rank,
                         is_primary = EXCLUDED.is_primary""",
                    (
                        code,
                        name,
                        ind.get("rank", 0),
                        ind.get("is_primary", False),
                    ),
                )
        conn.commit()
    finally:
        conn.close()


def get_top_industries(code: str, limit: int = 3) -> list[dict]:
    """取 rank 最小的 N 个行业（优先旧 akshare 行，无则回退麦蕊行业短名）。"""
    conn = _get_pg_conn()
    if conn is None:
        return []
    try:
        with conn.cursor() as cur:
            cur.execute(
                # sector_map 行 rank=0，不加过滤会顶掉 akshare 的 1/2/3。
                "SELECT industry_name, rank, is_primary FROM stock_industry "
                "WHERE code=%s AND sector_type IS NULL ORDER BY rank LIMIT %s",
                (code, limit),
            )
            rows = cur.fetchall()
            if not rows:
                cur.execute(
                    "SELECT industry_name, short_name, rank, is_primary, sector_type "
                    "FROM stock_industry "
                    "WHERE code=%s AND sector_type IN ('sw1', 'sw2', 'csrc') "
                    "ORDER BY CASE sector_type WHEN 'sw1' THEN 1 WHEN 'sw2' THEN 2 ELSE 3 END, "
                    "rank, industry_name",
                    (code,),
                )
                mairui_rows = cur.fetchall()
                seen: set[str] = set()
                out: list[dict] = []
                for full_name, short_name, rank, is_primary, stype in mairui_rows:
                    label = (short_name or "").strip() or sector_short_name(full_name, stype)
                    if not label or label in seen:
                        continue
                    seen.add(label)
                    out.append({"name": label, "rank": rank, "is_primary": is_primary})
                    if len(out) >= limit:
                        break
                return out
    finally:
        conn.close()
    return [{"name": r[0], "rank": r[1], "is_primary": r[2]} for r in rows]


def list_sector_memberships(
    codes: list[str], limit: int = 3
) -> dict[str, list[dict]]:
    """批量读 Phase 2 ``sector_map`` 归属（``sector_type IS NOT NULL``）。

    返回 ``{code: [{"sector_type","sector_code","sector_name"}, ...]}``，
    每只股票最多 ``limit`` 条。**只读 sector_map 行**：akshare 旧行业
    （``sector_type IS NULL``）由既有 getter 负责，两者不混用（第二轮 review
    C2 的过滤口径）。PG 不可用返回 ``{}``（失败开放）。
    """
    unique = [str(code) for code in (codes or []) if code]
    if not unique:
        return {}
    conn = _get_pg_conn()
    if conn is None:
        return {}
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT code, sector_type, sector_code, industry_name
                  FROM stock_industry
                 WHERE code = ANY(%s)
                   AND sector_type IS NOT NULL
                   AND sector_code IS NOT NULL
                 ORDER BY code, sector_type, rank, industry_name
                """,
                (unique,),
            )
            rows = cur.fetchall()
    finally:
        conn.close()

    out: dict[str, list[dict]] = {}
    for code, sector_type, sector_code, sector_name in rows:
        bucket = out.setdefault(str(code), [])
        if len(bucket) >= limit:
            continue
        bucket.append(
            {
                "sector_type": sector_type,
                "sector_code": sector_code,
                "sector_name": sector_name,
            }
        )
    return out


def list_stock_codes(codes: Optional[list[str]] = None) -> list[str]:
    """读取 ``stock`` 表已存在的代码（可按 codes 过滤）；PG 不可用返回 ``[]``。

    供板块成分同步脚本预校验：``stock_industry.code`` 有外键指向 ``stock(code)``，
    成分股不在 stock 表时写入会触发 ForeignKeyViolation。脚本用本函数取白名单，
    对库外代码记 warning 跳过。
    """
    conn = _get_pg_conn()
    if conn is None:
        return []
    try:
        with conn.cursor() as cur:
            if codes:
                cur.execute(
                    "SELECT code FROM stock WHERE code = ANY(%s)",
                    (list(codes),),
                )
            else:
                cur.execute("SELECT code FROM stock")
            return [row[0] for row in cur.fetchall()]
    finally:
        conn.close()


#: 板块类型取值域（与 Data/sync_sector_map.py 的前缀映射一致）
SECTOR_TYPES = ("sw1", "sw2", "gn", "csrc", "region")

_SECTOR_NAME_PREFIXES: tuple[str, ...] = (
    "A股-申万行业-",
    "A股-申万二级-",
    "A股-地域板块-",
    "A股-热门概念-",
    "A股-概念板块-",
)
_INDUSTRY_SECTOR_TYPES = ("sw1", "sw2", "csrc")


def sector_short_name(full_name: str, sector_type: str | None = None) -> str:
    """把麦蕊板块全路径名归一化为展示短名（如 ``A股-地域板块-广东省`` → ``广东省``）。

    先剥离已知前缀，避免概念名自带 ``-``（如 ``AI-PC``）被误截断；
    证监会多层路径（``A股-证监会行业-金融业-货币金融服务``）取末段叶子名。
    """
    text = str(full_name or "").strip()
    if not text:
        return ""
    for prefix in _SECTOR_NAME_PREFIXES:
        if text.startswith(prefix):
            return text[len(prefix) :].strip() or text
    if "-" in text and (sector_type == "csrc" or text.startswith("A股-")):
        tail = text.rsplit("-", 1)[-1].strip()
        if tail:
            return tail
    return text


def get_stock_sectors_batch(
    codes: list[str],
    *,
    fallback_meta: Optional[dict[str, dict]] = None,
) -> dict[str, dict]:
    """批量读取股票的完整板块信息：``{code: {"industries": [...], "region": "...", "concepts": [...]}}``。

    - ``industries``：优先取麦蕊行业（``sw1 -> sw2 -> csrc`` 短名去重），无则回退旧行
      （``sector_type IS NULL``），再空回退 ``stock.industry_l1``；
    - ``region``：取 ``sector_type == 'region'`` 短名，无则回退 ``stock.region``，仍空返回 ``"--"``；
    - ``concepts``：取 ``sector_type == 'gn'`` 短名并去重保序（自动合并 ``chgn_*`` 与 ``gn_*``）。
    """
    unique = [str(c) for c in (codes or []) if c]
    if not unique:
        return {}

    rows: list[tuple] = []
    conn = _get_pg_conn()
    if conn is not None:
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT code, sector_type, industry_name, short_name
                      FROM stock_industry
                     WHERE code = ANY(%s)
                     ORDER BY code,
                              CASE sector_type
                                  WHEN 'sw1' THEN 1
                                  WHEN 'sw2' THEN 2
                                  WHEN 'csrc' THEN 3
                                  WHEN 'region' THEN 4
                                  WHEN 'gn' THEN 5
                                  ELSE 6
                              END,
                              rank,
                              industry_name
                    """,
                    (unique,),
                )
                rows = cur.fetchall()
        except Exception as e:
            log.warning("批量读取股票板块失败（按空处理）: %s", e)
            rows = []
        finally:
            conn.close()

    buckets: dict[str, dict] = {
        code: {
            "mairui_industries": [],
            "legacy_industries": [],
            "region": "",
            "concepts": [],
            "_seen_ind": set(),
            "_seen_legacy": set(),
            "_seen_concepts": set(),
        }
        for code in unique
    }

    for code_val, stype, full_name, short_name in rows:
        b = buckets.get(str(code_val))
        if b is None:
            continue
        label = (short_name or "").strip() or sector_short_name(full_name, stype)
        if not label:
            continue
        if stype in _INDUSTRY_SECTOR_TYPES:
            if label not in b["_seen_ind"]:
                b["_seen_ind"].add(label)
                b["mairui_industries"].append(label)
        elif stype == "region":
            if not b["region"]:
                b["region"] = label
        elif stype == "gn":
            if label not in b["_seen_concepts"]:
                b["_seen_concepts"].add(label)
                b["concepts"].append(label)
        elif stype is None:
            if label not in b["_seen_legacy"]:
                b["_seen_legacy"].add(label)
                b["legacy_industries"].append(label)

    out: dict[str, dict] = {}
    fb_map = fallback_meta or {}
    for code in unique:
        b = buckets[code]
        fb = fb_map.get(code) or {}
        industries = b["mairui_industries"] or b["legacy_industries"]
        if not industries:
            fb_ind = str(fb.get("industry_l1") or "").strip()
            if fb_ind:
                industries = [fb_ind]
        region = b["region"] or str(fb.get("region") or "").strip() or "--"
        out[code] = {
            "industries": industries,
            "region": region,
            "concepts": b["concepts"],
        }
    return out


def upsert_sector_map(rows: list[dict], *, ensure: bool = True) -> int:
    """按 ``(code, sector_type, industry_name)`` 幂等写入板块归属，返回写入行数。

    与 ``upsert_industries`` 的区别：**不整 code 删除**，同一条股票可以同时保留
    申万一级/二级、概念、证监会行业、地域等多类型归属行；重复写入同一键只更新
    ``short_name/sector_code/source/rank/is_primary/updated_at``，并同步回填
    ``stock.industry_l1``（取 ``sw1`` 短名）与 ``stock.region``（取 ``region`` 短名）。

    行字段（缺省值见括号）：
    - ``code``（必填）：项目格式股票代码，如 ``sz.000001``；
    - ``sector_type``（必填）：``sw1``/``sw2``/``gn``/``csrc``/``region``；
    - ``industry_name``（必填）：板块名称，也接受 ``name`` 别名；
    - ``short_name``（自动从 ``industry_name`` 剥离前缀）：展示短名；
    - ``sector_code``（""）：麦蕊板块码，如 ``sw_yh``/``gn_bzsy``；
    - ``source``（"mairui"）：数据来源标记；
    - ``rank``（0）/ ``is_primary``（False）：展示排序与主行业标记。

    输入中重复的键只保留最后一条（PostgreSQL 的 ``ON CONFLICT DO UPDATE``
    不允许同一条语句触碰同一行两次）。

    :param ensure: 是否先执行惰性 DDL。批量循环（如按叶子板块逐批写入）应
        只在第一批传 ``True``：``_ensure_tables`` 每次开新连接跑约 40 条 DDL，
        1464 个节点会变成上千次全量 DDL。
    """
    if not rows:
        return 0
    if ensure:
        _ensure_tables_once()
    conn = _get_pg_conn()
    if conn is None:
        return 0

    deduped: dict[tuple[str, str, str], tuple] = {}
    sw1_updates: dict[str, str] = {}
    region_updates: dict[str, str] = {}
    for row in rows:
        code = row.get("code", "")
        sector_type = row.get("sector_type", "")
        industry_name = row.get("industry_name", row.get("name", ""))
        if not code or not sector_type or not industry_name:
            continue
        short_name = (
            str(row.get("short_name") or "").strip()
            or sector_short_name(industry_name, sector_type)
        )
        key = (code, sector_type, industry_name)
        deduped[key] = (
            code,
            sector_type,
            industry_name,
            short_name,
            row.get("sector_code", ""),
            row.get("source", "mairui"),
            row.get("rank", 0),
            row.get("is_primary", False),
        )
        if sector_type == "sw1" and short_name:
            sw1_updates[code] = short_name
        elif sector_type == "region" and short_name:
            region_updates[code] = short_name
    if not deduped:
        return 0

    try:
        with conn.cursor() as cur:
            cur.executemany(
                """INSERT INTO stock_industry
                       (code, sector_type, industry_name, short_name, sector_code,
                        source, rank, is_primary, updated_at)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, NOW())
                   ON CONFLICT (code, sector_type, industry_name) DO UPDATE SET
                     short_name = EXCLUDED.short_name,
                     sector_code = EXCLUDED.sector_code,
                     source = EXCLUDED.source,
                     rank = EXCLUDED.rank,
                     is_primary = EXCLUDED.is_primary,
                     updated_at = NOW()""",
                list(deduped.values()),
            )
            if sw1_updates:
                cur.executemany(
                    "UPDATE stock SET industry_l1 = %s "
                    "WHERE code = %s AND industry_l1 IS DISTINCT FROM %s",
                    [(name, c, name) for c, name in sw1_updates.items()],
                )
            if region_updates:
                cur.executemany(
                    "UPDATE stock SET region = %s "
                    "WHERE code = %s AND region IS DISTINCT FROM %s",
                    [(name, c, name) for c, name in region_updates.items()],
                )
        conn.commit()
        return len(deduped)
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 按域写入（stock-metadata-sync）：UPDATE SET 只含本域列
# ---------------------------------------------------------------------------


def code_exists(code: str) -> bool:
    """股票行是否存在（股票池边界判定）。"""
    conn = _get_pg_conn()
    if conn is None:
        return False
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT 1 FROM stock WHERE code=%s", (code,))
            return cur.fetchone() is not None
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 指数识别（大盘指数入 stock 表后需要与 A 股个股区分）
# ---------------------------------------------------------------------------
# 判定实现在 ChanAnalyse/Common/func_util.is_index_code（单一真源），
# 见文件头导入处说明。

# 指数在 stock.board 上的取值（list_pool_codes 据此排除）
INDEX_BOARD = "指数"


def list_pool_codes(
    enabled: Optional[bool] = None,
    exclude_st: bool = False,
    exclude_index: bool = True,
) -> list[str]:
    """列出股票池代码；enabled=None 表示全部行（identity 域用）。

    exclude_st=True 时排除 ST 股票（逐股元数据域用）；identity 域不排除，
    以便识别新股、更名与 ST 进入/退出。

    exclude_index=True（默认）排除指数：指数没有巨潮档案/财务三表/股东户数，
    留在池里只会让逐股元数据域稳定失败，也会被选股器当成标的扫描。
    指数**仍**存在于 stock 表并出现在搜索下拉（list_stocks 不过滤指数）。
    """
    _ensure_tables_once()
    conn = _get_pg_conn()
    if conn is None:
        return []
    conditions = []
    params: list[Any] = []
    if enabled is not None:
        conditions.append("s.enabled = %s")
        params.append(enabled)
    if exclude_st:
        conditions.append(ST_EXCLUDE_SQL)
    if exclude_index:
        conditions.append("s.board <> %s")
        params.append(INDEX_BOARD)
    where_clause = "WHERE " + " AND ".join(conditions) if conditions else ""
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT s.code FROM stock s {where_clause} ORDER BY s.code",
                params,
            )
            return [r[0] for r in cur.fetchall()]
    finally:
        conn.close()


def apply_identity(
    code: str,
    name: str,
    exchange: str,
    ipo_date,
    board: str,
    industry_l1: str,
    in_list: bool,
) -> str:
    """身份域写入。返回 'created' | 'updated' | 'disabled' | 'unchanged'。

    - in_list=False（三所名单均缺失）：仅置 enabled=false，不刷新来源字段、不删行；
    - in_list=True 且行不存在：INSERT（用户列取默认值）；
    - in_list=True 且行存在：UPDATE 身份列；ipo_date 为静态字段，仅当目标列为 NULL 时写。
    """
    _ensure_tables_once()
    conn = _get_pg_conn()
    if conn is None:
        return "unchanged"
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT 1 FROM stock WHERE code=%s", (code,))
            exists = cur.fetchone() is not None

            if not in_list:
                if not exists:
                    return "unchanged"
                cur.execute(
                    "UPDATE stock SET enabled = FALSE WHERE code=%s AND enabled IS DISTINCT FROM FALSE",
                    (code,),
                )
                changed = cur.rowcount > 0
                conn.commit()
                return "disabled" if changed else "unchanged"

            if not exists:
                cur.execute(
                    """
                    INSERT INTO stock (code, name, name_py, exchange, ipo_date, board, industry_l1)
                    VALUES (%s, %s, %s, %s, %s, %s, %s)
                    """,
                    (code, name, gen_name_py(name), exchange, ipo_date, board, industry_l1),
                )
                conn.commit()
                return "created"

            cur.execute(
                """
                UPDATE stock SET
                    name        = %s,
                    name_py     = %s,
                    exchange    = %s,
                    board       = %s,
                    industry_l1 = %s,
                    ipo_date    = CASE WHEN stock.ipo_date IS NULL THEN %s ELSE stock.ipo_date END
                WHERE code = %s
                """,
                (name, gen_name_py(name), exchange, board, industry_l1, ipo_date, code),
            )
        conn.commit()
        return "updated"
    finally:
        conn.close()


def ensure_stock_row(
    code: str,
    name: str = "",
    exchange: str = "",
    board: str = "",
    ipo_date=None,
    kl_types: Optional[list[str]] = None,
    autypes: Optional[list[str]] = None,
    overwrite_name: bool = False,
) -> str:
    """**只补建、不覆盖**：行不存在则 INSERT，已存在则保持原样（除非 overwrite_name）。

    用途：灌数链路（`Data/download_kl.py`）把新标的写入 DuckDB 后，需要让它在
    PG `stock` 表里存在，K 线页搜索下拉（`GET /api/stocks`）才能搜到。
    与 `apply_identity` 的区别：
    - 不参与「三所名单缺失 → enabled=false」判定（指数本就不在任何一所的 A 股名单里）；
    - 已存在的行默认**保持原样**，不覆盖身份域已写入的名称/板块/行业（identity 域才是
      个股身份的真源，灌数链路不应反向污染它）。

    overwrite_name=True 仅用于**指数**：指数不参与 identity 域同步（被排除出池），
    BaoStock 是它名称的唯一来源，因此需要允许修正（如 `深证成份指数(价格)` → `深证成份指数`）。

    返回 'created' | 'exists' | 'no-pg'。
    """
    _ensure_tables_once()
    conn = _get_pg_conn()
    if conn is None:
        return "no-pg"
    try:
        with conn.cursor() as cur:
            conflict = (
                "DO UPDATE SET name = EXCLUDED.name, name_py = EXCLUDED.name_py, "
                "updated_at = NOW()"
                if overwrite_name
                else "DO NOTHING"
            )
            cur.execute(
                f"""
                INSERT INTO stock (code, name, name_py, exchange, board, ipo_date, kl_types, autypes)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (code) {conflict}
                """,
                (
                    code,
                    name or code,
                    gen_name_py(name or code),
                    exchange,
                    board,
                    ipo_date,
                    kl_types or [],
                    autypes or [],
                ),
            )
            created = cur.rowcount > 0
        conn.commit()
        # DO UPDATE 时 rowcount 也 > 0，无法据此区分「新建」与「改名」，统一返回 created/exists
        return "created" if created else "exists"
    finally:
        conn.close()


def sync_kl_types(code: str, kl_types: list[str], autypes: list[str]) -> bool:
    """把某标的已灌入 DuckDB 的级别/复权类型合并进 stock 表（幂等并集）。

    灌数是增量的：先灌 K_DAY 再灌 K_5M 时，stock.kl_types 必须是并集而非覆盖，
    否则「已有哪些级别」的信息会随最后一次灌数丢失。
    行不存在则不动（应先 ensure_stock_row）。返回是否发生变更。
    """
    _ensure_tables_once()
    conn = _get_pg_conn()
    if conn is None:
        return False
    try:
        with conn.cursor() as cur:
            # 用 PostgreSQL 数组并集去重：unnest + DISTINCT 保持幂等
            cur.execute(
                """
                UPDATE stock SET
                    kl_types = (
                        SELECT ARRAY(SELECT DISTINCT x FROM unnest(stock.kl_types || %s::varchar[]) AS x ORDER BY x)
                    ),
                    autypes  = (
                        SELECT ARRAY(SELECT DISTINCT x FROM unnest(stock.autypes || %s::varchar[]) AS x ORDER BY x)
                    )
                WHERE code = %s
                """,
                (list(kl_types), list(autypes), code),
            )
            changed = cur.rowcount > 0
        conn.commit()
        return changed
    finally:
        conn.close()


def apply_profile(
    code: str,
    full_name: str = "",
    en_name: str = "",
    former_names: str = "",
    legal_person: str = "",
    reg_capital: str = "",
    found_date=None,
    website: str = "",
    email: str = "",
    phone: str = "",    fax: str = "",
    reg_addr: str = "",
    office_addr: str = "",
    postal_code: str = "",
    main_business: str = "",
    business_scope: str = "",
    intro: str = "",
) -> bool:
    """档案域写入：仅 SET 巨潮 16 列，不碰身份/用户列。

    found_date 为静态字段，仅当目标列为 NULL 时写。行不存在返回 False（档案不建档）。
    """
    _ensure_tables_once()
    conn = _get_pg_conn()
    if conn is None:
        return False
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE stock SET
                    full_name      = %s,
                    en_name        = %s,
                    former_names   = %s,
                    legal_person   = %s,
                    reg_capital    = %s,
                    found_date     = CASE WHEN stock.found_date IS NULL THEN %s ELSE stock.found_date END,
                    website        = %s,
                    email          = %s,
                    phone          = %s,
                    fax            = %s,
                    reg_addr       = %s,
                    office_addr    = %s,
                    postal_code    = %s,
                    main_business  = %s,
                    business_scope = %s,
                    intro          = %s
                WHERE code = %s
                """,
                (
                    full_name,
                    en_name,
                    former_names,
                    legal_person,
                    reg_capital,
                    found_date,
                    website,
                    email,
                    phone,
                    fax,
                    reg_addr,
                    office_addr,
                    postal_code,
                    main_business,
                    business_scope,
                    intro,
                    code,
                ),
            )
            updated = cur.rowcount > 0
        conn.commit()
        return updated
    finally:
        conn.close()


def apply_snapshot(
    code: str,
    price=None,
    total_mv=None,
    float_mv=None,
    pe_ttm=None,
    pb=None,
    turnover_rate=None,
    main_net_inflow=None,
    snapshot_at=None,
) -> bool:
    """快照域写入：仅 SET 快照 8 列（整行覆盖语义）。行不存在返回 False。"""
    _ensure_tables_once()
    conn = _get_pg_conn()
    if conn is None:
        return False
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE stock SET
                    price           = %s,
                    total_mv        = %s,
                    float_mv        = %s,
                    pe_ttm          = %s,
                    pb              = %s,
                    turnover_rate   = %s,
                    main_net_inflow = %s,
                    snapshot_at     = %s
                WHERE code = %s
                """,
                (price, total_mv, float_mv, pe_ttm, pb, turnover_rate, main_net_inflow, snapshot_at, code),
            )
            updated = cur.rowcount > 0
        conn.commit()
        return updated
    finally:
        conn.close()


def apply_instrument(
    code: str,
    ipo_date=None,
    up_price=None,
    dp_price=None,
    is_suspended=None,
    float_shares=None,
    total_shares=None,
    limit_flag=None,
    instrument_at=None,
) -> bool:
    """基础信息域写入（麦蕊 ``/hsstock/instrument``）。

    仅 SET 本域列：``up_price`` 涨停价、``dp_price`` 跌停价、``is_suspended``
    停牌状态、``float_shares``/``total_shares`` 股本、``limit_flag`` 标记
    （0=普通 / ±1=涨跌停 / 2=停牌）、``instrument_at`` 快照时间；``ipo_date``
    是静态字段，仅当目标列为 NULL 时写。不碰身份/用户/档案/快照列。

    行不存在返回 False（基础信息不建档）。
    """
    _ensure_tables_once()
    conn = _get_pg_conn()
    if conn is None:
        return False
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE stock SET
                    ipo_date      = CASE WHEN stock.ipo_date IS NULL THEN %s ELSE stock.ipo_date END,
                    up_price      = COALESCE(%s, stock.up_price),
                    dp_price      = COALESCE(%s, stock.dp_price),
                    is_suspended  = COALESCE(%s, stock.is_suspended),
                    float_shares  = COALESCE(%s, stock.float_shares),
                    total_shares  = COALESCE(%s, stock.total_shares),
                    limit_flag    = COALESCE(%s, stock.limit_flag),
                    instrument_at = COALESCE(%s, stock.instrument_at)
                WHERE code = %s
                """,
                (
                    ipo_date,
                    up_price,
                    dp_price,
                    is_suspended,
                    float_shares,
                    total_shares,
                    limit_flag,
                    instrument_at,
                    code,
                ),
            )
            updated = cur.rowcount > 0
        conn.commit()
        return updated
    finally:
        conn.close()


def apply_industries(code: str, industries: list[dict]) -> bool:
    """行业域写入：包装 upsert_industries（先删后插）。行不存在返回 False。"""
    if not code_exists(code):
        return False
    upsert_industries(code, industries)
    return True


def upsert_financial(
    code: str,
    statement_type: str,
    report_date,
    notice_date=None,
    report_type: str = "",
    report_name: str = "",
    data: Optional[dict] = None,
) -> bool:
    """财务三表 upsert（复合主键 code+statement_type+report_date）。

    股票池边界：code 不在 stock 表 → 返回 False 不写（新档案只从名单建档）。
    """
    _ensure_tables_once()
    if not code_exists(code):
        return False
    conn = _get_pg_conn()
    if conn is None:
        return False
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO stock_financial_report
                    (code, statement_type, report_date, report_type, report_name, notice_date, data)
                VALUES (%s, %s, %s, %s, %s, %s, %s::jsonb)
                ON CONFLICT (code, statement_type, report_date) DO UPDATE SET
                    report_type = EXCLUDED.report_type,
                    report_name = EXCLUDED.report_name,
                    notice_date = EXCLUDED.notice_date,
                    data        = EXCLUDED.data,
                    updated_at  = NOW()
                """,
                (
                    code,
                    statement_type,
                    report_date,
                    report_type,
                    report_name,
                    notice_date,
                    json.dumps(data or {}, ensure_ascii=False, default=str),
                ),
            )
        conn.commit()
        return True
    finally:
        conn.close()


def upsert_holder_num(
    code: str,
    stat_date,
    notice_date=None,
    holder_num=None,
    prev_holder_num=None,
    holder_num_change=None,
    holder_num_change_pct=None,
    avg_hold_mv=None,
    avg_hold_shares=None,
    total_share=None,
) -> bool:
    """股东户数 upsert（复合主键 code+stat_date）。股票池边界同 upsert_financial。"""
    _ensure_tables_once()
    if not code_exists(code):
        return False
    conn = _get_pg_conn()
    if conn is None:
        return False
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO stock_holder_num
                    (code, stat_date, notice_date, holder_num, prev_holder_num,
                     holder_num_change, holder_num_change_pct,
                     avg_hold_mv, avg_hold_shares, total_share)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (code, stat_date) DO UPDATE SET
                    notice_date          = EXCLUDED.notice_date,
                    holder_num           = EXCLUDED.holder_num,
                    prev_holder_num      = EXCLUDED.prev_holder_num,
                    holder_num_change    = EXCLUDED.holder_num_change,
                    holder_num_change_pct = EXCLUDED.holder_num_change_pct,
                    avg_hold_mv          = EXCLUDED.avg_hold_mv,
                    avg_hold_shares      = EXCLUDED.avg_hold_shares,
                    total_share          = EXCLUDED.total_share,
                    updated_at           = NOW()
                """,
                (
                    code,
                    stat_date,
                    notice_date,
                    holder_num,
                    prev_holder_num,
                    holder_num_change,
                    holder_num_change_pct,
                    avg_hold_mv,
                    avg_hold_shares,
                    total_share,
                ),
            )
        conn.commit()
        return True
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 运维表：单元水位 + 任务记录
# ---------------------------------------------------------------------------


def set_watermark(code: str, domain: str) -> None:
    """单元成功后立即持久化完成水位。"""
    set_watermarks_batch([code], domain)


def set_watermarks_batch(codes: list[str], domain: str) -> None:
    """批量持久化完成水位（单连接单事务，避免逐股跑 _ensure_tables）。"""
    unique = [str(c) for c in (codes or []) if c]
    if not unique:
        return
    _ensure_tables_once()
    conn = _get_pg_conn()
    if conn is None:
        return
    try:
        with conn.cursor() as cur:
            cur.executemany(
                """
                INSERT INTO sync_watermark (code, domain, synced_at)
                VALUES (%s, %s, NOW())
                ON CONFLICT (code, domain) DO UPDATE SET synced_at = NOW()
                """,
                [(c, domain) for c in unique],
            )
        conn.commit()
    finally:
        conn.close()


def get_watermarks(codes: list[str], domain: str) -> dict[str, datetime]:
    """批量取 (code, domain) 水位：{code: synced_at}。"""
    if not codes:
        return {}
    _ensure_tables_once()
    conn = _get_pg_conn()
    if conn is None:
        return {}
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT code, synced_at FROM sync_watermark WHERE domain=%s AND code = ANY(%s)",
                (domain, list(codes)),
            )
            rows = cur.fetchall()
    finally:
        conn.close()
    return {r[0]: r[1] for r in rows}


def is_due(code: str, domain: str, interval_seconds: int, now: Optional[datetime] = None) -> bool:
    """到期判定：水位缺失或超间隔 = 到期。"""
    now = now or datetime.now(timezone.utc)
    wms = get_watermarks([code], domain)
    wm = wms.get(code)
    if wm is None:
        return True
    if wm.tzinfo is None:
        wm = wm.replace(tzinfo=timezone.utc)
    return (now - wm).total_seconds() >= interval_seconds


def create_sync_job(
    domains: list[str],
    scope: str = "market",
    force: bool = True,
) -> int:
    """创建任务记录（status=running），返回 job id。"""
    _ensure_tables_once()
    conn = _get_pg_conn()
    if conn is None:
        return 0
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO sync_job (domains, scope, force, status)
                VALUES (%s, %s, %s, 'running')
                RETURNING id
                """,
                (list(domains), scope, force),
            )
            job_id = cur.fetchone()[0]
        conn.commit()
        return job_id
    finally:
        conn.close()


def finish_sync_job(job_id: int, status: str, summary: Optional[dict] = None) -> None:
    """结束任务：status ∈ running/interrupted/done/failed，汇总持久化。"""
    if not job_id:
        return
    _ensure_tables_once()
    conn = _get_pg_conn()
    if conn is None:
        return
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE sync_job
                SET status = %s,
                    finished_at = NOW(),
                    summary = %s::jsonb
                WHERE id = %s
                """,
                (status, json.dumps(summary or {}, ensure_ascii=False, default=str), job_id),
            )
        conn.commit()
    finally:
        conn.close()


def get_last_sync_job(domains: Optional[list[str]] = None) -> Optional[dict]:
    """取最近一次任务记录；domains 给定时仅返回 domains 集合相同的任务。"""
    _ensure_tables_once()
    conn = _get_pg_conn()
    if conn is None:
        return None
    try:
        with conn.cursor() as cur:
            if domains is not None:
                cur.execute(
                    """
                    SELECT id, domains, scope, force, status, started_at, finished_at, summary
                    FROM sync_job
                    WHERE domains @> %s::text[] AND domains <@ %s::text[]
                    ORDER BY id DESC
                    LIMIT 1
                    """,
                    (list(domains), list(domains)),
                )
            else:
                cur.execute(
                    """
                    SELECT id, domains, scope, force, status, started_at, finished_at, summary
                    FROM sync_job
                    ORDER BY id DESC
                    LIMIT 1
                    """
                )
            row = cur.fetchone()
    finally:
        conn.close()
    if not row:
        return None
    return {
        "id": row[0],
        "domains": list(row[1] or []),
        "scope": row[2],
        "force": row[3],
        "status": row[4],
        "started_at": row[5],
        "finished_at": row[6],
        "summary": row[7],
    }


def mark_orphan_jobs_interrupted(keep_id: Optional[int] = None) -> int:
    """把 status=running 且非当前任务（keep_id）的孤儿任务置为 interrupted。"""
    _ensure_tables_once()
    conn = _get_pg_conn()
    if conn is None:
        return 0
    try:
        with conn.cursor() as cur:
            if keep_id is None:
                cur.execute(
                    """
                    UPDATE sync_job
                    SET status = 'interrupted', finished_at = NOW()
                    WHERE status = 'running'
                    """
                )
            else:
                cur.execute(
                    """
                    UPDATE sync_job
                    SET status = 'interrupted', finished_at = NOW()
                    WHERE status = 'running' AND id != %s
                    """,
                    (keep_id,),
                )
            n = cur.rowcount
        conn.commit()
        return n
    finally:
        conn.close()


def import_stocks(all_stocks: list[dict]) -> dict:
    """全市场批量导入，返回 {imported, skipped}。"""
    _ensure_tables_once()
    conn = _get_pg_conn()
    if conn is None:
        return {"imported": 0, "skipped": len(all_stocks)}
    imported = 0
    skipped = 0
    try:
        with conn.cursor() as cur:
            for s in all_stocks:
                code = s.get("code", "")
                if not code:
                    skipped += 1
                    continue
                try:
                    cur.execute(
                        """INSERT INTO stock (code, name, name_py, exchange, enabled, kl_types, autypes, tags, notes)
                           VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                           ON CONFLICT (code) DO UPDATE SET
                             name     = EXCLUDED.name,
                             name_py  = EXCLUDED.name_py,
                             exchange = EXCLUDED.exchange,
                             enabled  = EXCLUDED.enabled,
                             updated_at = NOW()""",
                        (
                            code,
                            s.get("name", code),
                            gen_name_py(s.get("name", code)),
                            s.get("exchange", ""),
                            s.get("enabled", True),
                            s.get("kl_types", []),
                            s.get("autypes", []),
                            s.get("tags", []),
                            s.get("notes", ""),
                        ),
                    )
                    imported += 1
                except Exception:
                    skipped += 1
        conn.commit()
    finally:
        conn.close()
    return {"imported": imported, "skipped": skipped}


def get_stocks_with_daily_close(codes: list[str]) -> list[dict]:
    """根据代码列表获取股票信息（含完整行业/地区/概念）并附带 DuckDB 最新收盘价。"""
    stocks_by_code: dict[str, dict] = {}

    conn = _get_pg_conn()
    if conn is not None:
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT code, name, exchange, industry_l1, region "
                    "FROM stock WHERE code = ANY(%s)",
                    (codes,),
                )
                for row in cur.fetchall():
                    stocks_by_code[row[0]] = {
                        "code": row[0],
                        "name": row[1] or row[0],
                        "exchange": row[2] or "",
                        "industry_l1": row[3] or "",
                        "region": row[4] or "",
                    }
        finally:
            conn.close()

    # 补充 DuckDB 内最新的收盘价 + 批量读取板块归属（行业/地区/概念）
    latest_prices = _get_latest_close_from_duckdb(codes)
    sectors_map = get_stock_sectors_batch(codes, fallback_meta=stocks_by_code)

    result = []
    for code in codes:
        stock = stocks_by_code.get(code, {"code": code, "name": code, "exchange": ""})
        sec = sectors_map.get(code) or {"industries": [], "region": "--", "concepts": []}
        price_info = latest_prices.get(code, {})
        result.append(
            {
                "code": stock["code"],
                "name": stock["name"],
                "exchange": stock.get("exchange", ""),
                "industries": sec["industries"],
                "price": price_info.get("close", 0),
                "change_pct": price_info.get("change_pct", 0),
                "region": sec["region"],
                "concepts": sec["concepts"],
            }
        )
    return result


def _get_latest_close_from_duckdb(codes: list[str]) -> dict[str, dict]:
    """从 DuckDB 获取各股票最新的收盘价和涨跌幅。

    单次窗口查询取每只股票最近两根日线（见 ``KLineStore.latest_bars``），
    不再搬运全部历史行、也不再逐 code 开连接。
    """
    if not codes:
        return {}

    try:
        # 延迟导入：duckdb 为可选依赖，仅需本函数时才要求可用。
        from ChanAnalyse.DataAPI.KLineStore import KLineStore, path_available

        if not path_available(DUCKDB_PATH):
            return {}

        with KLineStore(DUCKDB_PATH, read_only=True) as store:
            bars_by_code = store.latest_bars(codes, "K_DAY", "QFQ", 2)

        latest: dict[str, dict] = {}
        for code, bars in bars_by_code.items():
            if not bars:
                continue
            latest[code] = {"close": bars[0].get("close") or 0}
            prev_close = bars[1].get("close") if len(bars) >= 2 else None
            if prev_close:
                cur_close = latest[code]["close"]
                latest[code]["change_pct"] = round(
                    (cur_close - prev_close) / prev_close * 100, 2
                )
            else:
                latest[code]["change_pct"] = 0
        return latest
    except Exception:
        return {}


def _fallback_list_stocks(q: str = "", page: int = 1, page_size: int = 20) -> dict:
    """PG 不可用时的兜底：已移除。

    原 DuckDB 兜底列表只有 code、没有 name（name 回填为 code），无法判定 ST，
    返回它等于静默违反排除规则 —— 改为失败关闭（exclude-st-stocks design D2）。
    保留函数名以免下游旧引用直接 ImportError。
    """
    raise StockNameSourceUnavailable("PG 不可用，无法读取股票名称以排除 ST")


def _fallback_stock(code: str, name: str = "", exchange: str = "", enabled: bool = True) -> dict:
    """PG 不可用时的兜底返回。"""
    return {
        "code": code,
        "name": name or code,
        "exchange": exchange,
        "enabled": enabled,
        "kl_types": [],
        "autypes": [],
        "tags": [],
        "notes": "",
        "industries": [],
        "created_at": None,
        "updated_at": None,
    }


# 模块加载时自动建表
_ensure_tables_once()