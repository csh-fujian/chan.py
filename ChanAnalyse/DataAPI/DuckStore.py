# -*- coding: utf-8 -*-
"""DuckStore —— 非 kline 日频表的通用 DuckDB 存储层。

项目目前 DuckDB 只有 ``kline`` 一张表，``KLineStore`` 是 kline 专用
（12 列写死、只读模式不建表不迁移），无法承载 Phase 2 的
``market_daily`` / ``sector_daily`` / ``money_flow_daily`` / ``factor_daily``。
本模块提供一张表的通用读写底座：

- 表名白名单 ``_TABLES``（表名 → 建表 DDL）：任何 ``upsert`` / ``query``
  的 ``table`` 必须在白名单内，否则抛 ``ValueError``（防注入 + 防拼错）。
  本任务先留空，真实表由后续 Task 2.2/2.3/2.4/2.6 注册。
- 连接复用 ``KLineStore._connect``（含 30×0.2s 文件锁自旋）与
  ``KLineStore._is_lock_conflict``，不在此复制重试逻辑。
- ``read_only=True`` 且库文件不存在时不建库，读写入口失败开放返回空
  （与 ``WebAPI/signals/kl_reader.py`` 的只读路径一致）。
- ``ensure_tables()`` 仅写模式执行，幂等 ``CREATE TABLE IF NOT EXISTS``；
  只读模式直接返回（只读连接不能迁移）。

列名从注册的 DDL 解析得到（本模块不缓存，DDL 变更即时生效）。列名与表名
都会校验为合法标识符，并对 SQL 中的标识符加双引号，避免保留字问题。
"""

from __future__ import annotations

import logging
import re
from contextlib import contextmanager

import pandas as pd

from .KLineStore import KLineStore, path_available

log = logging.getLogger("DuckStore")

