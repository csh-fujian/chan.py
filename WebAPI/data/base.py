"""提供者底座：统一异常与默认「不支持」实现。

各提供者继承 ``Provider``，只覆盖自己支持的能力；管理器的回退顺序由
``manager`` 决定，与提供者本身无关。
"""

from __future__ import annotations


class ProviderError(Exception):
    """数据源请求失败（网络、HTTP 状态或响应无法解析）。"""


class Provider:
    """行情提供者基类（鸭子类型同样可用：管理器只依赖 ``name`` 与方法）。"""

    name: str = ""

    def get_quotes(self, codes: list[str]) -> dict[str, dict]:
        """按代码返回实时行情；不支持时抛 ``ProviderError``。"""
        raise ProviderError("unsupported")

    def get_index_quotes(self) -> list[dict]:
        """返回指数行情；不支持时抛 ``ProviderError``。"""
        raise ProviderError("unsupported")


__all__ = ["Provider", "ProviderError"]
