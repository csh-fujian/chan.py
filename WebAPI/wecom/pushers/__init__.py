# -*- coding: utf-8 -*-
"""企微推送渲染器注册表（design §10.2）。"""

from __future__ import annotations

from .market_close import render_market_close
from .market_open import render_market_open

RENDERERS = {
    "market_open": render_market_open,
    "market_close": render_market_close,
}

__all__ = ["RENDERERS", "render_market_open", "render_market_close"]
