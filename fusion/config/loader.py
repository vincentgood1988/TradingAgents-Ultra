"""融合配置加载。

读取优先级：
``admin_config 密文``（仅凭据键）> ``fusion_config 表`` > ``本文件默认值``。

安全约束：
- 8 个功能开关（``FUSION_ENABLE_*``）未配置即开启，只有显式写成 ``false`` 才算关闭；
  其中 ``FUSION_ENABLE_TRADING``（实盘交易）按 Boss 2026-11-22 裁定改为出厂开启，与其余开关一致；
- 高危项 ``FUSION_AUTO_EXECUTE``（自动执行）出厂关闭，只有显式写成 ``true`` 才算开启
  （运营端开关入口保留，可随时打开）；
- 凭据（注册表 ``secret=True``）只从 ``admin_config`` 的 ``sysconfig.<KEY>`` 密文行读取并解密，
  读不到或解不开都按未配置（空串 + warning）；``describe()`` 对含凭据标记的键一律打码；
- 其它键不读环境变量：即使写在 ``.env`` 或进程环境里也忽略，只认 ``fusion_config`` 覆盖层
  （配置页落库）与内置默认值。``.env`` 只承载九项启动期基础设施，本模块不再读它。
"""

from __future__ import annotations

import logging
import threading
from typing import Any, Dict, Mapping, Optional

ENV_PREFIX = "FUSION_"

_LOGGER = logging.getLogger(__name__)

#: 默认值集中在此处声明，改动需同步 admin/sysconfig.py 的展示元数据。
DEFAULT_ENV: Dict[str, str] = {
    # 模块开关（未配置即开启；覆盖层写 false 才算关闭），含实盘交易通道
    "FUSION_ENABLE_PICKER": "true",
    "FUSION_ENABLE_LONGHUBANG": "true",
    "FUSION_ENABLE_SECTOR": "true",
    "FUSION_ENABLE_MACRO": "true",
    "FUSION_ENABLE_NEWSFLOW": "true",
    "FUSION_ENABLE_MONITOR": "true",
    "FUSION_ENABLE_TRADING": "true",
    "FUSION_ENABLE_BATCH": "true",
    # 数据源
    "FUSION_TDX_ENDPOINT": "",
    "FUSION_TUSHARE_TOKEN": "",
    "FUSION_WENCAI_COOKIE": "",
    # 全项目唯一取数优先序：出厂留空表示沿用 chain.py 的 FACTORY_CHAIN。
    "FUSION_DATA_CHAIN": "",
    # 龙虎榜（留空表示沿用 data_vendors 的 dragon_tiger 链）
    "FUSION_LONGHUBANG_CHAIN": "",
    "FUSION_LONGHUBANG_TOP_N": "20",
    # 主源 / 降级链（B8：主源在前，原有源标 fallback；留空的主源表示只用降级段）
    "FUSION_LONGHUBANG_PRIMARY": "lhb_exchange",
    "FUSION_LONGHUBANG_FALLBACKS": "lhb_akshare,lhb_tushare",
    "FUSION_MACRO_PRIMARY": "macro_official",
    "FUSION_MACRO_FALLBACKS": "akshare,nbs",
    "FUSION_MONITOR_PRIMARY": "monitor_tencent",
    "FUSION_MONITOR_FALLBACKS": "tdx,cn_akshare",
    # 东方财富串行限流（该源共用一套风控面，参数取实测值）
    "FUSION_EASTMONEY_MIN_INTERVAL_SEC": "1.0",
    "FUSION_EASTMONEY_JITTER_SEC": "0.3",
    # 板块轮动（实采开关默认开启；关闭时不发任何请求）
    "FUSION_SECTOR_LIVE": "true",
    "FUSION_SECTOR_CHAIN": "",
    "FUSION_SECTOR_TOP_N": "20",
    # 新闻流量（实采开关默认开启；关闭时不发任何请求）
    "FUSION_NEWS_LIVE": "true",
    "FUSION_NEWS_INTERVAL_SEC": "0.8",
    "FUSION_NEWS_ITEMS_PER_PLATFORM": "50",
    # 市场情绪（实采开关默认开启；关闭时只回占位，不取任何行情）
    "FUSION_MARKET_LIVE": "true",
    "FUSION_MARKET_ARBR_SYMBOL": "510300",
    "FUSION_MARKET_ARBR_PERIOD": "26",
    "FUSION_MARKET_INDEX_SYMBOL": "000001",
    "FUSION_SENTIMENT_FLOW_WEIGHT": "40",
    "FUSION_SENTIMENT_PLATFORM_WEIGHT": "30",
    "FUSION_SENTIMENT_KEYWORD_WEIGHT": "30",
    # 取数稳定性
    "FUSION_FETCH_TIMEOUT_SEC": "15",
    "FUSION_SPOT_CACHE_TTL_SEC": "180",
    # 宏观（统计局直连实采默认开启；关闭时不发任何请求）
    "FUSION_MACRO_LIVE": "true",
    "FUSION_MACRO_RETRIES": "3",
    "FUSION_MACRO_RETRY_DELAY_SEC": "2",
    "FUSION_MACRO_STALE_DAYS": "30",
    # 盯盘（分钟级轮询；实采开关默认开启，关闭时不取任何行情）
    "FUSION_MONITOR_INTERVAL_SEC": "60",
    "FUSION_MONITOR_SESSION": "0915-1130,1300-1500",
    "FUSION_MONITOR_LIVE": "true",
    # 资金活跃度（实采开关默认开启；关闭时不发任何外部请求）
    "FUSION_ACTIVITY_LIVE": "true",
    # 交易（高危，默认全关）
    "FUSION_TRADE_MAX_ORDER": "500000",
    "FUSION_TRADE_MAX_DAILY": "500000",
    "FUSION_TRADE_MODE": "sim",
    # 自动执行（高危项，出厂关闭；覆盖层写 true 才算开启）
    "FUSION_AUTO_EXECUTE": "false",
    "FUSION_AUTO_POSITION_SIZE_PCT_MAX": "20",
    "FUSION_AUTO_DAILY_ORDER_LIMIT": "10",
    # 通知（四通道逐项开关，全部默认关闭；未开启时不发任何请求）。
    # 统一名单出厂留空：名单是历史兼容入口，出厂就把四个通道全塞进去会让「逐项开关关着」
    # 也显示成已上线；上线与否以逐通道开关为准，显式写成 false 时更是权威关闭信号。
    "FUSION_NOTIFY_CHANNELS": "",
    "FUSION_NOTIFY_EMAIL_ENABLED": "false",
    "FUSION_NOTIFY_EMAIL_TO": "",
    "FUSION_NOTIFY_WECOM_ENABLED": "false",
    "FUSION_NOTIFY_WECOM_WEBHOOK": "",
    "FUSION_NOTIFY_DINGTALK_ENABLED": "false",
    "FUSION_NOTIFY_FEISHU_ENABLED": "false",
    "FUSION_NOTIFY_TIMEOUT_SEC": "10",
    "FUSION_DINGTALK_WEBHOOK": "",
    "FUSION_DINGTALK_KEYWORD": "",
    "FUSION_FEISHU_WEBHOOK": "",
    # 运营层参数（第 6.6 条 · Boss 定 ④ A；归运营端，不下放用户端）
    "FUSION_AUTO_FAILOVER": "true",
    "FUSION_MACRO_FORECAST": "false",
    "FUSION_CREDENTIAL_ECHO": "false",
    # 免费期配额（需求 7 + T2-9）：注册起 N 天内、未配自有 Key、未订阅的调用按北京自然日
    # 与自然小时两个桶各限额。五个兜底值与注册表默认值一一对应；运行期以 ``fusion_config``
    # 覆盖层为准。
    "FUSION_FREE_TRIAL_DAYS": "7",
    "FUSION_FREE_ANALYSIS_HOURLY": "1",
    "FUSION_FREE_PICKER_HOURLY": "1",
    "FUSION_FREE_ANALYSIS_DAILY": "5",
    "FUSION_FREE_PICKER_DAILY": "5",
}

