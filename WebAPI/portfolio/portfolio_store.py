"""组合账户 / 现金 / 成交 / 持仓的 PG 持久化。

- ``portfolio_account``：账户（``name`` 唯一），``initial_cash`` 为初始资金；
- ``portfolio_cash``：资金流水（正数入金、负数出金），发生日为 ``DATE``；
- ``portfolio_trade``：成交流水，``side`` 仅 ``buy`` / ``sell``（DDL CHECK）；
- ``portfolio_position``：由成交推导出的当前持仓（``replace_positions`` 整体
  覆盖，``UNIQUE(account_id, code)``），不手工维护。

口径与其它 store 一致：惰性建表；``_get_pg_conn`` 探测失败时读取返回空值并
记一次 warning；写入（创建/更新/删除）在 PG 不可用时抛
``StoreUnavailable``，由路由映射为 503。时间对外统一为毫秒 epoch，日期为
``YYYY-MM-DD``。所有写入与 ``replace_positions`` 的「先删后插」都在单事务内
完成，失败整体回滚。
"""

from __future__ import annotations

import logging
from datetime import date, datetime
from typing import Any

import psycopg2
from psycopg2.extras import execute_values

from ..config import PG_DSN

log = logging.getLogger("portfolio.store")


class StoreUnavailable(RuntimeError):
    """PG 未配置/不可达（写接口据此 503）。"""


_pg_down = False


def _get_pg_conn():
    """获取 PG 连接；PG_DSN 未配置或不可达返回 None（降级）。"""
    global _pg_down
    if not PG_DSN:
        return None
    try:
        conn = psycopg2.connect(PG_DSN, connect_timeout=2)
    except psycopg2.OperationalError as e:
        if not _pg_down:
            log.warning("PG 不可达，组合存储降级为只读空模式: %s", e)
            _pg_down = True
        return None
    if _pg_down:
        log.info("PG 连接已恢复")
        _pg_down = False
    return conn


_ACCOUNT_COLS = "id, name, market, base_currency, initial_cash, created_at"
_CASH_COLS = "id, account_id, amount, occurred_at, note, created_at"
_TRADE_COLS = (
    "id, account_id, code, side, qty, price, fee, traded_at, "
    "signal_event_id, note, created_at"
)
_POSITION_COLS = "id, account_id, code, qty, avg_cost, realized_pnl, updated_at"

# update_account 允许修改的列（其余 patch 键忽略）。
_ACCOUNT_PATCH = (
    ("name", lambda value: str(value)),
    ("market", lambda value: str(value)),
    ("base_currency", lambda value: str(value)),
    ("initial_cash", lambda value: float(value or 0)),
)


