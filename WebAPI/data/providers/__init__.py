"""行情提供者集合。"""

from .akshare_ext import AkshareProvider
from .mairui import MairuiProvider
from .sina import SinaProvider
from .tencent import TencentProvider

__all__ = ["AkshareProvider", "MairuiProvider", "SinaProvider", "TencentProvider"]