#: 融合模块 → 开关键。
MODULE_SWITCHES: Dict[str, str] = {
    "picker": "FUSION_ENABLE_PICKER",
    "longhubang": "FUSION_ENABLE_LONGHUBANG",
    "sector": "FUSION_ENABLE_SECTOR",
    "macro": "FUSION_ENABLE_MACRO",
    "newsflow": "FUSION_ENABLE_NEWSFLOW",
    "monitor": "FUSION_ENABLE_MONITOR",
    "trading": "FUSION_ENABLE_TRADING",
    "batch": "FUSION_ENABLE_BATCH",
}

#: 值里含这些标记的键视为凭据，输出一律打码。
SECRET_MARKERS = ("TOKEN", "COOKIE", "WEBHOOK", "SECRET", "PASSWORD", "API_KEY")

_TRUTHY = ("1", "true", "yes", "on")
_MASK = "***已配置***"


def _as_bool(raw: Any, default: bool = False) -> bool:
    if raw is None:
        return default
    if isinstance(raw, bool):
        return raw
    text = str(raw).strip().lower()
    if not text:
        return default
    return text in _TRUTHY


class FusionConfig:
    """融合配置快照（不可变语义：修改请重新 ``load()``）。"""

    def __init__(self, values: Optional[Mapping[str, str]] = None) -> None:
        self._values: Dict[str, str] = dict(DEFAULT_ENV)
        #: 覆盖层／环境变量**显式**给过的键。出厂默认值不算：区分「显式留空」与「没配」。
        self._explicit: set = set()
        if values:
            for key, value in values.items():
                if key.startswith(ENV_PREFIX):
                    self._values[key] = "" if value is None else str(value)
                    self._explicit.add(key)

    def get(self, key: str, default: Optional[str] = None) -> Optional[str]:
        """取原始字符串值；未登记的键返回 ``default``。"""
        if key in self._values:
            return self._values[key]
        return DEFAULT_ENV.get(key, default)

    def override(self, key: str) -> Optional[str]:
        """取**显式**覆盖值（空串也是值）；没被显式配置过时返回 ``None``。

        与 :meth:`get` 的差别只在「没配」这一态：``get`` 会把出厂默认值当已配置，
        于是「运营把这一项清空」和「运营没动过这一项」拿到的都是非 ``None`` 的串，
        调用方无法区分。需要「留空表示不启用」这类语义的键读这个方法。
        """
        if key in self._explicit:
            return self._values.get(key, "")
        return None

    def get_str(self, key: str, default: str = "") -> str:
        raw = self.get(key)
        if raw is None or not str(raw).strip():
            return default
        return str(raw).strip()

    def get_bool(self, key: str, default: bool = False) -> bool:
        raw = self.get(key)
        if raw is None:
            return default
        return _as_bool(raw, default)

    def get_int(self, key: str, default: int = 0) -> int:
        raw = self.get_str(key)
        try:
            return int(raw) if raw else default
        except ValueError:
            return default

    def get_float(self, key: str, default: float = 0.0) -> float:
        raw = self.get_str(key)
        try:
            return float(raw) if raw else default
        except ValueError:
            return default

    def switch_key(self, module: str) -> str:
        """模块对应的开关键名。"""
        return MODULE_SWITCHES.get(module, f"{ENV_PREFIX}ENABLE_{module.upper()}")

    def enabled(self, module: str) -> bool:
        """模块是否启用；未登记模块同样默认关闭。"""
        return self.get_bool(self.switch_key(module), False)

    def module_states(self) -> Dict[str, bool]:
        """全部模块的启用状态，供健康检查使用。"""
        return {module: self.enabled(module) for module in MODULE_SWITCHES}

    def describe(self) -> Dict[str, str]:
        """脱敏后的配置快照；凭据类键只报是否已配置。"""
        snapshot: Dict[str, str] = {}
        for key in sorted(self._values):
            value = self._values[key]
            if any(marker in key.upper() for marker in SECRET_MARKERS):
                snapshot[key] = _MASK if value else ""
            else:
                snapshot[key] = value
        return snapshot


