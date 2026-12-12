"""东方财富（东财）HTTP 客户端：强制 IPv4 + 最小间隔 + 串行 + 指数退避。

东财免费接口没有证书、也没有 SLA：本机 IPv6 不通，DNS 一旦解析到 IPv6
地址连接就会失败；连续快速请求会被拒（实测连续 6 个请求全部失败，间隔
2 秒正常）。因此所有东财请求（板块列表、板块 K 线）都经由本模块，而不是
直接 ``requests.get``，也不复用 ``MairuiClient``（它的 licence 与错误码语义
是麦蕊专属）。

**🔴 强制 IPv4 是进程级全局副作用**：``urllib3.util.connection.allowed_gai_family``
是 urllib3 的模块级钩子，``requests`` 底层正是通过它决定 ``getaddrinfo`` 的
地址族。把它改成只返回 ``socket.AF_INET`` 后，**同一进程内所有后续 requests
调用**（麦蕊、LLM、免费行情 provider 等）都会被强制走 IPv4，且不会自动
恢复。

- 默认启用，可用环境变量 ``EASTMONEY_FORCE_IPV4=0`` 或构造参数
  ``force_ipv4=False`` 关闭；
- 需要恢复时调用模块级 :func:`uninstall_ipv4`（幂等）；
- 若未来有服务必须走 IPv6，应改为 per-session / per-adapter 方案
  （例如自定义 ``HTTPAdapter`` 覆盖 ``urllib3`` 的解析），而不是继续改这个
  全局钩子。

**控频与重试**：相邻两次 HTTP 调用（含重试）间隔不小于 ``min_interval``
秒（默认 2.0，基于 ``time.monotonic``），并用 ``threading.Lock`` 保证串行，
不并发；429/403、连接错误与 5xx 按 5s → 10s → 20s 指数退避（上限 60s），
最多重试 ``max_retries`` 次；其它 4xx 立即失败、不重试。响应非 JSON 或缺
``data`` 键同样立即失败。日志只记录状态码与异常类型，**绝不记录响应体**
（K 线响应可能很大）。

失败开放由调用方负责：客户端只负责取数与报错，不吞异常。
"""

from __future__ import annotations

import logging
import os
import socket
import threading
import time

import requests
from urllib3.util import connection

log = logging.getLogger("data.eastmoney")

DEFAULT_MIN_INTERVAL = 2.0
DEFAULT_TIMEOUT = 10.0
DEFAULT_MAX_RETRIES = 3

# 指数退避：5s → 10s → 20s，单次等待上限 60s。
BACKOFF_BASE_SECONDS = 5.0
BACKOFF_CAP_SECONDS = 60.0

_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/120.0 Safari/537.36"
    ),
    "Referer": "https://quote.eastmoney.com/",
}

_TRUE_TOKENS = {"1", "true", "yes", "on", "y", "t"}
_FALSE_TOKENS = {"0", "false", "no", "off", "n", "f", ""}

# 时钟与睡眠做成模块级别名，测试可 monkeypatch，避免改动全局 ``time`` 模块。
_clock = time.monotonic
_sleep = time.sleep

# IPv4 全局钩子的安装状态（加锁保证幂等；uninstall 恢复安装前的原值）。
_IPV4_LOCK = threading.Lock()
_IPV4_INSTALLED = False
_IPV4_ORIGINAL = None


def _ipv4_only() -> socket.AddressFamily:
    """``allowed_gai_family`` 的替代实现：只解析 IPv4。"""
    return socket.AF_INET


def install_ipv4() -> None:
    """强制 urllib3 只解析 IPv4（进程级、幂等）。

    **🔴 全局副作用**：修改 ``urllib3.util.connection.allowed_gai_family``
    会影响同进程内所有 ``requests`` 调用，不只是东财请求。重复调用安全；
    恢复用 :func:`uninstall_ipv4`。
    """
    global _IPV4_INSTALLED, _IPV4_ORIGINAL
    with _IPV4_LOCK:
        if _IPV4_INSTALLED:
            return
        _IPV4_ORIGINAL = connection.allowed_gai_family
        connection.allowed_gai_family = _ipv4_only
        _IPV4_INSTALLED = True


def uninstall_ipv4() -> None:
    """撤销 :func:`install_ipv4`，恢复安装前的 ``allowed_gai_family``（幂等）。"""
    global _IPV4_INSTALLED
    with _IPV4_LOCK:
        if not _IPV4_INSTALLED:
            return
        connection.allowed_gai_family = _IPV4_ORIGINAL
        _IPV4_INSTALLED = False


def _env_flag(name: str, default: bool) -> bool:
    """解析布尔环境变量；缺失或无法识别时回退 ``default``。"""
    raw = os.environ.get(name)
    if raw is None:
        return default
    token = raw.strip().lower()
    if token in _TRUE_TOKENS:
        return True
    if token in _FALSE_TOKENS:
        return False
    return default


