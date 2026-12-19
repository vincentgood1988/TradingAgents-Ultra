"""融合 API 层路由（统一前缀 ``/v1/fusion``）。

底座 ``api/main.py`` 只在静态文件段之前追加两行注册本路由，既有端点零改动。
当前暴露健康检查（聚合各模块开关、W1 数据源自检与 W5 通知通道状态）、
选股中心三个端点、批量分析一个端点、龙虎榜三个端点、宏观两个端点、新闻流量三个端点、
板块轮动两个端点、盯盘三个端点、持仓定时任务五个端点、实盘交易三个端点、
复盘五个端点、资金活跃度一个端点与用户层功能开关两个端点（``/v1/fusion/prefs``），
其余端点由后续任务在 ``api/fusion/`` 下补齐。
"""

from __future__ import annotations

from typing import Any, Dict, List, Sequence, Tuple

from fastapi import APIRouter

from fusion.adapters import (
    DEFAULT_CHAINS,
    FusionAdapter,
    build_chain,
    get_default_registry,
    module_state,
    split_names,
)
from fusion.adapters.field_spec import get_field, registered_fields
from fusion.adapters.notify_router import NotificationRouter
from fusion.config import get_config

# 导入即注册：回补任务的处理函数、派发窗口与间隔在该模块导入时登记（与盯盘同一范式）。
from fusion.market import backfill_scheduler as _backfill_scheduler  # noqa: F401
from fusion.market import picker_snapshot_backfill as _picker_snapshot_backfill  # noqa: F401

from .activity import router as activity_router
from .batch import router as batch_router
from .longhubang import router as longhubang_router
from .macro import router as macro_router
from .monitor import router as monitor_router
from .news_flow import router as news_router
from .notifications import router as notifications_router
from .portfolio import router as portfolio_router
from .prefs import router as prefs_router
from .review import router as review_router
from .sector import router as sector_router
from .stock_picker import router as stock_picker_router
from .trading import router as trading_router

#: W1 新增的数据源 provider（注册在底座 DataProviderRegistry 内）。
W1_PROVIDER_NAMES = ("tdx", "tushare", "wencai")

#: 已启用却没有任何 provider 时的降级原因（留痕用，不含内部细节）。
NO_PROVIDER = "no_provider"

#: 不参与取数健康的模块：模块内没有取数调用。
NO_FETCH_MODULES: frozenset[str] = frozenset({"batch"})

router = APIRouter(prefix="/v1/fusion", tags=["fusion"])
router.include_router(stock_picker_router)
router.include_router(activity_router)
router.include_router(batch_router)
router.include_router(longhubang_router)
router.include_router(macro_router)
router.include_router(news_router)
router.include_router(sector_router)
router.include_router(monitor_router)
router.include_router(notifications_router)
router.include_router(portfolio_router)
router.include_router(prefs_router)
router.include_router(trading_router)
router.include_router(review_router)


def _module_adapters() -> List[FusionAdapter]:
    """各模块已实现的适配器：来源是各模块自己的注册表工厂，不新造 provider。

    适配器实例只做构造（``__init__`` 只存取数入口，懒连网络），不发任何请求。
    新闻流没有 ``build_registry``，走它的 ``build_adapters``（返回适配器列表）。
    """
    from fusion.longhubang.fetch import build_registry as build_lhb_registry
    from fusion.macro.scheduler import build_registry as build_macro_registry
    from fusion.monitor.quotes import build_registry as build_monitor_registry
    from fusion.news.collector import build_adapters as build_news_adapters
    from fusion.sector.heat import build_registry as build_sector_registry

    adapters: List[FusionAdapter] = []
    for registry in (
        build_lhb_registry(),
        build_sector_registry(),
        build_macro_registry(),
        build_monitor_registry(),
    ):
        for name in registry.list_names():
            adapter = registry.get(name)
            if adapter is not None:
                adapters.append(adapter)
    adapters.extend(build_news_adapters())
    return adapters


def _register_health_adapters() -> None:
    """把各模块已实现的适配器注册进进程级默认注册表——health 的 provider 采集路径。

    只做「注册进 health 采集」这一件事：适配器实现与取数口径一行未改，也不为
    picker / trading 这类没有适配器的模块新造 provider（它们保持
    「已启用但零 provider → 降级」）。``batch`` 不取数，由
    :data:`NO_FETCH_MODULES` 整条剔除，不在健康条目里出现。未启用的模块照旧不参与判定。
    """
    registry = get_default_registry()
    for adapter in _module_adapters():
        registry.register(adapter)


_register_health_adapters()


#: 链运行态对外暴露的三项事实：写侧只为一个模块写这三项，读侧也只读这三项。
CHAIN_FACT_KEYS = ("primary_ok", "fallback_in_use", "last_source")

