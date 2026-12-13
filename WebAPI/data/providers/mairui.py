# -*- coding: utf-8 -*-
"""麦蕊数据源（Quant Pro / 钻石版）——行情、板块排行、涨停池、全市场广度。

设计要点：

- **单例惰性客户端**：licence 从 ``MAIRUI_LICENCE`` 读；缺失时**所有方法**抛
  ``ProviderError("unsupported")``，让门面静默跳过——**不在构造时抛**，否则
  没有 licence 的环境（CI、前端联调）连 provider 都造不出来。
- **单位与键对齐**：返回结构与 ``TencentProvider`` 完全一致（``price`` 元、
  ``volume`` 股、``amount`` 元、``change_pct`` 百分数），上层不做二次换算。
- **权限/参数类错误参与熔断**：403/101/102（``retryable=False``）抛
  ``ProviderError(counts_for_breaker=True)``，避免持续打无效请求。
- 取数口径全部来自 ``调研与需求分析/_raw/实测记录-phase2接口.md``：
  ``/hsrl/ssjy_more`` 参数名是 ``stock_codes``、批量里的 ``v`` 单位是**手**、
  指数走 ``/hsindex/*``（``/hsrl/ssjy/`` 不认指数代码）。
"""

from __future__ import annotations

import logging
import os

from ..base import Provider, ProviderError
from ._batch import cap_codes, chunked

log = logging.getLogger("data.provider.mairui")

#: 证书环境变量（绝不写入代码/日志）。
LICENCE_ENV = "MAIRUI_LICENCE"

#: ``ssjy_more`` 单次请求的代码上限（实测 20 只/次安全）。
SSJY_MORE_BATCH = 20

#: 批量行情里 ``v`` 的单位是「手」（实测 600519: v=49685 ↔ 成交额/价格≈4.95M 股）。
_HANDS_TO_SHARES = 100

#: 默认指数（``get_index_quotes`` 未指定时）。麦蕊指数走 ``/hsindex/latest``，
#: 返回的是**日 K 最后一条**而不是盘中实时。
DEFAULT_INDEX_CODES = ("000001.SH", "399001.SZ", "399006.SZ", "000688.SH")

#: ``/hsrl/ssjy/all/`` 的股票口径前缀（剔除 ETF/LOF/可转债：5/1 开头）。
_STOCK_PREFIX = frozenset({"0", "3", "6", "9"})