#: 表名 → 建表 DDL（表名白名单）。
#: Task 2.2/2.3/2.4/2.6 的日频底座表在此注册；列语义以
#: ``调研与需求分析/_raw/实测记录-phase2接口.md``（Task 2.0 口径裁定）为准。
_TABLES: dict[str, str] = {
    # 市场级每日快照（Task 2.2）：股池计数、连板高度、封成比均值、涨跌家数。
    # 注意 seal_ratio_mean 的口径是「股池内涨停股封成比均值」，不是全市场。
    "market_daily": (
        "trade_date VARCHAR, "
        "limit_up_count INTEGER, "
        "limit_down_count INTEGER, "
        "broken_count INTEGER, "
        "broken_rate DOUBLE, "
        "max_streak INTEGER, "
        "seal_ratio_mean DOUBLE, "
        "turnover_total DOUBLE, "
        "up_count INTEGER, "
        "down_count INTEGER, "
        "flat_count INTEGER, "
        "source VARCHAR, "
        "collected_at VARCHAR, "
        "PRIMARY KEY (trade_date)"
    ),
    # 涨停池 / 炸板池个股明细（Phase 4 Task 4.0，补 Phase 2 缺口）。
    # 与 market_daily 是同一批请求的两种粒度：market_daily 存计数，
    # 本表存逐股明细，供主线识别的「涨停聚集轴」与分歧判定聚合。
    # industry 取股池 ``hy``（文档重复 6 次，代码取第一个非空值）；
    # seal_ratio / seal_flow_ratio 只对「涨停池 ∩ 股池」有值，其余为 NULL。
    "limit_pool_daily": (
        "trade_date VARCHAR, "
        "code VARCHAR, "
        "name VARCHAR, "
        "industry VARCHAR, "
        "pool VARCHAR, "
        "change_pct DOUBLE, "
        "turnover DOUBLE, "
        "streak INTEGER, "
        "broken_count INTEGER, "
        "seal_amount DOUBLE, "
        "seal_ratio DOUBLE, "
        "seal_flow_ratio DOUBLE, "
        "source VARCHAR, "
        "collected_at VARCHAR, "
        "PRIMARY KEY (trade_date, code)"
    ),
    # 板块每日快照（Task 2.3）：当日 + 3/5/10 日涨跌与净流入。
    # 词表：sector_type ∈ {concept, csrc_industry}，sector_code 为 BK####（与东财同码）。
    # 申万（sw1/sw2）**不在这张表**——它只出现在 PG 的 stock_industry
    # （sector_type ∈ {sw1,sw2,gn,csrc,region}），因为板块树给的是成分归属而非资金。
    # 两套词表不要跨表直接 join，概念用 BK 码、申万用 sw_* 码。
    "sector_daily": (
        "trade_date VARCHAR, "
        "sector_type VARCHAR, "
        "sector_code VARCHAR, "
        "sector_name VARCHAR, "
        "change_pct DOUBLE, "
        "net_inflow DOUBLE, "
        "net_inflow_rate DOUBLE, "
        "leader_code VARCHAR, "
        "leader_name VARCHAR, "
        "leader_rate DOUBLE, "
        "ac3 DOUBLE, net3 DOUBLE, ra3 DOUBLE, "
        "ac5 DOUBLE, net5 DOUBLE, ra5 DOUBLE, "
        "ac10 DOUBLE, net10 DOUBLE, ra10 DOUBLE, "
        "source VARCHAR, "
        "collected_at VARCHAR, "
        "PRIMARY KEY (trade_date, sector_type, sector_code)"
    ),
    # 个股资金日序列（Task 2.4）：当日截面 + transaction 历史回补。
    # main_net_inflow = (zmbddcjzl+zmbtdcjzl) − (zmsddcjzl+zmstdcjzl)，见
    # 实测记录 §2.8（bdm* 与 zm* 是同一笔两侧，jlr* 系列不可用）。
    # net_inflow / net_inflow_rate 是**另一口径**（全市场总净流入，来自
    # /higg/jlr/）：实测与主力口径比值 0.18–3.87 不稳定，两列不可混用。
    "money_flow_daily": (
        "trade_date VARCHAR, "
        "code VARCHAR, "
        "main_net_inflow DOUBLE, "
        "main_net_inflow_rate DOUBLE, "
        "retail_net_inflow DOUBLE, "
        "retail_net_inflow_rate DOUBLE, "
        "net_inflow DOUBLE, "
        "net_inflow_rate DOUBLE, "
        "main_streak_days INTEGER, "
        "raw_main_buy DOUBLE, "
        "raw_main_sell DOUBLE, "
        "source VARCHAR, "
        "collected_at VARCHAR, "
        "PRIMARY KEY (trade_date, code)"
    ),
    # 龙虎榜机构席位明细（Phase 6 Task 6.2）：来源 ``/hilh/xwmx/``，仅近 6 个交易日。
    # 主键含 ``seat_type``：同股同日可能有多个 ``type`` 行（实测最多 2 行）。
    # ``buy_amount`` / ``sell_amount`` 单位为**万元**（接口原始口径），
    # ``net_amount = buy_amount - sell_amount``。
    # ⚠️ 不落 ``/hilh/jgxw/``：实测 ``be`` 恒 0、``ende != be - se``、与 xwmx
    # 对不上账，字段语义不可信（见 ``_raw/实测记录-龙虎榜.md`` §2.4）。
    "institution_seat_daily": (
        "trade_date VARCHAR, "
        "code VARCHAR, "
        "seat_type INTEGER, "
        "buy_amount DOUBLE, "
        "sell_amount DOUBLE, "
        "net_amount DOUBLE, "
        "source VARCHAR, "
        "collected_at VARCHAR, "
        "PRIMARY KEY (trade_date, code, seat_type)"
    ),
    # 因子日快照（Task 2.6）：长表，因子清单动态（不硬编码数量）。
    "factor_daily": (
        "trade_date VARCHAR, "
        "code VARCHAR, "
        "factor_id VARCHAR, "
        "value DOUBLE, "
        "category VARCHAR, "
        "tier VARCHAR, "
        "source VARCHAR, "
        "collected_at VARCHAR, "
        "PRIMARY KEY (trade_date, code, factor_id)"
    ),
}

#: 合法标识符（表名 / 列名）。表名来自白名单，列名来自开发者注册的 DDL；
#: 此校验用于挡住「已注册但含分号/空格」的异常 DDL 拼进 SQL。
_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

