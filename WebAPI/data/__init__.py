# ruff: noqa: N999
"""数据源层：多源行情、健康表与熔断（Phase 2）。

``DataSourceManager`` 是唯一对外的行情门面；各提供者只负责把原始响应解析
成统一的行情字典。熔断与缓存细节见 ``manager``。
"""

from .manager import DataSourceManager, clear_cache, get_manager

__all__ = ["DataSourceManager", "clear_cache", "get_manager"]
