import logging
from typing import Any, Callable, Dict, Optional

from .base import BaseMarketDataProvider
from .yfinance_provider import YFinanceProvider
from .alpha_vantage_provider import AlphaVantageProvider
from .china_equity_provider import CnStubProvider
from .cn_akshare_provider import CnAkshareProvider
from .cn_baostock_provider import CnBaoStockProvider
from .tdx_provider import TdxProvider
from .tushare_provider import TushareProvider
from .wencai_provider import WencaiProvider

logger = logging.getLogger(__name__)

#: 上层注入的「按名字取凭据」函数；``None`` 表示未注入（所有凭据按未配置处理）。
_credential_reader: Optional[Callable[[str], Any]] = None


def set_credential_reader(reader: Optional[Callable[[str], Any]]) -> None:
    """注入凭据读取函数；传 ``None`` 清空注入。

    只在进程启动时由上层调用（运营端配置中心 → provider），provider 模块不自己读凭据存储。
    """
    global _credential_reader
    _credential_reader = reader


def read_credential(name: str, default: str = "") -> str:
    """读一项 provider 凭据：有注入且值非空就用注入值，否则返回 *default*。

    任何情况下都不读环境变量：注入值才是唯一来源，未注入等于未配置。
    """
    reader = _credential_reader
    if reader is not None:
        value = reader(name)
        if value:
            return str(value).strip()
    return default


# 跳过日志只留一条：本函数在盯盘 tick 与健康检查里每轮都会调用，逐次打等于换个级别继续刷屏。
_tdx_skip_logged = False


class DataProviderRegistry:
    """Simple in-memory provider registry."""

    def __init__(self):
        self._providers: Dict[str, BaseMarketDataProvider] = {}

    def register(self, provider: BaseMarketDataProvider) -> None:
        self._providers[provider.name] = provider

    def get(self, provider_name: str) -> BaseMarketDataProvider | None:
        return self._providers.get(provider_name)

    def list_names(self) -> list[str]:
        return list(self._providers.keys())


def build_default_registry() -> DataProviderRegistry:
    global _tdx_skip_logged

    registry = DataProviderRegistry()
    registry.register(CnAkshareProvider())
    registry.register(CnBaoStockProvider())
    registry.register(YFinanceProvider())
    registry.register(AlphaVantageProvider())
    registry.register(CnStubProvider())
    tdx = TdxProvider()
    if tdx.endpoint:
        registry.register(tdx)
    elif not _tdx_skip_logged:
        _tdx_skip_logged = True
        logger.info("tdx 未配置 FUSION_TDX_ENDPOINT，已跳过该 provider")
    registry.register(TushareProvider())
    registry.register(WencaiProvider())
    return registry