class MairuiProvider(Provider):
    """麦蕊行情 provider（A 股）。"""

    name = "mairui"
    markets = {"cn"}

    def __init__(self, client=None):
        #: 测试注入用；生产为惰性构造的 ``MairuiClient``。
        self._client = client

    # ------------------------------------------------------------------ 内部
    def _get_client(self):
        if self._client is not None:
            return self._client
        licence = (os.environ.get(LICENCE_ENV) or "").strip()
        if not licence:
            # 无证书 = 该源不可用（不是故障）：不参与熔断。
            raise ProviderError("unsupported")
        from ChanAnalyse.DataAPI.mairui_client import MairuiClient

        self._client = MairuiClient(licence, min_interval=0.1, timeout=10.0)
        return self._client

    def _get(self, path: str, params=None):
        """调客户端并把麦蕊错误翻译成 ``ProviderError``。

        403/101/102/103/107/108 是权限或参数问题（``retryable=False``），
        不重试且计入熔断；网络/5xx 可重试，也计入熔断（连续失败该源就该下线）。
        """
        from ChanAnalyse.DataAPI.mairui_client import MairuiError

        client = self._get_client()
        try:
            return client.get(path, params)
        except MairuiError as e:
            raise ProviderError(
                f"mairui {e}", counts_for_breaker=True
            ) from e

    # ------------------------------------------------------------------ 行情
    def get_quotes(self, codes: list[str]) -> dict[str, dict]:
        """批量实时行情（``/hsrl/ssjy_more?stock_codes=``，20 只/批）。"""
        originals = cap_codes(
            [str(code or "").strip() for code in codes or []], log, self.name
        )
        if not originals:
            return {}

        # 麦蕊用 6 位裸码；``sh.600519`` → ``600519``（交易所由号段决定，无需前缀）。
        bare = {}
        for code in originals:
            digits = code.split(".", 1)[-1]
            if digits.isdigit() and len(digits) == 6:
                bare[digits] = code
        if not bare:
            return {}

        client = self._get_client()
        from ChanAnalyse.DataAPI.mairui_client import MairuiError

        out: dict[str, dict] = {}
        for group in chunked(list(bare), size=SSJY_MORE_BATCH):
            try:
                rows = client.get(
                    f"/hsrl/ssjy_more/{self._licence_of(client)}",
                    params={"stock_codes": ",".join(group)},
                )
            except MairuiError as e:
                raise ProviderError(f"mairui ssjy_more: {e}") from e
            if not isinstance(rows, list):
                raise ProviderError("mairui ssjy_more 响应不是数组")
            for row in rows:
                if not isinstance(row, dict):
                    continue
                quote = _quote_of(row)
                if quote is None:
                    continue
                key = bare.get(str(row.get("dm") or "").strip())
                if key is not None:
                    out[key] = quote
        if not out:
            raise ProviderError("mairui ssjy_more 无有效行情", counts_for_breaker=False)
        return out

    def get_index_quotes(self) -> list[dict]:
        """指数行情（``/hsindex/latest/{code}/d/`` 的**日 K 最后一条**）。"""
        client = self._get_client()
        from ChanAnalyse.DataAPI.mairui_client import MairuiError

        licence = self._licence_of(client)
        rows: list[dict] = []
        for code in DEFAULT_INDEX_CODES:
            try:
                data = client.get(f"/hsindex/latest/{code}/d/{licence}")
            except MairuiError as e:
                raise ProviderError(f"mairui hsindex {code}: {e}") from e
            bar = _last_bar(data)
            if bar is None:
                continue
            price = _to_float(bar.get("c"))
            pre_close = _to_float(bar.get("pc"))
            rows.append(
                {
                    "code": code,
                    "name": _index_name(code),
                    "price": price,
                    "pre_close": pre_close,
                    "change_pct": _pct(price, pre_close),
                    "date": str(bar.get("t") or "")[:10] or None,
                    "provider": self.name,
                }
            )
        if not rows:
            raise ProviderError("mairui 指数无数据", counts_for_breaker=False)
        return rows

    # ------------------------------------------------------------------ 板块/涨停
    def get_sector_ranking(self, limit: int = 20) -> list[dict]:
        """概念 + 证监会行业按当日涨跌幅排序取前 ``limit``。

        两个接口各一次请求；任一失败只丢该部分（不整体失败）。
        """
        client = self._get_client()
        from ChanAnalyse.DataAPI.mairui_client import MairuiError

        licence = self._licence_of(client)
        rows: list[dict] = []
        last_error: Exception | None = None
        for path, sector_type in (
            ("/hibk/gnbk/", "concept"),
            ("/hibk/zjhhy/", "csrc_industry"),
        ):
            try:
                data = client.get(f"{path}{licence}")
            except MairuiError as e:
                last_error = e
                continue
            for item in data if isinstance(data, list) else []:
                if not isinstance(item, dict):
                    continue
                rows.append(
                    {
                        "code": item.get("dm"),
                        "name": item.get("mc"),
                        "sector_type": sector_type,
                        "change_pct": _to_float(item.get("zdf")),
                        "net_inflow": _to_float(item.get("jlr")),
                        "leader_code": item.get("lzgdm"),
                        "leader_name": item.get("lzgmc"),
                        "provider": self.name,
                    }
                )
        if not rows:
            if last_error is not None:
                raise ProviderError(f"mairui 板块排行: {last_error}") from last_error
            raise ProviderError("mairui 板块排行为空", counts_for_breaker=False)
        rows.sort(key=lambda r: (r.get("change_pct") or 0.0), reverse=True)
        return rows[: max(1, int(limit))]

    def get_limit_pool(self, date=None) -> list[dict]:
        """涨停池（``/hslt/ztgc/{date}/``），字段对齐 akshare provider。"""
        client = self._get_client()
        from ChanAnalyse.DataAPI.mairui_client import MairuiError

        day = _yyyymmdd(date)
        try:
            data = client.get(f"/hslt/ztgc/{day}/{self._licence_of(client)}")
        except MairuiError as e:
            # 非交易日 404 是确定性语义：当作「无池」，不计熔断。
            raise ProviderError(
                f"mairui ztgc {day}: {e}", counts_for_breaker=False
            ) from e
        if not isinstance(data, list):
            raise ProviderError("mairui ztgc 响应不是数组", counts_for_breaker=False)
        rows: list[dict] = []
        for item in data:
            if not isinstance(item, dict):
                continue
            code = str(item.get("dm") or "").strip()
            if not code:
                continue
            rows.append(
                {
                    "code": code,
                    "name": item.get("mc"),
                    "price": _to_float(item.get("p")),
                    "change_pct": _to_float(item.get("zf")),
                    "amount": _to_float(item.get("cje")),
                    "turnover_rate": _to_float(item.get("hs")),
                    "seal_amount": _to_float(item.get("zj")),
                    "first_seal_time": _hhmmss(item.get("fbt")),
                    "last_seal_time": _hhmmss(item.get("lbt")),
                    "break_count": _to_float(item.get("zbc")),
                    "limit_up_stat": item.get("tj"),
                    "streak": _to_float(item.get("lbc")),
                    "industry": item.get("hy"),
                    "provider": self.name,
                }
            )
        if not rows:
            raise ProviderError(f"mairui ztgc {day} 无数据", counts_for_breaker=False)
        return rows

    # ------------------------------------------------------------------ 广度
    def get_breadth(self) -> dict:
        """全市场涨跌家数与成交额（``/hsrl/ssjy/all/`` 自算）。

        剔除 ``dm`` 首位 ∈ {5,1}（ETF/LOF/可转债）；``p``/``yc`` 缺失的不计涨跌。
        """
        client = self._get_client()
        from ChanAnalyse.DataAPI.mairui_client import MairuiError

        try:
            data = client.get(f"/hsrl/ssjy/all/{self._licence_of(client)}")
        except MairuiError as e:
            raise ProviderError(f"mairui ssjy_all: {e}") from e
        if not isinstance(data, list):
            raise ProviderError("mairui ssjy_all 响应不是数组")

        up = down = flat = 0
        amount = 0.0
        amount_seen = False
        price_seen = False
        for item in data:
            if not isinstance(item, dict):
                continue
            if str(item.get("dm") or "")[:1] not in _STOCK_PREFIX:
                continue
            value = _to_float(item.get("cje"))
            if value is not None:
                amount += value
                amount_seen = True
            price = _to_float(item.get("p"))
            prev = _to_float(item.get("yc"))
            if not price or not prev:
                continue
            price_seen = True
            if price > prev:
                up += 1
            elif price < prev:
                down += 1
            else:
                flat += 1
        if not price_seen:
            raise ProviderError("mairui ssjy_all 无有效价格", counts_for_breaker=False)
        return {
            "up": up,
            "down": down,
            "flat": flat,
            "turnover": amount if amount_seen else None,
            "provider": self.name,
        }

    # ------------------------------------------------------------------ 工具
    @staticmethod
    def _licence_of(client) -> str:
        return getattr(client, "_licence", "") or os.environ.get(LICENCE_ENV, "")


