# ruff: noqa: BLE001
"""信号同步循环（design D2 / D13）。

每轮把四类来源适配进 ``signal_event``：
- 首次同步（台账为空）整体标记 ``backfilled=True``，**不**产生任何事件；
- 之后仅「首次插入」的去重键进入 ``new``，交给 ``dispatch_new_events``；
- 某类适配失败时只记入 ``failed``，不失效该类既有信号（避免一次读失败
  把整类标成 invalidated）；
- 某类适配成功但某个键不再出现 → ``invalidate_missing`` 标失效。
"""

from __future__ import annotations

import asyncio
import logging
import os

from ..notify import Message, notify
from . import adapters, signal_store

log = logging.getLogger("signals.sync")

SIGNAL_SYNC_ENABLED = os.environ.get("SIGNAL_SYNC_ENABLED", "1") not in (
    "0", "false", "False", "no", "off",
)
try:
    SIGNAL_SYNC_SECONDS = max(1, int(os.environ.get("SIGNAL_SYNC_SECONDS", "60")))
except ValueError:
    SIGNAL_SYNC_SECONDS = 60

# (kind, 适配器函数名)。在 sync_once 内按名取，便于测试替换 adapters。
_ADAPTER_SPECS = (
    ("bsp", "bsp_rows"),
    ("pattern", "pattern_rows"),
    ("strategy", "strategy_rows"),
    ("monitor", "monitor_rows"),
)

_DIRECTION_LABEL = {"buy": "买点", "sell": "卖点", "neutral": "监控"}


def sync_once(now=None) -> dict:
    """执行一轮同步，返回 ``{new, updated, invalidated, backfilled, failed}``。"""
    backfilled = signal_store.is_empty()
    result: dict = {
        "new": [],
        "updated": 0,
        "invalidated": 0,
        "backfilled": backfilled,
        "failed": [],
    }

    for kind, func_name in _ADAPTER_SPECS:
        func = getattr(adapters, func_name, None)
        if func is None:
            result["failed"].append(kind)
            continue
        try:
            rows = func()
        except Exception as e:
            log.warning(
                "信号适配失败 kind=%s: %s: %s", kind, type(e).__name__, e
            )
            result["failed"].append(kind)
            # 读取失败不失效该类：宁可保留旧状态，也不把整类误标失效
            continue

        try:
            upserted = signal_store.upsert_many(rows, backfilled=backfilled)
        except Exception as e:
            log.warning("写入信号台账失败 kind=%s: %s", kind, e)
            result["failed"].append(kind)
            continue

        # 非空输入却既无新增也无更新 = 写入失败（store 降级/异常），
        # 此时同样不做失效标记：读到了不等于写成功了。
        if rows and not upserted.get("added") and not upserted.get("updated"):
            log.warning("信号台账写入无生效 kind=%s，跳过失效标记", kind)
            result["failed"].append(kind)
            continue

        result["updated"] += upserted.get("updated", 0)
        if not backfilled:
            result["new"].extend(upserted.get("added", []))

        try:
            result["invalidated"] += signal_store.invalidate_missing(
                kind, {row["dedup_key"] for row in rows}
            )
        except Exception as e:
            log.warning("标记失效信号失败 kind=%s: %s", kind, e)

    return result


def _title(event: dict) -> str:
    label = _DIRECTION_LABEL.get(event.get("direction"), "信号")
    return f"{event.get('code', '')} {label}：{event.get('type', '')}"


def _body(event: dict) -> str:
    return (
        f"{event.get('kind', '')} 新信号 {event.get('code', '')} "
        f"{event.get('type', '')} @ {event.get('time_key', '')}"
    )


def dispatch_new_events(events: list[dict]) -> list[dict]:
    """对新信号发通知；同步调用预警引擎（Task 9 前不存在，忽略即可）。"""
    if not events:
        return []

    for event in events:
        try:
            notify(
                Message(
                    event_type=f"signal.new_{event.get('kind', '')}",
                    title=_title(event),
                    body=_body(event),
                    ref_type="signal_event",
                    ref_id=event.get("id"),
                    context={"dedup_key": event.get("dedup_key")},
                )
            )
        except Exception as e:  # notify 契约不抛出，这里只兜底消息构造异常
            log.warning("发送新信号通知失败 %s: %s", event.get("dedup_key"), e)

    # Task 9 的预警引擎：延迟导入，未就绪时只记日志（Task 9 完成后改为直接调用）
    try:
        from ..alerts import alert_engine
    except Exception as e:
        log.warning("预警引擎未就绪（Task 9），跳过: %s", type(e).__name__)
    else:
        try:
            alert_engine.on_new_events(events)
        except Exception as e:
            log.warning("预警引擎处理新信号失败: %s: %s", type(e).__name__, e)

    return events


async def sync_loop() -> None:
    """后台同步循环（``app.py`` 用 ``asyncio.create_task`` 启动）。"""
    if not SIGNAL_SYNC_ENABLED:
        log.info("SIGNAL_SYNC_ENABLED 已关闭，信号同步循环不启动")
        return
    while True:
        try:
            result = await asyncio.to_thread(sync_once)
            if result.get("new"):
                await asyncio.to_thread(dispatch_new_events, result["new"])
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.warning("信号同步循环异常: %s: %s", type(e).__name__, e)
        await asyncio.sleep(SIGNAL_SYNC_SECONDS)
