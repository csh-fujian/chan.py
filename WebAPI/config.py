# -*- coding: utf-8 -*-
"""
环境配置 — PG/DSN、DuckDB 路径等。
"""

import os

PG_DSN = os.environ.get("PG_DSN", "")

DUCKDB_PATH = os.environ.get(
    "DUCKDB_PATH",
    os.path.join(os.path.dirname(__file__), "..", "Data", "kl_store.duckdb"),
)

# ---- LLM 供应商 env 兜底（kline-page-change design D8.1 三层解析第 2 层） ----
# 环境变量: LLM_BASE_URL / LLM_API_KEY / LLM_MODEL / LLM_TIMEOUT（默认 60s）
# 注意：每次请求实时读取、不缓存进程内（见 llm_store.resolve_llm_config）
LLM_TIMEOUT_DEFAULT = 60.0


def get_llm_env() -> dict:
    """实时读取 LLM_* 环境变量，返回 {base_url, api_key, model, timeout}。"""
    timeout_raw = os.environ.get("LLM_TIMEOUT", "").strip()
    try:
        timeout = float(timeout_raw) if timeout_raw else LLM_TIMEOUT_DEFAULT
    except ValueError:
        timeout = LLM_TIMEOUT_DEFAULT
    return {
        "base_url": os.environ.get("LLM_BASE_URL", "").strip(),
        "api_key": os.environ.get("LLM_API_KEY", "").strip(),
        "model": os.environ.get("LLM_MODEL", "").strip(),
        "timeout": timeout,
    }


# ---- LLM 用量与预算（《LLM 用量记录与预算闸门》） ----
# 所有取值容错：未设置 / 非法 / 负数 / NaN / inf 一律回退 0（= 不限制 / 不计价）。

def _env_non_negative_float(name: str, default: float = 0.0) -> float:
    """读取非负浮点环境变量；缺失或非法（含负数/NaN/inf）返回 ``default``。"""
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    if value != value or value in (float("inf"), float("-inf")) or value < 0:
        return default
    return value


def get_llm_usage_config() -> dict:
    """LLM 月度预算与单价（每千 token）。

    返回 ``{monthly_budget, price_input_per_1k, price_output_per_1k}``；
    ``monthly_budget <= 0`` 表示不限预算，单价为 0 表示不计算成本。
    """
    return {
        "monthly_budget": _env_non_negative_float("LLM_MONTHLY_BUDGET"),
        "price_input_per_1k": _env_non_negative_float("LLM_PRICE_INPUT_PER_1K"),
        "price_output_per_1k": _env_non_negative_float("LLM_PRICE_OUTPUT_PER_1K"),
    }