#: DDL 以 CREATE TABLE 开头时，缺少 IF NOT EXISTS 的归一化前缀。
_CREATE_TABLE_RE = re.compile(r"(?i)^(\s*CREATE\s+TABLE\s+)")

#: 括号内不是列定义的约束关键字（解析列名时跳过）。
_CONSTRAINT_KEYWORDS = frozenset(
    {"PRIMARY", "UNIQUE", "FOREIGN", "CHECK", "CONSTRAINT"}
)


def _quote_ident(name: str) -> str:
    """给已校验的标识符加双引号（DuckDB 标识符转义）。"""
    return '"' + name.replace('"', '""') + '"'


def _normalize_ddl(table: str, schema: str) -> str:
    """把注册的 schema 归一化为幂等建表语句。

    支持两种写法（后续 Task 均可使用）：

    - 完整 DDL：``CREATE TABLE IF NOT EXISTS t (...)``（缺 IF NOT EXISTS 时补上）；
    - 仅列定义：``trade_date VARCHAR, code VARCHAR, PRIMARY KEY (...)``，
      自动包成 ``CREATE TABLE IF NOT EXISTS <table> (...)``。
    """
    text = (schema or "").strip()
    if not text:
        raise ValueError(f"表 {_quote_ident(table)} 的 schema 为空")
    if _CREATE_TABLE_RE.match(text):
        if not re.search(r"(?i)\bIF\s+NOT\s+EXISTS\b", text):
            text = _CREATE_TABLE_RE.sub(
                r"\1IF NOT EXISTS ", text, count=1
            )
        return text
    return f"CREATE TABLE IF NOT EXISTS {_quote_ident(table)} ({text})"


#: 完整 DDL 的头部：``CREATE TABLE [IF NOT EXISTS] <name|"name"> (``。
_CREATE_HEAD_RE = re.compile(
    r"(?is)^\s*CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?"
    r'(?:"[^"]+"|[A-Za-z_][A-Za-z0-9_]*)\s*\('
)


def _parse_columns(schema: str) -> list[str]:
    """从 DDL / 列定义中解析列名（按声明顺序）。

    支持 ``_normalize_ddl`` 的两种写法：完整 DDL 取表名后的最外层括号；
    裸列定义（``trade_date VARCHAR, ..., PRIMARY KEY (...)`）整体即括号内容。
    只做本模块所需的最小解析：按顶层逗号切分，去掉 ``PRIMARY KEY`` 等表级
    约束。真正的类型与约束交给 DuckDB。
    """
    text = schema or ""
    head = _CREATE_HEAD_RE.match(text)
    if head:
        body = text[head.end() :]
        close = body.rfind(")")
        if close < 0:
            return []
        body = body[:close]
    else:
        body = text

    parts: list[str] = []
    depth = 0
    start = 0
    for index, char in enumerate(body):
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
        elif char == "," and depth == 0:
            parts.append(body[start:index])
            start = index + 1
    parts.append(body[start:])

    columns: list[str] = []
    for part in parts:
        part = part.strip()
        if not part:
            continue
        name = part.split(None, 1)[0].strip('`"[]')
        if name.upper() in _CONSTRAINT_KEYWORDS:
            continue
        if not _IDENT_RE.match(name):
            raise ValueError(f"无法解析的列名：{name!r}")
        columns.append(name)
    return columns


