# -*- coding: utf-8 -*-
"""价格条件预警工具：企微对话里创建/查看/停用/删除自己的穿越规则。

owner_user_id 只取 runner 服务端注入的 user_id；LLM 无法指定所有者。
所有工具返回中文文本（runner 会 str() 后交给模型），失败不虚构规则编号。
"""

from __future__ import annotations

import logging
import math
from typing import Any, Optional

from ...alerts import alert_store, indicators
from ...alerts.quotes import fetch_quotes
from ...chan_watch import service as watch_service

log = logging.getLogger("agents.tools.alert")

_ERROR_TEXT = "预警规则暂时操作不了，请稍后再试。"
_PERMISSION_TEXT = "无法识别当前用户，请重新发送消息后再试。"


def _as_float(value: Any) -> Optional[float]:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    return number


def _as_nonneg_int(value: Any, default: int = 0) -> Optional[int]:
    if value is None or value == "":
        return default
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    if number < 0:
        return None
    return number


def _direction(value: str) -> Optional[str]:
    raw = str(value or "").strip().lower()
    if raw in ("below", "down", "下破", "跌破", "下穿"):
        return "price_cross_below"
    if raw in ("above", "up", "上破", "突破", "上穿"):
        return "price_cross_above"
    return None


def _fmt_threshold(value: Any) -> str:
    number = _as_float(value)
    return f"{number:.2f}" if number is not None else "—"


def _rule_owner(rule: dict) -> Optional[int]:
    try:
        return int(rule.get("owner_user_id"))
    except (TypeError, ValueError):
        return None


def _own_rule(rule_id: Any, user_id: int) -> Optional[dict]:
    """读取当前用户的规则；不存在或属于他人统一返回 None（不泄漏存在性）。"""
    try:
        rid = int(rule_id)
    except (TypeError, ValueError):
        return None
    rule = alert_store.get_rule(rid)
    if not rule or _rule_owner(rule) != int(user_id):
        return None
    return rule


def create_price_alert(
    code: str,
    direction: str,
    threshold: Any,
    name: str = "",
    cooldown_minutes: Any = 0,
    max_triggers_per_day: Any = 0,
    user_id: Optional[int] = None,
) -> str:
    """创建一条属于当前用户的价格穿越提醒（只通知，不下单）。"""
    if user_id is None:
        return _PERMISSION_TEXT
    rule_type = _direction(direction)
    if rule_type is None:
        return "提醒方向只能是 below（跌破）或 above（突破）。"
    value = _as_float(threshold)
    if value is None or value <= 0:
        return "价格阈值必须为正数。"

    resolved = watch_service.resolve_target_strict(str(code or ""))
    if not resolved.get("ok"):
        candidates = resolved.get("candidates") or []
        if candidates:
            hint = "、".join(
                f"{c.get('name', '')}（{c.get('code', '')}）"
                for c in candidates
                if c.get("code")
            )
            return f"{resolved.get('error')}\n候选：{hint}"
        return str(resolved.get("error") or f"未找到标的「{code}」")

    target = resolved["target"]
    target_code = str(target["code"])
    target_name = str(target.get("name") or target_code)
    cooldown = _as_nonneg_int(cooldown_minutes, 0)
    cap = _as_nonneg_int(max_triggers_per_day, 0)
    if cooldown is None or cap is None:
        return "冷却分钟数与单日上限必须是非负整数。"

    verb = "下破" if rule_type == "price_cross_below" else "上破"
    rule_name = (name or "").strip() or f"{target_name} {verb} {value:.2f}"
    try:
        rule = alert_store.create_rule(
            {
                "name": rule_name,
                "owner_user_id": int(user_id),
                "market": "cn",
                "code": target_code,
                "codes": [target_code],
                "kl_type": "K_DAY",
                "rule_type": rule_type,
                "params": {"threshold": value},
                "enabled": True,
                "cooldown_minutes": cooldown,
                "max_triggers_per_day": cap,
            }
        )
    except Exception:  # noqa: BLE001
        log.exception("create_price_alert 创建失败 code=%s", target_code)
        return _ERROR_TEXT
    if not rule or not rule.get("id"):
        return "创建价格提醒失败：预警规则存储暂不可用，规则未创建。"

    quote = None
    try:
        quote = fetch_quotes([target_code]).get(target_code)
    except Exception:  # noqa: BLE001
        log.warning("create_price_alert 取当前价失败 code=%s", target_code)
    price = _as_float((quote or {}).get("price"))
    if price is None:
        price_line = "- 当前价：暂时取不到（不影响规则生效）"
    else:
        side = indicators.price_side(price, value, rule_type)
        already = (rule_type == "price_cross_below" and side == "below") or (
            rule_type == "price_cross_above" and side == "above"
        )
        if already:
            price_line = (
                f"- 当前价：{price:.2f}（已在阈值{'下方' if rule_type == 'price_cross_below' else '上方'}，"
                "首次只建立基线；需先回到另一侧后再次穿越才会提醒）"
            )
        else:
            price_line = (
                f"- 当前价：{price:.2f}（在阈值"
                f"{'上方' if side == 'above' else '下方'}）"
            )
    return "\n".join(
        [
            f"已创建价格提醒 #{rule['id']}",
            f"- 标的：{target_name}（{target_code}）",
            f"- 条件：{rule.get('condition') or f'价格{verb} {_fmt_threshold(value)}'}",
            price_line,
            "- 生效：交易时段约每 60 秒评估；只在穿越时触发（首次观察仅建立基线）",
            "- 触发后通过企微通知你；这是提醒，不会自动下单",
        ]
    )


