# -*- coding: utf-8 -*-
"""
FastAPI 应用 — chan-web-viewer 后端入口。

启动方式:
    uvicorn WebAPI.main:app --host 0.0.0.0 --port 8000

注意：必须在项目根目录运行，或设置 PYTHONPATH 指向项目根目录，
以确保 from ChanAnalyse.Common.CEnum / Chan / DataAPI 等导入正常工作。

业务路由（stocks/bsp/watchlist/monitor/performance/screener/alerts/system/qa）
已迁移到独立路由器文件中，通过 app.py 组装。本文件仅保留：
  - /api/health         健康检查
  - /api/auth/*          认证相关
  - /api/klines          K线 + 缠论计算
"""

import logging
from typing import Optional

from fastapi import Depends, HTTPException, Query
from pydantic import BaseModel

from .app import app
from .auth import _authenticate, _make_token, get_current_user
from .cache import get_chan_cache
from .chan_service import (
    _make_chan_config,
    _compute_chan,
    _resolve_data_src,
    _resolve_kl_type,
    compute_sub_chan,
    resolve_sub_level,
)
from .serializer import serialize_chan
from .config_fingerprint import config_fingerprint
from .stock_store import StockNameSourceUnavailable, get_stock_name, is_st_name

log = logging.getLogger("main")


@app.get("/api/health")
async def health():
    """健康检查端点。"""
    return {"status": "ok"}


# ---- Auth 端点 ----


class LoginRequest(BaseModel):
    username: str
    password: str


@app.post("/api/auth/login")
async def login(body: LoginRequest):
    """
    用户登录。

    验证用户名密码，返回 JWT token + 用户信息 + 权限列表。
    """
    user = _authenticate(body.username, body.password)
    token = _make_token(user["id"], user["username"])
    return {
        "token": f"{token}",
        "user": {
            "id": user["id"],
            "username": user["username"],
            "nickname": user["nickname"],
            "role": user["role"],
            "status": user["status"],
        },
        "perms": user["perms"],
    }


@app.post("/api/auth/me")
async def me(user: dict = Depends(get_current_user)):
    """
    获取当前登录用户信息。

    从 Authorization header 提取 Bearer token，返回用户信息 + 权限列表。
    权限读取走 B 套 RBAC（app_user，按 username 解析，design D3）。
    """
    return {
        "user": {
            "id": user["id"],
            "username": user["username"],
            "nickname": user["nickname"],
            "role": user["role"],
            "status": user["status"],
        },
        "perms": user["perms"],
    }


@app.post("/api/auth/logout")
async def logout():
    """登出（token 由前端清除，后端无状态）。"""
    return {"success": True}


