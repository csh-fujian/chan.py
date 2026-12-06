"""数据源健康表 ``data_source_health`` 的 PG 持久化。

表以 ``(provider, api_name)`` 为主键，记录最近成功/失败、连续失败次数、
平均延迟与熔断截止时间。时间对外统一为毫秒 epoch；PG 不可达时与项目其它
store 同口径静默降级：读返回空、写不生效、不抛异常。
"""

from __future__ import annotations

import logging

import psycopg2

from ..config import PG_DSN

log = logging.getLogger("data.health")

_COLS = (
    "provider, api_name, last_success_at, last_failure_at, "
    "consecutive_failures, avg_latency_ms, breaker_open_until, last_error"
)

# 单条错误文本上限，避免异常栈把表撑大。
_ERROR_MAX = 2000

_pg_down = False


def _get_pg_conn():
    """获取 PG 连接；PG_DSN 未配置或不可达返回 None（降级）。"""
    global _pg_down
    if not PG_DSN:
        return None
    try:
        conn = psycopg2.connect(PG_DSN, connect_timeout=2)
    except Exception as e:  # noqa: BLE001 - 连接失败（含认证/网络）统一降级
        if not _pg_down:
            log.warning("PG 不可达，数据源健康表降级为只读空模式: %s", e)
            _pg_down = True
        return None
    if _pg_down:
        log.info("PG 连接已恢复")
        _pg_down = False
    return conn


def _ensure_tables() -> None:
    conn = _get_pg_conn()
    if conn is None:
        return
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS data_source_health (
                    provider              VARCHAR NOT NULL,
                    api_name              VARCHAR NOT NULL,
                    last_success_at       TIMESTAMPTZ,
                    last_failure_at       TIMESTAMPTZ,
                    consecutive_failures  INTEGER NOT NULL DEFAULT 0,
                    avg_latency_ms        INTEGER,
                    breaker_open_until    TIMESTAMPTZ,
                    last_error            TEXT,
                    PRIMARY KEY (provider, api_name)
                )
                """
            )
        conn.commit()
    except Exception as e:  # noqa: BLE001 - 降级口径：DDL 失败不阻断业务
        try:
            conn.rollback()
        except Exception:
            pass
        log.warning("创建数据源健康表失败（降级）: %s", e)
    finally:
        conn.close()


def ensure_tables() -> None:
    """惰性建表（对外入口；内部各函数也会先调用）。"""
    _ensure_tables()


def _ms_epoch(value) -> int | None:
    """TIMESTAMPTZ → 毫秒 epoch（None 原样返回）。"""
    if value is None:
        return None
    if hasattr(value, "timestamp"):
        return int(value.timestamp() * 1000)
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _int_or(value, default: int) -> int:
    if value is None:
        return int(default)
    try:
        return int(value)
    except (TypeError, ValueError):
        return int(default)


def _error_text(error) -> str:
    text = "" if error is None else str(error)
    return text[:_ERROR_MAX]


def _row_dict(row) -> dict:
    (
        provider,
        api_name,
        last_success_at,
        last_failure_at,
        consecutive_failures,
        avg_latency_ms,
        breaker_open_until,
        last_error,
    ) = row
    return {
        "provider": provider,
        "api_name": api_name,
        "last_success_at": _ms_epoch(last_success_at),
        "last_failure_at": _ms_epoch(last_failure_at),
        "consecutive_failures": _int_or(consecutive_failures, 0),
        "avg_latency_ms": (
            None if avg_latency_ms is None else _int_or(avg_latency_ms, 0)
        ),
        "breaker_open_until": _ms_epoch(breaker_open_until),
        "last_error": last_error,
    }


def record_success(
    provider: str, api_name: str, latency_ms: int | None
) -> None:
    """记录一次成功：刷新最近成功时间、清零连续失败与熔断、清空错误文本。"""
    latency = _int_or(latency_ms, 0)
    _ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        return
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO data_source_health
                    (provider, api_name, last_success_at,
                     consecutive_failures, avg_latency_ms)
                VALUES (%s, %s, NOW(), 0, %s)
                ON CONFLICT (provider, api_name) DO UPDATE SET
                    last_success_at = NOW(),
                    consecutive_failures = 0,
                    breaker_open_until = NULL,
                    last_error = NULL,
                    avg_latency_ms = (
                        COALESCE(
                            data_source_health.avg_latency_ms,
                            EXCLUDED.avg_latency_ms
                        )
                        + EXCLUDED.avg_latency_ms
                    ) / 2
                """,
                (str(provider), str(api_name), latency),
            )
        conn.commit()
    except Exception as e:  # noqa: BLE001 - 健康记录失败不影响行情
        try:
            conn.rollback()
        except Exception:
            pass
        log.warning("记录数据源成功失败: %s", e)
    finally:
        conn.close()