def _ensure_tables() -> None:
    conn = _get_pg_conn()
    if conn is None:
        return
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS portfolio_account (
                    id            SERIAL PRIMARY KEY,
                    name          VARCHAR UNIQUE NOT NULL,
                    market        VARCHAR DEFAULT 'cn',
                    base_currency VARCHAR DEFAULT 'CNY',
                    initial_cash  DOUBLE PRECISION DEFAULT 0,
                    created_at    TIMESTAMPTZ DEFAULT NOW()
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS portfolio_cash (
                    id          SERIAL PRIMARY KEY,
                    account_id  INT REFERENCES portfolio_account(id)
                                ON DELETE CASCADE,
                    amount      DOUBLE PRECISION NOT NULL,
                    occurred_at DATE NOT NULL,
                    note        TEXT DEFAULT '',
                    created_at  TIMESTAMPTZ DEFAULT NOW()
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS portfolio_trade (
                    id              SERIAL PRIMARY KEY,
                    account_id      INT REFERENCES portfolio_account(id)
                                    ON DELETE CASCADE,
                    code            VARCHAR NOT NULL,
                    side            VARCHAR NOT NULL
                                    CHECK (side IN ('buy', 'sell')),
                    qty             DOUBLE PRECISION NOT NULL,
                    price           DOUBLE PRECISION NOT NULL,
                    fee             DOUBLE PRECISION DEFAULT 0,
                    traded_at       DATE NOT NULL,
                    signal_event_id INT,
                    note            TEXT DEFAULT '',
                    created_at      TIMESTAMPTZ DEFAULT NOW()
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS portfolio_position (
                    id           SERIAL PRIMARY KEY,
                    account_id   INT REFERENCES portfolio_account(id)
                                 ON DELETE CASCADE,
                    code         VARCHAR NOT NULL,
                    qty          DOUBLE PRECISION NOT NULL,
                    avg_cost     DOUBLE PRECISION NOT NULL,
                    realized_pnl DOUBLE PRECISION DEFAULT 0,
                    updated_at   TIMESTAMPTZ DEFAULT NOW(),
                    UNIQUE (account_id, code)
                )
                """
            )
        conn.commit()
    except Exception as e:
        conn.rollback()
        log.warning("建组合表失败: %s", e)
    finally:
        conn.close()


def ensure_tables() -> None:
    """惰性建表（对外入口；内部各函数也会先调用）。"""
    _ensure_tables()


def is_available() -> bool:
    """PG 当前是否可达：探测一次连接后立即关闭（写接口区分 503 用）。"""
    conn = _get_pg_conn()
    if conn is None:
        return False
    try:
        conn.close()
    except Exception:
        pass
    return True


def _ms(value) -> int | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return int(value.timestamp() * 1000)
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _date_text(value) -> str:
    if value is None:
        return ""
    if isinstance(value, (date, datetime)):
        return value.strftime("%Y-%m-%d")
    return str(value)[:10]


def _clamp_limit(value, default: int, maximum: int = 10000) -> int:
    """``limit`` 容错：非数字用默认值，小于 1 按 1，大于上限截断。"""
    try:
        number = int(value)
    except (TypeError, ValueError):
        number = int(default)
    return max(1, min(number, maximum))


def _row_to_account(row) -> dict:
    return {
        "id": int(row[0]),
        "name": row[1],
        "market": row[2] or "cn",
        "base_currency": row[3] or "CNY",
        "initial_cash": float(row[4] or 0.0),
        "created_at": _ms(row[5]),
    }


def _row_to_cash(row) -> dict:
    return {
        "id": int(row[0]),
        "account_id": row[1],
        "amount": float(row[2] or 0.0),
        "occurred_at": _date_text(row[3]),
        "note": row[4] or "",
        "created_at": _ms(row[5]),
    }


def _row_to_trade(row) -> dict:
    return {
        "id": int(row[0]),
        "account_id": row[1],
        "code": row[2],
        "side": row[3],
        "qty": float(row[4] or 0.0),
        "price": float(row[5] or 0.0),
        "fee": float(row[6] or 0.0),
        "traded_at": _date_text(row[7]),
        "signal_event_id": int(row[8]) if row[8] is not None else None,
        "note": row[9] or "",
        "created_at": _ms(row[10]),
    }


def _row_to_position(row) -> dict:
    return {
        "id": int(row[0]),
        "account_id": row[1],
        "code": row[2],
        "qty": float(row[3] or 0.0),
        "avg_cost": float(row[4] or 0.0),
        "realized_pnl": float(row[5] or 0.0),
        "updated_at": _ms(row[6]),
    }


# ---- 账户 ----

def create_account(
    name: str,
    market: str = "cn",
    base_currency: str = "CNY",
    initial_cash: float = 0.0,
) -> dict:
    """创建账户；PG 不可用抛 ``StoreUnavailable``。"""
    _ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        raise StoreUnavailable("组合存储不可用")
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"""
                INSERT INTO portfolio_account
                    (name, market, base_currency, initial_cash)
                VALUES (%s, %s, %s, %s)
                RETURNING {_ACCOUNT_COLS}
                """,
                (
                    str(name),
                    str(market or "cn"),
                    str(base_currency or "CNY"),
                    float(initial_cash or 0),
                ),
            )
            row = cur.fetchone()
        conn.commit()
        return _row_to_account(row)
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def list_accounts() -> list[dict]:
    """账户列表（按 id 升序）；PG 不可用返回空列表。"""
    _ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        return []
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT {_ACCOUNT_COLS} FROM portfolio_account ORDER BY id"
            )
            rows = cur.fetchall()
    except Exception as e:
        log.warning("读取组合账户失败: %s", e)
        return []
    finally:
        conn.close()
    return [_row_to_account(row) for row in rows]


def get_account(account_id: int) -> dict | None:
    """单个账户；不存在或 PG 不可用返回 None。"""
    _ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        return None
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT {_ACCOUNT_COLS} FROM portfolio_account WHERE id = %s",
                (int(account_id),),
            )
            row = cur.fetchone()
    except Exception as e:
        log.warning("读取组合账户失败: %s", e)
        return None
    finally:
        conn.close()
    return _row_to_account(row) if row else None


def update_account(account_id: int, patch: dict) -> dict | None:
    """按 patch 更新账户（仅白名单列）；账户不存在返回 None。

    PG 不可用抛 ``StoreUnavailable``。
    """
    _ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        raise StoreUnavailable("组合存储不可用")

    assignments: list[str] = []
    values: list[Any] = []
    for column, caster in _ACCOUNT_PATCH:
        if column in (patch or {}):
            assignments.append(f"{column} = %s")
            values.append(caster((patch or {})[column]))

    try:
        with conn.cursor() as cur:
            if assignments:
                cur.execute(
                    f"""
                    UPDATE portfolio_account
                       SET {', '.join(assignments)}
                     WHERE id = %s
                    RETURNING {_ACCOUNT_COLS}
                    """,
                    (*values, int(account_id)),
                )
            else:
                cur.execute(
                    f"SELECT {_ACCOUNT_COLS} FROM portfolio_account WHERE id = %s",
                    (int(account_id),),
                )
            row = cur.fetchone()
        conn.commit()
        return _row_to_account(row) if row else None
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def delete_account(account_id: int) -> bool:
    """删除账户（级联删除现金/成交/持仓）；PG 不可用抛 ``StoreUnavailable``。"""
    _ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        raise StoreUnavailable("组合存储不可用")
    try:
        with conn.cursor() as cur:
            cur.execute(
                "DELETE FROM portfolio_account WHERE id = %s", (int(account_id),)
            )
            deleted = cur.rowcount > 0
        conn.commit()
        return deleted
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


# ---- 现金 ----

def add_cash(
    account_id: int,
    amount: float,
    occurred_at,
    note: str = "",
) -> dict:
    """记一笔资金流水（正入负出）；PG 不可用抛 ``StoreUnavailable``。"""
    _ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        raise StoreUnavailable("组合存储不可用")
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"""
                INSERT INTO portfolio_cash (account_id, amount, occurred_at, note)
                VALUES (%s, %s, %s, %s)
                RETURNING {_CASH_COLS}
                """,
                (
                    int(account_id),
                    float(amount or 0),
                    _date_text(occurred_at),
                    str(note or ""),
                ),
            )
            row = cur.fetchone()
        conn.commit()
        return _row_to_cash(row)
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def list_cash(account_id: int) -> list[dict]:
    """资金流水（按发生日、id 升序）；PG 不可用返回空列表。"""
    _ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        return []
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"""
                SELECT {_CASH_COLS}
                  FROM portfolio_cash
                 WHERE account_id = %s
                 ORDER BY occurred_at, id
                """,
                (int(account_id),),
            )
            rows = cur.fetchall()
    except Exception as e:
        log.warning("读取组合资金流水失败: %s", e)
        return []
    finally:
        conn.close()
    return [_row_to_cash(row) for row in rows]


def cash_balance(account_id: int) -> float:
    """现金余额 = 初始资金 + Σ资金流水；PG 不可用或账户不存在返回 0.0。"""
    _ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        return 0.0
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT COALESCE(a.initial_cash, 0) + COALESCE(SUM(c.amount), 0)
                  FROM portfolio_account a
                  LEFT JOIN portfolio_cash c ON c.account_id = a.id
                 WHERE a.id = %s
                 GROUP BY a.initial_cash
                """,
                (int(account_id),),
            )
            row = cur.fetchone()
    except Exception as e:
        log.warning("读取组合现金余额失败: %s", e)
        return 0.0
    finally:
        conn.close()
    return float(row[0]) if row else 0.0


# ---- 成交 ----

def add_trade(
    account_id: int,
    code: str,
    side: str,
    qty: float,
    price: float,
    fee: float,
    traded_at,
    signal_event_id: int | None = None,
    note: str = "",
) -> dict:
    """新增成交；PG 不可用抛 ``StoreUnavailable``。"""
    _ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        raise StoreUnavailable("组合存储不可用")
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"""
                INSERT INTO portfolio_trade
                    (account_id, code, side, qty, price, fee, traded_at,
                     signal_event_id, note)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                RETURNING {_TRADE_COLS}
                """,
                (
                    int(account_id),
                    str(code),
                    str(side or "").strip().lower(),
                    float(qty),
                    float(price),
                    float(fee or 0),
                    _date_text(traded_at),
                    int(signal_event_id) if signal_event_id is not None else None,
                    str(note or ""),
                ),
            )
            row = cur.fetchone()
        conn.commit()
        return _row_to_trade(row)
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def add_trades_bulk(
    account_id: int,
    rows: list[dict],
    positions_builder=None,
) -> list[dict]:
    """单事务批量插入成交（可同时重算并覆盖持仓）。

    ``rows`` 为已校验的成交字典（``code/side/qty/price/fee/traded_at/
    signal_event_id/note``），按传入顺序插入。``positions_builder`` 可选：
    在本事务内以插入后的成交列表调用，返回值（``positions.rebuild`` 输出）
    在同一事务内覆盖持仓表。任一插入/重算/覆盖失败整体回滚，不会留下部分
    成交或「成交已写、持仓未更新」的中间态。PG 不可用抛
    ``StoreUnavailable``。
    """
    if not rows:
        return []

    # 先完成行转换再取连接：任何 malformed row 都不会占用/泄漏连接。
    values = [
        (
            int(account_id),
            str(row.get("code") or ""),
            str(row.get("side") or "").strip().lower(),
            float(row.get("qty") or 0),
            float(row.get("price") or 0),
            float(row.get("fee") or 0),
            _date_text(row.get("traded_at")),
            int(row["signal_event_id"])
            if row.get("signal_event_id") is not None
            else None,
            str(row.get("note") or ""),
        )
        for row in rows
    ]

    _ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        raise StoreUnavailable("组合存储不可用")

    try:
        with conn.cursor() as cur:
            inserted = execute_values(
                cur,
                f"""
                INSERT INTO portfolio_trade
                    (account_id, code, side, qty, price, fee, traded_at,
                     signal_event_id, note)
                VALUES %s
                RETURNING {_TRADE_COLS}
                """,
                values,
                fetch=True,
                page_size=max(1, len(values)),
            )
            saved = [_row_to_trade(row) for row in inserted]
            if positions_builder is not None:
                rebuilt = positions_builder(saved)
                _replace_positions_cur(cur, account_id, rebuilt)
        conn.commit()
        return saved
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def list_trades(account_id: int, limit: int = 500) -> list[dict]:
    """成交列表（最近 ``limit`` 条，返回时按交易日、id 升序）。

    先按 ``ORDER BY traded_at DESC, id DESC LIMIT`` 取最新记录，再在 Python
    中反转为升序，避免长账本只看到最早的 500 条。PG 不可用返回空列表。
    """
    _ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        return []
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"""
                SELECT {_TRADE_COLS}
                  FROM portfolio_trade
                 WHERE account_id = %s
                 ORDER BY traded_at DESC, id DESC
                 LIMIT %s
                """,
                (int(account_id), _clamp_limit(limit, 500)),
            )
            rows = cur.fetchall()
    except Exception as e:
        log.warning("读取组合成交失败: %s", e)
        return []
    finally:
        conn.close()
    rows.reverse()
    return [_row_to_trade(row) for row in rows]


