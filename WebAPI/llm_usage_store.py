# -*- coding: utf-8 -*-
"""LLM 用量与成本持久化（PG）— ``llm_usage`` 表。

设计口径：

- **静默降级**：PG 未配置/不可达时 ``record`` 返回 ``None``、读取接口返回
  空值（不抛异常），LLM 主流程绝不因计量失败而失败；
- 惰性建表：每个操作在自有连接上执行幂等 DDL（与 init.sql / update-*.sql
  一致），无需部署时手工迁移；
- ``created_at`` 由数据库 ``NOW()`` 写入，对外统一为毫秒 epoch；
- 月度口径按 ``LLM_MONTHLY_BUDGET``（``<=0`` 表示不限）与本地月份边界统计。
"""

from __future__ import annotations

import logging
import time
from datetime import datetime
from typing import Any, Optional

import psycopg2

from .config import PG_DSN, get_llm_usage_config

log = logging.getLogger("llm.usage_store")

_pg_down = False
# 连接失败后的熔断窗口：期间直接返回 None，避免 LLM 计量把每个调用拖慢。
_PG_DOWN_SECONDS = 30.0
_pg_down_until = 0.0

# 月份年份上限：保证「次月初」仍落在 datetime 支持的 1..9999 年。
_MAX_MONTH_YEAR = 9998

_COLUMNS = (
    "id, scene, provider, model, prompt_tokens, completion_tokens, "
    "latency_ms, cost, created_at"
)

_DDL = (
    """
    CREATE TABLE IF NOT EXISTS llm_usage (
        id                BIGSERIAL PRIMARY KEY,
        scene             VARCHAR,
        provider          VARCHAR,
        model             VARCHAR,
        prompt_tokens     INT,
        completion_tokens INT,
        latency_ms        INT,
        cost              DOUBLE PRECISION,
        created_at        TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_llm_usage_created_at
        ON llm_usage (created_at DESC)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_llm_usage_scene_created_at
        ON llm_usage (scene, created_at DESC)
    """,
)


def _get_pg_conn():
    """获取 PG 连接；未配置/不可达/DSN 非法/熔断期返回 ``None``（静默降级）。"""
    global _pg_down, _pg_down_until
    if not PG_DSN:
        return None
    now = time.monotonic()
    if _pg_down_until > now:
        return None
    try:
        conn = psycopg2.connect(PG_DSN, connect_timeout=2)
    except psycopg2.Error as e:
        # 包含 OperationalError（不可达）与 ProgrammingError（DSN 非法）等，
        # 一律静默降级，避免用量读接口因配置错误 500。
        _pg_down_until = now + _PG_DOWN_SECONDS
        if not _pg_down:
            log.warning(
                "PG 不可达/配置非法，LLM 用量记录降级（%.0fs 内不再重试）: %s",
                _PG_DOWN_SECONDS,
                e,
            )
            _pg_down = True
        return None
    if _pg_down:
        log.info("PG 连接已恢复（LLM 用量）")
        _pg_down = False
    _pg_down_until = 0.0
    return conn


def _run_ddl(cur) -> None:
    for statement in _DDL:
        cur.execute(statement)


def _connect_with_tables():
    """建表并返回连接；失败返回 ``None``（调用方静默跳过）。"""
    conn = _get_pg_conn()
    if conn is None:
        return None
    try:
        with conn.cursor() as cur:
            _run_ddl(cur)
        conn.commit()
        return conn
    except Exception as e:  # noqa: BLE001 - 计量失败静默
        conn.rollback()
        conn.close()
        log.warning("初始化 llm_usage 表失败（忽略）: %s", e)
        return None


def ensure_tables() -> None:
    """显式建表（幂等；部署自检/测试用）。"""
    conn = _connect_with_tables()
    if conn is not None:
        conn.close()


def is_available() -> bool:
    """PG 当前是否可达（探测一次连接后立即关闭）。"""
    conn = _get_pg_conn()
    if conn is None:
        return False
    try:
        conn.close()
    except Exception:  # noqa: BLE001
        pass
    return True


# ---------------------------------------------------------------- 时间口径


def current_month() -> str:
    """当前本地月份 ``YYYY-MM``。"""
    return datetime.now().strftime("%Y-%m")


