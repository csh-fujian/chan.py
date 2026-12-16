# -*- coding: utf-8 -*-
"""缠论盘中走势监测 Agent 工具：绑定、解绑、查询监测清单。"""

from __future__ import annotations

from typing import Optional

from ...chan_watch import service as watch_service


def bind_chan_monitor(
    target: str,
    periods: Optional[list[str]] = None,
    user_id: Optional[int] = None,
) -> dict:
    """绑定个股或指数的盘中缠论监测（5m/15m/30m），user_id 由 runner 服务端注入。"""
    uid = int(user_id) if user_id is not None else 1
    return watch_service.bind_target(uid, target, periods=periods)


def unbind_chan_monitor(
    target: str,
    user_id: Optional[int] = None,
) -> dict:
    """解绑个股或指数的盘中缠论监测，user_id 由 runner 服务端注入。"""
    uid = int(user_id) if user_id is not None else 1
    return watch_service.unbind_target(uid, target)


def list_chan_monitors(user_id: Optional[int] = None) -> dict:
    """查看当前用户的盘中缠论监测列表（含默认三大指数与已绑定个股）。"""
    uid = int(user_id) if user_id is not None else 1
    return watch_service.list_targets(uid)