@app.get("/api/klines")
async def get_klines(
    symbol: str = Query(..., description="股票代码，如 sz.000001"),
    period: str = Query("1d", description="K线周期: 5m/15m/30m/60m/1d/1w/1M"),
    end: Optional[int] = Query(
        None,
        description="增量加载分页游标（毫秒），返回 <= 此时间戳的更早K线",
    ),
):
    """
    获取指定标的的 K 线数据和完整缠论结构。

    返回 design.md D2 契约格式的 JSON:
    - klines: 原始 K 线 (timestamp/open/high/low/close/volume)
    - bi: 笔 (begin/end + dir + is_sure)
    - seg: 线段（同 bi 结构）
    - zs: 笔中枢 (begin_t/end_t/low/high/mid)
    - seg_zs: 线段中枢（同 zs 结构）
    - bsp: 买卖点 (t/v/is_buy/types)

    **增量加载 (design.md D4)**：
      ?end=<ts> 分页契约预留在接口签名上。阶段一（日线/常见周期数据量小）先全量返回
      K线+缠论；短周期历史过长时前端可通过 getBars('backward') 请求更早 K 线，
      此时后端返回 timestamp <= end 的 K 线子集，缠论 overlay 全量返回。
    """
    kl_type = _resolve_kl_type(period)
    data_src = _resolve_data_src(period)

    # ST 股票排除（exclude-st-stocks design D5）：在任何缓存读写之前判定。
    # ST 直接 404，既不读缓存也不写缓存；PG 名称来源不可用时放行（记 warning），
    # 因 /api/klines 纯 DuckDB 计算、不依赖 PG，不应因 PG 故障而失败。
    try:
        name = get_stock_name(symbol)
    except StockNameSourceUnavailable:
        log.warning("跳过 ST 判定：股票名称来源（PG）不可用（symbol=%s）", symbol)
    else:
        if is_st_name(name):
            raise HTTPException(status_code=404, detail="已排除：ST 股票")

    # 尝试缓存命中（带买卖点配置指纹：切档位后旧口径的缓存必须视为未命中）
    cache = get_chan_cache()
    try:
        fingerprint = config_fingerprint(_make_chan_config())
    except Exception:
        fingerprint = None
    # 失效键：DuckDB 当前最新 K 线时间戳（毫秒）。新 K 线落库后缓存必须失效。
    # 读失败（DuckDB 锁竞争等）时给 None = 跳过该层校验，失败开放。
    try:
        from .chan_service import kline_last_timestamp
        _kl_last = kline_last_timestamp(symbol, kl_type)
    except Exception:
        _kl_last = None
    cached_hit, cached_data = cache.get(symbol, kl_type, fingerprint=fingerprint,
                                        kline_last_ts=_kl_last)
    # 完整响应体短路（2026-11-29）：22 种形态检测让全量计算涨到 10~15 秒，
    # 而缓存的 klines/pattern 与缠论结构同源（同一 DuckDB 快照 + 同一检测
    # 代码版本 + 同一配置指纹 + 同一最新 K 线水位）。命中时跳过重算直接
    # 返回；ST 判定已在上面完成，与全量路径同一位置。
    if cached_hit:
        try:
            result = cached_data
            if end is not None and end > 0:
                result["klines"] = [k for k in result["klines"] if k["timestamp"] <= end]
            return result
        except Exception:
            log.exception("缓存命中数据组装失败（回退全量计算）: %s", symbol)
    # 数据存在性预检（2026-11-29）：月线/周线等周期只有部分股票灌了数
    # （全库 49 只日线，仅 9 只有周/月线）。无数据时 CChan 内部
    # `KLine_List.cal_seg_and_zs` 会对空列表做 `self.lst[-1]` 抛
    # `IndexError: list index out of range`，被外层包装成
    # 「symbol may not exist / data source unavailable」——用户看到月线报错
    # 却查不出是「这只股票没灌月线」。这里提前拦截给准确提示。
    try:
        from .chan_service import kline_available
        _ok, _n = kline_available(symbol, kl_type)
        if not _ok:
            raise HTTPException(
                status_code=404,
                detail=(
                    f"{symbol} 的 {period} 周期暂无 K 线数据（库内 {_n} 根，"
                    f"至少需要 3 根）。请先用 Data/download_kl.py 灌入该周期数据："
                    f"python Data/download_kl.py --code {symbol} "
                    f"--kl-type {kl_type.name} --autype QFQ"
                ),
            )
    except HTTPException:
        raise
    except Exception:
        log.warning("K 线数据预检失败（放行计算）: %s %s", symbol, kl_type.name)

    # 未命中 → 全量计算（缓存缺失两列的存量行也走这里，回写时补上）

    try:
        chan = _compute_chan(symbol, kl_type, data_src)
    except Exception as e:
        raise HTTPException(
            status_code=404,
            detail=(
                f"Failed to compute Chan theory for {symbol!r} ({period}): {e}. "
                "The symbol may not exist in the database, or the data source may be unavailable."
            ),
        )

    # 阶梯佐证轴子级别计算（chan-bsp-ladder-change D3）：D→30m/W→D/M→W；失败降级 None
    # （未确认行不标 L1），不阻断主级别响应。分钟级周期无子级（None）零开销。
    sub_chan = compute_sub_chan(symbol, kl_type)
    sub_kl_type = resolve_sub_level(kl_type) if sub_chan is not None else None

    result = serialize_chan(chan, kl_type, sub_chan=sub_chan, sub_kl_type=sub_kl_type)

    # 增量加载分页支持：若指定 end，只返回时间戳 <= end 的 K 线
    if end is not None and end > 0:
        result["klines"] = [k for k in result["klines"] if k["timestamp"] <= end]
    # 缠论 overlay 始终全量返回 -- 按时间戳锚定，与 K 线加载范围解耦

    # 写入缓存（异步容错：失败不影响响应）。指纹/水位与读取时同源
    cache.set(symbol, kl_type, result, fingerprint=fingerprint,
              kline_last_ts=_kl_last)

    return result