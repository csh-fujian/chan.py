# ruff: noqa: BLE001
"""预警规则 / 触发记录 / 站内通知的 PG 持久化（design §7）。

- ``alert_rule``：规则本体；``condition`` 由 ``rule_type`` + ``params`` 生成
  中文说明，``codes`` 为空时回退为 ``[code]``。
- ``alert_trigger``：触发明细；``dedup_key`` 唯一，重复键不写行、不增加
  ``trigger_count``、不更新 ``last_triggered_at``。
- ``notification``：站内通知；``read_at`` 为空即未读。

除 ``create_notification``（站内渠道需要感知失败）外，PG 不可达时与本项目
其它 store 同口径降级：读返回空、写返回空结果，不抛异常。
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone

import psycopg2

from ..config import PG_DSN

log = logging.getLogger("alerts.store")

_RULE_COLS = (
    "id, name, owner_user_id, market, code, codes, kl_type, rule_type, params, "
    "condition, enabled, cooldown_minutes, max_triggers_per_day, notify_level, "
    "trigger_count, last_triggered_at, created_at"
)

_TRIGGER_COLS = (
    "id, rule_id, code, triggered_at, snapshot, message, dedup_key"
)

_NOTIFICATION_COLS = (
    "id, user_id, event_type, title, body, ref_type, ref_id, read_at, created_at"
)

# ``update_rule`` 允许修改的字段（condition 由规则类型/参数派生，不可直改）。
_UPDATABLE = (
    "name",
    "owner_user_id",
    "market",
    "code",
    "codes",
    "kl_type",
    "rule_type",
    "params",
    "enabled",
    "cooldown_minutes",
    "max_triggers_per_day",
    "notify_level",
)


def _get_pg_conn():
    """获取 PG 连接；PG_DSN 未配置或不可达返回 None（降级）。"""
    global _pg_down
    if not PG_DSN:
        return None
    try:
        conn = psycopg2.connect(PG_DSN, connect_timeout=2)
    except psycopg2.OperationalError as e:
        if not _pg_down:
            log.warning("PG 不可达，预警存储降级为只读空模式: %s", e)
            _pg_down = True
        return None
    if _pg_down:
        log.info("PG 连接已恢复")
        _pg_down = False
    return conn


_pg_down = False


def _ensure_tables() -> None:
    conn = _get_pg_conn()
    if conn is None:
        return
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS alert_rule (
                    id                    SERIAL PRIMARY KEY,
                    name                  VARCHAR NOT NULL DEFAULT '',
                    owner_user_id         INTEGER NOT NULL,
                    market                VARCHAR NOT NULL DEFAULT 'cn',
                    code                  VARCHAR NOT NULL DEFAULT '',
                    codes                 JSONB NOT NULL DEFAULT '[]',
                    kl_type               VARCHAR NOT NULL DEFAULT 'K_DAY',
                    rule_type             VARCHAR NOT NULL,
                    params                JSONB NOT NULL DEFAULT '{}',
                    condition             VARCHAR NOT NULL DEFAULT '',
                    enabled               BOOLEAN NOT NULL DEFAULT TRUE,
                    cooldown_minutes      INTEGER NOT NULL DEFAULT 240,
                    max_triggers_per_day  INTEGER NOT NULL DEFAULT 3,
                    notify_level          VARCHAR NOT NULL DEFAULT '',
                    trigger_count         INTEGER NOT NULL DEFAULT 0,
                    last_triggered_at     TIMESTAMPTZ,
                    created_at            TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
                """
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_alert_rule_owner "
                "ON alert_rule (owner_user_id, enabled)"
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_alert_rule_type "
                "ON alert_rule (rule_type, enabled)"
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS alert_trigger (
                    id            SERIAL PRIMARY KEY,
                    rule_id       INTEGER NOT NULL,
                    code          VARCHAR NOT NULL DEFAULT '',
                    triggered_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    snapshot      JSONB NOT NULL DEFAULT '{}',
                    message       TEXT NOT NULL DEFAULT '',
                    dedup_key     VARCHAR NOT NULL UNIQUE
                )
                """
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_alert_trigger_rule "
                "ON alert_trigger (rule_id, triggered_at DESC)"
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS notification (
                    id          SERIAL PRIMARY KEY,
                    user_id     INTEGER NOT NULL,
                    event_type  VARCHAR NOT NULL DEFAULT '',
                    title       VARCHAR NOT NULL DEFAULT '',
                    body        TEXT NOT NULL DEFAULT '',
                    ref_type    VARCHAR,
                    ref_id      VARCHAR,
                    read_at     TIMESTAMPTZ,
                    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
                """
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_notification_user "
                "ON notification (user_id, created_at DESC)"
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_notification_unread "
                "ON notification (user_id) WHERE read_at IS NULL"
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS alert_rule_state (
                    rule_id      INTEGER NOT NULL,
                    code         VARCHAR NOT NULL,
                    last_price   DOUBLE PRECISION,
                    last_side    VARCHAR(8) NOT NULL DEFAULT '',
                    observed_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    PRIMARY KEY (rule_id, code)
                )
                """
            )
        conn.commit()
    finally:
        conn.close()


def ensure_tables() -> None:
    """惰性建表（对外入口；内部各函数也会先调用）。"""
    _ensure_tables()


def is_available() -> bool:
    """PG 当前是否可达：探测一次连接后立即关闭（写接口区分 503/404 用）。"""
    conn = _get_pg_conn()
    if conn is None:
        return False
    try:
        conn.close()
    except Exception:
        pass
    return True


# ---- 序列化辅助 ----


def _ms_epoch(value) -> int | None:
    """TIMESTAMPTZ → 毫秒 epoch（对外时间戳统一为整数，None 原样返回）。"""
    if value is None:
        return None
    if isinstance(value, datetime):
        return int(value.timestamp() * 1000)
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _int_or(value, default: int) -> int:
    """显式 None/空串才用默认值；``0`` 是合法值（无冷却 / 无上限）。"""
    if value is None or value == "":
        return int(default)
    return int(value)


def _json(value) -> str:
    return json.dumps(value if value is not None else {}, ensure_ascii=False)


def _list(value) -> list:
    if isinstance(value, list):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
            return parsed if isinstance(parsed, list) else []
        except (TypeError, ValueError):
            return []
    return []


def _dict(value) -> dict:
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
            return parsed if isinstance(parsed, dict) else {}
        except (TypeError, ValueError):
            return {}
    return {}


def _num(value) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _price_text(value) -> str:
    number = _num(value)
    return f"{number:.2f}" if number is not None else "?"


def _int_text(value) -> str:
    number = _num(value)
    return str(int(number)) if number is not None else "?"


def _ratio_text(value) -> str:
    number = _num(value)
    if number is None:
        return "?"
    text = f"{number:.2f}".rstrip("0")
    return text if not text.endswith(".") else text + "0"


def _plain_text(value) -> str:
    number = _num(value)
    return f"{number:g}" if number is not None else "?"


def build_condition(rule_type: str, params: dict | None) -> str:
    """由规则类型与参数生成中文条件说明（写库与前端展示共用）。"""
    params = params if isinstance(params, dict) else {}
    if rule_type == "price_above":
        return f"价格上穿 {_price_text(params.get('threshold'))}"
    if rule_type == "price_below":
        return f"价格下穿 {_price_text(params.get('threshold'))}"
    if rule_type == "price_cross_below":
        return f"价格下破 {_price_text(params.get('threshold'))}"
    if rule_type == "price_cross_above":
        return f"价格上破 {_price_text(params.get('threshold'))}"
    if rule_type == "pct_change":
        threshold = _num(params.get("threshold"))
        relation = "≤" if threshold is not None and threshold < 0 else "≥"
        return f"涨跌幅 {relation} {_ratio_text(threshold)}%"
    if rule_type == "volume_ratio":
        return f"量比 ≥ {_ratio_text(params.get('threshold'))}"
    if rule_type == "ma_cross":
        return (
            f"MA({_int_text(params.get('fast'))}) "
            f"上穿 MA({_int_text(params.get('slow'))})"
        )
    if rule_type == "macd_cross":
        return "DIF 上穿 DEA"
    if rule_type == "rsi_threshold":
        relation = "高于" if params.get("above", True) else "低于"
        return (
            f"RSI({_int_text(params.get('period') or 14)}) {relation} "
            f"{_plain_text(params.get('threshold'))}"
        )
    if rule_type == "bsp_new":
        return "新买卖点"
    if rule_type == "pattern_new":
        return "新形态信号"
    if rule_type == "strategy_new":
        return "新策略信号"
    if rule_type == "monitor_pnl":
        return "监控盈亏"
    return str(rule_type or "")


def _codes(value, code: str) -> list[str]:
    """规整代码列表（保序去重）；为空时回退为 ``[code]``。"""
    raw = value if isinstance(value, (list, tuple)) else []
    codes: list[str] = []
    seen: set[str] = set()
    for item in raw:
        text = str(item or "").strip()
        if text and text not in seen:
            seen.add(text)
            codes.append(text)
    if not codes and code:
        codes = [str(code).strip()]
    return codes


def _stock_names(conn, codes: list[str]) -> dict[str, str]:
    """批量取股票名称；``stock`` 表不可用时按空处理（回退为代码）。"""
    wanted = [c for c in dict.fromkeys(codes) if c]
    if not wanted:
        return {}
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT code, name FROM stock WHERE code = ANY(%s)", (wanted,)
            )
            return {row[0]: row[1] for row in cur.fetchall() if row[0]}
    except Exception:
        # 测试 schema / 未初始化库没有 stock 表：结束失败事务后按无名称降级。
        try:
            conn.rollback()
        except Exception as e:
            log.debug("回滚失败事务时出错: %s", type(e).__name__)
        return {}


# ---- 行转换 ----


def _rule_row(row, stock_name: str | None) -> dict:
    (
        rule_id,
        name,
        owner_user_id,
        market,
        code,
        codes,
        kl_type,
        rule_type,
        params,
        condition,
        enabled,
        cooldown_minutes,
        max_triggers_per_day,
        _notify_level,
        trigger_count,
        last_triggered_at,
        created_at,
    ) = row
    return {
        "id": rule_id,
        "name": name,
        "owner_user_id": owner_user_id,
        "market": market,
        "code": code,
        "codes": _list(codes),
        "stock_name": stock_name or code,
        "kl_type": kl_type,
        "rule_type": rule_type,
        "params": _dict(params),
        "condition": condition,
        "enabled": bool(enabled),
        "cooldown_minutes": int(cooldown_minutes),
        "max_triggers_per_day": int(max_triggers_per_day),
        "trigger_count": int(trigger_count or 0),
        "last_triggered_at": _ms_epoch(last_triggered_at),
        "created_at": _ms_epoch(created_at),
    }


def _trigger_row(row) -> dict:
    (trigger_id, rule_id, code, triggered_at, snapshot, message, dedup_key) = row
    return {
        "id": trigger_id,
        "rule_id": rule_id,
        "code": code,
        "triggered_at": _ms_epoch(triggered_at),
        "snapshot": _dict(snapshot),
        "message": message,
        "dedup_key": dedup_key,
    }


def _notification_row(row) -> dict:
    (
        notification_id,
        user_id,
        event_type,
        title,
        body,
        ref_type,
        ref_id,
        read_at,
        created_at,
    ) = row
    return {
        "id": notification_id,
        "user_id": user_id,
        "event_type": event_type,
        "title": title,
        "body": body,
        "ref_type": ref_type,
        "ref_id": ref_id,
        "read_at": _ms_epoch(read_at),
        "created_at": _ms_epoch(created_at),
    }


# ---- 规则 ----


def create_rule(data: dict) -> dict:
    """新建规则；``condition``/``codes`` 由规则类型、参数与代码派生。"""
    data = data or {}
    _ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        return {}

    rule_type = str(data.get("rule_type") or "")
    params = _dict(data.get("params"))
    code = str(data.get("code") or "")
    codes = _codes(data.get("codes"), code)
    values = (
        str(data.get("name") or ""),
        int(data.get("owner_user_id") or 0),
        str(data.get("market") or "cn"),
        code,
        _json(codes),
        str(data.get("kl_type") or "K_DAY"),
        rule_type,
        _json(params),
        build_condition(rule_type, params),
        bool(data.get("enabled", True)),
        _int_or(data.get("cooldown_minutes"), 240),
        _int_or(data.get("max_triggers_per_day"), 3),
        str(data.get("notify_level") or ""),
    )
    sql = f"""
        INSERT INTO alert_rule
            (name, owner_user_id, market, code, codes, kl_type, rule_type,
             params, condition, enabled, cooldown_minutes,
             max_triggers_per_day, notify_level)
        VALUES (%s, %s, %s, %s, %s::jsonb, %s, %s, %s::jsonb, %s, %s, %s, %s, %s)
        RETURNING {_RULE_COLS}
    """
    row = None
    stock_name = code or None
    try:
        with conn.cursor() as cur:
            cur.execute(sql, values)
            row = cur.fetchone()
        conn.commit()
        stock_name = _stock_names(conn, [code]).get(code) or code
    except Exception as e:
        conn.rollback()
        log.warning("创建预警规则失败: %s", e)
        return {}
    finally:
        conn.close()
    return _rule_row(row, stock_name)


def update_rule(rule_id: int, patch: dict) -> dict | None:
    """更新规则；规则类型/参数变化时重算 ``condition``。"""
    patch = patch or {}
    _ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        return None

    try:
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT {_RULE_COLS} FROM alert_rule WHERE id = %s",
                (int(rule_id),),
            )
            row = cur.fetchone()
            if row is None:
                return None
            current = _rule_row(row, None)

            fields = {key: patch[key] for key in _UPDATABLE if key in patch}
            if not fields:
                return current
            if "cooldown_minutes" in fields:
                fields["cooldown_minutes"] = _int_or(
                    fields["cooldown_minutes"], 240
                )
            if "max_triggers_per_day" in fields:
                fields["max_triggers_per_day"] = _int_or(
                    fields["max_triggers_per_day"], 3
                )

            rule_type = fields.get("rule_type", current["rule_type"])
            params = fields.get("params", current["params"])
            if "rule_type" in fields or "params" in fields:
                fields["params"] = _dict(params)
                fields["condition"] = build_condition(rule_type, params)

            if "codes" in fields:
                code = str(fields.get("code", current["code"]) or "")
                fields["codes"] = _codes(fields["codes"], code)
            elif "code" in fields and current["codes"] in (
                [],
                [current["code"]],
            ):
                fields["codes"] = _codes(None, str(fields["code"] or ""))

            set_parts: list[str] = []
            values: list = []
            for key, value in fields.items():
                if key in ("codes", "params"):
                    set_parts.append(f"{key} = %s::jsonb")
                    values.append(_json(value))
                else:
                    set_parts.append(f"{key} = %s")
                    values.append(value)
            values.append(int(rule_id))
            cur.execute(
                f"UPDATE alert_rule SET {', '.join(set_parts)} WHERE id = %s",
                values,
            )
        conn.commit()
    except Exception as e:
        conn.rollback()
        log.warning("更新预警规则失败: %s", e)
        return None
    finally:
        conn.close()

    return get_rule(rule_id)


def delete_rule(rule_id: int) -> bool:
    _ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        return False
    try:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM alert_rule WHERE id = %s", (int(rule_id),))
            deleted = cur.rowcount > 0
            cur.execute(
                "DELETE FROM alert_rule_state WHERE rule_id = %s", (int(rule_id),)
            )
        conn.commit()
        return deleted
    finally:
        conn.close()


def get_rule(rule_id: int) -> dict | None:
    _ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        return None
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT {_RULE_COLS} FROM alert_rule WHERE id = %s",
                (int(rule_id),),
            )
            row = cur.fetchone()
        if row is None:
            return None
        stock_name = _stock_names(conn, [row[4]]).get(row[4]) or row[4]
    finally:
        conn.close()
    return _rule_row(row, stock_name)


def list_rules(
    owner_user_id: int | None = None, is_admin: bool = False
) -> list[dict]:
    """规则列表；非管理员只返回自己的规则（未给 owner 时返回空）。"""
    if not is_admin and owner_user_id is None:
        return []
    _ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        return []

    where_sql = ""
    params: list = []
    if not is_admin:
        where_sql = "WHERE owner_user_id = %s"
        params.append(int(owner_user_id))
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT {_RULE_COLS} FROM alert_rule {where_sql} "
                "ORDER BY created_at DESC, id DESC",
                params,
            )
            rows = cur.fetchall()
        names = _stock_names(conn, [row[4] for row in rows])
    finally:
        conn.close()
    return [_rule_row(row, names.get(row[4])) for row in rows]


def list_enabled_rules(rule_types: tuple[str, ...]) -> list[dict]:
    """启用中且类型命中的规则（供定时/事件驱动评估）。"""
    types = [str(t) for t in (rule_types or ()) if t]
    if not types:
        return []
    _ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        return []
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT {_RULE_COLS} FROM alert_rule "
                "WHERE enabled = TRUE AND rule_type = ANY(%s) "
                "ORDER BY id",
                (types,),
            )
            rows = cur.fetchall()
        names = _stock_names(conn, [row[4] for row in rows])
    finally:
        conn.close()
    return [_rule_row(row, names.get(row[4])) for row in rows]


# ---- 穿越规则观察状态 ----


def record_rule_observation(
    rule_id: int, code: str, price: float, side: str
) -> dict | None:
    """原子记录一次行情观察，返回上次所在侧；PG 不可用 / 并发异常返回 None。

    首次观察插入基线并返回 ``{"baseline": True, "prev_side": None, ...}``；
    已有状态则锁定该行、更新本次价格/所在侧，并返回更新前的侧与价格。
    调用方据此判断是否穿越；状态先落库、触发通知后发。
    """
    key = (int(rule_id), str(code))
    _ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        return None
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO alert_rule_state (rule_id, code, last_price, last_side)
                VALUES (%s, %s, %s, %s)
                ON CONFLICT (rule_id, code) DO NOTHING
                RETURNING last_price
                """,
                (*key, float(price), str(side)),
            )
            inserted = cur.fetchone()
            if inserted is not None:
                conn.commit()
                return {
                    "baseline": True,
                    "prev_side": None,
                    "prev_price": None,
                }

            cur.execute(
                "SELECT last_side, last_price FROM alert_rule_state "
                "WHERE rule_id = %s AND code = %s FOR UPDATE",
                key,
            )
            row = cur.fetchone()
            if row is None:
                conn.rollback()
                return None
            prev_side, prev_price = row
            cur.execute(
                "UPDATE alert_rule_state SET last_price = %s, last_side = %s, "
                "observed_at = NOW() WHERE rule_id = %s AND code = %s",
                (float(price), str(side), *key),
            )
        conn.commit()
        return {
            "baseline": False,
            "prev_side": prev_side,
            "prev_price": float(prev_price) if prev_price is not None else None,
        }
    except Exception as e:  # noqa: BLE001 - 状态存储降级不能拖垮整轮评估
        conn.rollback()
        log.warning("记录穿越规则观察状态失败 rule=%s code=%s: %s", key[0], key[1], e)
        return None
    finally:
        conn.close()