def list_all_trades(account_id: int) -> list[dict]:
    """账户全部成交（按交易日、id 升序，不截断）；PG 不可用返回空列表。

    持仓重算与生命周期盈亏必须基于完整账本，不能使用 ``list_trades`` 的
    默认 500 条上限（长账本会被静默截断）。
    """
    _ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        return []
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"""
                SELECT {_TRADE_COLS}
                  FROM portfolio_trade
                 WHERE account_id = %s
                 ORDER BY traded_at, id
                """,
                (int(account_id),),
            )
            rows = cur.fetchall()
    except Exception as e:
        log.warning("读取组合成交失败: %s", e)
        return []
    finally:
        conn.close()
    return [_row_to_trade(row) for row in rows]


def list_all_trades_strict(account_id: int) -> list[dict]:
    """账户全部成交（严格读取，不截断）；读取失败抛 ``StoreUnavailable``。

    与 :func:`list_all_trades` 的唯一差异是错误语义。写路径（下单前模拟、
    持仓重算）必须基于真实账本：若读取失败被降级成空列表，超量卖出校验会在
    空账本上通过，随后重算并覆盖持仓表，造成账本与持仓不一致。因此这里只在
    **PG 未配置**（``PG_DSN`` 为空）时返回空列表——这与只读接口「无库读空」的
    既有约定一致，且写接口在进入业务前已由 ``is_available()`` 直接 503；
    连接不可达或查询异常一律抛 ``StoreUnavailable``（路由映射 503）。
    """
    _ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        if not PG_DSN:
            return []
        raise StoreUnavailable("组合存储不可用")
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"""
                SELECT {_TRADE_COLS}
                  FROM portfolio_trade
                 WHERE account_id = %s
                 ORDER BY traded_at, id
                """,
                (int(account_id),),
            )
            rows = cur.fetchall()
    except Exception as e:
        log.warning("读取组合成交失败（严格模式）: %s", e)
        raise StoreUnavailable("读取组合成交失败") from e
    finally:
        conn.close()
    return [_row_to_trade(row) for row in rows]


