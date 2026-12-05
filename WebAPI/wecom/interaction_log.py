# -*- coding: utf-8 -*-
"""
企微交互日志 — JSON 行文件日志（design §12）。

独立 logger `wecom.interaction`，`RotatingFileHandler` 写
`<WECOM_LOG_DIR 或 Log/wecom>/interaction.log`，10 MB × 5 个备份。
每条事件一行 JSON（UTF-8，`ensure_ascii=False`），字段以 `ts` / `event` 开头。

约定：
- **绝不写消息正文**——正文在 PG 的 qa_message；这里只写长度与元数据。
- handler 首次写入时惰性挂载且幂等（同一进程重复调用不重复挂载）。
- 写日志失败不阻断业务：`log_event` 内部吞掉异常并在 `wecom.interaction`
  上告警（该告警不会再递归调用本模块）。
"""

import json
import logging
import os
import threading
from datetime import datetime
from logging.handlers import RotatingFileHandler

LOGGER_NAME = "wecom.interaction"
LOG_FILENAME = "interaction.log"
MAX_BYTES = 10 * 1024 * 1024
BACKUP_COUNT = 5

# 标记本模块挂载的 handler，避免重复挂载
_HANDLER_FLAG = "_wecom_interaction_handler"
# 事件循环线程与推送线程都可能写日志：挂载动作加锁，防止并发重复挂载
_HANDLER_LOCK = threading.Lock()

log = logging.getLogger(LOGGER_NAME)


def _log_dir() -> str:
    """日志目录：WECOM_LOG_DIR 优先，缺省 Log/wecom（相对进程工作目录）。"""
    return os.environ.get("WECOM_LOG_DIR") or os.path.join("Log", "wecom")


def _ensure_handler() -> None:
    """惰性挂载 RotatingFileHandler（幂等；目录不可写时抛异常由调用方兜底）。"""
    if any(getattr(h, _HANDLER_FLAG, False) for h in log.handlers):
        return
    with _HANDLER_LOCK:
        # 锁内二次检查：并发首写只挂一个
        if any(getattr(h, _HANDLER_FLAG, False) for h in log.handlers):
            return
        directory = _log_dir()
        os.makedirs(directory, exist_ok=True)
        handler = RotatingFileHandler(
            os.path.join(directory, LOG_FILENAME),
            maxBytes=MAX_BYTES,
            backupCount=BACKUP_COUNT,
            encoding="utf-8",
        )
        handler.setFormatter(logging.Formatter("%(message)s"))
        setattr(handler, _HANDLER_FLAG, True)
        log.addHandler(handler)
        log.setLevel(logging.INFO)
        # 交互日志只落文件，不向 root 传播（避免终端/日志文件重复）
        log.propagate = False


def log_event(event: str, level: str = "info", **fields) -> None:
    """写一条交互日志；任何失败只告警、不向调用方抛出。

    `level` 显式落进 JSON 行（默认 info，失败路径传 error），供后台
    `/api/wecom/logs?level=` 过滤——否则该过滤器在真实日志上恒为空。
    """
    try:
        _ensure_handler()
        record = {
            "ts": datetime.now().astimezone().isoformat(timespec="seconds"),
            "event": event,
            "level": level,
        }
        record.update(fields)
        log.info(json.dumps(record, ensure_ascii=False, default=str))
    except Exception:
        # 日志不可写不应影响问答；用本 logger 自身告警（不递归调用 log_event）
        try:
            log.warning("交互日志写入失败: event=%s", event, exc_info=True)
        except Exception:
            pass
