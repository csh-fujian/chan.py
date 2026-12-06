"""AkShare 行情提供者：个股快照、指数、行业板块与涨停池。

AkShare 惰性导入（``import akshare`` 放在方法内），因此导入 ``WebAPI.data``
不要求安装 akshare。所有 AkShare 调用都包在 ``try/except`` 中，失败统一抛
``ProviderError``，由管理器回退到下一个源。

**单位**：AkShare ``成交量`` 为「手」→ ×100 转为股；``成交额`` 已是元。
列名以 AkShare 实际输出为准（代码/名称/最新价/昨收/今开/最高/最低/成交量/
成交额/涨跌幅）。
"""

from __future__ import annotations

import logging
import math
import time
from datetime import date as date_cls
from datetime import datetime

from ..base import Provider, ProviderError

log = logging.getLogger("data.akshare")

_VOLUME_SCALE = 100


def _ak():
    """惰性导入 akshare；未安装时抛 ``ProviderError``。"""
    try:
        import akshare as ak
    except Exception as e:  # noqa: BLE001 - 依赖缺失统一转数据源错误
        raise ProviderError(f"akshare unavailable: {e}") from e
    return ak


def _to_float(value) -> float | None:
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if math.isnan(number) or math.isinf(number):
        return None
    return number


def _text(value) -> str | None:
    text = "" if value is None else str(value).strip()
    return text or None


def _normalize_code(value) -> str:
    """``sz.000001`` / ``sh600000`` / ``000001`` → 六位裸代码。"""
    text = str(value or "").strip().lower()
    if "." in text:
        text = text.split(".", 1)[1]
    if text[:2] in ("sh", "sz", "bj"):
        text = text[2:]
    return text


def _records(frame) -> list[dict]:
    if frame is None:
        return []
    try:
        return frame.to_dict("records")
    except Exception:  # noqa: BLE001 - 非 DataFrame 按空处理
        return []


def _as_of() -> int:
    return int(time.time() * 1000)


def _limit(limit) -> int:
    try:
        return max(0, int(limit))
    except (TypeError, ValueError):
        return 20


def _yyyymmdd(value) -> str:
    if value is None:
        value = date_cls.today()
    if isinstance(value, datetime):
        value = value.date()
    if isinstance(value, date_cls):
        return value.strftime("%Y%m%d")
    text = str(value).strip().replace("-", "")
    if len(text) != 8 or not text.isdigit():
        raise ProviderError(
            f"invalid date: {value}", counts_for_breaker=False
        )
    return text


