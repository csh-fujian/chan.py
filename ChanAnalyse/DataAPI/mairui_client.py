# -*- coding: utf-8 -*-
"""麦蕊（Mairui）HTTP 客户端。

独立于数据源适配器的一层 HTTP 封装，集中处理麦蕊特有的：

- 错误码映射：``101``/``102``/``107``/``108``/``403`` 等为永久错误，
  ``103``/``429``/``503`` 为可重试错误；
- 指数退避重试：默认最多 3 次（不含首次），5s → 10s → 20s，单次上限 60s；
  重试次数可由构造参数 ``retries`` 覆盖（下载器把它设为 0，只保留外层的退避
  与连续失败统计，避免内外两层叠成 4×4=16 次请求）；
- 并发：请求不再持客户端全局锁，可由线程池并发调用；每个线程一个
  ``requests.Session``（Session 本身不是线程安全的）；
- 全局限速：所有线程共享一个均匀调度器，默认 **90 QPS**（钻石版 6000 次/分钟，
  留 10% 余量）。可用构造参数 ``max_qps``、环境变量 ``MAIRUI_MAX_QPS`` 覆盖；
  兼容旧的 ``min_interval`` 参数（显式传入时按其倒数换算 QPS）；
- 证书保密：日志与异常信息中绝不出现 licence。

响应不是 JSON（例如 nginx 404 HTML、302 跳转页）时抛
``MairuiError(code=None, retryable=False)``，由上层决定是否失败开放。
"""

from __future__ import annotations

import logging
import os
import re
import threading
import time

import requests

log = logging.getLogger("mairui")

# licence 拼在 URL path 上，urllib3 的 DEBUG 日志会打印完整 URL。
# 本模块自身只记录脱敏 path，依赖库的 DEBUG 必须单独压制到 INFO。
for _urllib3_logger in ("urllib3", "urllib3.connectionpool", "urllib3.util.retry"):
    logging.getLogger(_urllib3_logger).setLevel(logging.INFO)

#: 永久错误：重试也不会成功（超限/证书无效/未开通/未加购）。
_NON_RETRYABLE_CODES = frozenset({101, 102, 107, 108, 403})
#: 临时错误：值得退避后重试。
_RETRYABLE_CODES = frozenset({103, 429, 503})
_KNOWN_CODES = _NON_RETRYABLE_CODES | _RETRYABLE_CODES

#: 默认内层重试次数（不含首次）；下载器会显式传 0，只保留外层退避。
_MAX_RETRIES = 3
_BACKOFF_SECONDS = (5.0, 10.0, 20.0)
_MAX_BACKOFF_SECONDS = 60.0
_TIMEOUT_SECONDS = 5.0

#: 麦蕊钻石版接口额度为 6000 次/分钟（约 100 QPS）。默认留 10% 余量，
#: 避免并发调度下的瞬时抖动触发 101/103/429；可用 MAIRUI_MAX_QPS 调高到 100。
DEFAULT_MAX_QPS = 90.0
_MAX_QPS_ENV = "MAIRUI_MAX_QPS"

#: 配置类异常（base_url 拼错等）重试也不会成功，必须立即失败。
_PERMANENT_REQUEST_ERRORS = (
    requests.exceptions.MissingSchema,
    requests.exceptions.InvalidSchema,
    requests.exceptions.InvalidURL,
    requests.exceptions.URLRequired,
    requests.exceptions.InvalidHeader,
)

#: 麦蕊错误响应形如 ``"108:未开通或已过期的量化Pro增强包"``。
_ERROR_CODE_RE = re.compile(r"^\s*(\d{3})(?=\D|$)")

# 模块级别名，便于测试替换时间源而不影响全局 time 模块。
_monotonic = time.monotonic
_sleep = time.sleep


def _env_max_qps() -> float | None:
    """读取 ``MAIRUI_MAX_QPS``；非法值忽略并回退默认。"""
    raw = os.environ.get(_MAX_QPS_ENV, "").strip()
    if not raw:
        return None
    try:
        return float(raw)
    except ValueError:
        log.warning("%s 不是数字（%r），忽略", _MAX_QPS_ENV, raw)
        return None


class MairuiError(Exception):
    """麦蕊接口错误。

    :param code: 麦蕊错误码（HTTP 状态码或响应体中的 3 位码）；无法识别时为 ``None``。
    :param retryable: 是否属于可退避重试的临时错误。
    """

    def __init__(self, message: str, code: int | None = None, retryable: bool = False):
        super().__init__(message)
        self.code = code
        self.retryable = retryable


class _ThreadLocalSession:
    """按线程懒创建 ``requests.Session``。

    ``requests.Session`` 会维护 cookies / adapters / headers 等可变状态，不是
    线程安全的；并发拉取时每个工作线程独立一个 Session。实例本身仍挂在
    ``MairuiClient._session`` 上，便于测试/探针替换为假对象。
    """

    def __init__(self) -> None:
        self._local = threading.local()

    def _get(self):
        session = getattr(self._local, "session", None)
        if session is None:
            session = requests.Session()
            self._local.session = session
        return session

    def get(self, *args, **kwargs):
        return self._get().get(*args, **kwargs)

    def post(self, *args, **kwargs):
        return self._get().post(*args, **kwargs)