def get_rule_state(rule_id: int, code: str) -> dict | None:
    """只读读取规则×代码的最后观察状态；PG 不可用返回 None。"""
    _ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        return None
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT last_price, last_side, observed_at FROM alert_rule_state "
                "WHERE rule_id = %s AND code = %s",
                (int(rule_id), str(code)),
            )
            row = cur.fetchone()
        if row is None:
            return None
        return {
            "last_price": float(row[0]) if row[0] is not None else None,
            "last_side": str(row[1] or ""),
            "observed_at": _ms_epoch(row[2]),
        }
    finally:
        conn.close()


# ---- 触发记录 ----


def count_triggers_since(rule_id: int, since) -> int:
    """某规则自 ``since`` 起的触发次数（用于冷却与每日上限）。

    ``since`` 接受毫秒 epoch 整数（对外时间戳口径）、ISO 字符串或 datetime；
    统一转换为带时区的 datetime 后再与 ``timestamptz`` 比较。
    """
    if isinstance(since, (int, float)):
        since = datetime.fromtimestamp(
            since / 1000.0, tz=timezone.utc  # noqa: UP017
        )
    elif isinstance(since, str):
        try:
            since = datetime.fromisoformat(since)
        except ValueError:
            return 0
    _ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        return 0
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT count(*) FROM alert_trigger "
                "WHERE rule_id = %s AND triggered_at >= %s",
                (int(rule_id), since),
            )
            return int(cur.fetchone()[0])
    finally:
        conn.close()