# ---------------------------------------------------------------------- 纯函数
def _quote_of(row: dict) -> dict | None:
    """``ssjy_more`` 一行 → 与腾讯 provider 同键的 quote；现价无效返回 None。"""
    price = _to_float(row.get("p"))
    if price is None or price <= 0:
        return None
    pre_close = _to_float(row.get("yc"))
    volume = _to_float(row.get("v"))
    amount = _to_float(row.get("cje"))
    return {
        "name": None,
        "price": price,
        "pre_close": pre_close,
        "open": _to_float(row.get("o")),
        # 批量接口的 v 是「手」（实测 600519: v=49685 ↔ 成交额/价格 ≈ 4.95M 股）。
        "volume": volume * _HANDS_TO_SHARES if volume is not None else None,
        "high": _to_float(row.get("h")),
        "low": _to_float(row.get("l")),
        "amount": amount,
        # 批量接口的 pc 是涨跌幅（百分数），与 K 线接口的「前收」是两套语义。
        "change_pct": _to_float(row.get("pc")),
        "currency": "CNY",
    }


def _last_bar(data) -> dict | None:
    if isinstance(data, list) and data and isinstance(data[-1], dict):
        return data[-1]
    return None


def _pct(price, pre_close) -> float | None:
    if price is None or not pre_close:
        return None
    return (price / pre_close - 1) * 100


def _to_float(value) -> float | None:
    if value is None or value == "":
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number:
        return None
    return number


def _hhmmss(value) -> str | None:
    """``92500`` → ``09:25:00``（麦蕊给的是 ``HHMMSS`` 整数/字符串）。"""
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    text = text.zfill(6)
    return f"{text[:2]}:{text[2:4]}:{text[4:6]}"


def _yyyymmdd(value) -> str:
    """``date/datetime/str`` → ``YYYYMMDD``；缺省取今天。"""
    from datetime import date as _date
    from datetime import datetime as _dt

    if value is None:
        return _dt.now().strftime("%Y%m%d")
    if isinstance(value, _dt):
        return value.strftime("%Y%m%d")
    if isinstance(value, _date):
        return value.strftime("%Y%m%d")
    return str(value).strip().replace("-", "")[:8]


def _index_name(code: str) -> str:
    return {
        "000001.SH": "上证指数",
        "399001.SZ": "深证成指",
        "399006.SZ": "创业板指",
        "000688.SH": "科创50",
    }.get(code, code)


__all__ = ["MairuiProvider"]