def get_trade(trade_id: int) -> dict | None:
    """单笔成交；不存在或 PG 不可用返回 None。"""
    _ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        return None
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT {_TRADE_COLS} FROM portfolio_trade WHERE id = %s",
                (int(trade_id),),
            )
            row = cur.fetchone()
    except Exception as e:
        log.warning("读取组合成交失败: %s", e)
        return None
    finally:
        conn.close()
    return _row_to_trade(row) if row else None


def delete_trade(trade_id: int) -> bool:
    """删除成交；PG 不可用抛 ``StoreUnavailable``。

    注意：删除成交与调用方的持仓重算是两个独立事务（非原子）。若删除已提交
    而随后的重算失败，持仓表会短暂滞后于账本；下一次任意写入/重算会自愈。
    """
    _ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        raise StoreUnavailable("组合存储不可用")
    try:
        with conn.cursor() as cur:
            cur.execute(
                "DELETE FROM portfolio_trade WHERE id = %s", (int(trade_id),)
            )
            deleted = cur.rowcount > 0
        conn.commit()
        return deleted
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


# ---- 持仓（由成交推导，整体覆盖） ----

_POSITION_INSERT = """
    INSERT INTO portfolio_position
        (account_id, code, qty, avg_cost, realized_pnl)
    VALUES %s
"""


