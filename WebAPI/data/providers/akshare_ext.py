"""AkShare 行情提供者：个股快照、指数、行业板块与涨停池。

AkShare 惰性导入（``import akshare`` 放在方法内），因此导入 ``WebAPI.data``
不要求安装 akshare。所有 AkShare 调用都包在 ``try/except`` 中，失败统一抛
``ProviderError``，由管理器回退到下一个源。

**单位**：AkShare ``成交量`` 为「手」→ ×100 转为股；``成交额`` 已是元。
列名以 AkShare 实际输出为准（代码/名称/最新价/昨收/今开/最高/最低/成交量/
成交额/涨跌幅）。

**多市场**：``get_quotes`` 按市场分组——A 股走 ``stock_zh_a_spot_em``（成交量
手→股），港股走 ``stock_hk_spot_em``、美股走 ``stock_us_spot_em``（成交量已是
股，不再换算），行情字典新增 ``currency``（CNY/HKD/USD）。港美报价由
``HK_US_QUOTE_ENABLED`` 控制（默认开启）；港美源异常只影响该市场，A 股源在
仅请求 A 股时仍按原语义上抛 ``ProviderError``。
"""

from __future__ import annotations

import logging
import math
import os
import time
from datetime import date as date_cls
from datetime import datetime

from ..base import Provider, ProviderError
from ... import markets
from ...review import breadth

log = logging.getLogger("data.akshare")

_VOLUME_SCALE = 100

# 港股/美股报价总开关：默认开启；设为 0/false/off/no 时关闭。
_HK_US_OFF_VALUES = {"0", "false", "off", "no"}


def _env_flag(name: str, default: bool = True) -> bool:
    """读取布尔环境变量；仅显式的 0/false/off/no 视为关闭。"""
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() not in _HK_US_OFF_VALUES


HK_US_QUOTE_ENABLED = _env_flag("HK_US_QUOTE_ENABLED", True)

# 全市场快照列名（AkShare 偶有改名的防御性别名）。
_PRICE_COLUMNS = ("最新价", "现价", "price")
_CHANGE_PCT_COLUMNS = ("涨跌幅", "涨跌幅度", "change_pct")
_AMOUNT_COLUMNS = ("成交额", "成交金额", "amount")

# 各市场快照列名 → 统一行情字段（现价/名称三市场一致，其余列名不同）。
_CN_FIELDS = {
    "pre_close": "昨收",
    "open": "今开",
    "high": "最高",
    "low": "最低",
    "volume": "成交量",
    "amount": "成交额",
    "change_pct": "涨跌幅",
}
_HK_FIELDS = dict(_CN_FIELDS)
_US_FIELDS = {
    "pre_close": "昨收价",
    "open": "开盘价",
    "high": "最高价",
    "low": "最低价",
    "volume": "成交量",
    "amount": "成交额",
    "change_pct": "涨跌幅",
}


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


def _frame_records(
    frame,
    required: tuple[str, ...],
    api: str,
    any_of: tuple[str, ...] = (),
) -> list[dict]:
    """校验 AkShare DataFrame 结构并转为记录列表。

    - ``None`` / 非 DataFrame / 无列：结构错误（参与熔断）；
    - 零行：正常空结果（软失败，由管理器不计数），直接返回 ``[]``；
    - 有行但缺必需列：结构错误（参与熔断）。
    """
    if frame is None:
        raise ProviderError(f"akshare {api} returned no frame")
    columns = getattr(frame, "columns", None)
    if columns is None:
        raise ProviderError(f"akshare {api} frame has no columns")
    try:
        records = frame.to_dict("records")
    except Exception as e:  # noqa: BLE001 - 非 DataFrame 结构错误
        raise ProviderError(f"akshare {api} invalid frame: {e}") from e
    if not records:
        return []
    missing = [name for name in required if name not in columns]
    if any_of and not any(name in columns for name in any_of):
        missing.append("|".join(any_of))
    if missing:
        raise ProviderError(f"akshare {api} missing columns: {missing}")
    return records


def _as_of() -> int:
    return int(time.time() * 1000)


