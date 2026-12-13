"""多源行情门面：按接口配置顺序回退、健康记录、熔断与短时缓存。

契约：

- 所有 ``get_*`` **永不抛异常**；全部提供者都失败时返回空值（``{}`` / ``[]``）。
- 每次真正尝试提供者都写一条健康记录（成功/失败）；缓存命中不触碰提供者
  与健康表。能力不支持（``ProviderError("unsupported")``）静默跳过，不记
  成功/失败，也永远不会因此熔断。
- 熔断：同一 ``(provider, api_name)`` 连续**数据源故障**达到
  ``DATA_BREAKER_FAILURES`` 次即写 ``breaker_open_until = now +
  DATA_BREAKER_SECONDS``；打开期间直接跳过；冷却结束后只放行一个探测（进程内
  互斥），成功清零、失败重新打开。无行情/空结果/输入非法属于软失败：记录
  时间与错误，但不增加连续失败计数、不打开熔断。
- 提供者顺序按接口固定：行情 ``tencent, sina, akshare``；指数/板块/涨停池
  ``akshare, tencent``（腾讯仅个股行情）；市场广度仅 ``akshare``。
- 行情按市场分流：``cn`` 走 ``tencent, sina, akshare`` 回退链；``hk`` / ``us``
  只交给 ``markets`` 声明支持该市场的提供者（当前仅 ``akshare``），健康与
  熔断使用 ``quotes:hk`` / ``quotes:us`` 与 A 股状态隔离；``HK_US_QUOTE_ENABLED``
  关闭时跳过港美分组。
- 缓存键是「去重后的代码集合」，与传入顺序无关；广度结果单独缓存
  ``DATA_BREADTH_CACHE_SECONDS``（默认 60s）。
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time

from .. import markets
from . import health_store
from .base import ProviderError, env_float, env_int

log = logging.getLogger("data.manager")

DATA_QUOTE_CACHE_SECONDS = env_float("DATA_QUOTE_CACHE_SECONDS", 30.0)
DATA_BREADTH_CACHE_SECONDS = env_float("DATA_BREADTH_CACHE_SECONDS", 60.0)
DATA_BREAKER_FAILURES = max(1, env_int("DATA_BREAKER_FAILURES", 3))
DATA_BREAKER_SECONDS = max(0.0, env_float("DATA_BREAKER_SECONDS", 300.0))

# 单次提供者请求的代码上限：与腾讯/新浪批量接口同口径；超限由管理器分块。
MAX_QUOTE_CODES = 200

#: 各能力的默认回退顺序（麦蕊优先：它同时覆盖行情/板块/涨停池/广度，
#: 无 licence 时其方法抛 ``unsupported``，门面静默跳到下一个源）。
_DEFAULT_API_ORDER = {
    "quotes": ("mairui", "tencent", "sina", "akshare"),
    "quotes:hk": ("akshare",),
    "quotes:us": ("akshare",),
    "index_quotes": ("mairui", "akshare", "tencent"),
    "sector_ranking": ("mairui", "akshare", "tencent"),
    "limit_pool": ("mairui", "akshare", "tencent"),
    "breadth": ("mairui", "akshare"),
}


def load_api_order(raw: str | None = None) -> dict:
    """解析 ``DATA_API_ORDER``（JSON 对象：能力名 → 源名数组）。

    缺失/非法时回退默认值并 warning；未知键与非法值逐项忽略，
    不让一个笔误把整个行情门面打挂。
    """
    order = dict(_DEFAULT_API_ORDER)
    text = (raw if raw is not None else os.environ.get("DATA_API_ORDER", "")).strip()
    if not text:
        return order
    try:
        payload = json.loads(text)
    except ValueError:
        log.warning("DATA_API_ORDER 不是合法 JSON，使用默认顺序")
        return order
    if not isinstance(payload, dict):
        log.warning("DATA_API_ORDER 不是对象，使用默认顺序")
        return order
    for key, value in payload.items():
        if key not in order:
            log.warning("DATA_API_ORDER 含未知能力 %r，忽略", key)
            continue
        if isinstance(value, list) and all(isinstance(item, str) for item in value):
            order[key] = tuple(value)
        else:
            log.warning("DATA_API_ORDER[%r] 不是字符串数组，忽略", key)
    return order


_API_ORDER = load_api_order()

# key: tuple(sorted(unique codes)) -> (monotonic ts, {code: quote})
_QUOTE_CACHE: dict[tuple[str, ...], tuple[float, dict[str, dict]]] = {}
# (monotonic ts, breadth dict)
_BREADTH_CACHE: tuple[float, dict] | None = None
_MANAGER: DataSourceManager | None = None

# 冷却结束后的「探测位」：同一 (provider, api_name) 进程内只允许一个在途探测。
_PROBE_LOCK = threading.Lock()
_PROBE_INFLIGHT: set[tuple[str, str]] = set()


def _provider_name(provider) -> str:
    name = getattr(provider, "name", "")
    return str(name or type(provider).__name__)


def _latency_ms(started: float) -> int:
    return max(0, int((time.monotonic() - started) * 1000))


def _now_ms() -> int:
    return int(time.time() * 1000)


def _breaker_until_ms() -> int:
    return _now_ms() + int(DATA_BREAKER_SECONDS * 1000)


def _cache_key(codes: list[str]) -> tuple[str, ...]:
    return tuple(sorted({code for code in codes if code}))


def _partition_markets(codes: list[str]) -> dict[str, list[str]]:
    """按市场分组（保序）；``detect_market`` 只会返回已知市场。"""
    groups: dict[str, list[str]] = {market: [] for market in markets.MARKETS}
    for code in codes:
        groups[markets.detect_market(code)].append(code)
    return groups


def _hk_us_quotes_enabled() -> bool:
    """港美报价开关：与 AkShare 提供者共用同一模块常量（便于统一开关）。

    惰性导入避免 manager 在模块加载阶段就拉入具体提供者；每次调用重新读取
    模块属性，测试 monkeypatch ``akshare_ext.HK_US_QUOTE_ENABLED`` 即生效。
    """
    from .providers import akshare_ext

    return bool(akshare_ext.HK_US_QUOTE_ENABLED)


def _copy_quotes(quotes: dict[str, dict]) -> dict[str, dict]:
    """浅拷贝每条行情，避免调用方修改污染缓存。"""
    return {
        code: dict(quote) if isinstance(quote, dict) else quote
        for code, quote in quotes.items()
    }


def _release_probe(provider: str, api_name: str) -> None:
    _PROBE_INFLIGHT.discard((provider, api_name))


def clear_cache() -> None:
    """清空行情与广度缓存（测试与手动刷新用）。"""
    global _BREADTH_CACHE
    _QUOTE_CACHE.clear()
    _BREADTH_CACHE = None


class DataSourceManager:
    """按接口顺序尝试的行情门面。"""

    def __init__(self, providers: list | None = None):
        if providers is None:
            from .providers.akshare_ext import AkshareProvider
            from .providers.mairui import MairuiProvider
            from .providers.sina import SinaProvider
            from .providers.tencent import TencentProvider

            # 列表顺序无关紧要：实际顺序由 ``_API_ORDER`` 决定。
            providers = [
                MairuiProvider(),
                TencentProvider(),
                SinaProvider(),
                AkshareProvider(),
            ]
        self.providers = list(providers)

    # ---- 熔断 ----

    def _is_open(self, provider: str, api_name: str) -> bool:
        """熔断打开时返回 ``True``；冷却结束的第一个调用拿到探测位（返回 False）。"""
        row = health_store.get_health(provider, api_name)
        until = (row or {}).get("breaker_open_until")
        if until is None:
            return False
        if _now_ms() < int(until):
            return True
        key = (provider, api_name)
        with _PROBE_LOCK:
            if key in _PROBE_INFLIGHT:
                return True
            _PROBE_INFLIGHT.add(key)
        return False

    def _record_failure(
        self,
        provider: str,
        api_name: str,
        error,
        latency_ms: int,
        *,
        counts_for_breaker: bool = True,
    ) -> None:
        """记录一次失败；仅数据源故障才计数并携带熔断阈值。"""
        if counts_for_breaker:
            health_store.record_failure(
                provider,
                api_name,
                error,
                latency_ms,
                count_for_breaker=True,
                breaker_failures=DATA_BREAKER_FAILURES,
                breaker_until_ms=_breaker_until_ms(),
            )
            return
        health_store.record_failure(
            provider,
            api_name,
            error,
            latency_ms,
            count_for_breaker=False,
        )

    def _ordered(self, api_name: str, market: str | None = None) -> list:
        order = _API_ORDER.get(api_name, ())
        rank = {name: index for index, name in enumerate(order)}
        ordered = sorted(
            self.providers,
            key=lambda provider: rank.get(
                _provider_name(provider), len(order)
            ),
        )
        if market is None:
            return ordered
        return [
            provider
            for provider in ordered
            if market in getattr(provider, "markets", {"cn"})
        ]

    def _attempts(self, api_name: str, call, market: str | None = None):
        """逐个尝试提供者，产出 ``(name, result)``；健康与熔断在此统一处理。

        ``market`` 不为空时只尝试 ``markets`` 声明支持该市场的提供者。
        探测位在 ``finally`` 释放：即使 ``KeyboardInterrupt`` 等非 ``Exception``
        路径逃逸也不会永久占位；正常路径在写完健康记录后才释放，避免「探测
        成功但健康尚未落库」的窗口里其他线程再次进入。
        """
        for provider in self._ordered(api_name, market):
            name = _provider_name(provider)
            if self._is_open(name, api_name):
                continue

            try:
                started = time.monotonic()
                try:
                    result = call(provider)
                except ProviderError as e:
                    if str(e) == "unsupported":
                        # 能力不支持：不记成功/失败，也不熔断。
                        continue
                    self._record_failure(
                        name,
                        api_name,
                        e,
                        _latency_ms(started),
                        counts_for_breaker=getattr(
                            e, "counts_for_breaker", True
                        ),
                    )
                    log.warning(
                        "%s %s 失败，尝试下一个源: %s", name, api_name, e
                    )
                    continue
                except Exception as e:  # noqa: BLE001 - 单个源失败继续回退
                    self._record_failure(
                        name, api_name, e, _latency_ms(started)
                    )
                    log.warning(
                        "%s %s 失败，尝试下一个源: %s", name, api_name, e
                    )
                    continue

                latency = _latency_ms(started)
                if result:
                    health_store.record_success(name, api_name, latency)
                    _release_probe(name, api_name)
                    yield name, result
                    return
                # 无行情/无数据是正常结果：记录可观测性，但不计入熔断。
                self._record_failure(
                    name,
                    api_name,
                    "empty result",
                    latency,
                    counts_for_breaker=False,
                )
            finally:
                _release_probe(name, api_name)

    # ---- 行情 ----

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

        # 保序去重后按单源上限分块：每块独立走提供者回退并各自缓存，
        # 某块失败不影响其它块（告警引擎一次可能传入数百个代码）。
        unique = list(dict.fromkeys(wanted))
        chunks = [
            unique[index : index + MAX_QUOTE_CODES]
            for index in range(0, len(unique), MAX_QUOTE_CODES)
        ]
        if len(chunks) == 1:
            return self._get_quote_chunk(chunks[0])

        merged: dict[str, dict] = {}
        for chunk in chunks:
            merged.update(self._get_quote_chunk(chunk))
        return merged

    def _get_quote_chunk(self, codes: list[str]) -> dict[str, dict]:
        key = _cache_key(codes)
        cached = _QUOTE_CACHE.get(key)
        if (
            cached is not None
            and time.monotonic() - cached[0] < DATA_QUOTE_CACHE_SECONDS
        ):
            return _copy_quotes(cached[1])

        # 保序去重后按市场分组：各市场独立走能力匹配的提供者，互不短路。
        # 缓存仍按整个代码集合存放合并结果（与既有键口径一致）。
        unique = list(dict.fromkeys(codes))
        groups = _partition_markets(unique)

        quotes: dict[str, dict] = {}
        if groups["cn"]:
            quotes.update(self._market_quotes("cn", groups["cn"]))
        if _hk_us_quotes_enabled():
            for market in ("hk", "us"):
                if groups[market]:
                    quotes.update(self._market_quotes(market, groups[market]))

        if not quotes:
            return {}
        _QUOTE_CACHE[key] = (time.monotonic(), _copy_quotes(quotes))
        return _copy_quotes(quotes)

    def _market_quotes(self, market: str, codes: list[str]) -> dict[str, dict]:
        """单个市场的首个非空结果；全部失败返回 ``{}``。

        A 股沿用 ``quotes`` 健康行；港美使用 ``quotes:hk`` / ``quotes:us``，
        避免与 A 股的连续失败/熔断状态互相影响。
        """
        api_name = "quotes" if market == "cn" else f"quotes:{market}"
        for _name, result in self._attempts(
            api_name,
            lambda provider: provider.get_quotes(codes),
            market=market,
        ):
            return result
        return {}

    def get_index_quotes(self) -> list[dict]:
        """指数行情；全部提供者失败返回 ``[]``，不抛异常。"""
        try:
            for _name, rows in self._attempts(
                "index_quotes", lambda provider: provider.get_index_quotes()
            ):
                return rows
        except Exception as e:  # noqa: BLE001 - 门面契约：永不抛异常
            log.warning("指数行情获取异常（按空处理）: %s", e)
        return []

    def get_sector_ranking(self, limit: int = 20) -> list[dict]:
        """行业板块涨幅排行；失败返回 ``[]``。"""
        try:
            for _name, rows in self._attempts(
                "sector_ranking",
                lambda provider: provider.get_sector_ranking(limit),
            ):
                return rows
        except Exception as e:  # noqa: BLE001 - 门面契约：永不抛异常
            log.warning("板块排行获取异常（按空处理）: %s", e)
        return []

    def get_limit_pool(self, date=None) -> list[dict]:
        """涨停池；失败返回 ``[]``。"""
        try:
            for _name, rows in self._attempts(
                "limit_pool",
                lambda provider: provider.get_limit_pool(date),
            ):
                return rows
        except Exception as e:  # noqa: BLE001 - 门面契约：永不抛异常
            log.warning("涨停池获取异常（按空处理）: %s", e)
        return []

    def get_breadth(self) -> dict:
        """全市场广度指标；失败返回 ``{}``，结果缓存 60s（不抛异常）。"""
        try:
            return self._get_breadth()
        except Exception as e:  # noqa: BLE001 - 门面契约：永不抛异常
            log.warning("市场广度获取异常（按空处理）: %s", e)
            return {}

    def _get_breadth(self) -> dict:
        global _BREADTH_CACHE
        cached = _BREADTH_CACHE
        if (
            cached is not None
            and time.monotonic() - cached[0] < DATA_BREADTH_CACHE_SECONDS
        ):
            return dict(cached[1])

        for _name, result in self._attempts(
            "breadth", lambda provider: provider.get_breadth()
        ):
            data = dict(result) if isinstance(result, dict) else {}
            if not data:
                continue
            _BREADTH_CACHE = (time.monotonic(), data)
            return dict(data)
        return {}

    # ---- 健康 ----

    def health(self) -> list[dict]:
        return health_store.list_health()

    def reset(self, provider: str, api_name: str) -> bool:
        return health_store.reset_breaker(provider, api_name)


def get_manager() -> DataSourceManager:
    """进程内单例（行情顺序 腾讯 → 新浪 → AkShare）。"""
    global _MANAGER
    if _MANAGER is None:
        _MANAGER = DataSourceManager()
    return _MANAGER


__all__ = [
    "DATA_BREADTH_CACHE_SECONDS",
    "DATA_BREAKER_FAILURES",
    "DATA_BREAKER_SECONDS",
    "DATA_QUOTE_CACHE_SECONDS",
    "MAX_QUOTE_CODES",
    "DataSourceManager",
    "clear_cache",
    "get_manager",
]
