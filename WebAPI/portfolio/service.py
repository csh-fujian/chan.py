"""组合业务服务：成交校验、持仓重算与实时估值。

职责边界：
- 成交写入前先「模拟」：读取完整账本 + 新成交后跑 :func:`positions.rebuild`，
  卖出超量在写库前抛 ``ValueError``（路由 422），保证无任何部分写入；
- 写入成功后重算并整体覆盖持仓表；重算失败时补偿删除刚插入的成交；
- 估值只读，行情缺失按序回退：实时行情 → DuckDB 最新收盘 → 无价格（跳过市值）。

单位：数量股、价格/金额元；持仓表的 ``avg_cost`` 为移动加权平均（买入含费）。
时间对外为 ``YYYY-MM-DD``。所有函数为同步阻塞实现，路由统一用
``asyncio.to_thread`` 调用。
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
from datetime import date, datetime

from .. import stock_store
from ..data import get_manager
from ..news.context import normalize_code
from . import import_csv, portfolio_store, positions

log = logging.getLogger("portfolio.service")

_SIDES = ("buy", "sell")
_QTY_EPS = 1e-9
_DATE_FORMATS = ("%Y-%m-%d", "%Y/%m/%d")


# ---- 参数校验 ----

def _finite_float(value, field: str, *, positive: bool = False) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field} 必须是数字") from exc
    if not math.isfinite(number):
        raise ValueError(f"{field} 必须是有限数字")
    if positive and number <= 0:
        raise ValueError(f"{field} 必须大于 0")
    return number


def _trade_date(value, field: str = "traded_at") -> str:
    """成交日归一为 ``YYYY-MM-DD``；非法日期抛 ``ValueError``。"""
    if isinstance(value, (date, datetime)):  # datetime 是 date 子类
        return value.strftime("%Y-%m-%d")
    text = str(value or "").strip()
    if not text:
        raise ValueError(f"{field} 不能为空")
    text = text[:10]
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(text, fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    raise ValueError(f"{field} 非法：{value}")


def _validate_trade(payload: dict) -> dict:
    """校验并归一一条新成交；返回可直接传给 ``portfolio_store.add_trade`` 的字典。"""
    if not isinstance(payload, dict):
        raise ValueError("成交参数必须是对象")

    side = str(payload.get("side") or "").strip().lower()
    if side not in _SIDES:
        raise ValueError("side 必须是 buy 或 sell")

    code = normalize_code(payload.get("code"))
    if not code:
        raise ValueError("code 非法，无法归一为 sh./sz./bj. + 6 位")

    # 先按落库精度（4 位）取整，再要求 > 0：0.00004 这类小数取整后为 0，
    # 必须拒绝，避免写入零数量/零价格成交。
    qty = round(_finite_float(payload.get("qty"), "qty"), 4)
    if qty <= 0:
        raise ValueError("qty 必须大于 0")
    price = round(_finite_float(payload.get("price"), "price"), 4)
    if price <= 0:
        raise ValueError("price 必须大于 0")
    fee = round(_finite_float(payload.get("fee", 0) or 0, "fee"), 2)
    if fee < 0:
        raise ValueError("fee 不能为负")

    signal_event_id = payload.get("signal_event_id")
    if signal_event_id in (None, ""):
        signal_event_id = None
    else:
        try:
            signal_event_id = int(signal_event_id)
        except (TypeError, ValueError) as exc:
            raise ValueError("signal_event_id 必须是整数") from exc

    return {
        "code": code,
        "side": side,
        "qty": qty,
        "price": price,
        "fee": fee,
        "traded_at": _trade_date(payload.get("traded_at")),
        "signal_event_id": signal_event_id,
        "note": str(payload.get("note") or ""),
    }


def _limit(value, default: int = 500, maximum: int = 2000) -> int:
    """``limit`` 容错：非数字回退默认值，小于 1 按 1，大于上限截断。"""
    try:
        number = int(value)
    except (TypeError, ValueError):
        number = int(default)
    return max(1, min(number, maximum))


def _next_trade_id(trades: list[dict]) -> int:
    ids = [0]
    for trade in trades:
        try:
            ids.append(int(trade.get("id") or 0))
        except (TypeError, ValueError):
            continue
    return max(ids) + 1


# ---- 账户 ----

def list_accounts() -> list[dict]:
    return portfolio_store.list_accounts()


def get_account(account_id: int) -> dict | None:
    return portfolio_store.get_account(account_id)


def create_account(payload: dict) -> dict:
    if not isinstance(payload, dict):
        raise ValueError("账户参数必须是对象")
    name = str(payload.get("name") or "").strip()
    if not name:
        raise ValueError("name 不能为空")
    initial_cash = _finite_float(payload.get("initial_cash", 0) or 0, "initial_cash")
    return portfolio_store.create_account(
        name,
        market=str(payload.get("market") or "cn"),
        base_currency=str(payload.get("base_currency") or "CNY"),
        initial_cash=initial_cash,
    )


def update_account(account_id: int, patch: dict) -> dict | None:
    if not isinstance(patch, dict):
        raise ValueError("账户参数必须是对象")
    if "name" in patch and not str(patch.get("name") or "").strip():
        raise ValueError("name 不能为空")
    if "initial_cash" in patch:
        patch = {
            **patch,
            "initial_cash": _finite_float(
                patch.get("initial_cash") or 0, "initial_cash"
            ),
        }
    return portfolio_store.update_account(account_id, patch)


def delete_account(account_id: int) -> bool:
    return portfolio_store.delete_account(account_id)


# ---- 现金 ----

def list_cash(account_id: int) -> list[dict]:
    return portfolio_store.list_cash(account_id)


def add_cash(account_id: int, payload: dict) -> dict:
    if not isinstance(payload, dict):
        raise ValueError("资金参数必须是对象")
    amount = round(_finite_float(payload.get("amount"), "amount"), 2)
    return portfolio_store.add_cash(
        account_id,
        amount,
        _trade_date(payload.get("occurred_at"), field="occurred_at"),
        note=str(payload.get("note") or ""),
    )


# ---- 成交 ----

def list_trades(account_id: int, limit: int = 500) -> list[dict]:
    """成交列表（只读接口，按交易日、id 升序，最多 ``limit`` 条）。

    返回扁平数组以保持既有接口向后兼容。``limit`` 默认 500、上限 2000
    （非数字回退默认值，超出上限截断），避免长账本一次性全量下发；
    持仓重算等写路径不走这里，始终读取完整账本。
    """
    return portfolio_store.list_trades(
        account_id, limit=_limit(limit, default=500, maximum=2000)
    )


def add_trade(account_id: int, payload: dict) -> dict:
    """校验 → 模拟 → 插入成交 + 现金流水 + 重算持仓（单事务）。

    卖出超量在插入前 ``ValueError``；插入、配对现金流水与持仓覆盖由
    ``portfolio_store.add_trade`` 在同一事务内完成，任一步失败整体回滚，
    无需补偿删除。账本读取走严格模式：读取失败抛 ``StoreUnavailable``
    （路由 503），绝不能在空账本上通过模拟后覆盖持仓。
    """
    trade = _validate_trade(payload)

    existing = portfolio_store.list_all_trades_strict(account_id)
    simulated = [*existing, {**trade, "id": _next_trade_id(existing)}]
    positions.rebuild(account_id, simulated)  # 超量卖出在此抛 ValueError

    return portfolio_store.add_trade(
        account_id,
        **trade,
        positions_builder=lambda saved: positions.rebuild(
            account_id, [*existing, saved]
        ),
    )


def delete_trade(trade_id: int) -> bool:
    """删除成交并冲销现金流水，再按剩余账本重算持仓；不存在返回 False。"""
    trade = portfolio_store.get_trade(trade_id)
    if trade is None:
        return False
    deleted = portfolio_store.delete_trade(trade_id)
    if deleted:
        rebuild_positions(trade["account_id"])
    return deleted


# ---- CSV 批量导入 ----

_MAX_IMPORT_ROWS = 1000


def _apply_trade_state(state: dict[str, dict[str, float]], trade: dict) -> bool:
    """按 ``positions.rebuild`` 的同一规则推进一笔成交；超卖返回 False。

    只维护 ``qty`` / ``avg_cost``；用于导入前的单次线性模拟，避免每行都
    全量重跑 ``positions.rebuild``（O(n²)）。
    """
    code = str(trade.get("code") or "").strip()
    if not code:
        return True
    side = str(trade.get("side") or "").strip().lower()
    qty = round(float(trade.get("qty") or 0), 4)
    price = round(float(trade.get("price") or 0), 4)
    fee = round(float(trade.get("fee") or 0), 2)

    position = state.setdefault(code, {"qty": 0.0, "avg_cost": 0.0})
    if side == "buy":
        total_qty = round(position["qty"] + qty, 4)
        if total_qty <= _QTY_EPS:
            return True
        total_cost = position["avg_cost"] * position["qty"] + price * qty + fee
        position["qty"] = total_qty
        position["avg_cost"] = round(total_cost / total_qty, 4)
    elif side == "sell":
        if qty - position["qty"] > _QTY_EPS:
            return False
        position["qty"] = round(position["qty"] - qty, 4)

    if position["qty"] <= _QTY_EPS:
        state.pop(code, None)
    return True


def _payload_hash(rows: list[dict]) -> str:
    """导入内容指纹（与行顺序无关的稳定 JSON），用于 import_id 幂等比对。"""
    encoded = json.dumps(
        rows, sort_keys=True, ensure_ascii=False, default=str
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def import_trades(
    account_id: int,
    rows: list[dict],
    dry_run: bool = False,
    import_id: str | None = None,
    payload_hash: str = "",
) -> dict:
    """逐行校验 + 单次顺序模拟超卖，全部合法后才写入（全有或全无）。

    ``rows`` 为 :func:`import_csv.parse` 的合法行（含物理行号 ``line``）。
    账本读取走 ``list_all_trades_strict``（读取失败 → ``StoreUnavailable``，
    路由 503，不写任何行）。校验为一次按 ``(traded_at, id)`` 排序的顺序模拟：
    已有成交与本次行一起推进持仓状态，卖出超量归属到当前导入行。

    写入使用 ``portfolio_store.add_trades_bulk``：单连接/单事务批量插入成交
    与配对现金流水，并在同一事务内用
    ``positions.rebuild([*existing, *saved])`` 重算后覆盖持仓；任一步失败整体
    回滚（无补偿删除）。单次最多 1000 行，超出抛 ``ValueError``（路由 422）。

    ``import_id`` 提供时，实际写入前调用 ``claim_import``：同 id 同内容重放
    返回 ``{"duplicate": True, "valid": 0, "errors": [], "imported": 0}`` 且不写库；
    同 id 不同内容抛 ``ImportConflict``（路由 409）。``dry_run`` 不认领。

    返回 ``{"valid", "errors", "imported", "dry_run"}``（重放时为 duplicate 结构）。
    """
    rows = list(rows or [])
    if len(rows) > _MAX_IMPORT_ROWS:
        raise ValueError(f"单次最多导入 {_MAX_IMPORT_ROWS} 行")

    existing = portfolio_store.list_all_trades_strict(account_id)
    next_id = _next_trade_id(existing)
    candidates: list[dict] = []
    line_by_id: dict[int, int] = {}
    errors: list[dict] = []

    for index, row in enumerate(rows):
        line = int(row.get("line") or index + 2)
        try:
            trade = _validate_trade(
                {
                    "code": row.get("code"),
                    "side": row.get("side"),
                    "qty": row.get("qty"),
                    "price": row.get("price"),
                    "fee": row.get("fee", 0),
                    "traded_at": row.get("date") or row.get("traded_at"),
                    "note": row.get("note", ""),
                    "signal_event_id": row.get("signal_event_id"),
                }
            )
        except ValueError as exc:
            errors.append({"line": line, "message": str(exc) or "数据非法"})
            continue
        candidates.append({**trade, "id": next_id})
        line_by_id[next_id] = line
        next_id += 1

    accepted: set[int] = set()
    state: dict[str, dict[str, float]] = {}
    for trade in sorted([*existing, *candidates], key=_trade_sort_key):
        trade_id = trade.get("id")
        if _apply_trade_state(state, trade):
            if trade_id in line_by_id:
                accepted.add(trade_id)
            continue
        if trade_id in line_by_id:
            errors.append({"line": line_by_id[trade_id], "message": "卖出数量超过持仓"})
            continue
        # 已有账本本身无法通过持仓推导：宁可整批失败，也不写坏新账本。
        raise ValueError("账本数据异常：卖出数量超过持仓")

    prepared = [
        {key: value for key, value in candidate.items() if key != "id"}
        for candidate in candidates
        if candidate["id"] in accepted
    ]
    errors.sort(key=lambda error: int(error.get("line") or 0))

    result = {
        "valid": len(prepared),
        "errors": errors,
        "imported": 0,
        "dry_run": bool(dry_run),
    }
    if errors or dry_run or not prepared:
        return result

    def _positions_builder(saved_trades):
        return positions.rebuild(account_id, [*existing, *saved_trades])

    text_id = str(import_id or "").strip()
    if text_id:
        # 认领 import_id 与写入同事务：写入失败时 import 行一并回滚，可安全重试。
        outcome = portfolio_store.add_trades_bulk_idempotent(
            account_id,
            text_id,
            payload_hash or _payload_hash(prepared),
            prepared,
            positions_builder=_positions_builder,
        )
        if outcome.get("duplicate"):
            return {
                "duplicate": True,
                "valid": 0,
                "errors": [],
                "imported": 0,
            }
        result["imported"] = int(outcome.get("imported") or 0)
        return result

    saved = portfolio_store.add_trades_bulk(
        account_id,
        prepared,
        positions_builder=_positions_builder,
    )
    result["imported"] = len(saved)
    return result


def import_csv_text(
    account_id: int,
    text: str,
    dry_run: bool = False,
    import_id: str | None = None,
) -> dict:
    """解析 CSV 文本并导入；解析错误与逐行业务错误合并后一次返回。

    ``import_id`` 用于幂等：同 id 同内容重放直接返回 duplicate，不写库。
    """
    parsed = import_csv.parse(text)
    if not parsed["rows"] and not parsed["errors"]:
        raise ValueError("CSV 无数据行")
    has_parse_errors = bool(parsed["errors"])
    fingerprint = hashlib.sha256(str(text or "").encode("utf-8")).hexdigest()
    # 解析阶段有过错误时只做业务校验，绝不写入（全有或全无）。
    result = import_trades(
        account_id,
        parsed["rows"],
        dry_run=bool(dry_run) or has_parse_errors,
        import_id=import_id,
        payload_hash=fingerprint,
    )
    if result.get("duplicate"):
        return result
    errors = sorted(
        [*parsed["errors"], *result["errors"]],
        key=lambda error: int(error.get("line") or 0),
    )
    return {
        "valid": result["valid"],
        "errors": errors,
        "imported": 0 if errors else result["imported"],
        "dry_run": bool(dry_run),
    }


# ---- 持仓与估值 ----

def rebuild_positions(account_id: int) -> list[dict]:
    """按完整成交流重算并覆盖持仓表；超量卖出抛 ``ValueError``。

    账本读取走严格模式：读取失败抛 ``StoreUnavailable``，不会用空账本
    覆盖已有持仓。
    """
    trades = portfolio_store.list_all_trades_strict(account_id)
    rows = positions.rebuild(account_id, trades)
    portfolio_store.replace_positions(account_id, rows)
    return rows


def _price(value) -> float | None:
    """有效价格（有限且 >0）；无效返回 None。"""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number) or number <= 0:
        return None
    return round(number, 4)


def _pct(value) -> float | None:
    """涨跌幅（有限数字）；无效返回 None。"""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    return round(number, 2)


def _stock_name(code: str) -> str | None:
    """按代码取名称；PG 不可用/查询失败按无名称处理（不阻断估值）。"""
    try:
        name = stock_store.get_stock_name(code)
    except Exception as exc:  # 名称只是展示字段，失败不影响估值
        log.debug("组合估值读取股票名称失败: %s (%s)", code, exc)
        return None
    return str(name) if name else None


def _trade_sort_key(trade: dict) -> tuple[str, int]:
    try:
        trade_id = int(trade.get("id") or 0)
    except (TypeError, ValueError):
        trade_id = 0
    return (str(trade.get("traded_at") or "")[:10], trade_id)


def _lifetime_realized(trades: list[dict]) -> float:
    """完整账本上的生命周期已实现盈亏（含已清仓代码）。

    与 :func:`positions.rebuild` 同一套移动加权平均规则；单独计算是因为
    ``rebuild`` 会把清仓代码从结果中删除，无法从中还原历史已实现盈亏。
    """
    state: dict[str, dict[str, float]] = {}
    realized = 0.0
    for trade in sorted(trades or [], key=_trade_sort_key):
        code = str(trade.get("code") or "").strip()
        if not code:
            continue
        side = str(trade.get("side") or "").strip().lower()
        try:
            qty = round(float(trade.get("qty") or 0), 4)
            price = round(float(trade.get("price") or 0), 4)
            fee = round(float(trade.get("fee") or 0), 2)
        except (TypeError, ValueError):
            continue

        position = state.setdefault(code, {"qty": 0.0, "avg_cost": 0.0})
        if side == "buy":
            total_qty = round(position["qty"] + qty, 4)
            if total_qty <= _QTY_EPS:
                continue
            total_cost = position["avg_cost"] * position["qty"] + price * qty + fee
            position["qty"] = total_qty
            position["avg_cost"] = round(total_cost / total_qty, 4)
        elif side == "sell":
            realized = round(
                realized + (price - position["avg_cost"]) * qty - fee, 2
            )
            position["qty"] = round(position["qty"] - qty, 4)
        else:
            continue

        if position["qty"] <= _QTY_EPS:
            state.pop(code, None)
    return realized


def _optional_date(value, field: str) -> str:
    """可选日期：空值返回空串，非空按成交日规则归一。"""
    if value is None or (isinstance(value, str) and not value.strip()):
        return ""
    return _trade_date(value, field=field)


def _prices_for(codes: list[str]) -> dict[str, float | None]:
    """批量取代码最新价：实时行情优先，缺失回退 DuckDB 收盘；失败按无价。"""
    if not codes:
        return {}
    quotes: dict[str, dict] = {}
    try:
        quotes = get_manager().get_quotes(codes) or {}
    except Exception as exc:  # 行情门面契约本不抛，双保险
        log.warning("按信号估值获取行情失败，按缺失处理: %s", exc)
    prices: dict[str, float | None] = {
        code: _price((quotes.get(code) or {}).get("price")) for code in codes
    }
    missing = [code for code in codes if prices.get(code) is None]
    if missing:
        try:
            closes = stock_store._get_latest_close_from_duckdb(missing) or {}
        except Exception as exc:
            log.warning("按信号估值读取最新收盘失败，按缺失处理: %s", exc)
            closes = {}
        for code in missing:
            prices[code] = _price((closes.get(code) or {}).get("close"))
    return prices


def signals(account_id: int, from_: str = "", to: str = "") -> list[dict]:
    """按 ``signal_event_id`` 聚合成交的逐信号盈亏（spec D9）。

    仅统计 ``signal_event_id`` 非空的成交，按 ``traded_at`` 区间（含边界，
    空表示不限）分组：

    - ``buy_qty/buy_amount``：买入数量与成交额（``qty*price``，不含费）；
    - ``sell_qty/sell_amount``：卖出数量与成交额（``qty*price``，不含费）；
    - ``avg_buy_price = buy_amount / buy_qty``（无买入为 ``None``）；
    - ``net_qty = buy_qty - sell_qty``；
    - ``realized_pnl = sell_amount - sell_qty * avg_buy_price``；
    - 剩余成本 ``net_qty * avg_buy_price``；
    - ``market_value = net_qty * price``，``unrealized_pnl = market_value -
      剩余成本``；``price`` 取实时行情，缺失回退最新收盘，仍缺失则为 ``None``
      （此时 ``market_value``/``unrealized_pnl`` 同为 ``None``）。

    ``codes`` 为该信号涉及的代码列表（升序）。返回按 ``signal_event_id`` 升序。
    """
    start = _optional_date(from_, "from")
    end = _optional_date(to, "to")
    if start and end and start > end:
        raise ValueError("from 不能晚于 to")

    groups: dict[int, dict] = {}
    for trade in portfolio_store.list_trades_between(account_id, start, end):
        signal_event_id = trade.get("signal_event_id")
        if signal_event_id is None:
            continue
        try:
            qty = round(float(trade.get("qty") or 0), 4)
            price = round(float(trade.get("price") or 0), 4)
        except (TypeError, ValueError):
            continue
        code = str(trade.get("code") or "")
        group = groups.setdefault(
            int(signal_event_id),
            {"buy_qty": 0.0, "buy_amount": 0.0, "sell_qty": 0.0,
             "sell_amount": 0.0, "codes": set()},
        )
        if code:
            group["codes"].add(code)
        if str(trade.get("side") or "").strip().lower() == "buy":
            group["buy_qty"] = round(group["buy_qty"] + qty, 4)
            group["buy_amount"] = round(group["buy_amount"] + qty * price, 2)
        elif str(trade.get("side") or "").strip().lower() == "sell":
            group["sell_qty"] = round(group["sell_qty"] + qty, 4)
            group["sell_amount"] = round(group["sell_amount"] + qty * price, 2)

    all_codes = sorted(
        {code for group in groups.values() for code in group["codes"] if code}
    )
    prices = _prices_for(all_codes)

    rows: list[dict] = []
    for signal_event_id in sorted(groups):
        group = groups[signal_event_id]
        buy_qty = round(group["buy_qty"], 4)
        sell_qty = round(group["sell_qty"], 4)
        buy_amount = round(group["buy_amount"], 2)
        sell_amount = round(group["sell_amount"], 2)
        avg_buy = round(buy_amount / buy_qty, 4) if buy_qty > 0 else None
        net_qty = round(buy_qty - sell_qty, 4)

        codes = sorted(code for code in group["codes"] if code)
        # 逐信号行按单一价格口径展示：有多代码时取排序后的首个代码价格。
        price = prices.get(codes[0]) if codes else None

        if buy_qty <= 0 or avg_buy is None:
            # 窗口内只有卖出（买入发生在窗口外）：没有可归属的买入成本，
            # 不臆造负市值/负浮亏；数量仍按 buys-sells 给出。
            realized = None
            market_value = None
            unrealized = None
        else:
            realized = round(sell_amount - sell_qty * avg_buy, 2)
            remaining_cost = round(net_qty * avg_buy, 2)
            if price is not None:
                market_value = round(net_qty * price, 2)
                unrealized = round(market_value - remaining_cost, 2)
            else:
                market_value = None
                unrealized = None

        rows.append(
            {
                "signal_event_id": int(signal_event_id),
                "codes": codes,
                "buy_qty": buy_qty,
                "buy_amount": buy_amount,
                "sell_qty": sell_qty,
                "sell_amount": sell_amount,
                "avg_buy_price": avg_buy,
                "net_qty": net_qty,
                "realized_pnl": realized,
                "unrealized_pnl": unrealized,
                "market_value": market_value,
                "price": price,
            }
        )
    return rows


def valuations(account_id: int) -> dict:
    """持仓 + 行情 → 每行估值与账户汇总（只读，不写任何表）。

    ``weight`` 为**持仓权重**：``market_value / Σ已定价持仓 market_value * 100``，
    已定价持仓的权重合计约 100；无有效价格的持仓其 ``market_value`` /
    ``unrealized_pnl`` / ``pnl_pct`` / ``weight`` 均为 ``None``，且不进入权重
    分母（只记一次 warning）。``asset_weight`` 另给出占总资产（含现金）百分比，
    便于对照账户整体配置。
    """
    positions_rows = portfolio_store.list_positions(account_id)
    codes = [str(row.get("code") or "") for row in positions_rows]
    codes = [code for code in codes if code]

    quotes: dict[str, dict] = {}
    if codes:
        try:
            quotes = get_manager().get_quotes(codes) or {}
        except Exception as exc:  # 行情门面契约本不抛，双保险
            log.warning("组合估值获取行情失败，按缺失处理: %s", exc)
            quotes = {}

    missing = [code for code in codes if _price((quotes.get(code) or {}).get("price")) is None]
    closes: dict[str, dict] = {}
    if missing:
        try:
            closes = stock_store._get_latest_close_from_duckdb(missing) or {}
        except Exception as exc:
            log.warning("组合估值读取最新收盘失败，按缺失处理: %s", exc)
            closes = {}

    rows: list[dict] = []
    unpriced: list[str] = []
    for position in positions_rows:
        code = str(position.get("code") or "")
        qty = float(position.get("qty") or 0)
        avg_cost = float(position.get("avg_cost") or 0)
        quote = quotes.get(code) or {}

        name = quote.get("name")
        price = _price(quote.get("price"))
        price_source = "quote" if price is not None else None
        day_change_pct = _pct(quote.get("change_pct")) if price is not None else None
        if price is None:
            close_row = closes.get(code) or {}
            price = _price(close_row.get("close"))
            if price is not None:
                price_source = "close"
                # 回退收盘价同时带回当日涨跌幅与名称（名称仅缺失时补）。
                day_change_pct = _pct(close_row.get("change_pct"))
                if not name:
                    name = _stock_name(code)
        if price is None:
            unpriced.append(code)

        cost_value = round(qty * avg_cost, 2)
        if price is None:
            market_value = None
            unrealized_pnl = None
            pnl_pct = None
        else:
            market_value = round(qty * price, 2)
            unrealized_pnl = round(market_value - cost_value, 2)
            pnl_pct = (
                round(unrealized_pnl / cost_value * 100, 2)
                if cost_value
                else None
            )

        rows.append(
            {
                "code": code,
                "name": name or code,
                "qty": round(qty, 4),
                "avg_cost": round(avg_cost, 4),
                "price": price,
                "cost_value": cost_value,
                "market_value": market_value,
                "unrealized_pnl": unrealized_pnl,
                "pnl_pct": pnl_pct,
                "day_change_pct": day_change_pct,
                "weight": None,  # 持仓权重，汇总后回填；无价格保持 None
                "asset_weight": None,
                "price_source": price_source,
            }
        )

    if unpriced:
        log.warning(
            "组合估值缺少行情，按无市值处理: account=%s codes=%s",
            account_id,
            unpriced,
        )

    cash = round(portfolio_store.cash_balance(account_id), 2)
    position_value = round(
        sum(row["market_value"] for row in rows if row["market_value"] is not None),
        2,
    )
    market_value = position_value  # summary 口径不变：已定价持仓市值合计
    total_assets = round(cash + market_value, 2)
    unrealized = round(
        sum(row["unrealized_pnl"] for row in rows if row["unrealized_pnl"] is not None),
        2,
    )
    realized_total = _lifetime_realized(portfolio_store.list_all_trades(account_id))

    if position_value > 0:
        for row in rows:
            if row["market_value"] is None:
                continue
            row["weight"] = round(row["market_value"] / position_value * 100, 2)
            if total_assets > 0:
                row["asset_weight"] = round(
                    row["market_value"] / total_assets * 100, 2
                )

    return {
        "positions": rows,
        "summary": {
            "cash": cash,
            "market_value": market_value,
            "total_assets": total_assets,
            "total_pnl": round(realized_total + unrealized, 2),
            "realized_pnl_total": realized_total,
            "unrealized_pnl": unrealized,
            "position_count": len(rows),
        },
    }