def _replace_positions_cur(cur, account_id: int, rows: list[dict]) -> int:
    """在当前事务内整体替换账户持仓（先删后插）；返回写入条数。"""
    deduped: dict[str, dict] = {}
    for row in rows or []:
        code = str(row.get("code") or "").strip()
        if code:
            deduped[code] = row

    values = [
        (
            int(account_id),
            code,
            round(float(row.get("qty") or 0), 4),
            round(float(row.get("avg_cost") or 0), 4),
            round(float(row.get("realized_pnl") or 0), 2),
        )
        for code, row in deduped.items()
    ]

    cur.execute(
        "DELETE FROM portfolio_position WHERE account_id = %s",
        (int(account_id),),
    )
    if values:
        execute_values(cur, _POSITION_INSERT, values)
    return len(values)


def replace_positions(account_id: int, rows: list[dict]) -> int:
    """整体替换账户持仓（同事务先删后插，幂等）；返回写入条数。

    ``rows`` 为 ``positions.rebuild`` 的输出（``code/qty/avg_cost/realized_pnl``）；
    同一代码重复时保留最后一条。PG 不可用抛 ``StoreUnavailable``。
    """
    _ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        raise StoreUnavailable("组合存储不可用")

    try:
        with conn.cursor() as cur:
            written = _replace_positions_cur(cur, account_id, rows)
        conn.commit()
        return written
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def list_positions(account_id: int) -> list[dict]:
    """账户持仓（按代码升序）；PG 不可用返回空列表。"""
    _ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        return []
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"""
                SELECT {_POSITION_COLS}
                  FROM portfolio_position
                 WHERE account_id = %s
                 ORDER BY code
                """,
                (int(account_id),),
            )
            rows = cur.fetchall()
    except Exception as e:
        log.warning("读取组合持仓失败: %s", e)
        return []
    finally:
        conn.close()
    return [_row_to_position(row) for row in rows]
