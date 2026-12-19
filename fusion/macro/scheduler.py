"""调度归并：把宏观轮询登记进底座 ``scheduler/`` 的任务类型注册表。

取数编排是**主源 + 按数据集的三级链**：

0. ``official_api.fetch_all``（人民银行 / 统计局 / 中债官方口径，主源）；
1. 主源缺数时按数据集跑降级段（:func:`_fallback_providers`）：级序取「全局链
   ``FUSION_DATA_CHAIN`` ∩ 本字段支持源」，出厂与配置为空时回退 :data:`DATASET_CHAIN`
   （统计局直连 → a-stock-data 补缺 → akshare 兜底）。

每一级都能独立失败——抛异常降级、返回空表也降级；每级原因按**数据集**写进 ``attempts``
并逐级 ``WARNING``；三级都空才返回 ``empty``。组帧与落库仍走 :mod:`fusion.macro.snapshot`，
本文件不碰任何算法。实采开关未开启时直接返回 ``disabled``，不发任何外部请求。
子模块在任务体内按需导入，导入本包时不会加载数据库与网络依赖。

主源那一级的调度走统一字段执行器（``fusion.adapters.field_executor.fetch_field``）：
链上登记了哪几级仍由 :func:`build_chain` 回答，按本次生效链收窄字段声明的源后交给
执行器，空表按本级失败、异常分类与逐级 attempts 都归执行器。降级段按数据集累积补缺
（一个数据集不够最低条数才问下一级、只补缺的那几条序列），执行器的「首个非空即停」
表达不了这个口径，故仍由 :func:`collect_chain` / :func:`_fill_missing_series` 编排；
它的级序由 :func:`_fallback_providers` 用 ``resolve_sources`` 从已登记的字段声明派生，
不再有 ``run_chain`` 直调。

本轮取到序列、宏观快照写成功之后，再把 ``/v1/fusion/macro/stat`` 的响应体
按当时的快照渲染一遍存进 ``fusion_macro_stat_snapshot``，接口直接读这一行。

统计快照表 ``fusion_macro_stat_snapshot`` 的列：

- ``trade_date``：这批数据的业务日期：响应体里的所属期（``data_date``）优先，其次调用方
  钉住的业务日；两个来源都没有就**不写这一行**——业务日的含义是「这批数据属于哪一天」，
  没有所属期又没人钉住时它没有事实来源，不拿北京时间当天顶替。``snapshot_date``（写入日）
  不算业务日来源：任务路径与直写入口（``record_stat_snapshot``）在这件事上同一份判据
  （:func:`_stat_business_day`），不许一个入口禁、另一个入口准；
- ``computed_at``：本次算完的时刻（ISO 8601，**UTC 带 ``+00:00``**，与库内其它时刻同口径）；
- ``source``：数据来源标签，与宏观快照行同源；
- ``total_rows``：渲染出的序列总条数；
- ``payload_json``：响应体全文，JSON 文本。

写入只追加：每算一轮插一行，读端按 ``computed_at`` 取最新一行。
取数全空、渲染失败、序列为空或业务日没有事实来源时不写行，空结果不进快照。
"""

from __future__ import annotations

import logging
from dataclasses import replace
from typing import TYPE_CHECKING, Any, Dict, List, Mapping, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo

from fusion.adapters import (
    ROLE_FALLBACK,
    UPSTREAM_EXCEPTIONS,
    ChainOutcome,
    FusionAdapter,
    FusionAdapterRegistry,
    FusionError,
    FusionErrorCode,
    SourceChain,
    auto_failover_enabled,
    build_chain,
    defect_cause,
    remember,
    remember_degraded,
    remember_failure,
    remember_partial_primary,
    role_from_chain,
)
from fusion.adapters.chain import resolve_sources
from fusion.adapters.errors import error_text
from fusion.adapters.field_spec import FieldSpec, get_field, register_field

if TYPE_CHECKING:  # 仅类型标注；执行器在真正取数时才导入（见 collect_official 内的说明）
    from fusion.adapters.field_executor import FieldOutcome

logger = logging.getLogger(__name__)

#: 任务类型名（底座任务类型注册表里的键）。
TASK_TYPE = "fusion_macro_poll"

#: 统计快照表名。
STAT_TABLE = "fusion_macro_stat_snapshot"

#: 存响应体全文的列：正文会超过 MySQL 的 TEXT 上限，放宽到 LONGTEXT。
LARGE_TEXT_COLUMNS: Tuple[str, ...] = ("payload_json",)

#: 统计快照表列，顺序固定，供逐列写入与读取。
STAT_COLUMNS: Tuple[str, ...] = (
    "trade_date",
    "computed_at",
    "source",
    "total_rows",
    "payload_json",
)