def _pick_column(columns, aliases: tuple[str, ...]) -> str | None:
    """按别名顺序返回第一个存在的列名；都不存在返回 None。"""
    available = set(columns or ())
    for name in aliases:
        if name in available:
            return name
    return None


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
    markets = {"cn", "hk", "us"}

    # ---- 个股行情 ----

    def get_quotes(self, codes: list[str]) -> dict[str, dict]:
        """按市场分组取行情：A 股 / 港股 / 美股互不影响。

        港美源异常只在本地记录日志并返回该市场的已有结果；只请求 A 股时
        保持原有语义（源失败上抛 ``ProviderError``，由管理器回退/熔断）。
        """
        wanted = [
            str(code or "").strip()
            for code in codes or []
            if str(code or "").strip()
        ]
        if not wanted:
            return {}

        cn_codes: list[str] = []
        hk_codes: list[str] = []
        us_codes: list[str] = []
        for code in wanted:
            market = markets.detect_market(code)
            if market == "hk":
                hk_codes.append(code)
            elif market == "us":
                us_codes.append(code)
            else:
                cn_codes.append(code)

        out: dict[str, dict] = {}
        try:
            if cn_codes:
                out.update(self._get_cn_quotes(cn_codes))
        except Exception as e:  # noqa: BLE001 - 按市场隔离，见方法说明
            if not hk_codes and not us_codes:
                raise
            log.warning("akshare A 股行情失败（仅返回港美行情）: %s", e)

        if HK_US_QUOTE_ENABLED:
            if hk_codes:
                try:
                    out.update(self._get_hk_quotes(hk_codes))
                except Exception as e:  # noqa: BLE001 - 单市场失败不影响其它市场
                    log.warning("akshare 港股行情失败（已忽略）: %s", e)
            if us_codes:
                try:
                    out.update(self._get_us_quotes(us_codes))
                except Exception as e:  # noqa: BLE001 - 单市场失败不影响其它市场
                    log.warning("akshare 美股行情失败（已忽略）: %s", e)
        return out

    def _get_cn_quotes(self, codes: list[str]) -> dict[str, dict]:
        """A 股快照：沿用原路径与单位（成交量手 → 股）。"""
        try:
            frame = _ak().stock_zh_a_spot_em()
        except ProviderError:
            raise
        except Exception as e:
            raise ProviderError(f"akshare spot failed: {e}") from e

        records = _frame_records(frame, ("代码", "最新价"), "spot")
        by_code: dict[str, dict] = {}
        for record in records:
            key = _normalize_code(record.get("代码"))
            if key and key not in by_code:
                by_code[key] = record

        as_of = _as_of()
        out: dict[str, dict] = {}
        for code in codes:
            record = by_code.get(_normalize_code(code))
            if record is None:
                continue
            quote = _quote_from_record(
                record, code, as_of, currency=markets.currency("cn")
            )
            if quote is not None:
                out[code] = quote
        return out

    def _get_hk_quotes(self, codes: list[str]) -> dict[str, dict]:
        """港股快照：``代码`` 为 5 位数字，成交量已是股、金额为港元。"""
        try:
            frame = _ak().stock_hk_spot_em()
        except ProviderError:
            raise
        except Exception as e:
            raise ProviderError(f"akshare hk spot failed: {e}") from e

        records = _frame_records(frame, ("代码", "最新价"), "hk spot")
        by_code: dict[str, dict] = {}
        for record in records:
            key = markets.normalize_code(record.get("代码"), "hk")
            if key and key not in by_code:
                by_code[key] = record

        as_of = _as_of()
        out: dict[str, dict] = {}
        for code in codes:
            record = by_code.get(markets.normalize_code(code))
            if record is None:
                continue
            quote = _quote_from_record(
                record,
                code,
                as_of,
                currency=markets.currency("hk"),
                fields=_HK_FIELDS,
                volume_scale=1,
            )
            if quote is not None:
                out[code] = quote
        return out

    def _get_us_quotes(self, codes: list[str]) -> dict[str, dict]:
        """美股快照：``代码`` 形如 ``105.MSFT``，取最后一个点后的简称。"""
        try:
            frame = _ak().stock_us_spot_em()
        except ProviderError:
            raise
        except Exception as e:
            raise ProviderError(f"akshare us spot failed: {e}") from e

        records = _frame_records(frame, ("代码", "最新价"), "us spot")
        by_code: dict[str, dict] = {}
        for record in records:
            raw = str(record.get("代码") or "").strip()
            if not raw:
                continue
            ticker = raw.rsplit(".", 1)[-1]
            key = markets.normalize_code(ticker, "us")
            if key and key not in by_code:
                by_code[key] = record

        as_of = _as_of()
        out: dict[str, dict] = {}
        for code in codes:
            record = by_code.get(markets.normalize_code(code))
            if record is None:
                continue
            quote = _quote_from_record(
                record,
                code,
                as_of,
                currency=markets.currency("us"),
                fields=_US_FIELDS,
                volume_scale=1,
            )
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

        records = _frame_records(frame, ("代码", "最新价"), "index")
        as_of = _as_of()
        rows: list[dict] = []
        for record in records:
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

        records = _frame_records(
            frame,
            ("涨跌幅",),
            "sector",
            any_of=("板块名称", "名称"),
        )
        rows: list[dict] = []
        for record in records:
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

        records = _frame_records(frame, ("代码",), "limit pool")
        rows: list[dict] = []
        for record in records:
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

    # ---- 市场广度 ----

    def get_breadth(self) -> dict:
        """取全市场快照并计算广度；上游异常/缺列抛 ``ProviderError``。"""
        try:
            frame = _ak().stock_zh_a_spot_em()
        except ProviderError:
            raise
        except Exception as e:
            raise ProviderError(f"akshare spot failed: {e}") from e

        records = _frame_records(frame, (), "spot")
        columns = getattr(frame, "columns", ())
        change_col = _pick_column(columns, _CHANGE_PCT_COLUMNS)
        if change_col is None:
            raise ProviderError("akshare spot missing columns: ['涨跌幅']")
        if not records:
            return breadth.compute([])

        price_col = _pick_column(columns, _PRICE_COLUMNS)
        amount_col = _pick_column(columns, _AMOUNT_COLUMNS)
        rows: list[dict] = []
        for record in records:
            if price_col is not None:
                price = _to_float(record.get(price_col))
                # 停牌/未开盘的 0 价与缺失现价不是有效样本。
                if price is None or price <= 0:
                    continue
            rows.append(
                {
                    "change_pct": _to_float(record.get(change_col)),
                    "amount": (
                        _to_float(record.get(amount_col))
                        if amount_col is not None
                        else None
                    ),
                }
            )
        return breadth.compute(rows)