def _overlay_values() -> Dict[str, str]:
    """配置页写入的覆盖层；读不到（无表、无库）时按空集合处理。"""
    try:
        from . import registry

        return {
            key: value
            for key, value in registry.load_overrides().items()
            if key.startswith(ENV_PREFIX)
        }
    except Exception:
        return {}


def _secret_values() -> Dict[str, str]:
    """凭据键：只从 ``admin_config`` 的 ``sysconfig.<KEY>`` 密文行取，解密后交给快照。

    未配置、读库失败、密文解不开都按空串处理并留一条 warning——凭据缺一块不该让
    整份快照加载失败。注册表不可用时一个凭据都不收（失败关闭），不退回「凡是带前缀都收」。
    """
    try:
        from . import registry

        keys = registry.secret_keys()
    except Exception as exc:
        _LOGGER.error("[config] 读取凭据键清单失败，本份快照不含凭据：%s", exc)
        return {}
    values: Dict[str, str] = {}
    for key in keys:
        try:
            values[key] = registry.decrypt_secret(key)
        except Exception as exc:  # noqa: BLE001 - 单个凭据读不出来只影响它自己
            _LOGGER.warning(
                "[config] %s 的库内密文读不出来，按未配置处理：%s", key, str(exc) or "密文解不开"
            )
            values[key] = ""
    return values


def load(env_file: Optional[str] = None) -> FusionConfig:
    """从数据库加载一份配置快照。

    取值顺序：``admin_config`` 密文（仅凭据键）> ``fusion_config`` 覆盖层 > 内置默认值。
    ``.env`` 只承载启动期基础设施（库连接、超管引导、主密钥、运行环境），本函数不读它；
    ``env_file`` 参数保留是为了不改调用方签名。
    """
    values = dict(_overlay_values())
    values.update(_secret_values())
    return FusionConfig(values)


_CONFIG_LOCK = threading.Lock()
_CONFIG_CACHE: Optional[FusionConfig] = None


def get_config(reload: bool = False) -> FusionConfig:
    """进程级配置单例；``reload=True`` 时重新读取。"""
    global _CONFIG_CACHE
    with _CONFIG_LOCK:
        if _CONFIG_CACHE is None or reload:
            _CONFIG_CACHE = load()
        return _CONFIG_CACHE


def reload_config() -> FusionConfig:
    """丢弃缓存并重新加载（配置页保存后调用）。"""
    return get_config(reload=True)