def record_trigger(
    rule: dict,
    code: str,
    snapshot: dict,
    message: str,
    dedup_key: str,
) -> dict | None:
    """写触发记录并累加规则计数；``dedup_key`` 已存在返回 ``None``。"""
    if not rule or rule.get("id") is None:
        return None
    _ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        return None

    rule_id = int(rule["id"])
    sql = f"""
        INSERT INTO alert_trigger (rule_id, code, snapshot, message, dedup_key)
        VALUES (%s, %s, %s::jsonb, %s, %s)
        ON CONFLICT (dedup_key) DO NOTHING
        RETURNING {_TRIGGER_COLS}
    """
    try:
        with conn.cursor() as cur:
            cur.execute(
                sql,
                (rule_id, str(code or ""), _json(snapshot), message, dedup_key),
            )
            row = cur.fetchone()
            if row is None:
                # 重复键：不计数、不更新 last_triggered_at。
                conn.rollback()
                return None
            cur.execute(
                "UPDATE alert_rule "
                "SET trigger_count = trigger_count + 1, "
                "    last_triggered_at = NOW() "
                "WHERE id = %s",
                (rule_id,),
            )
        conn.commit()
    except Exception as e:
        conn.rollback()
        log.warning("写入预警触发失败: %s", e)
        return None
    finally:
        conn.close()
    return _trigger_row(row)