def _extract_known_code(text: str | None) -> int | None:
    """从响应体开头提取已知的麦蕊错误码，未知码返回 ``None``。"""
    if not text:
        return None
    match = _ERROR_CODE_RE.match(text)
    if match is None:
        return None
    code = int(match.group(1))
    return code if code in _KNOWN_CODES else None


def _dict_error_code(data: dict) -> int | None:
    """JSON 对象里的错误信息（``{"error": "107:..."}``）中的错误码。"""
    for key in ("error", "err"):
        value = data.get(key)
        if isinstance(value, str) and value.strip():
            return _extract_known_code(value)
    for key in ("msg", "message"):
        value = data.get(key)
        if isinstance(value, str):
            code = _extract_known_code(value)
            if code is not None:
                return code
    return None


def _is_error_dict(data: dict) -> bool:
    """``{"error": ...}`` / ``{"err": ...}`` 视为错误响应。"""
    for key in ("error", "err"):
        value = data.get(key)
        if isinstance(value, str) and value.strip():
            return True
    return False


class MairuiClient:
    """麦蕊接口 HTTP 客户端（线程安全，可由线程池并发调用）。"""

    def __init__(
        self,
        licence: str,
        base_url: str = "https://api.mairui.club",
        pro_base_url: str = "https://pro.mairui.club",
        min_interval: float | None = None,
        retries: int = _MAX_RETRIES,
        timeout: float | None = None,
        max_qps: float | None = None,
    ):
        self._licence = licence or ""
        self._base_url = base_url.rstrip("/")
        self._pro_base_url = pro_base_url.rstrip("/")
        # 显式 max_qps 优先；其次兼容旧 min_interval；都没有时读环境变量，
        # 最后回退钻石版默认 90 QPS。0 表示不限速。
        self._max_qps_arg = max_qps
        self._max_qps = self._resolve_max_qps(min_interval, max_qps)
        self._interval = 1.0 / self._max_qps if self._max_qps > 0 else 0.0
        self._min_interval = self._interval  # 兼容旧内部字段/探针读取
        # 内层重试次数（不含首次）。默认 3；灌数侧会传 0，让失败统一由
        # download_kl.fetch_with_retry 的外层退避与连续失败统计处理。
        self._retries = max(0, int(retries))
        # 单请求超时（秒）。默认 5；批量接口（如 /factor/batch 20 因子 × 50 股）
        # 服务端计算耗时常超 5 秒，调用方需按端点传更大的值。
        self._timeout = max(1.0, float(timeout)) if timeout is not None else _TIMEOUT_SECONDS
        self._next_request_at = 0.0
        # 只保护限速调度器的槽位计算，不包住网络请求。
        self._rate_lock = threading.Lock()
        self._session = _ThreadLocalSession()

    @staticmethod
    def _resolve_max_qps(min_interval: float | None, max_qps: float | None) -> float:
        if max_qps is not None:
            return max(0.0, float(max_qps))
        if min_interval is not None:
            interval = max(0.0, float(min_interval))
            return 1.0 / interval if interval > 0 else 0.0
        env_qps = _env_max_qps()
        return env_qps if env_qps is not None else DEFAULT_MAX_QPS

    @property
    def retries(self) -> int:
        """内层重试次数（不含首次请求）。"""
        return self._retries

    @property
    def max_qps(self) -> float:
        """当前生效的 QPS 上限；0 表示不限速。"""
        return self._max_qps

    @property
    def configured_max_qps(self) -> float | None:
        """构造时显式传入的 max_qps（用于共享客户端的复用判断）。"""
        return self._max_qps_arg

    # ------------------------------------------------------------------ public
    def get(
        self,
        path: str,
        params: dict | None = None,
        *,
        pro: bool = False,
    ) -> list | dict:
        """请求麦蕊接口并返回解析后的 JSON。

        :param path: 接口路径，可带或不带前导 ``/``；若含 licence，日志中会被脱敏。
        :param params: 查询参数。
        :param pro: 是否走 Pro 域名。
        :raises MairuiError: 请求失败、错误码或响应非 JSON 时。
        """
        base_url = self._pro_base_url if pro else self._base_url
        url = f"{base_url}/{path.lstrip('/')}"
        safe_path = self._sanitize(path)

        return self._request(
            lambda: self._session.get(
                url,
                params=params,
                timeout=self._timeout,
                allow_redirects=False,
            ),
            safe_path,
        )

    def post(
        self,
        path: str,
        payload: dict,
        *,
        pro: bool = False,
    ) -> list | dict:
        """以 JSON body POST 麦蕊接口并返回解析后的 JSON。

        与 :meth:`get` 共用同一套串行锁、限速、错误码映射与退避重试；
        ``payload`` 通过 ``requests`` 的 ``json=`` 参数发送（不是 form 编码）。
        ``/factor/batch``、``/factor/screen`` 等写接口使用本方法。

        :param path: 接口路径，可带或不带前导 ``/``；若含 licence，日志中会被脱敏。
        :param payload: 请求体（会被序列化为 JSON）。
        :param pro: 是否走 Pro 域名。
        :raises MairuiError: 请求失败、错误码或响应非 JSON 时。
        """
        base_url = self._pro_base_url if pro else self._base_url
        url = f"{base_url}/{path.lstrip('/')}"
        safe_path = self._sanitize(path)

        return self._request(
            lambda: self._session.post(
                url,
                json=payload,
                timeout=self._timeout,
                allow_redirects=False,
            ),
            safe_path,
        )

    def _request(self, send, safe_path: str) -> list | dict:
        """执行请求并按统一语义重试（不持客户端全局锁，可多线程并发）。

        ``send`` 是无参可调用对象，由 :meth:`get` / :meth:`post` 提供，
        以复用完全相同的退避、限速与响应解析逻辑。
        """
        last_error: MairuiError | None = None
        for attempt in range(self._retries + 1):
            if attempt > 0:
                delay = min(
                    _BACKOFF_SECONDS[min(attempt - 1, len(_BACKOFF_SECONDS) - 1)],
                    _MAX_BACKOFF_SECONDS,
                )
                log.warning(
                    "麦蕊请求重试 %d/%d：path=%s code=%s 等待 %.0fs",
                    attempt,
                    self._retries,
                    safe_path,
                    last_error.code if last_error else None,
                    delay,
                )
                _sleep(delay)

            self._throttle()

            try:
                response = send()
            except requests.RequestException as exc:
                retryable = not isinstance(exc, _PERMANENT_REQUEST_ERRORS)
                error = MairuiError(
                    f"麦蕊请求网络异常：path={safe_path} ({type(exc).__name__})",
                    code=None,
                    retryable=retryable,
                )
                last_error = error
                log.warning(
                    "麦蕊请求网络异常：path=%s type=%s retryable=%s",
                    safe_path,
                    type(exc).__name__,
                    retryable,
                )
                if retryable:
                    continue
                # I-6：requests 的异常消息里含完整 URL（licence 在 path 上），
                # 不能用 ``raise ... from exc`` 把原始异常挂进异常链（traceback 会
                # 打印「The above exception was the direct cause of...」）。
                raise error from None

            try:
                return self._parse_response(response, safe_path)
            except MairuiError as exc:
                last_error = exc
                log.warning(
                    "麦蕊请求失败：path=%s code=%s retryable=%s",
                    safe_path,
                    exc.code,
                    exc.retryable,
                )
                if not exc.retryable:
                    raise

        if last_error is None:  # pragma: no cover - 循环内必赋值
            raise MairuiError(f"麦蕊请求失败：path={safe_path} code=None", code=None)
        raise last_error

    # ----------------------------------------------------------------- private
    def _throttle(self) -> None:
        """线程安全地按 ``1/max_qps`` 间隔为每次调用预约发送时刻。"""
        if self._interval <= 0:
            return
        with self._rate_lock:
            now = _monotonic()
            slot = max(now, self._next_request_at)
            self._next_request_at = slot + self._interval
        wait = slot - now
        if wait > 0:
            _sleep(wait)

    def _parse_response(self, response, safe_path: str) -> list | dict:
        status = response.status_code
        text = response.text or ""

        try:
            data = response.json()
            json_ok = True
        except ValueError:
            data = None
            json_ok = False

        body_code = _extract_known_code(text)
        dict_code = _dict_error_code(data) if isinstance(data, dict) else None
        code = body_code if body_code is not None else dict_code

        if code is not None:
            raise self._error(safe_path, code)

        # 429/503 的可重试性优先于「JSON error 字典」兜底：
        # 即使响应体是 {"error": "Service Unavailable"} 也必须可重试。
        if status in _RETRYABLE_CODES:
            raise self._error(safe_path, status)

        # 403 等已知的永久状态码。
        if status in _NON_RETRYABLE_CODES:
            raise self._error(safe_path, status)

        if isinstance(data, dict) and _is_error_dict(data):
            raise self._error(safe_path, None)

        if status >= 400 or status < 200:
            raise self._error(safe_path, None)

        if not json_ok:
            # nginx 404 HTML、302 页面等：无法识别的非 JSON 响应。
            raise self._error(safe_path, None)

        if isinstance(data, (list, dict)):
            log.debug("麦蕊请求成功：path=%s", safe_path)
            return data

        raise self._error(safe_path, None)

    @staticmethod
    def _error(safe_path: str, code: int | None) -> MairuiError:
        retryable = code in _RETRYABLE_CODES
        return MairuiError(
            f"麦蕊接口错误：path={safe_path} code={code} retryable={retryable}",
            code=code,
            retryable=retryable,
        )

    def _sanitize(self, text: str) -> str:
        """日志/异常中脱敏 licence。"""
        safe = str(text)
        if self._licence:
            safe = safe.replace(self._licence, "***")
        return safe