class DuckStore:
    """非 kline 日频表的通用 DuckDB store（短连接 + 文件锁自旋）。

    用法::

        with DuckStore(path) as store:
            store.ensure_tables()
            store.upsert("market_daily", df)
            df = store.query("market_daily", where={"trade_date": "2026-12-12"})

    ``read_only=True`` 用于 WebAPI 读路径：不建库、不建表、不迁移；
    库文件或表缺失时 ``query`` 返回空 DataFrame（列按注册 schema 给出），
    不把异常抛到调用方。
    """

    #: 模块级 ``_TABLES`` 的类级别名，便于 ``DuckStore._TABLES["x"] = ddl``
    #: 或测试 ``monkeypatch.setitem(DuckStore._TABLES, ...)`` 注册。
    _TABLES = _TABLES

    def __init__(self, db_path: str, read_only: bool = False):
        self._db_path = db_path
        self._read_only = bool(read_only)
        self._conn = None
        # 只读且文件不存在：不建库、不重试，读写入口直接失败开放返回空。
        self._unavailable = (
            self._read_only
            and db_path != ":memory:"
            and not path_available(db_path)
        )
        if self._unavailable:
            log.debug("read_only: %s 不存在，读写入口返回空（不建库）", db_path)
        if db_path == ":memory:":
            # 内存库不能重开，只能长连接持有（与 KLineStore 同策略）。
            self._conn = KLineStore._connect(db_path, self._read_only)

    # ------------------------------------------------------------------
    # 连接管理：复用 KLineStore 的短连接 + 锁冲突自旋
    # ------------------------------------------------------------------
    @contextmanager
    def _open(self):
        """按操作开合短连接（:memory: 复用长连接）。

        文件锁冲突的重试在 ``KLineStore._connect`` 内（30 × 0.2s + 抖动），
        本模块不重复实现。
        """
        if self._conn is not None:
            yield self._conn
            return
        conn = KLineStore._connect(self._db_path, self._read_only)
        try:
            yield conn
        finally:
            conn.close()

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()

    # ------------------------------------------------------------------
    # 表名白名单与列解析
    # ------------------------------------------------------------------
    def _table_schema(self, table: str) -> tuple[str, list[str]]:
        """校验表名并返回 (DDL, 列名)。未注册或非法表名抛 ``ValueError``。"""
        if not isinstance(table, str) or not _IDENT_RE.match(table):
            raise ValueError(f"非法的表名：{table!r}")
        schema = self._TABLES.get(table)
        if schema is None:
            raise ValueError(
                f"表名不在 DuckStore 白名单内：{table!r}"
                f"（已注册：{sorted(self._TABLES)}）"
            )
        columns = _parse_columns(schema)
        if not columns:
            raise ValueError(f"表 {table!r} 的 schema 未解析出任何列")
        return schema, columns

    @staticmethod
    def _where_clause(table: str, columns: list[str], where: dict | None):
        """构造参数化 WHERE；列名必须在白名单列内。"""
        if not where:
            return "", []
        allowed = set(columns)
        clauses: list[str] = []
        params: list = []
        for column, value in where.items():
            if column not in allowed:
                raise ValueError(
                    f"where 列名不在表 {table!r} 的 schema 内：{column!r}"
                    f"（可用列：{columns}）"
                )
            clauses.append(f"{_quote_ident(column)} = ?")
            params.append(value)
        return " WHERE " + " AND ".join(clauses), params

    @staticmethod
    def _order_clause(table: str, columns: list[str], order_by: str | None):
        """构造 ORDER BY；只接受「白名单列 + 可选 ASC/DESC」，可逗号分隔多列。"""
        if not order_by:
            return ""
        allowed = set(columns)
        terms: list[str] = []
        for raw in str(order_by).split(","):
            raw = raw.strip()
            if not raw:
                continue
            pieces = raw.split()
            if len(pieces) > 2:
                raise ValueError(f"无法解析的 order_by：{raw!r}")
            column = pieces[0]
            direction = pieces[1].upper() if len(pieces) == 2 else "ASC"
            if column not in allowed:
                raise ValueError(
                    f"order_by 列名不在表 {table!r} 的 schema 内：{column!r}"
                    f"（可用列：{columns}）"
                )
            if direction not in {"ASC", "DESC"}:
                raise ValueError(
                    f"order_by 只支持 ASC/DESC，收到：{pieces[1]!r}"
                )
            terms.append(f"{_quote_ident(column)} {direction}")
        if not terms:
            raise ValueError(f"无法解析的 order_by：{order_by!r}")
        return " ORDER BY " + ", ".join(terms)

    @staticmethod
    def _table_exists(conn, table: str) -> bool:
        row = conn.execute(
            "SELECT 1 FROM information_schema.tables "
            "WHERE table_name = ? LIMIT 1",
            [table],
        ).fetchone()
        return row is not None

    # ------------------------------------------------------------------
    # DDL / 写入 / 查询
    # ------------------------------------------------------------------
    def ensure_tables(self) -> None:
        """按白名单幂等建表；**仅写模式**执行，只读模式直接返回（不迁移）。"""
        if self._read_only:
            return
        items = list(self._TABLES.items())
        if not items:
            return
        with self._open() as conn:
            for table, schema in items:
                conn.execute(_normalize_ddl(table, schema))

    def upsert(self, table: str, df: pd.DataFrame) -> int:
        """幂等写入 ``table``（按该表主键 ``INSERT OR REPLACE``），返回行数。

        入参 DataFrame 按注册 schema 的列序对齐：缺失列补 NULL，多余列丢弃。
        写模式首次写入时会先执行该表的幂等建表（不依赖调用方先 ensure_tables）。
        只读模式调用视为编程错误，抛 ``RuntimeError``。
        """
        schema, columns = self._table_schema(table)
        if self._read_only:
            raise RuntimeError(f"read_only DuckStore 不支持写入表 {table!r}")
        if df is None or len(df) == 0:
            return 0

        normalized = df.reindex(columns=columns)
        column_sql = ", ".join(_quote_ident(column) for column in columns)
        with self._open() as conn:
            conn.execute(_normalize_ddl(table, schema))
            conn.register("_upsert_df", normalized)
            try:
                conn.execute(
                    f"INSERT OR REPLACE INTO {_quote_ident(table)} "
                    f"({column_sql}) SELECT {column_sql} FROM _upsert_df"
                )
            finally:
                conn.unregister("_upsert_df")
        return len(normalized)

    def query(
        self,
        table: str,
        where: dict | None = None,
        order_by: str | None = None,
    ) -> pd.DataFrame:
        """查询 ``table``，``where`` 参数化、``order_by`` 仅限白名单列。

        只读模式且库文件 / 表缺失时返回空 DataFrame（列按注册 schema 给出），
        不抛异常；未知表名或非法列名仍抛 ``ValueError``（编程错误要暴露）。
        """
        _, columns = self._table_schema(table)
        if self._unavailable:
            return pd.DataFrame(columns=columns)

        where_sql, params = self._where_clause(table, columns, where)
        select_sql = ", ".join(_quote_ident(column) for column in columns)
        sql = (
            f"SELECT {select_sql} FROM {_quote_ident(table)}"
            f"{where_sql}{self._order_clause(table, columns, order_by)}"
        )
        with self._open() as conn:
            if not self._table_exists(conn, table):
                log.debug("表 %s 不存在，返回空 DataFrame", table)
                return pd.DataFrame(columns=columns)
            return conn.execute(sql, params).fetchdf()

    def query_between(
        self,
        table: str,
        column: str,
        start,
        end,
        *,
        where: dict | None = None,
        order_by: str | None = None,
    ) -> pd.DataFrame:
        """闭区间查询 ``column BETWEEN start AND end``（参数化，列名白名单校验）。

        ``query`` 只支持等值 where；序列读取（Phase 3.3 滚动窗口、3.4 连续
        流入天数）需要区间，故单独提供。只读模式库/表缺失时返回空表。
        """
        _, columns = self._table_schema(table)
        if column not in columns:
            raise ValueError(
                f"区间列不在表 {table!r} 的 schema 内：{column!r}（可用列：{columns}）"
            )
        if self._unavailable:
            return pd.DataFrame(columns=columns)

        where_sql, params = self._where_clause(table, columns, where)
        conditions = [f"{_quote_ident(column)} >= ?", f"{_quote_ident(column)} <= ?"]
        range_params = [start, end]
        if where_sql:
            conditions.append(where_sql[len(" WHERE "):])
            range_params.extend(params)
        select_sql = ", ".join(_quote_ident(c) for c in columns)
        sql = (
            f"SELECT {select_sql} FROM {_quote_ident(table)} WHERE "
            + " AND ".join(conditions)
            + self._order_clause(table, columns, order_by or column)
        )
        with self._open() as conn:
            if not self._table_exists(conn, table):
                log.debug("表 %s 不存在，返回空 DataFrame", table)
                return pd.DataFrame(columns=columns)
            return conn.execute(sql, range_params).fetchdf()

    def execute(self, sql: str, params=None) -> list:
        """执行任意 SQL 并返回全部行（元组列表），供测试 / 诊断用。"""
        if self._unavailable:
            return []
        with self._open() as conn:
            return conn.execute(sql, params or []).fetchall()