def list_triggers(rule_id: int, limit: int = 50) -> list[dict]:
    _ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        return []
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT {_TRIGGER_COLS} FROM alert_trigger "
                "WHERE rule_id = %s ORDER BY triggered_at DESC, id DESC "
                "LIMIT %s",
                (int(rule_id), max(1, int(limit))),
            )
            return [_trigger_row(row) for row in cur.fetchall()]
    finally:
        conn.close()


# ---- 站内通知 ----


def create_notification(
    user_id: int, title: str, body: str, ref_type, ref_id
) -> dict:
    """写一条站内通知。

    PG 不可用或写入失败时抛异常——站内渠道据此把投递记为 failed，而不是
    静默吞掉用户的通知。
    """
    _ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        raise RuntimeError("pg unavailable")

    try:
        with conn.cursor() as cur:
            cur.execute(
                f"""
                INSERT INTO notification
                    (user_id, event_type, title, body, ref_type, ref_id)
                VALUES (%s, '', %s, %s, %s, %s)
                RETURNING {_NOTIFICATION_COLS}
                """,
                (
                    int(user_id),
                    title,
                    body,
                    ref_type,
                    None if ref_id is None else str(ref_id),
                ),
            )
            row = cur.fetchone()
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    return _notification_row(row)


def list_notifications(
    user_id: int, unread_only: bool = False, limit: int = 100
) -> list[dict]:
    _ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        return []
    where = "WHERE user_id = %s"
    if unread_only:
        where += " AND read_at IS NULL"
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT {_NOTIFICATION_COLS} FROM notification {where} "
                "ORDER BY created_at DESC, id DESC LIMIT %s",
                (int(user_id), max(1, int(limit))),
            )
            return [_notification_row(row) for row in cur.fetchall()]
    finally:
        conn.close()


def mark_read(notification_id: int, user_id: int) -> bool:
    """标记单条已读；不属于该用户或已读返回 False。"""
    _ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        return False
    try:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE notification SET read_at = NOW() "
                "WHERE id = %s AND user_id = %s AND read_at IS NULL",
                (int(notification_id), int(user_id)),
            )
            changed = cur.rowcount > 0
        conn.commit()
        return changed
    finally:
        conn.close()


def mark_all_read(user_id: int) -> int:
    """把该用户的未读通知全部标为已读，返回更新条数。"""
    _ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        return 0
    try:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE notification SET read_at = NOW() "
                "WHERE user_id = %s AND read_at IS NULL",
                (int(user_id),),
            )
            count = cur.rowcount
        conn.commit()
        return int(count)
    finally:
        conn.close()


__all__ = [
    "build_condition",
    "count_triggers_since",
    "create_notification",
    "create_rule",
    "delete_rule",
    "ensure_tables",
    "get_rule",
    "is_available",
    "list_enabled_rules",
    "list_notifications",
    "list_rules",
    "list_triggers",
    "mark_all_read",
    "mark_read",
    "record_trigger",
    "update_rule",
]
