# -*- coding: utf-8 -*-
"""缠论走势监测业务服务：名称/代码解析与绑定/解绑/列表管理。"""

from __future__ import annotations

import re
from typing import Any, Optional

from ChanAnalyse.Common.func_util import is_index_code

from .. import stock_store
from . import watch_store

# 常见指数别名，保障在离线/无前缀查询时也能精准匹配
_INDEX_ALIASES: dict[str, tuple[str, str]] = {
    "上证指数": ("sh.000001", "上证指数"),
    "上证": ("sh.000001", "上证指数"),
    "大盘": ("sh.000001", "上证指数"),
    "sh.000001": ("sh.000001", "上证指数"),
    "创业板指": ("sz.399006", "创业板指"),
    "创业板": ("sz.399006", "创业板指"),
    "sz.399006": ("sz.399006", "创业板指"),
    "科创50": ("sh.000688", "科创50"),
    "sh.000688": ("sh.000688", "科创50"),
    "深证成指": ("sz.399001", "深证成指"),
    "sz.399001": ("sz.399001", "深证成指"),
    "沪深300": ("sh.000300", "沪深300"),
    "sh.000300": ("sh.000300", "沪深300"),
    "中证500": ("sh.000905", "中证500"),
    "sh.000905": ("sh.000905", "中证500"),
}

_FULL_CODE_RE = re.compile(r"^(sh|sz|bj)\.(\d{6})$", re.IGNORECASE)
_SIX_DIGITS_RE = re.compile(r"^(\d{6})$")


def _infer_prefix_code(digits: str) -> str:
    if digits.startswith(("5", "6", "9")):
        return f"sh.{digits}"
    if digits.startswith(("4", "8")):
        return f"bj.{digits}"
    return f"sz.{digits}"


def resolve_target(query: str) -> Optional[dict[str, str]]:
    """把标的名称或代码解析为 ``{code, name, target_type}``。"""
    text = (query or "").strip()
    if not text:
        return None

    alias = _INDEX_ALIASES.get(text.lower()) or _INDEX_ALIASES.get(text)
    if alias is not None:
        return {"code": alias[0], "name": alias[1], "target_type": "index"}

    full = _FULL_CODE_RE.match(text)
    if full:
        code = f"{full.group(1).lower()}.{full.group(2)}"
        info = None
        try:
            info = stock_store.get_stock(code)
        except Exception:  # noqa: BLE001
            info = None
        name = (info or {}).get("name") or code
        ttype = "index" if is_index_code(code) else "stock"
        return {"code": code, "name": name, "target_type": ttype}

    # 按 stock 表模糊查（先精确匹配名称，再退化取首条）
    try:
        res = stock_store.list_stocks(q=text, page=1, page_size=10)
        items = res.get("items") or []
        for item in items:
            if (item.get("name") or "").strip() == text or item.get("code") == text:
                code = item["code"]
                return {
                    "code": code,
                    "name": item.get("name") or code,
                    "target_type": "index" if is_index_code(code) else "stock",
                }
        if items:
            first = items[0]
            code = first["code"]
            return {
                "code": code,
                "name": first.get("name") or code,
                "target_type": "index" if is_index_code(code) else "stock",
            }
    except Exception:  # noqa: BLE001
        pass

    digits = _SIX_DIGITS_RE.match(text)
    if digits:
        code = _infer_prefix_code(digits.group(1))
        return {
            "code": code,
            "name": code,
            "target_type": "index" if is_index_code(code) else "stock",
        }
    return None


_SPLIT_RE = re.compile(r"[，,、；;\n\r|/]+|\s+(?:和|与|及|以及)\s+|\s+")


def split_targets(raw: str) -> list[str]:
    """把批量标的字符串（支持逗号/顿号/分号/空白/和与等分隔）拆分为去重有序列表。"""
    text = (raw or "").strip()
    if not text:
        return []
    tokens: list[str] = []
    seen: set[str] = set()
    for part in _SPLIT_RE.split(text):
        item = part.strip(" \t\r\n「」【】\"'()（）")
        if not item:
            continue
        key = item.lower()
        if key not in seen:
            seen.add(key)
            tokens.append(item)
    return tokens


def bind_target(
    user_id: int,
    query: str,
    periods: Optional[list[str]] = None,
) -> dict[str, Any]:
    """为指定用户绑定个股或指数的缠论监测。"""
    target = resolve_target(query)
    if target is None:
        return {"ok": False, "error": f"未找到标的「{query}」，请提供准确股票名称或 6 位代码。"}

    watch_store.ensure_default_indices(user_id)
    sub = watch_store.upsert_subscription(
        user_id=int(user_id),
        code=target["code"],
        name=target["name"],
        target_type=target["target_type"],
        periods=periods,
        enabled=True,
    )
    return {"ok": True, "subscription": sub}


def bind_targets(
    user_id: int,
    raw: str,
    periods: Optional[list[str]] = None,
) -> dict[str, Any]:
    """批量绑定多个标的的盘中缠论监测，支持部分成功。"""
    tokens = split_targets(raw)
    if not tokens:
        return {
            "ok": False,
            "succeeded": [],
            "failed": [],
            "error": "请提供至少一个股票名称或 6 位代码。",
        }
    watch_store.ensure_default_indices(user_id)
    succeeded: list[dict[str, Any]] = []
    failed: list[dict[str, str]] = []
    for token in tokens:
        res = bind_target(user_id, token, periods=periods)
        if res.get("ok"):
            succeeded.append(res["subscription"])
        else:
            failed.append({"query": token, "error": str(res.get("error") or "未找到标的")})
    return {
        "ok": len(succeeded) > 0,
        "succeeded": succeeded,
        "failed": failed,
    }


def unbind_target(user_id: int, query: str) -> dict[str, Any]:
    """解绑指定用户的标的监测。"""
    target = resolve_target(query)
    code = target["code"] if target else (query or "").strip().lower()
    name = target["name"] if target else code
    ok = watch_store.disable_subscription(int(user_id), code)
    if not ok:
        return {
            "ok": False,
            "code": code,
            "name": name,
            "error": f"未在你的缠论监测列表中找到 {name}（{code}）。",
        }
    return {"ok": True, "code": code, "name": name}


def unbind_targets(user_id: int, raw: str) -> dict[str, Any]:
    """批量解绑多个标的的盘中缠论监测，支持部分成功。"""
    tokens = split_targets(raw)
    if not tokens:
        return {
            "ok": False,
            "succeeded": [],
            "failed": [],
            "error": "请提供至少一个要解绑的股票名称或 6 位代码。",
        }
    succeeded: list[dict[str, Any]] = []
    failed: list[dict[str, str]] = []
    for token in tokens:
        res = unbind_target(user_id, token)
        if res.get("ok"):
            succeeded.append({"code": res["code"], "name": res["name"]})
        else:
            failed.append({"query": token, "error": str(res.get("error") or "未在监测列表中")})
    return {
        "ok": len(succeeded) > 0,
        "succeeded": succeeded,
        "failed": failed,
    }
    return {"ok": True, "code": code, "name": name}


def list_targets(user_id: int) -> dict[str, Any]:
    """列出用户当前启用的缠论监测标的（自动补齐默认三大指数）。"""
    subs = watch_store.ensure_default_indices(int(user_id))
    return {"ok": True, "count": len(subs), "items": subs}
