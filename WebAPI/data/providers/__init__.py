"""行情提供者集合。"""

from .akshare_ext import AkshareProvider
from .sina import SinaProvider
from .tencent import TencentProvider

__all__ = ["AkshareProvider", "SinaProvider", "TencentProvider"]