def _month_bounds(month: str = "") -> tuple[str, datetime, datetime]:
    """归一化月份并返回 ``(YYYY-MM, 月初, 次月初)``；非法/空回退当前月。

    起止为**应用本地时区**的 aware datetime，直接作为 timestamptz 参数传入 SQL，
    避免把裸日期字符串交给 PG 按会话时区解释导致的预算窗口偏移。

    年份上限 9998：``9999-12`` 的次月初为 10000 年，超出 ``datetime`` 支持范围，
    这里统一抛 ``ValueError``（读取接口会兜住并降级为空值）。
    """
    text = str(month or "").strip()
    try:
        parsed = datetime.strptime(text, "%Y-%m") if text else None
    except ValueError:
        parsed = None
    if parsed is None:
        now = datetime.now()
        year, mon = now.year, now.month
    else:
        year, mon = parsed.year, parsed.month
    key = f"{year:04d}-{mon:02d}"
    if year < 1 or year > _MAX_MONTH_YEAR:
        raise ValueError(f"月份超出支持范围: {key}")
    tz = datetime.now().astimezone().tzinfo
    try:
        start = datetime(year, mon, 1, tzinfo=tz)
        if mon == 12:
            end = datetime(year + 1, 1, 1, tzinfo=tz)
        else:
            end = datetime(year, mon + 1, 1, tzinfo=tz)
    except (OverflowError, ValueError) as e:
        raise ValueError(f"月份超出支持范围: {key}") from e
    return key, start, end


def _ms(value) -> Optional[int]:
    if value is None:
        return None
    if isinstance(value, datetime):
        return int(value.timestamp() * 1000)
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _clamp_limit(value, default: int = 200, maximum: int = 1000) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        number = int(default)
    return max(1, min(number, maximum))


def _row_to_usage(row) -> dict[str, Any]:
    return {
        "id": int(row[0]),
        "scene": row[1] or "",
        "provider": row[2] or "",
        "model": row[3] or "",
        "prompt_tokens": row[4],
        "completion_tokens": row[5],
        "latency_ms": row[6],
        "cost": float(row[7]) if row[7] is not None else None,
        "created_at": _ms(row[8]),
    }


# ---------------------------------------------------------------- 写入


def record(
    scene: Optional[str],
    provider: Optional[str],
    model: Optional[str],
    prompt_tokens: Optional[int],
    completion_tokens: Optional[int],
    latency_ms: Optional[int],
    cost: Optional[float],
) -> Optional[dict[str, Any]]:
    """写入一条用量；PG 不可用/写入失败返回 ``None``（静默）。"""
    conn = _connect_with_tables()
    if conn is None:
        return None
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"""
                INSERT INTO llm_usage
                    (scene, provider, model, prompt_tokens, completion_tokens,
                     latency_ms, cost)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                RETURNING {_COLUMNS}
                """,
                (
                    scene,
                    provider,
                    model,
                    prompt_tokens,
                    completion_tokens,
                    latency_ms,
                    cost,
                ),
            )
            row = cur.fetchone()
        conn.commit()
        return _row_to_usage(row) if row else None
    except Exception as e:  # noqa: BLE001 - 计量失败静默
        conn.rollback()
        log.warning("写入 LLM 用量失败（忽略）: %s", e)
        return None
    finally:
        conn.close()


# ---------------------------------------------------------------- 读取


def list_usage(
    month: str = "", scene: str = "", limit: int = 200
) -> list[dict[str, Any]]:
    """按月（默认当前月）/场景列出用量，``created_at`` 倒序。

    月份/边界等任何异常都降级为空列表（不向路由抛 500）。
    """
    clamped = _clamp_limit(limit)
    conn = None
    try:
        _, start, end = _month_bounds(month)
        sql = f"""
            SELECT {_COLUMNS}
            FROM llm_usage
            WHERE created_at >= %s
              AND created_at <  %s
        """
        params: list[Any] = [start, end]
        scene_text = str(scene or "").strip()
        if scene_text:
            sql += " AND scene = %s"
            params.append(scene_text)
        sql += " ORDER BY created_at DESC, id DESC LIMIT %s"
        params.append(clamped)

        conn = _connect_with_tables()
        if conn is None:
            return []
        with conn.cursor() as cur:
            cur.execute(sql, params)
            return [_row_to_usage(row) for row in cur.fetchall()]
    except Exception as e:  # noqa: BLE001 - 读取失败按空处理
        log.warning("读取 LLM 用量失败（按空处理）: %s", e)
        return []
    finally:
        if conn is not None:
            conn.close()