def _resolve_force_ipv4(value: bool | None) -> bool:
    """显式参数优先，否则读 ``EASTMONEY_FORCE_IPV4``（默认开启）。"""
    if value is not None:
        return bool(value)
    return _env_flag("EASTMONEY_FORCE_IPV4", True)


class EastmoneyError(Exception):
    """东财请求失败。

    ``retryable`` 区分可重试故障（限频、连接错误、5xx）与确定性失败
    （其它 4xx、非 JSON、缺 ``data``）。
    """

    def __init__(self, *args, retryable: bool = False):
        super().__init__(*args)
        self.retryable = bool(retryable)


class EastmoneyClient:
    """东财 HTTP 客户端：串行、控频、指数退避。

    构造时若 ``force_ipv4`` 解析为真（默认读 ``EASTMONEY_FORCE_IPV4``），会
    调用 :func:`install_ipv4`；这是**进程级全局副作用**，详见模块 docstring。

    ``min_interval`` 为相邻两次 HTTP 调用的最小间隔（秒），时钟用
    ``time.monotonic``；``timeout`` 是单次请求超时；``max_retries`` 是最多
    重试次数（总请求数 = ``max_retries + 1``）。
    """

    def __init__(
        self,
        min_interval: float = 2.0,
        timeout: float = 10.0,
        max_retries: int = 3,
        force_ipv4: bool | None = None,
    ):
        self.min_interval = max(0.0, float(min_interval))
        self.timeout = max(0.1, float(timeout))
        self.max_retries = max(0, int(max_retries))
        self.force_ipv4 = _resolve_force_ipv4(force_ipv4)

        self._lock = threading.Lock()
        self._last_call: float | None = None

        if self.force_ipv4:
            install_ipv4()

    def get(self, url: str, params: dict | None = None) -> dict:
        """GET ``url`` 并返回解析后的 JSON（必须含 ``data`` 键）。

        失败抛 :class:`EastmoneyError`；``retryable`` 为真且未超过
        ``max_retries`` 时按 5s/10s/20s 退避后重试。
        """
        attempt = 0
        while True:
            try:
                return self._request_once(url, params)
            except EastmoneyError as exc:
                if not exc.retryable or attempt >= self.max_retries:
                    raise
                delay = min(
                    BACKOFF_BASE_SECONDS * (2**attempt), BACKOFF_CAP_SECONDS
                )
                attempt += 1
                log.warning(
                    "eastmoney 请求失败，第 %d/%d 次重试将在 %.0fs 后进行：%s",
                    attempt,
                    self.max_retries,
                    delay,
                    exc,
                )
                _sleep(delay)

    def _request_once(self, url: str, params: dict | None) -> dict:
        """单次请求：持锁控频 + 发请求，然后在锁外校验/解析响应。"""
        with self._lock:
            self._pace_unlocked()
            try:
                resp = requests.get(
                    url,
                    params=params,
                    timeout=self.timeout,
                    headers=_HEADERS,
                )
            except requests.RequestException as exc:
                # 消息只放异常类型：连接错误可能带很长的底层文本。
                raise EastmoneyError(
                    f"eastmoney 请求失败：{type(exc).__name__}",
                    retryable=True,
                ) from exc
            finally:
                # 记录本次调用结束时刻，重试同样要遵守最小间隔。
                self._last_call = _clock()

        status = resp.status_code
        if status in (403, 429):
            raise EastmoneyError(
                f"eastmoney 限频：HTTP {status}", retryable=True
            )
        if 400 <= status < 500:
            # 其它 4xx 是确定性错误（参数/路径/代码不对），重试无意义。
            raise EastmoneyError(
                f"eastmoney 客户端错误：HTTP {status}", retryable=False
            )
        if status >= 500:
            raise EastmoneyError(
                f"eastmoney 服务端错误：HTTP {status}", retryable=True
            )

        try:
            payload = resp.json()
        except ValueError as exc:
            # requests 的 JSONDecodeError 同时是 RequestException 与
            # ValueError；先按 ValueError 处理，避免被误判成连接错误重试。
            raise EastmoneyError(
                "eastmoney 响应不是合法 JSON", retryable=False
            ) from exc

        if not isinstance(payload, dict) or "data" not in payload:
            raise EastmoneyError(
                "eastmoney 响应缺少 data 键", retryable=False
            )
        return payload

    def _pace_unlocked(self) -> None:
        """调用方必须持有 ``self._lock``：距上次调用不足 ``min_interval`` 时等待。"""
        if self._last_call is None:
            return
        wait = self.min_interval - (_clock() - self._last_call)
        if wait > 0:
            _sleep(wait)


__all__ = [
    "EastmoneyClient",
    "EastmoneyError",
    "install_ipv4",
    "uninstall_ipv4",
]