class AkshareProvider(Provider):
    """AkShare 数据源：支持行情、指数、板块与涨停池。"""

    name = "akshare"

    # ---- 个股行情 ----

    def get_quotes(self, codes: list[str]) -> dict[str, dict]:
        wanted = [
            str(code or "").strip()
            for code in codes or []
            if str(code or "").strip()
        ]
        if not wanted:
            return {}

        try:
            frame = _ak().stock_zh_a_spot_em()
        except ProviderError:
            raise
        except Exception as e:
            raise ProviderError(f"akshare spot failed: {e}") from e

        by_code: dict[str, dict] = {}
        for record in _records(frame):
            key = _normalize_code(record.get("代码"))
            if key and key not in by_code:
                by_code[key] = record

        as_of = _as_of()
        out: dict[str, dict] = {}
        for code in wanted:
            record = by_code.get(_normalize_code(code))
            if record is None:
                continue
            quote = _quote_from_record(record, code, as_of)
            if quote is not None:
                out[code] = quote
        return out

    # ---- 指数 ----

    def get_index_quotes(self) -> list[dict]:
        try:
            frame = _ak().stock_zh_index_spot_em(symbol="沪深重要指数")
        except ProviderError:
            raise
        except Exception as e:
            raise ProviderError(f"akshare index failed: {e}") from e

        as_of = _as_of()
        rows: list[dict] = []
        for record in _records(frame):
            code = _text(record.get("代码"))
            price = _to_float(record.get("最新价"))
            if not code or price is None:
                continue
            volume = _to_float(record.get("成交量"))
            rows.append(
                {
                    "code": code,
                    "name": _text(record.get("名称")),
                    "price": price,
                    "pre_close": _to_float(record.get("昨收")),
                    "open": _to_float(record.get("今开")),
                    "high": _to_float(record.get("最高")),
                    "low": _to_float(record.get("最低")),
                    "volume": (
                        None if volume is None else volume * _VOLUME_SCALE
                    ),
                    "amount": _to_float(record.get("成交额")),
                    "change_pct": _to_float(record.get("涨跌幅")),
                    "provider": self.name,
                    "as_of": as_of,
                }
            )
        return rows

    # ---- 行业板块 ----

    def get_sector_ranking(self, limit: int = 20) -> list[dict]:
        try:
            frame = _ak().stock_board_industry_name_em()
        except ProviderError:
            raise
        except Exception as e:
            raise ProviderError(f"akshare sector failed: {e}") from e

        rows: list[dict] = []
        for record in _records(frame):
            name = _text(record.get("板块名称")) or _text(record.get("名称"))
            if not name:
                continue
            rows.append(
                {
                    "code": _text(record.get("板块代码"))
                    or _text(record.get("代码")),
                    "name": name,
                    "price": _to_float(record.get("最新价")),
                    "change_pct": _to_float(record.get("涨跌幅")),
                    "turnover": _to_float(record.get("换手率")),
                    "leader": _text(record.get("领涨股票")),
                    "provider": self.name,
                }
            )

        rows.sort(
            key=lambda row: (
                row["change_pct"]
                if row["change_pct"] is not None
                else float("-inf")
            ),
            reverse=True,
        )
        return rows[: _limit(limit)]

    # ---- 涨停池 ----

    def get_limit_pool(self, date=None) -> list[dict]:
        day = _yyyymmdd(date)
        try:
            frame = _ak().stock_zt_pool_em(date=day)
        except ProviderError:
            raise
        except Exception as e:
            raise ProviderError(f"akshare limit pool failed: {e}") from e

        rows: list[dict] = []
        for record in _records(frame):
            code = _text(record.get("代码"))
            if not code:
                continue
            rows.append(
                {
                    "code": code,
                    "name": _text(record.get("名称")),
                    "price": _to_float(record.get("最新价")),
                    "change_pct": _to_float(record.get("涨跌幅")),
                    "amount": _to_float(record.get("成交额")),
                    "turnover_rate": _to_float(record.get("换手率")),
                    "seal_amount": _to_float(record.get("封板资金")),
                    "first_seal_time": _text(record.get("首次封板时间")),
                    "last_seal_time": _text(record.get("最后封板时间")),
                    "break_count": _to_float(record.get("炸板次数")),
                    "limit_up_stat": _text(record.get("涨停统计")),
                    "streak": _to_float(record.get("连板数")),
                    "industry": _text(record.get("所属行业")),
                    "provider": self.name,
                }
            )
        return rows


def _quote_from_record(record: dict, code: str, as_of: int) -> dict | None:
    """把 AkShare 快照行转成统一行情字典；缺现价时返回 ``None``。"""
    price = _to_float(record.get("最新价"))
    if price is None:
        return None
    pre_close = _to_float(record.get("昨收"))
    change_pct = _to_float(record.get("涨跌幅"))
    if change_pct is None and pre_close:
        change_pct = (price / pre_close - 1) * 100
    volume = _to_float(record.get("成交量"))
    return {
        "name": _text(record.get("名称")),
        "price": price,
        "pre_close": pre_close,
        "open": _to_float(record.get("今开")),
        "volume": None if volume is None else volume * _VOLUME_SCALE,
        "high": _to_float(record.get("最高")),
        "low": _to_float(record.get("最低")),
        "amount": _to_float(record.get("成交额")),
        "change_pct": change_pct,
        "code": code,
        "provider": "akshare",
        "as_of": as_of,
    }


__all__ = ["AkshareProvider"]
