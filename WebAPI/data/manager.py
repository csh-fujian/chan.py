"""多源行情门面：按顺序回退、健康记录与短时缓存。

设计约束（Phase 2 Task 1）：

- ``get_quotes`` **永不抛异常**；所有提供者都失败时返回 ``{}``。
- 每次真正尝试提供者都写一条健康记录（成功/失败）；缓存命中不触碰提供者
  与健康表。
- 熔断判断留给 Task 2：``_is_open`` 当前恒为 ``False``，但调用点已经就位。
- 缓存键是「去重后的代码集合」，与传入顺序无关。
"""

from __future__ import annotations

import logging
import os
import time

from . import health_store

log = logging.getLogger("data.manager")

DATA_QUOTE_CACHE_SECONDS = float(
    os.environ.get("DATA_QUOTE_CACHE_SECONDS", "30")
)

# key: tuple(sorted(unique codes)) -> (monotonic ts, {code: quote})
_QUOTE_CACHE: dict[tuple[str, ...], tuple[float, dict[str, dict]]] = {}
_MANAGER: DataSourceManager | None = None


def _provider_name(provider) -> str:
    name = getattr(provider, "name", "")
    return str(name or type(provider).__name__)


def _latency_ms(started: float) -> int:
    return max(0, int((time.monotonic() - started) * 1000))


def _cache_key(codes: list[str]) -> tuple[str, ...]:
    return tuple(sorted({code for code in codes if code}))


def _copy_quotes(quotes: dict[str, dict]) -> dict[str, dict]:
    """浅拷贝每条行情，避免调用方修改污染缓存。"""
    return {
        code: dict(quote) if isinstance(quote, dict) else quote
        for code, quote in quotes.items()
    }


def clear_cache() -> None:
    """清空行情缓存（测试与手动刷新用）。"""
    _QUOTE_CACHE.clear()


class DataSourceManager:
    """按 ``providers`` 顺序尝试的行情门面。"""

    def __init__(self, providers: list | None = None):
        if providers is None:
            from .providers.tencent import TencentProvider

            providers = [TencentProvider()]
        self.providers = list(providers)

    def _is_open(self, provider: str, api_name: str) -> bool:
        """熔断状态（Task 2 接入 ``breaker_open_until``；当前恒为未熔断）。"""
        return False

    def get_quotes(self, codes: list[str]) -> dict[str, dict]:
        """返回行情字典；任何异常都被吞掉并退化为 ``{}``。"""
        try:
            return self._get_quotes(codes)
        except Exception as e:  # noqa: BLE001 - 门面契约：永不抛异常
            log.warning("行情获取异常（按空处理）: %s", e)
            return {}

    def _get_quotes(self, codes: list[str]) -> dict[str, dict]:
        wanted = [
            str(code).strip()
            for code in (codes or [])
            if str(code or "").strip()
        ]
        if not wanted:
            return {}

        key = _cache_key(wanted)
        cached = _QUOTE_CACHE.get(key)
        if (
            cached is not None
            and time.monotonic() - cached[0] < DATA_QUOTE_CACHE_SECONDS
        ):
            return _copy_quotes(cached[1])

        # 保序去重：提供者只请求一次，缓存键仍按集合比较。
        unique = list(dict.fromkeys(wanted))
        for provider in self.providers:
            name = _provider_name(provider)
            if self._is_open(name, "quotes"):
                continue

            started = time.monotonic()
            try:
                result = provider.get_quotes(unique)
            except Exception as e:  # noqa: BLE001 - 单个源失败继续回退
                health_store.record_failure(
                    name, "quotes", e, _latency_ms(started)
                )
                log.warning("%s 行情失败，尝试下一个源: %s", name, e)
                continue

            latency = _latency_ms(started)
            if result:
                health_store.record_success(name, "quotes", latency)
                quotes = _copy_quotes(result)
                _QUOTE_CACHE[key] = (time.monotonic(), quotes)
                return _copy_quotes(quotes)

            health_store.record_failure(
                name, "quotes", "empty result", latency
            )
        return {}

    def get_index_quotes(self) -> list[dict]:
        """指数行情；全部提供者失败返回 ``[]``，不抛异常。"""
        try:
            for provider in self.providers:
                name = _provider_name(provider)
                if self._is_open(name, "index_quotes"):
                    continue

                started = time.monotonic()
                try:
                    rows = provider.get_index_quotes()
                except Exception as e:  # noqa: BLE001 - 单个源失败继续回退
                    health_store.record_failure(
                        name, "index_quotes", e, _latency_ms(started)
                    )
                    continue

                latency = _latency_ms(started)
                if rows:
                    health_store.record_success(name, "index_quotes", latency)
                    return rows
                health_store.record_failure(
                    name, "index_quotes", "empty result", latency
                )
        except Exception as e:  # noqa: BLE001 - 门面契约：永不抛异常
            log.warning("指数行情获取异常（按空处理）: %s", e)
        return []

    def health(self) -> list[dict]:
        return health_store.list_health()

    def reset(self, provider: str, api_name: str) -> bool:
        return health_store.reset_breaker(provider, api_name)


def get_manager() -> DataSourceManager:
    """进程内单例（腾讯优先；后续任务在 ``DataSourceManager`` 追加新浪/AkShare）。"""
    global _MANAGER
    if _MANAGER is None:
        _MANAGER = DataSourceManager()
    return _MANAGER


__all__ = [
    "DATA_QUOTE_CACHE_SECONDS",
    "DataSourceManager",
    "clear_cache",
    "get_manager",
]