#: 没有可用链事实时的读数：未知，按「不假报降级」处理。
UNKNOWN_CHAIN_FACTS: Dict[str, Any] = {
    "primary_ok": None,
    "fallback_in_use": False,
    "last_source": "",
}


def _chain_levels(primary: Any, fallbacks: Any) -> Tuple[str, ...]:
    """一条链上的来源名，**按取数顺序**：主源在前、降级按清单顺序，重复的只留第一次出现。

    顺序是链身份的一部分，不能压成集合：``FUSION_<MODULE>_FALLBACKS`` 从 ``a,b`` 改成
    ``b,a`` 换掉的是「哪一级先供数」，同一条读数在新链上已经不是同一句话。名字的规范化
    （去空、去重、保序）走 :func:`fusion.adapters.split_names`，与
    :meth:`fusion.adapters.SourceChain.names` 同一份口径，不在这里另写一套。
    """
    head = str(primary or "").strip()
    names: List[str] = [head] if head else []
    names.extend(name for name in split_names(fallbacks) if name != head)
    return tuple(names)


def _keeps_order(recorded: Sequence[str], current: Sequence[str]) -> bool:
    """记下的层级是否**按原序**都还在当前链上（当前链可以多出几级）。

    判「都在」而不管顺序，``a,b`` 与 ``b,a`` 就是同一条链；判逐字节相等，则运维新增一级
    降级源会把本来有效的历史事实一起作废。所以判的是**保序子序列**：顺序换过 → 不是同一
    条链；只多出几级（加在末尾、插在中间都算）→ 仍是这条链上的取数。
    """
    position = 0
    for name in recorded:
        while position < len(current) and current[position] != name:
            position += 1
        if position >= len(current):
            return False
        position += 1
    return True


def _same_chain(state: Dict[str, Any], chain: Any) -> bool:
    """这份运行态是不是**当前这条链**产生的：主源相同，且记下的层级按原序仍在当前链上。

    只比主源不够：只跑降级链（``primary=""``）时「还没取过数」与「真取过」的主源都是空串，
    判据分不开这两种状态，另一条降级清单跑出来的旧事实会被当成当前链的读数。所以把降级
    清单一起记下来核对，且**顺序参与比较**（:func:`_keeps_order`）：

    - 记下的某一级已不在当前链上（换过、删过）→ 不是当前链的事实，报未知；
    - 记下的层级顺序与当前链相反（``a,b`` → ``b,a``）→ 换的是「哪一级先供数」，
      ``last_source`` / ``fallback_in_use`` 说的是上一轮哪一级先供的，报未知；
    - 当前链比记下的多几级（新增了降级源）→ 仍是这条链上的取数，事实照报：多出来的那几级
      只会在这之后才可能供数，它们不改变「上次是哪一级供的」这句话。
    """
    if str(state.get("fetched_primary") or "") != str(chain.primary or ""):
        return False
    recorded = _chain_levels(state.get("fetched_primary"), state.get("fetched_fallbacks"))
    current = _chain_levels(chain.primary, getattr(chain, "fallbacks", ()))
    return _keeps_order(recorded, current)


def chain_facts(chain: Any) -> Dict[str, Any]:
    """某个模块的链事实；事实必须是**当前这条链**产生的，否则按未知处理。

    运行态是进程级的：模块停用过、链改过之后，旧事实仍留在 ``_STATE`` 里。直接读它
    会把另一条链的失败算到当前链头上——典型是主源换过之后，健康检查拿旧主源的
    ``primary_ok=False`` 一直报降级，而当前主源一次都没跑过；只换降级清单时同样如此，
    那一条降级链的事实里并没有当前链的任何取数。链身份对不上就报未知，
    ``status`` 也就不因为这份旧事实变成 ``degraded``。
    """
    state = module_state(chain.module)
    if not _same_chain(state, chain):
        return dict(UNKNOWN_CHAIN_FACTS)
    return {key: state.get(key) for key in CHAIN_FACT_KEYS}


def _unified_chain_fields(module: str) -> Dict[str, Tuple[str, ...]]:
    """某模块在融合字段登记表里的字段名与声明源（按登记顺序）。

    选股这类已改走统一链的模块不再向底座 ``DataProviderRegistry`` 注册适配器，取数
    能力只写在 :class:`fusion.adapters.field_spec.FieldSpec` 里。健康判定必须以这份
    字段声明为第二事实来源：声明了源就说明「有源可用」，不拿旧注册表的空白冒充
    「没有源」。凭据是否配全属于运行期门槛，不在这里剔除——本函数只回答声明。
    """
    fields: Dict[str, Tuple[str, ...]] = {}
    for name in registered_fields():
        spec = get_field(name)
        if spec.module == module:
            fields[name] = tuple(spec.sources)
    return fields