def list_my_alerts(user_id: Optional[int] = None) -> str:
    """列出当前用户自己的价格提醒（不返回他人规则）。"""
    if user_id is None:
        return _PERMISSION_TEXT
    try:
        rules = alert_store.list_rules(owner_user_id=int(user_id), is_admin=False) or []
    except Exception:  # noqa: BLE001
        log.exception("list_my_alerts 失败 user=%s", user_id)
        return _ERROR_TEXT
    if not rules:
        try:
            if not alert_store.is_available():
                return "预警规则存储暂不可用，请稍后再试。"
        except Exception:  # noqa: BLE001
            pass
        return "你还没有设置价格提醒。"
    lines = [f"你当前有 {len(rules)} 条价格提醒："]
    for rule in rules[:30]:
        code = str(rule.get("code") or "")
        name = str(rule.get("stock_name") or code)
        state = "启用" if rule.get("enabled") else "停用"
        lines.append(
            f"- #{rule.get('id')} {name}（{code}） {rule.get('condition') or rule.get('rule_type')} [{state}]"
        )
    if len(rules) > 30:
        lines.append(f"……其余 {len(rules) - 30} 条未列出")
    return "\n".join(lines)


def delete_alert(rule_id: Any, user_id: Optional[int] = None) -> str:
    """删除当前用户自己的一条价格提醒；他人规则按未找到处理。"""
    if user_id is None:
        return _PERMISSION_TEXT
    rule = _own_rule(rule_id, int(user_id))
    if rule is None:
        return f"未找到规则 #{rule_id}。"
    try:
        deleted = alert_store.delete_rule(int(rule["id"]))
    except Exception:  # noqa: BLE001
        log.exception("delete_alert 失败 rule=%s", rule_id)
        return _ERROR_TEXT
    if not deleted:
        return f"删除规则 #{rule_id} 失败，请稍后再试。"
    return f"已删除价格提醒 #{rule_id}。"


def set_alert_enabled(
    rule_id: Any, enabled: bool, user_id: Optional[int] = None
) -> str:
    """启用/停用当前用户自己的一条价格提醒。"""
    if user_id is None:
        return _PERMISSION_TEXT
    rule = _own_rule(rule_id, int(user_id))
    if rule is None:
        return f"未找到规则 #{rule_id}。"
    try:
        updated = alert_store.update_rule(
            int(rule["id"]), {"enabled": bool(enabled)}
        )
    except Exception:  # noqa: BLE001
        log.exception("set_alert_enabled 失败 rule=%s", rule_id)
        return _ERROR_TEXT
    if not updated:
        return f"更新规则 #{rule_id} 失败，请稍后再试。"
    return f"价格提醒 #{rule_id} 已{'启用' if enabled else '停用'}。"