def _empty_bucket() -> dict[str, Any]:
    return {"calls": 0, "cost": 0.0, "prompt_tokens": 0, "completion_tokens": 0}


def _accumulate(bucket: dict[str, Any], row) -> None:
    bucket["calls"] += 1
    if row[5] is not None:
        bucket["cost"] += float(row[5])
    if row[3] is not None:
        bucket["prompt_tokens"] += int(row[3])
    if row[4] is not None:
        bucket["completion_tokens"] += int(row[4])


def month_summary(month: str = "") -> dict[str, Any]:
    """月度汇总：总成本/总次数 + 按场景、按模型分组。

    返回 ``{total_cost, total_calls, by_scene, by_model}``；PG 不可用时
    各项为 0 / 空列表。分组按成本倒序、再按名称升序。
    """
    empty = {"total_cost": 0.0, "total_calls": 0, "by_scene": [], "by_model": []}
    conn = None
    try:
        _, start, end = _month_bounds(month)
        conn = _connect_with_tables()
        if conn is None:
            return empty
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT scene, provider, model,
                       prompt_tokens, completion_tokens, cost
                FROM llm_usage
                WHERE created_at >= %s
                  AND created_at <  %s
                """,
                (start, end),
            )
            rows = cur.fetchall()
    except Exception as e:  # noqa: BLE001 - 读取失败按空处理
        log.warning("汇总 LLM 用量失败（按空处理）: %s", e)
        return empty
    finally:
        if conn is not None:
            conn.close()

    by_scene: dict[str, dict[str, Any]] = {}
    by_model: dict[tuple[str, str], dict[str, Any]] = {}
    total_cost = 0.0
    for row in rows:
        scene = row[0] or ""
        provider = row[1] or ""
        model = row[2] or ""
        scene_bucket = by_scene.setdefault(scene, {"scene": scene, **_empty_bucket()})
        model_bucket = by_model.setdefault(
            (provider, model),
            {"provider": provider, "model": model, **_empty_bucket()},
        )
        _accumulate(scene_bucket, row)
        _accumulate(model_bucket, row)
        if row[5] is not None:
            total_cost += float(row[5])

    return {
        "total_cost": total_cost,
        "total_calls": len(rows),
        "by_scene": sorted(
            by_scene.values(), key=lambda item: (-item["cost"], item["scene"])
        ),
        "by_model": sorted(
            by_model.values(),
            key=lambda item: (-item["cost"], item["provider"], item["model"]),
        ),
    }


def month_cost(month: str = "") -> float:
    """月度总成本；PG 不可用或月份越界等异常时返回 0.0。"""
    conn = None
    try:
        _, start, end = _month_bounds(month)
        conn = _connect_with_tables()
        if conn is None:
            return 0.0
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT COALESCE(SUM(cost), 0)
                FROM llm_usage
                WHERE created_at >= %s
                  AND created_at <  %s
                """,
                (start, end),
            )
            row = cur.fetchone()
        return float(row[0] or 0.0) if row else 0.0
    except Exception as e:  # noqa: BLE001 - 读取失败按 0 处理
        log.warning("读取 LLM 月度成本失败（按 0 处理）: %s", e)
        return 0.0
    finally:
        if conn is not None:
            conn.close()


def budget_exceeded() -> bool:
    """当月成本是否已达到预算（预算未配置/探测失败时恒为 False）。"""
    try:
        budget = get_llm_usage_config()["monthly_budget"]
        if budget <= 0:
            return False
        return month_cost("") >= budget
    except Exception as e:  # noqa: BLE001 - 预算探测失败放行
        log.warning("LLM 预算探测失败（放行）: %s", e)
        return False


__all__ = [
    "budget_exceeded",
    "current_month",
    "ensure_tables",
    "is_available",
    "list_usage",
    "month_cost",
    "month_summary",
    "record",
]
