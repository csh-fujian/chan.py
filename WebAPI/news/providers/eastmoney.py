# ruff: noqa: BLE001
"""东方财富公告采集：沪深京 A 股公告按日抓取。

列名以 AkShare ``stock_notice_report`` 实际输出为准
（``代码/名称/公告标题/公告类型/公告日期/网址``），同时兼容少量别名。
代码统一归一为 ``sz.000001`` / ``sh.600000``（前缀推断与
``WebAPI/data/providers/_batch.market_symbol`` 一致）。

所有 AkShare 调用都包在 ``try/except`` 中：依赖缺失、网络异常、响应结构
错误统一转 ``ProviderError``，由调用方按天隔离。
"""

from __future__ import annotations

import logging
import math
import re
from datetime import date as date_cls
from datetime import datetime, time

from ...data.base import ProviderError
from ...data.providers._batch import market_symbol

log = logging.getLogger("news.eastmoney")

SOURCE = "eastmoney"

# 列名别名（按顺序取第一个存在的列）；缺 code/title 视为结构错误。
_COLUMN_ALIASES = {
    "code": ("代码", "股票代码", "证券代码"),
    "name": ("名称", "股票名称", "证券简称"),
    "title": ("公告标题", "标题"),
    "type": ("公告类型", "类型"),
    "date": ("公告日期", "发布日期", "日期"),
    "url": ("网址", "链接", "URL", "url"),
    "summary": ("摘要", "公告摘要", "内容"),
}

_DOT_SUFFIX = re.compile(r"^(\d{6})\.(sh|sz|bj)$", re.IGNORECASE)


def _ak():
    """惰性导入 akshare；未安装时抛 ``ProviderError``。"""
    try:
        import akshare as ak
    except Exception as e:  # noqa: BLE001 - 依赖缺失统一转数据源错误
        raise ProviderError(f"akshare unavailable: {e}") from e
    return ak


def _text(value) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and math.isnan(value):
        return ""
    text = str(value).strip()
    if text.lower() in ("nan", "none", "null"):
        return ""
    return text


def normalize_code(raw) -> str:
    """异构代码 → ``<sh|sz>.<6位>``；无法归一返回空串。

    全包唯一实现（``news.context`` 直接复用）；北交所裸代码目前按 data 包
    规则推断为 ``sz.``（已知限制）。
    """
    text = _text(raw).lower()
    if not text:
        return ""
    # 000001.SZ → sz.000001（_batch.market_symbol 不处理点后缀，先反转）
    match = _DOT_SUFFIX.match(text)
    if match:
        text = f"{match.group(2)}.{match.group(1)}"
    symbol = market_symbol(text)
    body = symbol[2:] if len(symbol) > 2 else ""
    if symbol[:2] in ("sh", "sz", "bj") and len(body) == 6 and body.isdigit():
        return f"{symbol[:2]}.{body}"
    return ""


def _yyyymmdd(value) -> str:
    if value is None:
        value = date_cls.today()
    if isinstance(value, datetime):
        value = value.date()
    if isinstance(value, date_cls):
        return value.strftime("%Y%m%d")
    text = str(value).strip().replace("-", "").replace("/", "")
    if len(text) != 8 or not text.isdigit():
        raise ProviderError(f"invalid date: {value}", counts_for_breaker=False)
    return text


def _day_start(value, fallback: date_cls) -> datetime:
    """公告日期 → 当日 00:00（本地）；无法解析时回退抓取日。"""
    if isinstance(value, datetime):
        return value.replace(hour=0, minute=0, second=0, microsecond=0)
    if isinstance(value, date_cls):
        return datetime.combine(value, time.min)
    text = _text(value)[:10]
    for fmt in ("%Y-%m-%d", "%Y/%m/%d"):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    return datetime.combine(fallback, time.min)


def _pick(columns, key: str) -> str:
    for alias in _COLUMN_ALIASES[key]:
        if alias in columns:
            return alias
    return ""


def _filter_codes(codes) -> list[str] | None:
    """``None`` 表示不过滤；空列表表示明确的空集合（调用方应短路）。"""
    if codes is None:
        return None
    unique: list[str] = []
    for raw in codes:
        code = normalize_code(raw)
        if code and code not in unique:
            unique.append(code)
    return unique


def fetch_announcements(date: str, codes: list[str] | None = None) -> list[dict]:
    """抓取指定日期的东财公告，映射为新闻项。

    - ``date``：``YYYY-MM-DD`` / ``YYYYMMDD`` / ``date``；
    - ``codes`` 非空时只保留这些代码；显式空列表直接返回 ``[]``（不触网）；
    - 无代码/标题的行跳过；上游异常统一抛 ``ProviderError``。
    """
    api_date = _yyyymmdd(date)
    day = datetime.strptime(api_date, "%Y%m%d").date()
    wanted = _filter_codes(codes)
    if wanted is not None and not wanted:
        return []

    ak = _ak()
    try:
        frame = ak.stock_notice_report(symbol="全部", date=api_date)
    except ProviderError:
        raise
    except (KeyError, IndexError) as e:
        # AkShare 在无数据日（如周末）返回空表后按列名取值会抛
        # ``KeyError('代码')`` / ``IndexError``；这表示当日无公告，不是来源故障。
        log.info("东财公告当日无数据 %s: %s", api_date, type(e).__name__)
        return []
    except Exception as e:  # noqa: BLE001 - 网络/上游错误统一转数据源错误
        raise ProviderError(f"eastmoney notices failed: {e}") from e

    columns = getattr(frame, "columns", None)
    if columns is None:
        raise ProviderError("eastmoney notices returned no frame")
    try:
        records = frame.to_dict("records")
    except Exception as e:  # noqa: BLE001 - 非 DataFrame 结构错误
        raise ProviderError(f"eastmoney notices invalid frame: {e}") from e
    if not records:
        return []

    code_col = _pick(columns, "code")
    title_col = _pick(columns, "title")
    if not code_col or not title_col:
        raise ProviderError(
            "eastmoney notices missing columns: 代码/公告标题"
        )
    date_col = _pick(columns, "date")
    url_col = _pick(columns, "url")
    summary_col = _pick(columns, "summary")

    wanted_set = set(wanted) if wanted is not None else None
    items: list[dict] = []
    for record in records:
        code = normalize_code(record.get(code_col))
        title = _text(record.get(title_col))
        if not code or not title:
            continue
        if wanted_set is not None and code not in wanted_set:
            continue
        summary = _text(record.get(summary_col)) if summary_col else ""
        items.append(
            {
                "source": SOURCE,
                "market": "cn",
                "code": code,
                "title": title,
                "url": _text(record.get(url_col)) if url_col else "",
                "published_at": _day_start(
                    record.get(date_col) if date_col else None, day
                ),
                "summary": summary or title,
                "raw": dict(record),
            }
        )
    return items


__all__ = ["SOURCE", "fetch_announcements", "normalize_code"]