def _quote_from_record(
    record: dict,
    code: str,
    as_of: int,
    *,
    currency: str = "CNY",
    fields: dict[str, str] | None = None,
    volume_scale: int = _VOLUME_SCALE,
) -> dict | None:
    """把 AkShare 快照行转成统一行情字典；缺现价或现价≤0 时返回 ``None``。"""
    columns = fields or _CN_FIELDS
    price = _to_float(record.get("最新价"))
    # 停牌/未开盘/无成交时快照常给 0：不是有效行情，整条丢弃。
    if price is None or price <= 0:
        return None
    pre_close = _to_float(record.get(columns["pre_close"]))
    change_pct = _to_float(record.get(columns["change_pct"]))
    if change_pct is None and pre_close:
        change_pct = (price / pre_close - 1) * 100
    volume = _to_float(record.get(columns["volume"]))
    return {
        "name": _text(record.get("名称")),
        "price": price,
        "pre_close": pre_close,
        "open": _to_float(record.get(columns["open"])),
        "volume": None if volume is None else volume * volume_scale,
        "high": _to_float(record.get(columns["high"])),
        "low": _to_float(record.get(columns["low"])),
        "amount": _to_float(record.get(columns["amount"])),
        "change_pct": change_pct,
        "code": code,
        "currency": currency,
        "provider": "akshare",
        "as_of": as_of,
    }


__all__ = ["AkshareProvider", "HK_US_QUOTE_ENABLED"]