@router.get("/health")
def fusion_health() -> Dict[str, Any]:
    """融合子模块状态（各模块开关、provider 数量、取数路径、主源/降级链与最近一次取数事实）。

    主源三项 ``primary_ok`` / ``fallback_in_use`` / ``last_source`` 来自最近一次真实取数
    （:mod:`fusion.adapters.chain` 的运行态），没有取数记录时为未知（``primary_ok=null``），
    不拿「一个 provider 都没接」之外的东西冒充健康。

    每个模块条目带 ``mode``：注册表里有适配器走 ``registry``；选股这类已改走统一链、
    不再向底座注册适配器的模块，改用融合字段声明判定，走 ``unified_chain``。两条路都
    先回答「声明上有没有源」，不把凭据未配这类运行期门槛算成没有取数能力。

    主源三项只写在「已启用且在 :data:`DEFAULT_CHAINS` 里」的模块条目上，所以判定降级时
    也只读同一批条目（:func:`chain_facts` 的返回），不去扫全部条目：未启用、未声明链的
    模块本就没有这几项，扫全表读到的只会是别人的事实。
    """
    config = get_config()
    registry = get_default_registry()
    modules: Dict[str, Dict[str, Any]] = {}
    facts: Dict[str, Dict[str, Any]] = {}
    for module, enabled in config.module_states().items():
        if module in NO_FETCH_MODULES:
            continue
        adapters = registry.list_for_module(module)
        entry: Dict[str, Any] = {
            "enabled": enabled,
            "providers": len(adapters),
            "mode": "registry",
        }
        if enabled:
            if adapters:
                entry["ok"] = all(adapter.health().get("enabled", True) for adapter in adapters)
            else:
                # 空注册表上 all([]) 恒为 True，不能直接报健康。先查融合字段登记：
                # 选股这类已改走统一链的模块不在底座注册适配器，取数能力写在字段声明里；
                # 声明了源就说明有源，providers 取这些字段声明源的并集。
                fields = _unified_chain_fields(module)
                if fields:
                    sources = {name for names in fields.values() for name in names}
                    entry["mode"] = "unified_chain"
                    entry["providers"] = len(sources)
                    entry["fields"] = list(fields)
                    entry["ok"] = bool(sources)
                else:
                    entry["ok"] = False
                if not entry["ok"]:
                    entry["reason"] = NO_PROVIDER
            if module in DEFAULT_CHAINS:
                chain = build_chain(module)
                entry["source_chain"] = chain.describe()
                facts[module] = chain_facts(chain)
                entry.update(facts[module])
        modules[module] = entry

    data_sources = _data_source_health()
    # 通知通道下发三列（运营是否开放 / 凭据是否配全 / 是否启用）：这是契约不是顺带字段，
    # 用户端按「运营端已开放」决定渲染哪几个通道，把三列压成一个布尔就分不出
    # 「运营没开」和「开了但凭据没配」这两种不同的故障。凭据本身一个字段都不出现。
    notify = NotificationRouter.from_env().status()

    degraded = any(entry.get("ok") is False for entry in modules.values())
    # 最近一次取数走了降级源同样是降级：主源没取到数这件事必须在健康检查里看得见。
    degraded = degraded or any(bool(item.get("fallback_in_use")) for item in facts.values())
    # 全链失败、以及「主源只取到一部分、降级链也没补上」两种情形，运行态都记
    # primary_ok=False、fallback_in_use=False：只认后一项会把这两种报成 status=ok。
    # 两者要分开看细节时读 last_source：彻底失败为空，主源残缺写着主源的名字。
    degraded = degraded or any(item.get("primary_ok") is False for item in facts.values())
    # 配置齐全但探测失败的数据源同样视为降级（未配置的源不参与判定）
    degraded = degraded or any(
        item["configured"] and not item["healthy"] for item in data_sources.values()
    )
    return {
        "status": "degraded" if degraded else "ok",
        "modules": modules,
        "registry": {"total": len(registry.list_names())},
        "data_sources": data_sources,
        "notify": notify,
    }


def data_source_health() -> Dict[str, Dict[str, Any]]:
    """W1 数据源自检的公开入口：运营端的运行状态页复用同一份判定。"""
    return _data_source_health()


def _data_source_health() -> Dict[str, Dict[str, Any]]:
    """W1 数据源自检：只报配置状态、优先级与存活，不落库、不回显凭据。"""
    from tradingagents.dataflows.providers import build_default_registry

    providers = build_default_registry()
    result: Dict[str, Dict[str, Any]] = {}
    for name in W1_PROVIDER_NAMES:
        provider = providers.get(name)
        if provider is None:
            result[name] = {"configured": False, "priority": None, "healthy": False}
            continue
        result[name] = {
            "configured": bool(getattr(provider, "configured", False)),
            "priority": getattr(provider, "priority", None),
            "healthy": bool(provider.health_check()),
        }
    return result