def record_failure(
    provider: str,
    api_name: str,
    error,
    latency_ms: int | None,
    *,
    count_for_breaker: bool = True,
    breaker_failures: int | None = None,
    breaker_until_ms: int | None = None,
) -> None:
    """记录一次失败：刷新最近失败时间、保存错误文本。

    ``latency_ms`` 保留在签名里以便调用方统一计时；失败延迟不计入平均延迟。

    - ``count_for_breaker=False``（软失败：无行情/空结果/输入非法）：只更新
      ``last_failure_at`` 与 ``last_error``，**不**修改 ``consecutive_failures``
      与 ``breaker_open_until``；
    - 默认（硬失败：网络/HTTP/结构错误）：累加 ``consecutive_failures``；若传入
      ``breaker_failures`` 与 ``breaker_until_ms``，达到阈值即写入熔断截止时间。
    """
    del latency_ms
    _ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        return
    text = _error_text(error)
    try:
        with conn.cursor() as cur:
            if not count_for_breaker:
                cur.execute(
                    """
                    INSERT INTO data_source_health
                        (provider, api_name, last_failure_at,
                         consecutive_failures, last_error)
                    VALUES (%s, %s, NOW(), 0, %s)
                    ON CONFLICT (provider, api_name) DO UPDATE SET
                        last_failure_at = NOW(),
                        last_error = EXCLUDED.last_error
                    """,
                    (str(provider), str(api_name), text),
                )
            elif breaker_failures is None or breaker_until_ms is None:
                cur.execute(
                    """
                    INSERT INTO data_source_health
                        (provider, api_name, last_failure_at,
                         consecutive_failures, last_error)
                    VALUES (%s, %s, NOW(), 1, %s)
                    ON CONFLICT (provider, api_name) DO UPDATE SET
                        last_failure_at = NOW(),
                        consecutive_failures = (
                            data_source_health.consecutive_failures + 1
                        ),
                        last_error = EXCLUDED.last_error
                    """,
                    (str(provider), str(api_name), text),
                )
            else:
                cur.execute(
                    """
                    INSERT INTO data_source_health
                        (provider, api_name, last_failure_at,
                         consecutive_failures, last_error, breaker_open_until)
                    VALUES (
                        %s, %s, NOW(), 1, %s,
                        CASE
                            WHEN 1 >= %s
                            THEN to_timestamp(%s::double precision / 1000.0)
                            ELSE NULL
                        END
                    )
                    ON CONFLICT (provider, api_name) DO UPDATE SET
                        last_failure_at = NOW(),
                        consecutive_failures = (
                            data_source_health.consecutive_failures + 1
                        ),
                        last_error = EXCLUDED.last_error,
                        breaker_open_until = CASE
                            WHEN data_source_health.consecutive_failures + 1
                                 >= %s
                            THEN to_timestamp(
                                %s::double precision / 1000.0
                            )
                            ELSE data_source_health.breaker_open_until
                        END
                    """,
                    (
                        str(provider),
                        str(api_name),
                        text,
                        int(breaker_failures),
                        int(breaker_until_ms),
                        int(breaker_failures),
                        int(breaker_until_ms),
                    ),
                )
        conn.commit()
    except Exception as e:  # noqa: BLE001 - 健康记录失败不影响行情
        try:
            conn.rollback()
        except Exception:
            pass
        log.warning("记录数据源失败失败: %s", e)
    finally:
        conn.close()


def list_health() -> list[dict]:
    """全部健康行，按 ``provider, api_name`` 排序。"""
    _ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        return []
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT {_COLS} FROM data_source_health "
                "ORDER BY provider, api_name"
            )
            return [_row_dict(row) for row in cur.fetchall()]
    except Exception as e:  # noqa: BLE001 - 降级口径
        log.warning("读取数据源健康表失败: %s", e)
        return []
    finally:
        conn.close()


def get_health(provider: str, api_name: str) -> dict | None:
    """单条健康行；不存在或 PG 不可用返回 ``None``。"""
    _ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        return None
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT {_COLS} FROM data_source_health "
                "WHERE provider = %s AND api_name = %s",
                (str(provider), str(api_name)),
            )
            row = cur.fetchone()
        return _row_dict(row) if row is not None else None
    except Exception as e:  # noqa: BLE001 - 降级口径
        log.warning("读取数据源健康行失败: %s", e)
        return None
    finally:
        conn.close()


def reset_breaker(provider: str, api_name: str) -> bool:
    """手动恢复：清零连续失败、关闭熔断并清空错误文本；行不存在返回 ``False``。"""
    _ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        return False
    try:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE data_source_health "
                "SET consecutive_failures = 0, breaker_open_until = NULL, "
                "last_error = NULL "
                "WHERE provider = %s AND api_name = %s",
                (str(provider), str(api_name)),
            )
            changed = cur.rowcount > 0
        conn.commit()
        return changed
    except Exception as e:  # noqa: BLE001 - 降级口径
        try:
            conn.rollback()
        except Exception:
            pass
        log.warning("重置数据源熔断失败: %s", e)
        return False
    finally:
        conn.close()


def is_available() -> bool:
    """探测 PG 与健康表是否可用（重置接口区分 503 与 404 用）。

    与其它函数同口径静默：PG 未配置、不可达或表不可读均返回 ``False``。
    """
    _ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        return False
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT 1 FROM data_source_health LIMIT 1")
            cur.fetchone()
        return True
    except Exception as e:  # noqa: BLE001 - 降级口径
        log.warning("探测数据源健康表失败: %s", e)
        return False
    finally:
        conn.close()


__all__ = [
    "ensure_tables",
    "get_health",
    "is_available",
    "list_health",
    "record_failure",
    "record_success",
    "reset_breaker",
]