STAT_DDL: Tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS fusion_macro_stat_snapshot (
        id            INTEGER NOT NULL AUTO_INCREMENT,
        trade_date    TEXT NOT NULL,
        computed_at   VARCHAR(191) NOT NULL,
        source        TEXT,
        total_rows    INTEGER NOT NULL DEFAULT 0,
        -- 响应体全文会超过 64KB：TEXT 在 MySQL 上装不下，放宽到 LONGTEXT（4GB）。
        payload_json  LONGTEXT NOT NULL,
        PRIMARY KEY (id)
    )
    """,
    """
    CREATE INDEX idx_fusion_macro_stat_computed
        ON fusion_macro_stat_snapshot(computed_at)
    """,
)

STATUS_SUCCESS = "success"
STATUS_DISABLED = "disabled"
STATUS_EMPTY = "empty"
STATUS_DEGRADED = "degraded"

LIVE_OFF = "实采开关未开启，未发起外部请求"

#: 降级链的提供方标签（与 ``attempts`` 里的 ``provider`` 一致）。
PROVIDER_AKSHARE = "akshare"
PROVIDER_NBS = "nbs"
PROVIDER_ASTOCK = "astock"
PROVIDER_OFFICIAL = "macro_official"

#: 五个数据集的固定顺序（与 :data:`fusion.macro.nbs_api.DATASETS` 同序，主指标 pmi 在最前）。
DATASET_ORDER: Tuple[str, ...] = ("pmi", "cpi_ppi", "social_financing_m2", "gdp", "trade")

#: 降级段的**出厂回退级序**：统计局直连 → a-stock-data 补缺 → akshare 兜底。
#:
#: 生效级序由 :func:`_fallback_providers` 取「全局链 ∩ 本字段支持源」决定；只有全局链
#: 与本字段支持源没有交集时才用这条常量。取值保持出厂口径不变。
DATASET_CHAIN: Tuple[str, ...] = (PROVIDER_NBS, PROVIDER_ASTOCK, PROVIDER_AKSHARE)

#: 本字段（宏观序列）支持的取数源；生效顺序由全局链决定，这里只声明「有哪些」。
#: ``macro_official`` 是 ``macro`` 链位的唯一实现源（4.5），与其他三个具名源一样按
#: 总序排序；主源那一级由 :func:`collect_official` 单独编排，降级段不重复请求它。
MACRO_FALLBACK_SOURCES: Tuple[str, ...] = (
    PROVIDER_NBS,
    PROVIDER_ASTOCK,
    PROVIDER_AKSHARE,
    PROVIDER_OFFICIAL,
)

#: 宏观序列行里除行键之外的全部字段：十个键是各源共同的出行契约
#: （``fusion/macro/collect.py:make_row``），补列时一个都不许丢，读侧不必按来源分叉。
MACRO_COLUMNS: Tuple[str, ...] = (
    "nbs_code",
    "name",
    "indicator",
    "period",
    "value",
    "unit",
    "transform",
)

#: 序列行的十个键（:func:`fusion.macro.collect.make_row` 的契约）。
MACRO_ROW_KEYS: Tuple[str, ...] = (
    "series_code",
    "nbs_code",
    "name",
    "dataset",
    "indicator",
    "period_code",
    "period",
    "value",
    "unit",
    "transform",
)

#: 序列级缝合的行键与列集（5.2 口径：同一期只留先到的源）。
MACRO_SERIES_KEY: Tuple[str, ...] = ("series_code", "period_code")
MACRO_SERIES_COLUMNS: Tuple[str, ...] = tuple(
    name for name in MACRO_ROW_KEYS if name not in MACRO_SERIES_KEY
)

#: 字段名：字段注册表里的键，也是执行器 ``get_field`` 的入参。
FIELD_FALLBACK = "macro_fallback"

#: 链上登记了却没注册到适配器的源：与 ``run_chain`` 读注册表的结论同一个错误码。
NOT_REGISTERED_CODE = "FUSION_PROVIDER_NOT_REGISTERED"


class _MacroFieldAdapter:
    """字段执行器认的宏观适配器：一次交出某一源这一轮的整份载荷。

    宏观一个源的产出是 ``{series, errors, missing, ...}`` 一整包，拆成「一条序列一行」
    会把逐序列失败与缺口清单丢掉；执行器只判空与成败，载荷原样交回编排层。一条序列都
    没取到按本级失败返回空表（执行器据此换下一级），与 :func:`collect_official` 的
    「返回空表」同口径。
    """

    def __init__(self, name: str) -> None:
        self.name = name

    def fetch(self, ctx: Mapping[str, Any]) -> List[Dict[str, Any]]:
        #: 编排层给的逐源原始异常表：执行器只留类别与类名，回执要错误码与原文。
        raw_errors = ctx.get("errors")
        try:
            registry = ctx.get("registry")
            adapter = registry.get(self.name) if registry is not None else None
            if adapter is None:
                raise FusionError(
                    FusionErrorCode.PROVIDER_UNAVAILABLE,
                    f"宏观源 {self.name} 未注册",
                    provider=self.name,
                )
            payload = adapter.fetch()
            if not isinstance(payload, Mapping):
                raise TypeError(
                    f"宏观源 {self.name} 返回的不是载荷映射（{type(payload).__name__}）"
                )
        except Exception as exc:  # noqa: BLE001 - 照旧抛给执行器降级，原文另存一份给回执
            if isinstance(raw_errors, dict):
                raw_errors[self.name] = exc
            raise
        #: 载荷里的 errors / missing / message 不属于「一行一序列」的缝合列：按源名
        #: 另存一份给编排层回执用，执行器只看见真实的序列行。
        payloads = ctx.get("macro_payloads")
        if isinstance(payloads, dict):
            payloads[self.name] = dict(payload)
        series = payload.get("series")
        if not series:
            return []
        return [dict(row) for row in series if isinstance(row, Mapping)]


def _macro_field_adapter(name: str) -> _MacroFieldAdapter:
    """``FieldSpec.make_adapter``：按源名造执行器适配器，取数对象由 ``ctx`` 的注册表给出。"""
    return _MacroFieldAdapter(name)


#: 字段声明：宏观降级段（统计局 → a-stock-data → akshare）。本字段是网络取数口径，
#: 快照表 ``fusion_macro_snapshot`` 不是它的本地层（既有裁定），``local_tier`` 显式留空
#: ——执行器第 0 级不去读一个本字段没有的本地表。级序仍由 :func:`_fallback_providers`
#: 用 :func:`resolve_sources` 从 ``sources`` 派生。
_FIELD_DECL = FieldSpec(
    name=FIELD_FALLBACK,
    module="macro",
    sources=MACRO_FALLBACK_SOURCES,
    make_adapter=_macro_field_adapter,
    local_tier=None,
    # 行键 = 数据集 + 序列 + 所属期：同一期只留先到的源，后面的源补主源没有的期/序列。
    key=("dataset", "series_code", "period_code"),
    columns=MACRO_COLUMNS,
    # 行集允许后续源扩展：数据集里缺的序列、序列里缺的期都由下一源补出来。
    extend_keys=("dataset", "series_code", "period_code"),
)


def register_field_spec() -> None:
    """登记宏观字段；同名同对象幂等，注册表被清空后（测试）也能重新登记。"""
    register_field(_FIELD_DECL)


register_field_spec()

#: 业务时区：A 股业务日期一律按北京时间算，不按 UTC 裸日期。
BUSINESS_TZ = ZoneInfo("Asia/Shanghai")

#: 「只复现降级段」的哨兵：注入降级段 fetcher 时用它跳过主源。
_SKIP_OFFICIAL = object()

#: 哨兵命中时的回执原因：主源是被口径跳过的，不是取不到数。
SKIP_OFFICIAL_REASON = "注入降级段时只复现降级路径"

#: 降级段某一级本次不打的原因：只注入了主源，按离线复现处理，不联网。
FALLBACK_OFFLINE_REASON = "未注入也没开实采，本次不联网（离线复现）"

#: 降级段某一级没有缺口序列口径时记的原因。
FALLBACK_NO_SERIES_REASON = "没有缺口序列的口径，未调用"

#: 某一级对这个数据集没有口径时记的原因（按数据集取数时用，与上面按序列的那种分开）。
FALLBACK_NO_DATASET_REASON = "这一级没有该数据集的口径，未取数"

#: 某一级有这个数据集的口径、但其中几条它压根没有时补的那句：缺哪几条要写出来。
FALLBACK_PARTIAL_DATASET_REASON = "本级对该数据集只有 {have}/{total} 条口径，缺 {absent}"

#: 链上登记了一个没有取数实现的降级源名。
FALLBACK_UNKNOWN_REASON = "链上登记了未接入的降级源「{provider}」，未调用"

#: 链上任何一级都没有这个数据集的口径：谁来都供不上，不再为它逐级请求。
FALLBACK_NO_DATASET_ANYWHERE_REASON = "取数链上没有任何一级有这个数据集的口径，未取数"


def build_registry(
    official_fetcher: Any = None,
    http: Any = None,
    pbc_reader: Any = None,
    channel: Any = None,
    official_nbs_fetcher: Any = None,
    offline: bool = False,
) -> FusionAdapterRegistry:
    """主源适配器注册表：只放主源，降级段仍由 :func:`collect_chain` 按原口径跑。

    哨兵 :data:`_SKIP_OFFICIAL` 表示「这一轮不跑主源」，它不可调用；套成注入适配器只会
    让主源变成一级必然失败的东西，报出来的还是「上游错误」——把「按口径跳过」误报成缺陷。

    ``official_nbs_fetcher`` 是**主源那条统计局腿**的取数口子，与降级段那一级的
    ``nbs_fetcher`` 不是同一个东西：两级都能取统计局，注入点各有一个。

    ``offline`` 为真时只跑注入了取数对象的官方腿，其余几条按「不联网」跳过：定点复核
    一轮里没注入的腿若照常回落真实端点，复核读数就混进了外部读数。
    """
    from .official_api import MacroOfficialAdapter

    registry = FusionAdapterRegistry()
    if official_fetcher is _SKIP_OFFICIAL:
        return registry
    if official_fetcher is not None:
        registry.register(_InjectedOfficialAdapter(official_fetcher))
    else:
        registry.register(
            MacroOfficialAdapter(
                http=http,
                pbc_reader=pbc_reader,
                channel=channel,
                nbs_fetcher=official_nbs_fetcher,
                offline=offline,
            )
        )
    return registry


class _InjectedOfficialAdapter(FusionAdapter):
    """测试与运维注入：把一段取数函数当主源用，接口与适配器一致。

    必须是 :class:`FusionAdapter` 子类：注册表只收适配器，普通对象塞进去会直接
    抛 ``FUSION_INVALID_PARAM``（81803e650 的注入路径就是这样断的）。

    注入的是一段本地取数函数，不是网络适配器，故 ``fetch`` 直接调用它：不过模块开关、
    不进令牌桶、不重试 —— 那几件事属于真实适配器，注入路径要复现的是「主源这一级
    成功还是失败」本身。
    """

    module = "macro"

    def __init__(
        self,
        worker: Any,
        name: str = PROVIDER_OFFICIAL,
        *,
        enabled: bool = True,
    ) -> None:
        super().__init__(max_retries=0, backoff_base=0.0)
        self._worker = worker
        self.name = name
        #: 注入路径没有模块开关可读：开关状态由构造参数给出，缺省「开着」（注入即代表要跑）。
        self._enabled = bool(enabled)

    def enabled(self) -> bool:
        """注入路径的开关：由构造参数决定，不读 ``FUSION_ENABLE_<module>``。

        基类按模块开关判定；注入的是一段本地函数，读那个开关会把复现路径的可用性
        绑到线上配置上。要表达「这一级关着」就显式传 ``enabled=False``——只影响健康
        读数，``fetch`` 仍直连 worker（它本来就是绕过开关的注入路径）。
        """
        return self._enabled

    def fetch(self, *args: Any, **kwargs: Any) -> Any:
        """注入的 worker 抛什么都不许原样逃出去：与真实适配器一样归一成 ``FusionError``。

        真实适配器由基类 ``fetch`` 完成这件事；注入路径绕过了基类，故在这里补上同一层
        归一化——否则一段本地函数的 ``RuntimeError`` 会穿过降级链，直接抛给调用方。
        """
        try:
            return self._worker()
        except FusionError:
            raise
        except Exception as exc:
            raise FusionError.wrap(
                exc, FusionErrorCode.UPSTREAM_ERROR, provider=self.name
            ) from exc

    def _fetch(self, *args: Any, **kwargs: Any) -> Any:
        """抽象方法必须实现；注入路径统一走 ``fetch``，这里落到同一个 worker。"""
        return self._worker()

    def health(self) -> Dict[str, Any]:
        """与基类同一口径地报 ``enabled``：读 :meth:`enabled`，不写死 ``True``。"""
        return {"provider": self.name, "module": self.module, "enabled": self.enabled()}


#: 一次尝试记录的字段：整条链（含主源那几级）只有这一种形状。
ATTEMPT_KEYS: Tuple[str, ...] = ("provider", "series", "errors", "reason")


def _attempt(
    provider: Any,
    *,
    role: str = "",
    series: Any = 0,
    errors: Any = 0,
    reason: Any = "",
    **extra: Any,
) -> Dict[str, Any]:
    """尝试记录的唯一形状：``provider / series / errors / reason``（``role`` 有才写）。

    两种形状混在一张表里，下游就得按「这条是哪种」分支：``_count_message`` 取
    ``item["reason"]``、运营端按字段名读，遇到 ``run_chain`` 那种
    ``{provider, role, code, message}`` 直接 KeyError。所以入表之前一律先过这里。
    """
    item: Dict[str, Any] = {
        "provider": str(provider or ""),
        "series": int(series or 0),
        "errors": int(errors or 0),
        "reason": str(reason or ""),
    }
    if role:
        item["role"] = str(role)
    item.update(extra)
    return item


def _normalize_attempt(item: Mapping[str, Any]) -> Dict[str, Any]:
    """把链上的 ``{provider, role, code, message}`` 归一成同一种尝试记录。

    失败原因取 ``message``（人对人看的那句），没有就退到错误码；``code`` 单独留一列，
    不占 ``reason`` 的位置。
    """
    code = str(item.get("code") or "")
    reason = str(item.get("reason") or item.get("message") or code)
    extra = {"code": code} if code else {}
    return _attempt(
        item.get("provider"),
        role=str(item.get("role") or ""),
        series=item.get("series") or 0,
        errors=item.get("errors") or 0,
        reason=reason,
        **extra,
    )



def _effective_chain_names(chain: SourceChain) -> Tuple[str, ...]:
    """本次真正要问的级别：``FUSION_AUTO_FAILOVER`` 关掉时只留第一级，与 ``run_chain`` 同口径。"""
    names = chain.names()
    if names and not auto_failover_enabled():
        return names[:1]
    return names


def _primary_field_spec(chain: SourceChain, names: Sequence[str]) -> FieldSpec:
    """按本次生效链收窄字段声明的源：注册表声明「支持哪些」，链回答「这次问哪些」。

    执行器只调度链上第一级（主源）：本模块的主源注册表只登记主源适配器——降级段是按
    数据集的三级链，不在这张表里——把其余级别交给执行器只会让它们在适配器里读一次空
    注册表，报成一次来源失败（错误码 ``FUSION_PROVIDER_UNAVAILABLE``），与
    ``run_chain`` 逐级读注册表读到 ``FUSION_PROVIDER_NOT_REGISTERED`` 的结论不符。
    其余级别由 :func:`_unregistered_attempts` 按「未注册」记账，真实降级仍由数据集级链完成。
    """
    register_field_spec()
    return replace(get_field(FIELD_FALLBACK), sources=tuple(names[:1]))


def _field_attempts(
    chain: SourceChain, field: "FieldOutcome", errors: Mapping[str, BaseException]
) -> List[Dict[str, Any]]:
    """执行器的 attempts → 回执里的逐级记录：只留没取到数的源，形状与 ``run_chain`` 相同。

    执行器只记失败类别与异常类名，回执要错误码与原文，从 ``errors`` 里按源名取回原始异常；
    没有异常的那几档（空表 / 未注册 / 熔断）按类别补一句人读的原因。
    """
    rows: List[Dict[str, Any]] = []
    for item in field.attempts:
        name = str(item.get("provider") or "")
        if not name or item.get("ok"):
            continue
        reason = str(item.get("reason") or "")
        exc = errors.get(name)
        code = str(getattr(exc, "code", "") or "")
        if exc is not None:
            message = str(getattr(exc, "message", "") or error_text(exc))
        elif reason == "unsupported":
            code = code or NOT_REGISTERED_CODE
            message = "未注册"
        elif reason == "empty":
            message = "返回空表"
        elif reason == "breaker":
            message = str(item.get("detail") or "熔断冷却中，跳过本轮")
        else:
            message = str(item.get("error") or reason)
        code = code or FusionErrorCode.UPSTREAM_ERROR.code
        rows.append(
            _normalize_attempt(
                {
                    "provider": name,
                    "role": chain.role_of(name) or ROLE_FALLBACK,
                    "code": code,
                    "message": message,
                }
            )
        )
    return rows


def _unregistered_attempts(
    chain: SourceChain, names: Sequence[str], field: "FieldOutcome"
) -> List[Dict[str, Any]]:
    """执行器根本没走到的级别按「未注册」记账。

    字段执行器只调度「全局链 ∩ 字段声明」里的源；配置里登记过、全局链里却没有的名字会被
    这一层滤掉。不补这一条，运维配了降级源、回执上却看不到它——与 ``run_chain``
    逐级读注册表读到 ``None`` 时的结论（``FUSION_PROVIDER_NOT_REGISTERED``）同一个口径。
    """
    attempted = {str(item.get("provider") or "") for item in field.attempts}
    return [
        _attempt(
            name,
            role=chain.role_of(name) or ROLE_FALLBACK,
            reason="未注册",
            code=NOT_REGISTERED_CODE,
        )
        for name in names
        if name not in attempted
    ]

def collect_official(
    official_fetcher: Any = None,
    *,
    http: Any = None,
    pbc_reader: Any = None,
    channel: Any = None,
    official_nbs_fetcher: Any = None,
    offline: bool = False,
) -> Dict[str, Any]:
    """跑主源一级：返回 ``{"ok": bool, ...}``；失败只留原因，不抛给调用方。

    东财那条腿（1 年期 LPR）的串行限流通道必须能从这里注入：不给 ``channel`` 时
    LPR 会落到进程级共享通道，运维在配置页换通道或测试要定点复核都无从下手。
    统计局的取数函数同理：不传下去，主源那条腿只能打真实端点，定点复核无从谈起——
    四个注入开关（``http`` / ``pbc_reader`` / ``channel`` / ``official_nbs_fetcher``）
    每一个都必须经本函数下到对应的腿，少传一个就是那一条腿的复核做不成。

    这里收的是**主源**那条统计局腿的取数口子：降级段那一级同名的注入点在
    :func:`run_daily` 的 ``nbs_fetcher`` 上，两个入口分开，一个对象不会被两处共用。

    取数调度走统一字段执行器（``fusion.adapters.field_executor.fetch_field``）：链上
    登记了哪几级仍由 :func:`build_chain` 回答，按本次生效链收窄字段声明的源后交给
    执行器；空表按本级失败、异常分类与逐级 attempts 都由执行器完成。本模块不再直接
    调 ``run_chain``。
    """
    if official_fetcher is _SKIP_OFFICIAL:
        # 哨兵不是取数函数：让它继续往下走只会被套成一级必然失败的主源。
        return {
            "ok": False,
            "skipped": True,
            "reason": SKIP_OFFICIAL_REASON,
            "attempts": [],
        }
    chain = build_chain("macro")
    if not chain.primary:
        return {"ok": False, "skipped": True, "reason": "未配置主源", "attempts": []}
    primary = SourceChain(
        module=chain.module, primary=chain.primary, fallbacks=chain.fallbacks
    )
    registry = build_registry(
        official_fetcher,
        http=http,
        pbc_reader=pbc_reader,
        channel=channel,
        official_nbs_fetcher=official_nbs_fetcher,
        offline=offline,
    )
    #: 本次真正要问的级别：急停开关关掉时只留第一级，与 ``run_chain`` 同口径。
    names = _effective_chain_names(primary)
    #: 主源这一级抛出的原始异常（按源名）：执行器只留失败类别与异常类名，
    #: 回执要错误码与原文，从这份里取回。
    raw_errors: Dict[str, BaseException] = {}
    payloads: Dict[str, Dict[str, Any]] = {}
    # 执行器按需导入：它经熔断器取阈值常量时会执行 ``fusion.picker`` 的包初始化，
    # 在模块导入期就把选股任务登记进来，破坏「单独导入某个包只登记自己的任务」。
    from fusion.adapters.field_executor import fetch_field, run_sync

    field = run_sync(
        fetch_field(
            _primary_field_spec(primary, names),
            {"registry": registry, "errors": raw_errors, "macro_payloads": payloads},
        ),
        thread_name="macro-field-fetch",
    )
    attempts = _field_attempts(primary, field, raw_errors)
    if not field.ok:
        attempts.extend(_unregistered_attempts(primary, names, field))
        # 与 ``run_chain`` 全链失败的那一句同一个口径：点名整条链。
        reason = f"数据源链 {','.join(names)} 全部失败"
        remember_failure(primary)
        logger.warning("宏观主源取数失败（降级到 akshare / 统计局）：%s", reason)
        return {"ok": False, "skipped": False, "reason": reason, "attempts": attempts}
    # 执行器回的是「一行一条序列」，载荷里的 errors / missing 已另存在 payloads；
    # 回执仍按原口径读它们，行本身用执行器缝合后的 rows（单源时与载荷系列逐行一致）。
    payload = dict(payloads.get(str(field.source or primary.primary)) or {})
    rows = list(field.rows)
    source_used = str(payload.get("source") or field.source or "")
    missing_series = [str(item) for item in (payload.get("missing_series") or []) if str(item)]
    # 运行态按这一次真实取数记：主源命中 / 降级源供数两档由 ``remember`` 按角色写，
    # 与 ``run_chain`` 在链上当场记的是同一件事。
    remember(
        ChainOutcome(
            chain=primary,
            payload=payload,
            provider_used=field.source or "",
            source_used=source_used,
            degraded=bool(primary.primary) and field.source != primary.primary,
            attempts=attempts,
            role=role_from_chain(primary, field.source or ""),
        )
    )
    return {
        "ok": True,
        "skipped": False,
        "source": source_used,
        "series": rows,
        "errors": list(payload.get("errors") or []),
        "missing": list(payload.get("missing") or []),
        # 主源只覆盖一部分序列：这一级算成功，但「取到了全部」这句话不成立。
        # 缺口逐条传下去，任务体据此决定是否用降级源补。
        "missing_series": missing_series,
        "degraded": bool(payload.get("degraded")) or bool(missing_series),
        "attempts": attempts
        + [
            # 本级摘要也走同一个构造函数：与上面那几条同形状，下游只按一种字段名读。
            _attempt(
                field.source,
                role=str(primary.role_of(field.source or "") or ""),
                series=len(rows),
                errors=len(payload.get("errors") or []),
            )
        ],
    }


def _declared_dataset_series(module: Any) -> Dict[str, Tuple[str, ...]]:
    """某一级逐数据集**真能产出**的序列键：``{数据集: (序列键, ...)}``。

    与 :func:`_declared_datasets` 是两件事，不许用后者代替：

    - 数据集级（``_declared_datasets``）：这一级**有没有**该数据集的口径，用来区分
      「这一级压根不供这个数据集」与「供了但这次没取到」；
    - 序列级（本函数）：这个数据集下**哪几条**这一级没有口径。统计局把社融登记成
      ``UNAVAILABLE`` 之后，``social_financing_m2`` 仍是它「有口径」的数据集，
      可它永远供不满这个数据集——只看数据集级的那一份，缺口原因就写不出来。
    """
    specs = dict(getattr(module, "SERIES_MAP", {}) or {})
    unavailable = {
        str(item.get("series") or "") for item in (getattr(module, "UNAVAILABLE", ()) or ())
    }
    grouped: Dict[str, List[str]] = {}
    for key, spec in specs.items():
        if key in unavailable:
            continue
        dataset = str(spec.get("dataset") or "")
        if not dataset:
            continue
        grouped.setdefault(dataset, []).append(str(key))
    return {dataset: tuple(sorted(keys)) for dataset, keys in grouped.items()}


def _declared_datasets(module: Any) -> Tuple[str, ...]:
    """某一级**能产出**的数据集：登记成显式缺口的（``UNAVAILABLE``）不算产出。"""
    return tuple(sorted(_declared_dataset_series(module)))


def _declared_series(module: Any) -> Tuple[str, ...]:
    """某一级降级源**真能产出**的序列键：登记为显式缺口的（``UNAVAILABLE``）不算产出。"""
    specs = dict(getattr(module, "SERIES_MAP", {}) or {})
    unavailable = {
        str(item.get("series") or "") for item in (getattr(module, "UNAVAILABLE", ()) or ())
    }
    return tuple(sorted(key for key in specs if key not in unavailable))


def _fallback_coverage() -> set:
    """降级段**链上那几级**声明过的序列键：级序与 ``_fallback_legs`` 同一个来源。

    降级段起不来的那一轮（依赖缺失一类）同样要报「哪条缺口没有降级口径」：
    这时拿不到 ``_fallback_legs`` 的返回，但链上那几级与它们的登记表还在，能算的部分要算出来。

    级序只认 :func:`_fallback_providers`，与 :func:`_fallback_legs` 一样按运营端配置走：
    链路被清空、或配成别的顺序时，这里的口径跟着变，不会把内置两级的口径安到这次取数头上。
    链上登记了却没接入的名字按「没有口径」计——与 ``_fallback_legs`` 的 ``unknown`` 腿
    （``series=()``）同口径；链本身读不出时同理按一级都没有算，与 ``_fallback_legs``
    在那里直接抛出、一条腿都建不出来时的结论一致。
    """
    try:
        providers = _fallback_providers()
    except Exception as exc:  # 链路读不出：一级都建不出来，按「没有口径」算
        logger.warning("宏观降级链的级序读不出（%s）", type(exc).__name__)
        return set()
    modules = _fallback_modules()
    covered: set = set()
    for provider in providers:
        module = modules.get(provider)
        if module is None:  # 链上登记了没接入：这一级没有口径，与 unknown 腿同口径
            continue
        try:
            covered |= set(_declared_series(module))
        except Exception as exc:  # 某一级连登记表都读不出：按「没有口径」算这一级
            logger.warning("宏观降级段的序列登记表读不出（%s）", type(exc).__name__)
    return covered


def _fallback_modules() -> Dict[str, Any]:
    """降级段的取数模块：``provider 名 → 模块``；取不到就空着。"""
    try:
        from . import akshare_api, astock_api, nbs_api
    except Exception as exc:  # 依赖缺失：连模块都 import 不了
        logger.warning("宏观降级段的模块加载失败（%s）", type(exc).__name__)
        return {}
    return {
        PROVIDER_NBS: nbs_api,
        PROVIDER_ASTOCK: astock_api,
        PROVIDER_AKSHARE: akshare_api,
    }


def _fallback_providers() -> Tuple[str, ...]:
    """按数据集取数的级序：全局链 ∩ 本字段支持源，顺序由全局链决定。

    全局链未配置时 :func:`resolve_sources` 用出厂链，交集即 :data:`DATASET_CHAIN`
    （统计局 → a-stock-data → akshare）。全局链与本字段支持源无交集时回退到这条常量，
    不报错；``macro_official`` 不在支持源里，主源不进降级段。

    这里不读 ``FUSION_MACRO_FALLBACKS``：那条链只登记了 akshare / nbs 两级，
    拿它当级序会漏掉 a-stock-data，也让「统计局为主」这条口径在配置页上一改就失效。

    ``macro_official`` 从这份级序里滤掉：它是本模块的主源，由 :func:`collect_official`
    在第一级单独编排；同一轮再把它当降级级请求一次等于重复打一遍官方接口。字段声明
    （``_FIELD_DECL.sources``）仍包含它，供执行器按总序做序列级缝合。
    """
    names = tuple(
        name for name in resolve_sources(_FIELD_DECL) if name != PROVIDER_OFFICIAL
    )
    return names or DATASET_CHAIN


def _dataset_series(dataset: str) -> Tuple[str, ...]:
    """这个数据集**要**的序列键：``_dataset_min_rows`` 与缺口原因的同一个来源。

    与 :func:`_declared_dataset_series` 是两件事，不许互相顶替：

    - 本函数答「这个数据集要哪几条」——**数据集**的要求，与哪一级供得上无关；
    - ``_declared_dataset_series`` 答「某一级真能产出哪几条」——**这一级**的口径。

    所以这里**故意不排除** ``UNAVAILABLE``：统计局把社融登记成「我没有这个口径」，
    可「社融与货币供应」这个数据集仍然要社融增量，少了它九维的信用维度就是空的。
    把社融从要求条数里剔掉，统计局那两条序列就会直接把这个数据集判成「满了」，
    a-stock-data 那一级（它存在的唯一理由就是接社融）再也不会被请求——一轮降级下来
    社融凭空消失，而回执上写着「五个数据集都齐」。要求条数是**跨级**口径，不能按
    某一级的可达集合缩。
    """
    from . import nbs_api

    return tuple(
        str(spec.get("key") or "")
        for spec in nbs_api.NBS_SERIES
        if str(spec.get("dataset") or "") == dataset and str(spec.get("key") or "")
    )


def _dataset_min_rows() -> Dict[str, int]:
    """每个数据集的最低可展示条数：取它**要求**的序列条数（:func:`_dataset_series`）。

    少一条不算「这个数据集有数」：社融与 M2 同属 ``social_financing_m2``，只有 M2 时
    九维里的信用维度仍然是空的，该数据集按补缺口径落到下一级。要求里包含统计局自己没有
    口径的那几条（社融），所以统计局永远供不满它——这正是要的：社融必须由 a-stock-data
    那一级接。把社融从要求里剔掉会让这一级的需求凭空消失，见 :func:`_dataset_series`。

    ``DATASET_ORDER`` 里有、统计局口径里一条规格都没有的数据集**报出来**，并按「缺一条」计：
    按 0 计等于宣布「这个数据集不需要」，可下一级（a-stock-data / akshare）可能有它的口径，
    于是它再也不会被任何一级请求——数据集的缺失就这么被一条静默的 ``0`` 吞掉。
    """
    counts: Dict[str, int] = {key: len(_dataset_series(key)) for key in DATASET_ORDER}
    unknown = [key for key in DATASET_ORDER if not counts[key]]
    if unknown:
        logger.warning(
            "宏观数据集 %s 在统计局口径（nbs_api.NBS_SERIES）下没有任何序列规格："
            "按「缺一条」计，逐级问下去，不当作「不需要」",
            "、".join(unknown),
        )
        for key in unknown:
            counts[key] = 1
    return counts


def _dataset_states(
    rows: Sequence[Mapping[str, Any]], requested: Sequence[str]
) -> Dict[str, str]:
    """逐数据集本轮取数状态：有行 / 请求过但没有值 / 没请求过。

    ``requested`` 只收**真正调用过的源**所覆盖的数据集（主源登记表里的数据集 + 实际打过的
    降级级交回的口径）。没请求过与请求过没值必须分开：两者在期数列上都是空，混成一种，
    「源停更」就会被读成「系统没去取」。
    """
    from . import snapshot

    present = {
        str(row.get("dataset") or "")
        for row in rows
        if isinstance(row, Mapping) and str(row.get("dataset") or "")
    }
    asked = {str(item) for item in requested if str(item)}
    states: Dict[str, str] = {}
    for key in DATASET_ORDER:
        if key in present:
            states[key] = snapshot.DATASET_STATE_HAS_VALUE
        elif key in asked:
            states[key] = snapshot.DATASET_STATE_NO_VALUE
        else:
            states[key] = snapshot.DATASET_STATE_NOT_REQUESTED
    return states


def _primary_declared_datasets() -> Tuple[str, ...]:
    """主源登记表里**有数据集口径**的数据集：主源这一级真正会去取的范围。"""
    from . import official_api

    return _declared_datasets(official_api)


def _primary_uncovered_datasets() -> Tuple[str, ...]:
    """主源登记表里**一条口径都没有**的数据集（``DATASET_ORDER`` 顺序）。

    主源 ``official_api.OFFICIAL_SERIES`` 只登记 pmi / cpi_ppi / social_financing_m2 三条
    数据集口径；gdp 与 trade 一条都没有。主源成功时，``missing_series`` 只覆盖它自己
    登记过的序列键，这两个数据集于是永远不在缺口里——降级段一次都不会被请求。
    """
    declared = set(_primary_declared_datasets())
    return tuple(key for key in DATASET_ORDER if key not in declared)


def _fallback_legs(
    ak_fetcher: Any = None,
    nbs_fetcher: Any = None,
    astock_fetcher: Any = None,
    *,
    live_fallback: bool = True,
) -> List[Dict[str, Any]]:
    """降级段按 :func:`_fallback_providers` 的级序逐条列出：``provider`` / ``worker`` / 序列键。

    ``worker`` 为 ``None`` 表示这一级本次不打：只注入了主源时按离线复现处理，
    不再回落到真实的 akshare / a-stock-data / 统计局取数——那既会联网，也让复现读数
    混进外部请求。模块没接入时留一条 ``unknown``：拿别的降级源顶替等于改配置不生效。
    """
    modules = _fallback_modules()
    injected = {
        PROVIDER_AKSHARE: ak_fetcher,
        PROVIDER_NBS: nbs_fetcher,
        PROVIDER_ASTOCK: astock_fetcher,
    }
    legs: List[Dict[str, Any]] = []
    for provider in _fallback_providers():
        module = modules.get(provider)
        if module is None:
            legs.append(
                {
                    "provider": provider,
                    "worker": None,
                    "series": (),
                    "datasets": (),
                    "unknown": True,
                }
            )
            continue
        given = injected.get(provider)
        if given is not None:
            worker = given
        elif live_fallback:
            worker = module.fetch_all
        else:
            worker = None
        legs.append(
            {
                "provider": provider,
                "worker": worker,
                "series": _declared_series(module),
                "datasets": _declared_datasets(module),
                #: 逐数据集的口径明细：缺口原因要说清「缺哪几条」，不是只说「这一级没供数」。
                "dataset_series": _declared_dataset_series(module),
            }
        )
    return legs


def _merge_series_rows(
    base: Sequence[Mapping[str, Any]], partial: Sequence[Mapping[str, Any]]
) -> Tuple[List[Dict[str, Any]], int]:
    """两批序列行按 ``(series_code, period_code)`` 合并：先到者为准，只补缺的期。

    合并本身走执行器的 :func:`fusion.adapters.field_executor._stitch`，本函数只算
    「真正被采纳的补缺行数」并按时间序排好——同一份合并逻辑全仓只有 ``_stitch``。
    """
    from fusion.adapters.field_executor import _stitch

    seen = {
        (str(row.get("series_code") or ""), str(row.get("period_code") or "")) for row in base
    }
    adopted = 0
    for row in partial:
        key = (str(row.get("series_code") or ""), str(row.get("period_code") or ""))
        if key in seen or not key[0] or not key[1]:
            continue
        seen.add(key)
        adopted += 1
    merged, _ = _stitch(
        base,
        partial,
        MACRO_SERIES_KEY,
        MACRO_SERIES_COLUMNS,
        new_row_columns=MACRO_SERIES_COLUMNS,
    )
    merged.sort(
        key=lambda item: (str(item.get("series_code") or ""), str(item.get("period_code") or ""))
    )
    return merged, adopted


def _log_leg_failure(provider: str, exc: BaseException, *, stage: str) -> None:
    """降级段某一级失败的分流：上游失败留一行 warning，适配器缺陷留完整栈。

    只看异常类型名时，降级源里自己写错的 ``TypeError`` / ``AttributeError`` 与一次网络
    超时长得一样，真缺陷就混进一行普通警告里；链上那一层（``run_chain``）早按这条口径分流，
    降级段这里对齐同一把尺子。
    """
    if not isinstance(exc, UPSTREAM_EXCEPTIONS) or defect_cause(exc) is not None:
        logger.exception(
            "宏观降级段 %s %s时抛出非上游类异常（%s），已按本级失败处理，属适配器缺陷",
            provider,
            stage,
            type(exc).__name__,
        )
    else:
        logger.warning("宏观降级段 %s %s：%s", provider, stage, type(exc).__name__)


def _tag_errors(
    provider: str, items: Sequence[Any], *, fallback_key: str = "error"
) -> List[Dict[str, Any]]:
    """逐序列的失败（或缺口）明细补上 ``provider``：多级明细拼在同一张表里，不补就分不清是谁的。

    ``fallback_key`` 决定非映射项落在哪个键上：失败明细落 ``error``，缺口明细落 ``reason``。
    两类明细的形状本来就一致（``series`` + 一句原因），只有这一处的键名不同。
    """
    tagged: List[Dict[str, Any]] = []
    for item in items:
        if isinstance(item, Mapping):
            entry = dict(item)
            entry.setdefault("provider", str(provider))
        else:
            entry = {"provider": str(provider), fallback_key: str(item)}
        tagged.append(entry)
    return tagged


def collect_chain(
    ak_fetcher: Any = None,
    nbs_fetcher: Any = None,
    astock_fetcher: Any = None,
    *,
    live_fallback: bool = True,
) -> Dict[str, Any]:
    """按数据集逐条跑降级段三级链（级序见 :func:`_fallback_providers`），返回合并后的行与全部尝试。

    「一条全局链」的旧口径是「哪一级先有行就整轮用这一级」：统计局只供了 PMI 也算它赢，
    社融与 CPI 于是整轮没有；反过来一级有数时二级的补缺也永远轮不到。这里改成**按数据集**
    判：每个数据集各自算「够不够最低可展示条数」，够了就不再问下一级，不够才落到下一级，
    而且只补**缺的那几条序列**——同一序列已经有行时不许拿另一个源的同名读数覆盖。

    ``live_fallback`` 为假时未注入的那一级按离线复现跳过，不打真实取数。
    """
    attempts: List[Dict[str, Any]] = []
    #: 整轮逐腿累积的逐条失败：每一级补上 ``provider`` 后追加入内，任何一级的赋值都不许把它顶掉。
    errors: List[Dict[str, Any]] = []
    errors_by_provider: Dict[str, List[Dict[str, Any]]] = {}
    #: 整轮逐腿累积的逐序列缺口（哪条序列、这一级为什么没供）：同样补 ``provider`` 后追加。
    missing: List[Dict[str, Any]] = []
    #: 逐数据集的已采纳行：只在「这一级供了该数据集」时才长。
    buckets: Dict[str, List[Dict[str, Any]]] = {key: [] for key in DATASET_ORDER}
    #: 不属于五个数据集的行（只作序列展示）：哪一级给就收哪一级，不参与补缺判定。
    others: List[Dict[str, Any]] = []
    providers: List[str] = []
    sources: List[str] = []
    #: 本轮真正交给某一级取过的数据集：读侧据此把「请求过没值」与「没请求」分开。
    requested_datasets: List[str] = []
    min_rows = _dataset_min_rows()
    legs = _fallback_legs(ak_fetcher, nbs_fetcher, astock_fetcher, live_fallback=live_fallback)
    #: 链上**任何一级**都没有口径的数据集：兜底条数（``_dataset_min_rows`` 里那个 1）说的是
    #: 「不许当成不需要」，不是「每一级都要为它跑一遍」。把它算进收敛条件时 ``needed`` 永远
    #: 非空、``if not needed: break`` 永不触发，后面每一级（含最慢的那一级）都要为它白跑。
    #: 链上登记了未接入的源时不下这个结论：那一级本来可能有口径，提前判「谁来都供不上」
    #: 会把它的缺口从回执里抹掉。
    if any(leg.get("unknown") for leg in legs):
        reachable = set(DATASET_ORDER)
    else:
        reachable = {key for leg in legs for key in (leg.get("datasets") or ())}
    unreachable = [key for key in DATASET_ORDER if key not in reachable]
    if unreachable:
        logger.warning(
            "宏观取数链上没有任何一级有数据集 %s 的口径：不再为它逐级请求",
            "、".join(unreachable),
        )
        #: 谁都没口径也要留一条记录：静默丢掉会让「这个数据集没人供」在回执里看不出来。
        attempts.extend(
            _attempt("", dataset=key, reason=FALLBACK_NO_DATASET_ANYWHERE_REASON)
            for key in unreachable
        )
    for leg in legs:
        provider = str(leg["provider"])
        worker = leg["worker"]
        # 还要问这一级的数据集：**序列条数**没到最低可展示条数的那些。全够了就整级跳过。
        # 比的是不同序列的条数，不是行数：一条序列在窗口里本来就有多期，按行数比会让
        # 「只有 M2 一条」也凑够 3 行，缺口就这么被多出来的月份盖住了。
        needed = [
            key
            for key in DATASET_ORDER
            if key not in unreachable and _series_count(buckets[key]) < min_rows[key]
        ]
        if not needed:
            break
        if leg.get("unknown"):
            logger.warning("宏观取数链登记了未接入的源 %s", provider)
            attempts.extend(
                _attempt(
                    provider,
                    dataset=key,
                    reason=FALLBACK_UNKNOWN_REASON.format(provider=provider),
                )
                for key in needed
            )
            continue
        if worker is None:
            logger.warning("宏观取数 %s 未注入且本次不联网（离线复现）", provider)
            attempts.extend(
                _attempt(provider, dataset=key, reason=FALLBACK_OFFLINE_REASON) for key in needed
            )
            continue
        requested_datasets.extend(key for key in needed if key not in requested_datasets)
        try:
            result = worker() or {}
        except Exception as exc:
            _log_leg_failure(provider, exc, stage="取数失败（降级到下一级）")
            attempts.extend(
                _attempt(provider, dataset=key, reason=type(exc).__name__) for key in needed
            )
            continue
        returned = [row for row in (result.get("series") or []) if isinstance(row, Mapping)]
        leg_errors = list(result.get("errors") or [])
        # 每一级自己登记过的逐序列缺口（「这一级没有这条序列的口径」）：按来源汇总，不许在链上丢掉。
        missing.extend(_tag_errors(provider, list(result.get("missing") or ()), fallback_key="reason"))
        # 逐腿累积：每一级的逐条失败补上 ``provider`` 后追加进 ``errors``，同时留住按 provider
        # 分开的那份明细。任何一级的赋值都不许把上一级的那份顶掉。
        tagged_errors = _tag_errors(provider, leg_errors)
        errors.extend(tagged_errors)
        errors_by_provider[provider] = tagged_errors
        for key in needed:
            produced = [dict(row) for row in returned if str(row.get("dataset") or "") == key]
            taken = _adopt_rows(buckets[key], produced)
            if taken:
                _remember_leg(provider, result, providers, sources)
            attempts.append(
                _attempt(
                    provider,
                    dataset=key,
                    # 条数按**真正采纳**的记，与 ``providers`` / ``sources`` 同一把尺子：
                    # 这一级交回的期全都在库里时 ``taken`` 为空、``produced`` 非空，按 returned
                    # 记就会写成「这一级供了 N 条」，而来源标签里根本没有这一级——回执自相矛盾。
                    series=len(taken),
                    errors=len(tagged_errors),
                    reason=_dataset_reason(
                        key,
                        leg_errors,
                        declared=leg.get("datasets") or (),
                        caliber=(leg.get("dataset_series") or {}).get(key, ()),
                        produced=bool(produced),
                        # 交回的行非空、采纳为空 = 全是库里已有的期：重复供数不是缺口。
                        duplicate_only=bool(produced) and not taken,
                    ),
                )
            )
            if not produced:
                logger.warning("宏观 %s 这一级没供 %s 的行（降级到下一级）", provider, key)
            elif not taken:
                # 行都在库里了：这不是缺口，但也不静默——留一行说明为什么这一级条数是 0。
                logger.info("宏观 %s 这一级供的 %s 行都已在库里（重复供数，不计缺口）", provider, key)
        # 不属于五个数据集的行（只作序列展示）：**逐级合并去重**，不是「第一级给过就再不收」。
        # 后面的级别同样可能供出这类序列（没有 dataset 标签的 lpr_1y 一类），只收第一级会把
        # 它们静默丢掉，回执少行；这与数据集「缺的才补、不取先到者」的口径也相左。
        # 去重键与 _adopt_rows 同口径：(series_code, period_code)。
        # 收到新行的那一级同样要算「这一级供了数」，否则回执的 source 会漏掉真正出数的那一级。
        extra = [
            dict(row) for row in returned if str(row.get("dataset") or "") not in buckets
        ]
        if _adopt_rows(others, extra):
            _remember_leg(provider, result, providers, sources)
    rows: List[Dict[str, Any]] = []
    for key in DATASET_ORDER:
        rows.extend(buckets[key])
    rows.extend(others)
    source = "+".join(sources)
    if rows:
        return {
            "source": source,
            "provider": "+".join(providers),
            "series": rows,
            "errors": list(errors),
            "errors_by_provider": errors_by_provider,
            "missing": list(missing),
            "attempts": attempts,
            "requested_datasets": [key for key in DATASET_ORDER if key in requested_datasets],
            "message": _count_message(attempts),
        }
    return {
        "source": "",
        "provider": "",
        "series": [],
        # 整轮取空时这里是所有腿的逐条失败，不是最后一级那一份。
        "errors": list(errors),
        "errors_by_provider": errors_by_provider,
        "missing": list(missing),
        "attempts": attempts,
        "requested_datasets": [key for key in DATASET_ORDER if key in requested_datasets],
        "message": _count_message(attempts),
    }


def _fill_missing_series(
    missing: Sequence[str],
    *,
    ak_fetcher: Any = None,
    nbs_fetcher: Any = None,
    astock_fetcher: Any = None,
    live_fallback: bool = True,
) -> Dict[str, Any]:
    """主源缺的那几条序列用降级链补：只收缺口里的行，主源给出的读数一律不动。

    「主源先跑、降级只在前一级失败时发生」是按序列判的：取到的那几条不重取，
    缺的那几条本来就属于「这一级没取到」。既然按序列判，一级**有行**就不等于缺口补上了：
    这一级只供了别的序列时继续问下一级，直到缺口填满或两级都问完——整条链的结果里
    「第一个有行的源」可能压根没有缺口那两条的口径。
    """
    # 同一个缺口键重复进来时只算一条：主源那份缺口表没有去重，重复会翻倍成两份尝试记录，
    # 回执里的「仍未补到 / 没有口径」也跟着重复一遍。
    wanted = list(dict.fromkeys(str(item) for item in missing if str(item)))
    empty: Dict[str, Any] = {
        "rows": [],
        "attempts": [],
        "provider": "",
        "providers": [],
        "unfilled": [],
        "unfillable": [],
        "untried": [],
        "requested": [],
        "message": "",
    }
    if not wanted:
        return empty
    try:
        legs = _fallback_legs(
            ak_fetcher, nbs_fetcher, astock_fetcher, live_fallback=live_fallback
        )
    except Exception as exc:
        # 降级段本身起不来（依赖缺失一类）：主源已经取到的行不许跟着一起丢，
        # 缺口照旧报给上层，本次按「没补到」处置，原因留在日志里。
        logger.warning("宏观降级段启动失败，缺口未补：%s", type(exc).__name__)
        # 缺口分成哪两种仍然要算：早退时两张清单都空着，机器侧读到的只有 missing_series，
        # 「这一轮压根没试着补」与「补过又没补上」于是同形，也分不出哪条根本没降级口径。
        # 口径按链上配置算，与下面正常分支用的 ``legs`` 同源：两条路给出的是同一份降级面。
        covered = _fallback_coverage()
        return {
            **empty,
            "unfilled": [key for key in wanted if key in covered],
            "unfillable": [key for key in wanted if key not in covered],
        }
    # 缺口里哪些条降级段根本不可能有：lpr_1y / bond_yield_10y 只在官方口径里，
    # 拿「降级链也没有补到」说它们等于把「没有这个口径」冒充成「这一级今次没取到」。
    covered = {key for leg in legs for key in leg["series"]}
    unfillable = [key for key in wanted if key not in covered]
    remaining = [key for key in wanted if key in covered]
    rows: List[Dict[str, Any]] = []
    attempts: List[Dict[str, Any]] = []
    providers: List[str] = []
    #: 这一轮压根没打过的缺口：只有「离线复现」跳过的那几级会留下它。
    untried: List[str] = []
    #: 真正交给某一级取过的缺口序列键：状态表据此把「请求过没值」与「没请求」分开。
    requested: List[str] = []
    for leg in legs:
        provider = str(leg["provider"])
        if leg.get("unknown"):
            attempts.append(
                _attempt(provider, reason=FALLBACK_UNKNOWN_REASON.format(provider=provider))
            )
            continue
        usable = [key for key in remaining if key in leg["series"]]
        if not usable:
            # 这一级没有缺口里任何一条的口径：不打它，也不拿它的空表冒充「补过」。
            attempts.append(_attempt(provider, reason=FALLBACK_NO_SERIES_REASON))
            continue
        worker = leg["worker"]
        if worker is None:
            # 这一级本次不打：这些缺口是「没试过」，不是「试了没补到」。混成同一张清单，
            # 回执就会把「离线复现没跑」说成「降级链补不上」。
            untried = list(dict.fromkeys(untried + usable))
            attempts.append(_attempt(provider, reason=FALLBACK_OFFLINE_REASON))
            continue
        requested = list(dict.fromkeys(requested + usable))
        try:
            outcome = worker() or {}
        except Exception as exc:
            _log_leg_failure(provider, exc, stage="取数失败，缺口未补")
            attempts.append(_attempt(provider, reason=type(exc).__name__))
            continue
        leg_errors = list(outcome.get("errors") or [])
        # ``usable`` 在这一轮里是常量：集合在推导式外建一次，不按返回行重建。
        usable_keys = set(usable)
        returned = [row for row in (outcome.get("series") or []) if isinstance(row, Mapping)]
        leg_rows = [
            dict(row) for row in returned if str(row.get("series_code") or "") in usable_keys
        ]
        attempts.append(
            _attempt(
                provider,
                series=len(leg_rows),
                errors=len(leg_errors),
                reason="" if leg_rows else _off_gap_reason(len(returned), leg_errors),
            )
        )
        if not leg_rows:
            continue
        rows.extend(leg_rows)
        providers.append(provider)
        supplied = {str(row.get("series_code") or "") for row in leg_rows}
        remaining = [key for key in remaining if key not in supplied]
        if not remaining:
            break
    left = [key for key in remaining if key not in untried]
    # 后续降级级把先前记为「没试过」的缺口补上之后，``remaining`` 已经不含它，
    # 而 ``untried`` 是按级累积的：不跟着 ``remaining`` 收一遍，同一份回执会一边说
    # 「已补上」一边说「没试过」。只报既没试过、也还缺着的键。
    untried = [key for key in untried if key in remaining]
    return {
        "rows": rows,
        "attempts": attempts,
        # 供数的级按实际顺序写：混了两级时不许一律记成第一级。
        "provider": "+".join(providers),
        "providers": providers,
        # 补过没补上 / 压根没有降级口径 / 这一轮没打：三种缺口分开交回上层。
        "unfilled": left,
        "unfillable": unfillable,
        "untried": untried,
        "requested": requested,
        "message": _count_message(attempts),
    }


def run_daily(
    trade_date: Any = None,
    live: Optional[bool] = None,
    fetcher: Any = None,
    engine: Any = None,
    ak_fetcher: Any = None,
    nbs_fetcher: Any = None,
    astock_fetcher: Any = None,
    official_fetcher: Any = None,
    official_http: Any = None,
    pbc_reader: Any = None,
    official_channel: Any = None,
    official_nbs_fetcher: Any = None,
) -> Dict[str, Any]:
    """任务体：主源 → 按数据集的降级链（统计局 → a-stock-data → akshare）；全空时不写库。

    两级都取统计局，注入点各有一个：``official_nbs_fetcher`` 是主源那条腿的口子，
    ``nbs_fetcher`` 是降级段那一级的口子。写成同一个参数时，只复现降级段的那一轮会
    把注入对象同时喂给主源，主源于是「成功」，降级段一次都不跑——回执里的来源与
    「这一轮到底走了哪条路」对不上。

    显式注入 ``ak_fetcher`` 且没给 ``official_fetcher`` 时**不跑主源**：这类调用是定点
    复现降级段的 akshare 那一级，若再打一次真实官方接口，就既慢又会污染复现读数。只注入
    ``nbs_fetcher`` 时不走这条哨兵：主源照旧跑，但 ``offline_primary`` 为真，官方腿里没注入
    取数对象的一条都不出网，真实端点照旧打不到；主源的尝试记录留在回执里。

    官方主源那几条腿的注入开关（``official_fetcher`` / ``official_http`` /
    ``pbc_reader`` / ``official_channel`` / ``official_nbs_fetcher``）给了任何一个，
    这一轮就是「定点复核主源」：降级段没注入的那一级同样不许回落到真实取数。只给了
    其中一条（例如把某个通道塞进去跑主源）而没给 ``official_fetcher`` 时也一样——
    主源残缺或失败就会走到降级段，那里若按「没注主源就是生产」放行，一次本地复核
    会顺手打两家外部接口。

    ``trade_date`` 是调用方钉住的业务日：它下到统计快照的 ``trade_date`` 兜底位上，
    快照缺所属期时按它写，不被「今天」顶掉。所属期存在时仍以所属期为准。
    """
    from . import nbs_api, snapshot

    # 这一轮是不是「什么都不注入」的生产路径：只有生产路径才允许降级段打真实取数。
    nothing_injected = all(
        item is None
        for item in (
            official_fetcher,
            official_http,
            pbc_reader,
            official_channel,
            official_nbs_fetcher,
            ak_fetcher,
            nbs_fetcher,
            astock_fetcher,
        )
    )
    # 只注入 ``ak_fetcher`` 才走「主源按口径跳过」这条哨兵：这一轮的降级段只跑 akshare，
    # 主源一级整级跳过。只注入 ``nbs_fetcher`` 时不走哨兵——主源照旧跑一遍，但它这一轮的
    # ``offline`` 为真（见下面的 ``offline_primary``），没注入取数对象的官方腿一条都不出网，
    # 所以打不到真实端点；主源那一级的尝试记录也照旧留在回执第一位，运营端按它读
    # 「这一轮先走了主源、它没供数」。
    if official_fetcher is None and ak_fetcher is not None:
        official_fetcher = _SKIP_OFFICIAL
    # 降级段没注入的那一级按「离线复现」跳过，不回落到真实取数：否则一次本地复核
    # 会顺手打两家外部接口，复现读数还混进真实读数里。
    live_fallback = nothing_injected
    # 主源同一条口径：这一轮只要有注入，未注入的官方腿就不许回落真实端点。
    offline_primary = not nothing_injected

    is_live = nbs_api.live_enabled() if live is None else bool(live)
    if not is_live:
        return _payload(STATUS_DISABLED, live=False, message=LIVE_OFF)
    if fetcher is not None:
        return _run_single(fetcher, engine=engine, nbs_api=nbs_api, snapshot=snapshot)
    primary = (
        {"ok": False, "skipped": True, "reason": SKIP_OFFICIAL_REASON, "attempts": []}
        if official_fetcher is _SKIP_OFFICIAL
        else collect_official(
            official_fetcher,
            http=official_http,
            pbc_reader=pbc_reader,
            channel=official_channel,
            official_nbs_fetcher=official_nbs_fetcher,
            offline=offline_primary,
        )
    )
    # 降级段只在主源没取到时才跑：主源成功还去拉 akshare / 统计局，等于把
    # 「主源先跑、失败才降级」这条不变式破掉，也多打一轮外部请求。
    chain: Dict[str, Any] = {"attempts": [], "errors_by_provider": {}, "message": ""}
    #: 逐条失败按 provider 分开的明细：主源那一级与降级段每一级各占一个键。
    errors_by_provider: Dict[str, List[Dict[str, Any]]] = {}
    #: 主源缺的那几条与缺口的两种来源：没有降级口径的（``unfillable``）与有口径却没供上的
    #: （``unfilled``）分开写进回执。只在 message 里分一句话，机器侧读到的仍是同一片
    #: 「主源残缺」，分不出「降级段这次没取到」与「这条口径本来就只有主源有」。
    gap_fields: Dict[str, Any] = {
        "missing_series": [],
        "unfilled": [],
        "unfillable": [],
        "untried": [],
        "missing": [],
    }
    message = ""
    #: 本轮逐数据集状态：只有真正跑过的取数路径才写；没写时读侧保持旧口径。
    dataset_states: Dict[str, str] = {}
    #: 主源这一级是不是**真实**跑过：注入的取数对象是复核夹具，缺口由它自己登记，
    #: 不替它扩张请求；``attempts`` 为空说明连主源那一级的尝试记录都没有。
    primary_really_ran = official_fetcher is None and bool(primary.get("attempts"))
    if primary.get("ok"):
        rows = list(primary.get("series") or [])
        errors = list(primary.get("errors") or [])
        attempts = list(primary.get("attempts") or [])
        source = str(primary.get("source") or PROVIDER_OFFICIAL)
        # 主源自己登记的逐序列缺口照旧带上：只在 message 里说一句「缺哪几条」，
        # 运维看不到「哪一条、为什么」——那一份正是链上曾经丢掉的东西。
        gap_fields["missing"] = _tag_errors(
            source, primary.get("missing") or (), fallback_key="reason"
        )
        degraded = False
        gap = list(
            dict.fromkeys(str(item) for item in (primary.get("missing_series") or []) if str(item))
        )
        # 主源登记表里根本没有的数据集不会出现在 ``missing_series`` 里：主源成功时它们
        # 连请求都不会发生。真实主源跑过才按数据集口径把它们补进缺口，交给降级段取。
        if primary_really_ran:
            uncovered = _primary_uncovered_datasets()
            if uncovered:
                for key in uncovered:
                    gap.extend(item for item in _dataset_series(key) if item not in gap)
                logger.info(
                    "宏观主源没有数据集 %s 的口径：按缺口交给降级段补",
                    "、".join(uncovered),
                )
        gap_fields["missing_series"] = gap
        gap_text = "、".join(gap)
        filled: Dict[str, Any] = {}
        if gap:
            filled = _fill_missing_series(
                gap,
                ak_fetcher=ak_fetcher,
                nbs_fetcher=nbs_fetcher,
                astock_fetcher=astock_fetcher,
                live_fallback=live_fallback,
            )
            attempts = attempts + list(filled.get("attempts") or [])
            degraded = True
            gap_fields["unfilled"] = list(filled.get("unfilled") or [])
            gap_fields["unfillable"] = list(filled.get("unfillable") or [])
            gap_fields["untried"] = list(filled.get("untried") or [])
            merged_rows, adopted = _merge_series_rows(rows, list(filled.get("rows") or []))
            if adopted:
                rows = merged_rows
                provider = str(filled.get("provider") or PROVIDER_AKSHARE)
                # 行里既有主源也有降级源：来源标签两段都写，不把混出来的结果写成单一主源。
                source = f"{source}+{provider}"
                remember_degraded(
                    build_chain("macro"), source_used=source, provider_used=provider
                )
                message = f"官方口径缺 {gap_text}，已用降级源补 {adopted} 条"
                message += _gap_left_text(
                    filled.get("unfilled"),
                    filled.get("unfillable"),
                    untried=filled.get("untried"),
                )
            else:
                # 缺口没补上也是残缺：返回体能报 degraded，`primary_ok` 也不该还是全绿；
                # 但这一轮没有任何降级源供数，运行态不许写成「降级在跑」。
                remember_partial_primary(
                    build_chain("macro"),
                    source_used=source,
                    provider_used=str(primary.get("source") or PROVIDER_OFFICIAL),
                )
                message = f"官方口径缺 {gap_text}"
                if filled.get("rows"):
                    message += "，降级源交回的行都是主源已有的期"
                elif filled.get("unfilled"):
                    message += "，降级链也没有补到"
                message += _gap_left_text(
                    filled.get("unfilled"),
                    filled.get("unfillable"),
                    untried=filled.get("untried"),
                    prefix="（",
                    suffix="）",
                )
        else:
            message = f"官方口径 {len(rows)} 条"
        if primary_really_ran:
            requested = set(_primary_declared_datasets())
            for series_key in filled.get("requested") or ():
                dataset = str(nbs_api.SERIES_MAP.get(str(series_key), {}).get("dataset") or "")
                if dataset:
                    requested.add(dataset)
            dataset_states = _dataset_states(rows, requested)
    else:
        chain = collect_chain(
            ak_fetcher=ak_fetcher,
            nbs_fetcher=nbs_fetcher,
            astock_fetcher=astock_fetcher,
            live_fallback=live_fallback,
        )
        rows = list(chain.get("series") or [])
        gap_fields["missing"] = _tag_errors(
            str(primary.get("source") or PROVIDER_OFFICIAL),
            primary.get("missing") or (),
            fallback_key="reason",
        ) + list(chain.get("missing") or [])
        # 主源这一级失败时它自己也会报逐序列的失败：只交降级链的那份，运维看到的是
        # 「0 errors」，而主源实际报了 N 条。两份按 provider 分开留，不混成一条总数。
        primary_errors = _tag_errors(
            str(primary.get("source") or PROVIDER_OFFICIAL), primary.get("errors") or ()
        )
        errors = primary_errors + list(chain.get("errors") or [])
        errors_by_provider = dict(chain.get("errors_by_provider") or {})
        if primary_errors:
            errors_by_provider[PROVIDER_OFFICIAL] = primary_errors
        attempts = list(primary.get("attempts") or []) + list(chain.get("attempts") or [])
        source = str(chain.get("source") or PROVIDER_AKSHARE)
        degraded = bool(rows)
        dataset_states = _dataset_states(rows, chain.get("requested_datasets") or ())
        if degraded:
            # 记哪一个降级级真的供了数：akshare 空表、统计局给数的情形不许一律写成 akshare。
            remember_degraded(
                build_chain("macro"),
                source_used=source,
                provider_used=str(chain.get("provider") or PROVIDER_AKSHARE),
            )
            message = str(chain.get("message") or "")
    if not rows:
        return _payload(
            STATUS_EMPTY,
            live=True,
            errors=len(errors),
            # 逐级明细随回执一起交出去：整轮取空时排查靠它，不靠 attempts 里的自由文本。
            # 主源那一级也在内：它失败时同样会逐序列报原因，那份不许被降级段顶掉。
            errors_by_provider=errors_by_provider,
            attempts=attempts,
            source_used="",
            degraded=False,
            message=f"主源与两级降级都没有取到任何序列，未写入快照；{chain['message']}",
        )
    payload = snapshot.compose(
        values=nbs_api.indicator_overrides(rows),
        series=rows,
        errors=errors,
        source=source,
        dataset_states=dataset_states,
    )
    stored = snapshot.record(payload, engine=engine)
    return _payload(
        STATUS_SUCCESS,
        live=True,
        **gap_fields,
        series=len(rows),
        errors=len(errors),
        attempts=attempts,
        source_used=source,
        degraded=degraded,
        snapshot_date=stored.get("snapshot_date"),
        data_date=stored.get("data_date"),
        quadrant=(stored.get("cycle") or {}).get("quadrant"),
        stat_snapshot=_store_stat_snapshot(stored, engine=engine, trade_date=trade_date),
        message=message,
    )


def _run_single(worker: Any, *, engine: Any, nbs_api: Any, snapshot: Any) -> Dict[str, Any]:
    """单级取数（显式注入 ``fetcher`` 时用）：保持「一级即全部」的旧语义。"""
    try:
        result = worker()
    except Exception as exc:
        # 单级取数没有下一级可退，这一句日志就是运维唯一的现场：类名之外的原始消息
        # （DNS 解析失败、对端 502、字段解析错在哪一列）与调用栈一起留下。
        logger.exception("宏观取数异常（已降级）：%s", exc)
        return _payload(
            STATUS_DEGRADED,
            live=True,
            errors=1,
            message=f"宏观取数异常：{type(exc).__name__}",
        )
    rows = list(result.get("series") or [])
    errors = list(result.get("errors") or [])
    gaps = _tag_errors(
        str(result.get("source") or PROVIDER_NBS),
        result.get("missing") or (),
        fallback_key="reason",
    )
    if not rows:
        return _payload(
            STATUS_EMPTY,
            live=True,
            errors=len(errors),
            missing=gaps,
            message="本轮没有取到任何序列，未写入快照",
        )
    payload = snapshot.compose(
        values=nbs_api.indicator_overrides(rows),
        series=rows,
        errors=errors,
        source=str(result.get("source") or PROVIDER_NBS),
    )
    stored = snapshot.record(payload, engine=engine)
    return _payload(
        STATUS_SUCCESS,
        live=True,
        series=len(rows),
        errors=len(errors),
        missing=gaps,
        snapshot_date=stored.get("snapshot_date"),
        data_date=stored.get("data_date"),
        quadrant=(stored.get("cycle") or {}).get("quadrant"),
        stat_snapshot=_store_stat_snapshot(stored, engine=engine),
        message="",
    )


def ensure_stat_schema(engine: Any = None, widen: bool = True) -> Any:
    """幂等建统计快照表；``widen`` 为真时顺带把大对象列放宽，只有写路径需要。

    放宽是 DDL：列类型一旦被人改成非文本档，它会以 ``LargeTextError`` 停手。
    读路径传 ``False``——``load_stat_snapshot`` 由 ``GET /v1/fusion/macro/stat``
    直接调用，不该被一次类型漂移拖成 500；该报的错由写路径照旧报出来。
    """
    from admin import large_text
    from fusion import db as fusion_db

    target = fusion_db.ensure_schema(STAT_DDL, engine=engine)
    if widen:
        large_text.widen(target, STAT_TABLE, LARGE_TEXT_COLUMNS, logger=logger)
    return target


def stat_body(row: Mapping[str, Any], *, include_series: bool = True) -> Dict[str, Any]:
    """把宏观快照行渲染成 ``/macro/stat`` 响应体；接口现场计算与任务落快照共用。

    提示语直接沿用 ``stat_view`` 算好的那句（它按 ``stale_state`` 与滞后月数分口径），
    不在本函数另拼一句只认「过期」的话——否则 ``unknown`` 与 ``expired`` 两种状态
    在线上会退化成同一句「快照已过期」，看不出到底是没所属期还是真的过期。

    ``include_series`` **默认 ``True``**：落快照那条路（``_store_stat_snapshot``）用的是
    默认值，序列必须全量入库，内部重算 ``datasets`` 与回放都靠它；接口出口显式传
    ``False`` 只省传输。默认值不许翻成 ``False``，那会把快照一起清空。
    """
    from . import snapshot

    view = snapshot.stat_view(row, include_series=include_series)
    view["sync"] = {"requested": False, "live": False, "fetched": 0, "errors": 0}
    return view


def record_stat_snapshot(
    body: Mapping[str, Any],
    *,
    trade_date: Optional[str] = None,
    engine: Any = None,
) -> Optional[Dict[str, Any]]:
    """把渲染好的统计结果追加一行；序列与九维都为空、或业务日没有事实来源时不写，返回 ``None``。

    业务日由 :func:`_stat_business_day` 定：来源只有「数据自己的所属期」与「调用方钉住的业务日」
    两个，与任务路径（``_store_stat_snapshot`` → 同一函数）同口径。所属期在的响应以所属期为准，
    回放一份旧响应时原业务日原样保留，既不被「今天」顶掉，也不被别处顶掉；两个来源都没有就
    **不写这一行**——``trade_date`` 说的是「这批数据属于哪一天」，没有一批数据、就没有这一天。
    写入时刻另有 ``computed_at`` 记录，不靠业务日兼职。
    """
    from fusion import db as fusion_db

    total_rows = int(body.get("total_rows") or 0)
    if not body.get("series") and not body.get("indicators"):
        return None
    day = _stat_business_day(body, trade_date)
    if day is None:
        return None
    ensure_stat_schema(engine=engine)
    row = {
        "trade_date": day,
        "computed_at": fusion_db.now_iso(),
        "source": str(body.get("source") or ""),
        "total_rows": total_rows,
        "payload_json": fusion_db.dump_json(dict(body)),
    }
    fusion_db.insert_row(STAT_TABLE, row, STAT_COLUMNS, engine=engine)
    return row


def load_stat_snapshot(engine: Any = None) -> Optional[Dict[str, Any]]:
    """读最新一条统计快照；没有行返回 ``None``，正文坏了也返回 ``None`` 但留 WARNING。

    与新闻情绪快照同一口径：两种 ``None`` 都降级成接口现场渲染，但日志里分得清
    「没有快照」与「快照坏了」，损坏的快照不许无声无息地拖慢接口。

    读路径不下发放宽 DDL：``widen=False``。
    """
    from fusion import db as fusion_db

    ensure_stat_schema(engine=engine, widen=False)
    row = fusion_db.fetch_one(
        f"SELECT trade_date, computed_at, source, total_rows, payload_json FROM {STAT_TABLE}"
        " ORDER BY computed_at DESC, id DESC LIMIT 1",
        engine=engine,
    )
    if not row:
        return None
    payload = fusion_db.load_json_row(row, label="宏观统计快照", logger=logger)
    if not payload:
        return None
    return {
        "trade_date": row.get("trade_date"),
        "computed_at": row.get("computed_at"),
        "source": row.get("source") or "",
        "total_rows": int(row.get("total_rows") or 0),
        "payload": payload,
    }


def _stat_business_day(payload: Mapping[str, Any], trade_date: Any = None) -> Optional[str]:
    """统计快照的业务日，两条入口（任务路径与直写 ``record_stat_snapshot``）共用这一个判据。

    合法来源只有两个，按这个顺序取：

    1. 响应体里的**所属期**（``data_date``）：数据自己的期间，最硬的事实，回放旧响应也用它；
    2. **调用方钉住的业务日**：所属期缺失时的兜底。它有两个递送口子——参数 ``trade_date``
       （调度、补录显式给的那一天），或响应体自带的 ``trade_date`` 键（直写入口的历史调用与
       补录脚本一直是这么给的）。两者是同一个来源，谁在就用谁。

    ``snapshot_date`` **不在其中**，两条入口都不认它：它是快照行的**写入日**（落库那一刻的
    北京日期），不是这批数据属于哪一天。拿它兜底会有两个后果：同一份 body 经任务路径与直写
    路径得出两个不同的业务日；按业务日回放时，行会落在「当时写库的那天」上而不是数据的日子上。

    两个来源都空就返回 ``None`` 并留 ``WARNING``：业务日没有事实来源，调用方据此不写这一行，
    **不退回「今天」**，也不许拿 ``snapshot_date`` 顶替。

    判定必须先 ``strip``：空白串在 ``or`` 上是真值，原样拼进去会把 ``trade_date`` 写成一片空格
    （列是 NOT NULL，但内容是空）。
    """
    period = str(payload.get("data_date") or "").strip()
    if period:
        return period
    fixed = str(trade_date or payload.get("trade_date") or "").strip()
    if fixed:
        return fixed
    logger.warning(
        "宏观统计快照没有所属期（data_date=%r）、调用方也没给业务日，业务日没有事实来源，不写这一行："
        "快照里的 snapshot_date=%r 是写入日，不作业务日",
        payload.get("data_date"),
        payload.get("snapshot_date"),
    )
    return None


def _store_stat_snapshot(
    stored: Mapping[str, Any], engine: Any = None, trade_date: Any = None
) -> Optional[str]:
    """宏观快照落库成功之后补一份统计快照；写失败只降级，不打断任务。

    ``trade_date`` 是调用方钉住的业务日（调度或重放），只作所属期缺失时的兜底：
    所属期在的快照仍以所属期为准，回放一份旧响应不会被它顶掉。
    """
    try:
        day = _stat_business_day(stored, trade_date)
        if day is None:
            # 业务日没有事实来源：不写这一行。正文照旧由接口现场渲染，
            # 少一份缓存，不少一份读数。
            return None
        body = stat_body(stored)
        row = record_stat_snapshot(body, trade_date=day, engine=engine)
        return str(row["computed_at"]) if row else None
    except Exception as exc:  # 快照失败不影响本轮取数结果的回传
        # 这里的失败是被**故意吞掉**的：正文 dump、建表/放宽 DDL、约束冲突都会落到这一支。
        # 只打异常类名等于把「Data too long for column」这类唯一线索扔掉，运维无从定位，
        # 所以带上原始消息与调用栈；也不收窄成 (DBError, LargeTextError, ValueError)——
        # 那三类之外还有 dump_json 与引擎适配层，收窄会把未知失败变成静默。
        logger.exception("宏观统计快照写入失败（已降级）：%s", exc)
        return None


def _series_count(rows: Sequence[Mapping[str, Any]]) -> int:
    """一个数据集里已经有几条**不同的**序列（同一条的多期只算一条）。"""
    return len({str(row.get("series_code") or "") for row in rows})


def _remember_leg(
    provider: str, result: Mapping[str, Any], providers: List[str], sources: List[str]
) -> None:
    """记下真正供了数的那一级：来源标签按级序拼，同一级只记一次。"""
    if provider not in providers:
        providers.append(provider)
    source = str(result.get("source") or provider)
    if source not in sources:
        sources.append(source)


def _adopt_rows(
    current: List[Dict[str, Any]], produced: Sequence[Mapping[str, Any]]
) -> List[Dict[str, Any]]:
    """把这一级交回的行并入数据集：同一期只留先到者，只收缺的序列 / 期。

    「补缺」是补**缺的期**，不是「换个更新的源重写一遍」：一级已经写过的月份留在原地。
    合并本身走执行器的 ``_stitch``，本函数只把结果写回调用方的桶并返回新增行。
    """
    from fusion.adapters.field_executor import _stitch

    before = {
        (str(row.get("series_code") or ""), str(row.get("period_code") or ""))
        for row in current
    }
    merged, _ = _stitch(
        current,
        produced,
        MACRO_SERIES_KEY,
        MACRO_SERIES_COLUMNS,
        new_row_columns=MACRO_SERIES_COLUMNS,
    )
    taken = [
        row
        for row in merged
        if (str(row.get("series_code") or ""), str(row.get("period_code") or "")) not in before
    ]
    current[:] = merged
    return taken


def _dataset_reason(
    dataset: str,
    errors: Any,
    *,
    declared: Sequence[str] = (),
    caliber: Sequence[str] = (),
    produced: bool = False,
    duplicate_only: bool = False,
) -> str:
    """某一级这个数据集为什么没供上：无同口径 / 返回空表 / 缺哪几条口径，三件事分开报。

    处置完全不同：没有口径该去三级源，返回空表该重试这条腿，而「数据集有、其中一条没有」
    既不该去重试也不该指望这一级补齐——报成同一句话，运维只能挨个去猜。

    ``produced`` 为真表示这一级在这个数据集下供过行（只是没供满）：这时只补一句口径缺口，
    不把「返回空表」安上去。

    ``duplicate_only`` 为真表示交回的行**全是库里已有的期**（``produced`` 非空、采纳为空）：
    那是重复供数，不是缺口。这一级该供的都供了，只是没有新的期进来——挂一条原因就会让
    ``_count_message`` 把它记进失败清单，运维按那句「缺哪几条口径」去查一条根本不缺的数。
    """
    if dataset not in declared:
        return FALLBACK_NO_DATASET_REASON
    if duplicate_only:
        return ""
    note = _caliber_gap_note(dataset, caliber)
    if produced:
        return note
    base = _empty_reason(errors)
    return f"{base}；{note}" if note else base


def _caliber_gap_note(dataset: str, caliber: Sequence[str]) -> str:
    """这一级对该数据集缺哪几条口径：``本级 2/3 条，缺 social_financing``。

    分母取 :func:`_dataset_series`（数据集要求的那几条，含统计局自己没有口径的），与
    :func:`_dataset_min_rows` 同一个来源：一个数据集「要几条」只有一处定义，两处各算一份
    迟早对不上。所以统计局在社融这一格永远写着「2/3 条」，缺的正是它没有的那一条。
    没有缺口时返回空串。
    """
    required = _dataset_series(dataset)
    have = set(caliber)
    absent = tuple(key for key in required if key not in have)
    if not absent:
        return ""
    present = len([key for key in required if key in have])
    return FALLBACK_PARTIAL_DATASET_REASON.format(
        absent="、".join(absent), have=present, total=len(required)
    )


def _empty_reason(errors: Any) -> str:
    """一级返回空表时的原因：有逐条失败就报条数，否则就是空表。"""
    return f"返回空表，{len(errors)} 条取数失败" if errors else "返回空表，无逐条失败"


def _off_gap_reason(returned: int, errors: Any) -> str:
    """降级段这一级没补上缺口的原因：返回了行但都不是缺口口径，与返回空表不是一回事。

    整级真返回空表时说「返回空表」是准确的；返回了 N 行、只是没有缺口那几条的口径时
    再报「返回空表，无逐条失败」，就把「这一级没有缺口的口径」说成了「这一级没有数据」。
    """
    if not returned:
        return _empty_reason(errors)
    text = f"返回 {returned} 条，均不在缺口口径内"
    return f"{text}，{len(errors)} 条取数失败" if errors else text


def _count_message(attempts: List[Mapping[str, Any]]) -> str:
    """消息口径：``统计局 N 条 / a-stock-data M 条 / akshare K 条``，逐数据集累加。

    按数据集取数之后同一级会出现多条记录（每个数据集一条），条数必须累加：
    取最后一条会把「统计局这次一共供了 12 条」说成「1 条」。

    取字段一律用 ``.get``：这张表里可能出现上游链的尝试记录（形状由 ``_normalize_attempt``
    统一，但读的这一侧不假定形状齐全），缺字段按缺省值算，不许因为一条记录少一个键就崩掉
    整个任务的返回体。
    """
    def total(provider: str) -> int:
        return sum(
            int(item.get("series") or 0)
            for item in attempts
            if item.get("provider") == provider
        )

    def touched(provider: str) -> bool:
        return any(item.get("provider") == provider for item in attempts)

    nbs_text = (
        f"统计局 {total(PROVIDER_NBS)} 条" if touched(PROVIDER_NBS) else "统计局 0 条（未调用）"
    )
    text = (
        f"{nbs_text} / a-stock-data {total(PROVIDER_ASTOCK)} 条"
        f" / akshare {total(PROVIDER_AKSHARE)} 条"
    )
    failures: List[str] = []
    for item in attempts:
        reason = str(item.get("reason") or "")
        if not reason:
            continue
        dataset = str(item.get("dataset") or "")
        provider_name = str(item.get("provider") or "")
        if dataset and provider_name:
            label = f"{dataset}@{provider_name}"
        else:
            # 谁都没口径的数据集没有「哪一级」可言：只报数据集，不编一个来源名。
            label = dataset or provider_name or "未命名来源"
        entry = f"{label}：{reason}"
        if entry not in failures:
            failures.append(entry)
    if failures:
        text = f"{text}；{'，'.join(failures)}"
    return text


def _gap_left_text(
    unfilled: Any,
    unfillable: Any,
    *,
    untried: Any = (),
    prefix: str = "，",
    suffix: str = "",
) -> str:
    """缺口剩余部分：没补到、没有降级口径、这一轮没打，三种缺口分开写。

    「这一轮没打」单独一句是必须的：离线复核时降级段一级都没跑，写成「也没补到」
    等于把「没试过」说成「试过没成」，运维照着这句话去查上游只会查错地方。
    """
    parts: List[str] = []
    left = [str(item) for item in (unfilled or []) if str(item)]
    no_series = [str(item) for item in (unfillable or []) if str(item)]
    skipped = [str(item) for item in (untried or []) if str(item)]
    if left:
        parts.append(f"仍未补到 {'、'.join(left)}")
    if no_series:
        parts.append(f"降级链没有 {'、'.join(no_series)} 的口径")
    if skipped:
        parts.append(f"降级段本次没打 {'、'.join(skipped)}")
    return f"{prefix}{'，'.join(parts)}{suffix}" if parts else ""


def _payload(status: str, **extra: Any) -> Dict[str, Any]:
    """任务结果的统一形状：状态、条数与提示，缺省值填零。"""
    payload: Dict[str, Any] = {
        "task_type": TASK_TYPE,
        "status": status,
        "live": False,
        "series": 0,
        "errors": 0,
        "snapshot_date": None,
        "data_date": None,
        "quadrant": None,
        "attempts": [],
        # 缺口四项是回执形状的一部分，不是「成功时才有」的附加字段：主源失手、整轮取空、
        # 单级取数这几支同样要走这个构造函数，缺省成 ``[]`` 才能让读侧直接下标取值。
        "missing_series": [],
        "unfilled": [],
        "unfillable": [],
        "untried": [],
        # 逐序列缺口（哪条序列、哪一级、为什么没供）：与 missing_series 不是一件事——
        # 前者是逐条记录，后者是序列键字符串。
        "missing": [],
        "stat_snapshot": None,
        "source_used": "",
        "degraded": False,
        "message": "",
    }
    payload.update(extra)
    return payload


def register(registry: Any = None) -> Any:
    """把 :data:`TASK_TYPE` 登记进底座任务类型注册表（导入本模块时自动执行一次）。"""
    if registry is None:
        import scheduler as base_scheduler

        registry = base_scheduler
    registry.register_task_handler(TASK_TYPE, run_daily)
    return registry


register()
