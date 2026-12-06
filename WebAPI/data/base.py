"""提供者底座：统一异常、环境变量容错解析与默认「不支持」实现。

**单位契约**：所有提供者必须把行情统一成同一套单位，管理器与上层（预警、
选股、展示）不再做二次换算：

- ``price`` / ``pre_close`` / ``open`` / ``high`` / ``low``：元；
- ``volume``：股（源为「手」时 ×100）；
- ``amount``：源币种金额（元/港元/美元，见 ``quote.currency``；源为万元时
  ×10000）；
- ``currency``：报价币种，A 股 ``CNY``、港股 ``HKD``、美股 ``USD``（市场识别
  与代码归一见 ``WebAPI.markets``）。

各提供者继承 ``Provider``，只覆盖自己支持的能力；管理器的回退顺序由
``manager`` 决定，与提供者本身无关。不支持的能力抛 ``ProviderError("unsupported")``，
管理器据此静默跳过且不记健康失败。
"""

from __future__ import annotations

import math
import os


def env_float(name: str, default) -> float:
    """读取浮点环境变量；缺失、非法、非有限或负数时回退 ``default``。"""
    raw = os.environ.get(name)
    if raw is None:
        return float(default)
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return float(default)
    if not math.isfinite(value) or value < 0:
        return float(default)
    return value


def env_int(name: str, default) -> int:
    """读取整数环境变量；缺失、非法或负数时回退 ``default``。"""
    raw = os.environ.get(name)
    if raw is None:
        return int(default)
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return int(default)
    if value < 0:
        return int(default)
    return value


# 行情 HTTP 请求超时（腾讯/新浪共用；AkShare 由库内部管理）。
QUOTE_TIMEOUT_SECONDS = env_float("DATA_QUOTE_TIMEOUT_SECONDS", 5.0)


class ProviderError(Exception):
    """数据源请求失败。

    ``counts_for_breaker`` 区分「数据源故障」与「正常无行情/调用方输入问题」：

    - ``True``（默认）：网络、HTTP、响应结构错误等，参与连续失败计数与熔断；
    - ``False``：请求的代码本就没有行情、日期参数非法等，只记录健康用于
      可观测性，不计入熔断阈值。
    """

    def __init__(self, *args, counts_for_breaker: bool = True):
        super().__init__(*args)
        self.counts_for_breaker = bool(counts_for_breaker)


class Provider:
    """行情提供者基类（鸭子类型同样可用：管理器只依赖 ``name`` 与方法）。

    ``markets`` 声明提供者能处理的代码市场（``cn`` / ``hk`` / ``us``）；默认
    仅 A 股。管理器据此把港美代码只交给声明支持该市场的源。
    """

    name: str = ""
    markets: set[str] = {"cn"}

    def get_quotes(self, codes: list[str]) -> dict[str, dict]:
        """按代码返回实时行情；不支持时抛 ``ProviderError``。"""
        raise ProviderError("unsupported")

    def get_index_quotes(self) -> list[dict]:
        """返回指数行情；不支持时抛 ``ProviderError``。"""
        raise ProviderError("unsupported")

    def get_sector_ranking(self, limit: int = 20) -> list[dict]:
        """返回行业板块涨幅排行；不支持时抛 ``ProviderError``。"""
        raise ProviderError("unsupported")

    def get_limit_pool(self, date=None) -> list[dict]:
        """返回涨停池；``date`` 为空表示当天；不支持时抛 ``ProviderError``。"""
        raise ProviderError("unsupported")

    def get_breadth(self) -> dict:
        """返回全市场广度指标；不支持时抛 ``ProviderError``。"""
        raise ProviderError("unsupported")


__all__ = [
    "QUOTE_TIMEOUT_SECONDS",
    "Provider",
    "ProviderError",
    "env_float",
    "env_int",
]
