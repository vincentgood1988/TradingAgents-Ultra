"""主源 → 降级链：配置、运行时标识与健康快照。

主源与降级源的关系按 Boss 2026-11-04 定稿口径落地：``A --> B`` 读作「A 是主源、
B 是降级标识」。每个模块一份显式链（``<模块>_PRIMARY`` + ``<模块>_FALLBACKS``），
原有数据源一律保留、只标 ``role: fallback``，不删定义。

三条不变式：

1. **主源先跑，降级只在前一级失败时发生**：链上任何一级成功即停，``source_used``
   写实际取到数的那一级，``degraded`` 只在主源没取到时为真。
2. **降级不抛给前端**：全链失败才抛 :class:`FusionError`，由各业务模块按自己的
   降级口径落成空结果或上一份快照；单级失败只进 ``attempts`` 与日志。
3. **健康快照只记事实**：``primary_ok`` / ``fallback_in_use`` / ``last_source``
   来自最近一次真实取数，没有取数记录时为 ``None``（未知），不假报健康。
"""

from __future__ import annotations

import json
import logging
import threading
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from .errors import FusionError, FusionErrorCode, error_text

logger = logging.getLogger(__name__)

#: 上游库异常的类别：超时 / 断连 / 正文不是 JSON，属于「这一级这次没取到」，降级即可。
#: 其它异常（``AttributeError`` / ``KeyError`` / ``TypeError`` / 普通 ``ValueError`` …）
#: 是适配器自己写错的编程错误，也要降级以免掐断整条链，但必须带完整栈留痕，
#: 不许混成一次普通降级。
#:
#: ``ValueError`` 不进这一组：``int("")`` / 解包长度不对 / 结构读错一类缺陷
#: 全是 ``ValueError``，混进来就会被降级成一行 warning，真缺陷永远看不见。
#: 内容坏掉这一类有三项：``json.JSONDecodeError``，以及解码失败那一族 ``UnicodeError``
#: （``UnicodeDecodeError`` / ``UnicodeEncodeError`` / ``UnicodeTranslateError``）。
#: 后三个是 ``ValueError`` 的子类、却不是 ``JSONDecodeError`` 的子类，不在这里点名就会
#: 被下面的 ``DEFECT_CAUSES`` 认成适配器编程错误：上游给了一段坏字节，日志里留一份完整栈
#: 记成缺陷，真正写错代码的那一类缺陷反而和它混成同一个结论。
#: 经 :func:`fusion.adapters.http.get_json` 取数的适配器已把坏正文归一成 ``FusionError``，
#: 这一项只覆盖自己解析正文、自己解码的适配器。
UPSTREAM_EXCEPTIONS: Tuple[type, ...] = (
    OSError,
    TimeoutError,
    json.JSONDecodeError,
    UnicodeError,
)

#: 被归一成 ``FusionError`` 之后仍然要按缺陷留痕的类别。适配器基类的 ``fetch`` 会把
#: 适配器里的异常包成 ``FusionError`` 再抛，类型信息只剩在被包的那个异常上：只看错误码
#: 分不出「上游坏了」与「适配器自己写错了」。
DEFECT_CAUSES: Tuple[type, ...] = (AttributeError, IndexError, KeyError, TypeError, ValueError)


def defect_cause(exc: BaseException) -> Optional[BaseException]:
    """``FusionError`` 里包着的是不是适配器自己的编程错误；是就返回被包的那个。

    归一化有三条路，三条都要读：基类 ``fetch`` 与 :meth:`FusionError.wrap` 走 ``cause=``
    关键字；适配器自己写 ``raise FusionError(...) from exc`` 时类型只在 ``__cause__`` 上；
    在 ``except`` 块里直接 ``raise FusionError(...)`` 时只在 ``__context__`` 上。
    只认 ``cause`` 的那一版，后两种写法的缺陷会静默退回成一次普通降级。
    """
    for candidate in (getattr(exc, "cause", None), exc.__cause__, exc.__context__):
        if isinstance(candidate, DEFECT_CAUSES) and not isinstance(candidate, UPSTREAM_EXCEPTIONS):
            return candidate
    return None


#: 链上两种角色；``role`` 只做标识与健康判定，不改变取数顺序。
ROLE_PRIMARY = "primary"
ROLE_FALLBACK = "fallback"

#: 各模块的出厂链（主源 + 原有源降级顺序）。原有源一项都没删，只换了位置。
DEFAULT_CHAINS: Dict[str, Dict[str, Any]] = {
    "longhubang": {
        "primary": "lhb_exchange",
        "fallbacks": ("lhb_akshare", "lhb_tushare"),
    },
    "macro": {
        "primary": "macro_official",
        "fallbacks": ("akshare", "nbs"),
    },
    "monitor": {
        "primary": "monitor_tencent",
        "fallbacks": ("tdx", "cn_akshare"),
    },
}

#: 十个链位的跨链位顺序（配置值即链位名）。仅描述优先序与成员归属，不参与取数。
CHAIN_ORDER: Tuple[str, ...] = (
    "tencent",
    "lhb_exchange",
    "sina",
    "nbs",
    "wencai",
    "eastmoney",
    "akshare",
    "tushare",
    "macro",
    "websites",
)

#: 链位 → 成员元组。成员顺序等于其在 :data:`FACTORY_CHAIN` 中的出现顺序（Boss 第 1 条）：
#: 不按字母序、不人工重排，同一份顺序只在这里定义一次。
CHAIN_MEMBERS: Dict[str, Tuple[str, ...]] = {
    "tencent": ("tencent_rank", "tencent_pt", "monitor_tencent", "tencent"),
    "lhb_exchange": ("lhb_exchange",),
    "sina": ("sina_sector", "sina_members", "sina"),
    "nbs": ("nbs",),
    "wencai": ("wencai",),
    "eastmoney": ("eastmoney",),
    "akshare": ("lhb_akshare", "cn_akshare", "akshare"),
    "tushare": ("lhb_tushare",),
    "macro": ("macro_official",),
    "websites": ("sector_board", "sector_flow", "ths_flow", "astock", "tdx", "ths"),
}

#: 具名源 → 链位序号（1 起）。由 :data:`CHAIN_MEMBERS` 派生，不手写第二份。
SOURCE_POSITION: Dict[str, int] = {
    name: index
    for index, position in enumerate(CHAIN_ORDER, start=1)
    for name in CHAIN_MEMBERS[position]
}

#: 全项目唯一优先序（出厂值）：逐链位拼接成员，结果即 22 个具名源按十位链排列。
#: 各字段取全局链与自身支持源的交集，保持这里的顺序；成员顺序只由
#: :data:`CHAIN_MEMBERS` 决定，本常量不再抄第二份源名清单。
FACTORY_CHAIN: Tuple[str, ...] = tuple(
    member for position in CHAIN_ORDER for member in CHAIN_MEMBERS[position]
)

#: 模块 → 配置键名（配置页可改，改的是链而不是代码）。
PRIMARY_KEY = "FUSION_{module}_PRIMARY"
FALLBACKS_KEY = "FUSION_{module}_FALLBACKS"


def primary_key(module: str) -> str:
    return PRIMARY_KEY.format(module=str(module).upper())


def fallbacks_key(module: str) -> str:
    return FALLBACKS_KEY.format(module=str(module).upper())


def split_names(raw: Any) -> Tuple[str, ...]:
    """把 ``"a, b"`` 或序列规范成去空去重的 provider 名元组（保序）。"""
    if raw is None:
        return ()
    parts = str(raw).split(",") if isinstance(raw, str) else [str(item) for item in raw]
    names: List[str] = []
    for part in parts:
        name = part.strip()
        if name and name not in names:
            names.append(name)
    return tuple(names)


def expand_tokens(names: Sequence[str]) -> Tuple[str, ...]:
    """把配置里的 token 序列展开成具名源：链位名 → 成员，具名源原样保留。

    输出保序去重。未知 token 不在这里报错——它既不是链位也不是已登记的具名源时，
    由调用方按配置态处理（4.1）；本函数只负责原样透出，不做静默回落。
    """
    expanded: List[str] = []
    for name in names:
        for member in CHAIN_MEMBERS.get(name, (name,)):
            if member not in expanded:
                expanded.append(member)
    return tuple(expanded)


def global_chain() -> Tuple[str, ...]:
    """全项目唯一优先序：读 ``FUSION_DATA_CHAIN``，缺省用 :data:`FACTORY_CHAIN`。

    「从未配置」与「配成空串」行为一致，都返回出厂链：空串表示沿用出厂顺序，
    不表示空链、也不报错。这是对 :func:`run_chain`「空链 = 报错」旧口径的有意区分，
    新执行器按本函数的语义取链。
    """
    from fusion.config import get_config

    return split_names(get_config().get_str("FUSION_DATA_CHAIN")) or FACTORY_CHAIN


def resolve_sources(spec: Any) -> Tuple[str, ...]:
    """字段可用源 = 全局链 ∩ ``spec.sources``，保持全局链顺序（不是字段声明的顺序）。

    配置里的链位 token 先由 :func:`expand_tokens` 展开成具名源，再与字段支持源求交；
    缺省配置仍返回 :data:`FACTORY_CHAIN` 原样，行为不变。
    """
    supported = set(spec.sources)
    return tuple(name for name in expand_tokens(global_chain()) if name in supported)


@dataclass(frozen=True)
class SourceChain:
    """一个模块的显式链；``primary`` 可为空表示退回「只用降级源」的旧形态。"""

    module: str
    primary: str = ""
    fallbacks: Tuple[str, ...] = ()

    def names(self) -> Tuple[str, ...]:
        """按取数顺序展开：主源在前，降级源依次跟上。"""
        head = (self.primary,) if self.primary else ()
        return head + tuple(name for name in self.fallbacks if name != self.primary)

    def role_of(self, name: str) -> Optional[str]:
        if self.primary and name == self.primary:
            return ROLE_PRIMARY
        return ROLE_FALLBACK if name in self.fallbacks else None

    def describe(self) -> Dict[str, Any]:
        """对外描述：链路、角色与配置键，供健康检查与文档共用。"""
        names = self.names()
        return {
            "module": self.module,
            "primary": self.primary,
            "fallbacks": [name for name in self.fallbacks if name != self.primary],
            "chain": list(names),
            "roles": {name: self.role_of(name) for name in names},
            "keys": {"primary": primary_key(self.module), "fallbacks": fallbacks_key(self.module)},
        }


def build_chain(
    module: str,
    *,
    primary: Optional[str] = None,
    fallbacks: Any = None,
) -> SourceChain:
    """组装链：入参优先（显式注入／旧链覆盖），否则读配置，再否则用出厂链。

    配置只有两态，按 :meth:`fusion.config.FusionConfig.override` 判：**显式给过**的键
    按原值用（空串也是值——主源留空即「只跑降级链」，与登记文案一致；降级链留空即
    「一级都不跑」），**没配过**的键才回落到 :data:`DEFAULT_CHAINS` 的出厂声明。
    不用 ``get()``：``DEFAULT_ENV`` 已把这三个主源预置成具体值，``get()`` 永远非 ``None``，
    「没配」这一态在上层无法表达，``get_str`` 更会把显式空串吞成出厂值。
    """
    default = DEFAULT_CHAINS.get(module) or {}
    if primary is None or fallbacks is None:
        from fusion.config import get_config

        config = get_config()
        if primary is None:
            raw = config.override(primary_key(module))
            primary = str(default.get("primary") or "") if raw is None else raw
        if fallbacks is None:
            raw = config.override(fallbacks_key(module))
            fallbacks = ",".join(default.get("fallbacks") or ()) if raw is None else raw
    return SourceChain(
        module=module,
        primary=str(primary or "").strip(),
        fallbacks=split_names(fallbacks),
    )


def chain_from_csv(module: str, chain: Any) -> SourceChain:
    """把「第一条即主源」的逗号链拆成显式链（旧配置与调用方入参都走这里）。"""
    names = split_names(chain)
    if not names:
        return build_chain(module)
    return SourceChain(module=module, primary=names[0], fallbacks=names[1:])


@dataclass
class ChainOutcome:
    """一次链式取数的结果：取不到数的级只出现在 ``attempts`` 里。

    ``role`` 是**这一次取数用的角色**（由 :func:`run_chain` 判定时写定）。运行态与
    日志都读它，不再各自拿 ``provider_used`` 反查一遍链——同一个事实只算一次。
    """

    chain: SourceChain
    payload: Any = None
    provider_used: str = ""
    source_used: str = ""
    degraded: bool = False
    attempts: List[Dict[str, Any]] = field(default_factory=list)
    role: str = ""

    def meta(self) -> Dict[str, Any]:
        """返回体要写的三个字段：实际来源、是否降级、逐级尝试记录。"""
        return {
            "source_used": self.source_used,
            "degraded": bool(self.degraded),
            "attempts": list(self.attempts),
        }


# ---------------------------------------------------------------------------
# 运行态：最近一次取数的事实（健康检查只读这里，不主动打请求）
# ---------------------------------------------------------------------------

_state_lock = threading.Lock()
_STATE: Dict[str, Dict[str, Any]] = {}


def _record(
    chain: SourceChain,
    *,
    primary_ok: Optional[bool],
    fallback_in_use: bool,
    source_used: str,
    provider_used: str,
    role: str,
) -> None:
    """记一次取数事实；连同**产生这条事实的那条链**（主源 + 降级清单）一起记。

    运行态是进程级的：模块停用、链配置改动之后，上一份事实还留在 ``_STATE`` 里。
    不把链身份一起记下来，读侧就分不出「这条事实说的是当前这条链」还是「说的是已经被换掉的
    那条链」——后者会把一个与当前链无关的 ``primary_ok=False`` 报到健康检查上。
    链身份不止主源一项：``primary=""``（只跑降级链）时「还没取过数」与「真取过」的主源
    都是空串，降级清单换了另一套之后旧事实照样对得上主源那一项，所以降级清单一起记。
    """
    with _state_lock:
        _STATE[chain.module] = {
            # ``primary_ok`` 有三种取值：主源成了 / 主源失手 / 不适用（N 了也没有主源可成）。
            # 后两种都压成 ``bool`` 的话，「不适用」会被读成「主源失手」。
            "primary_ok": None if primary_ok is None else bool(primary_ok),
            "fallback_in_use": bool(fallback_in_use),
            "last_source": str(source_used or ""),
            "last_provider": str(provider_used or ""),
            "last_role": role,
            "fetched_primary": str(chain.primary or ""),
            # 产生这条事实的那条链的降级清单；与主源一起构成链身份（见本函数说明）。
            "fetched_fallbacks": list(chain.fallbacks),
        }


#: 上游异常明细里登记缺口名单的键：取数失败的标的写 ``missing``，
#: 归一不出交易所前缀的入参写 ``unreadable``；两者都是「这一只没读数」。
NAMED_GAP_KEYS: Tuple[str, ...] = ("missing", "unreadable")


def named_gap(details: Any) -> List[str]:
    """异常明细里点名的缺口标的（``missing`` + ``unreadable``，去空去重保序）。

    适配器整轮取空时把缺口写在自己的 ``FusionError.details`` 里。链上逐级兜住这个异常后
    只留一句 ``message``，点名的名单就在降级段门前消失：降级段只补到一部分时，
    剩下的标的既不在行情里、也不在缺值清单里，与「这只根本没点名」长得一样。
    """
    if not isinstance(details, Mapping):
        return []
    named: List[str] = []
    for key in NAMED_GAP_KEYS:
        raw = details.get(key) or ()
        if not isinstance(raw, (list, tuple, set)):
            continue
        for item in raw:
            text = str(item)
            if text and text not in named:
                named.append(text)
    return named


def role_from_chain(chain: SourceChain, name: str) -> str:
    """某个 provider 在这条链上的角色；链上没它的位置时按降级源记（不假报主源）。"""
    return chain.role_of(name) or ROLE_FALLBACK


def remember(outcome: ChainOutcome) -> None:
    """把一次成功取数的事实记进运行态。

    角色取 ``outcome.role``（取数当时判定的那一个），只在缺省时才回查链：
    两处各算一次，同一份链读出两个角色只是时间问题。

    链上没有主源（``primary=""``，即文档里写的「只跑降级链」）时不记降级：那一级就是
    配置里唯一的来源，没有任何东西在兜底。``primary_ok`` 记未知（``None``，与「还没取过
    数」同一个值，读侧只看它是不是 ``False``），``fallback_in_use`` 记假——记成真会让
    健康检查长期挂着一个不存在的故障。
    """
    role = outcome.role or role_from_chain(outcome.chain, outcome.provider_used)
    if not outcome.chain.primary:
        _record(
            outcome.chain,
            primary_ok=None,
            fallback_in_use=False,
            source_used=outcome.source_used,
            provider_used=outcome.provider_used,
            role=role,
        )
        return
    _record(
        outcome.chain,
        primary_ok=role == ROLE_PRIMARY,
        fallback_in_use=role != ROLE_PRIMARY,
        source_used=outcome.source_used,
        provider_used=outcome.provider_used,
        role=role,
    )


def remember_failure(chain: SourceChain) -> None:
    """全链失败：有主源时记「主源没取到数」，``last_source`` 清空、不留上次的成功值。

    链上没有主源（``primary=""``，即文档里写的「只跑降级链」）时与 :func:`remember` /
    :func:`remember_degraded` 对齐，记未知（``None``）而不是失败：那种配置下压根没有主源
    可失败，记成 ``False`` 会让健康检查长期挂着一个不存在的故障，读侧也分不出
    「主源挂了」与「这一级就是配置里唯一的来源」。
    """
    _record(
        chain,
        primary_ok=None if not chain.primary else False,
        fallback_in_use=False,
        source_used="",
        provider_used="",
        role="",
    )


def remember_partial_primary(
    chain: SourceChain, *, source_used: str, provider_used: str = ""
) -> None:
    """主源只取到一部分、降级段一条也没补上：记「主源残缺」，不记「降级在跑」。

    :func:`remember_degraded` 的前提是降级源真的供了数。缺口没补上时没有任何降级源
    在供数，写成 ``fallback_in_use=True`` 会让健康检查显示降级链在跑，而 ``last_provider``
    记的又是主源自己——两句话自相矛盾。缺口本身由业务字段（``degraded`` /
    ``missing_series``）表达，运行态这里只把 ``primary_ok`` 记成不成立，来源照实写主源。

    链上没有主源（``primary=""``，即文档里写的「只跑降级链」）时与 :func:`remember`
    对齐，``primary_ok`` 记未知（``None``）而不是失败：那种配置下压根没有主源可残缺，
    记成 ``False`` 会让健康检查长期挂着一个不存在的故障，读侧也分不出「主源供得残缺」与
    「这条链压根没有主源」。

    角色按 :func:`role_from_chain` 取供数的那一级，与 :func:`remember` 同一口径：
    ``ROLE_PRIMARY`` 会把这一级标成一条并不存在的主源，留空又会让「有来源」的数据读成
    「有来源、没角色」，读侧分不出这条数据是哪一级供的。只有 :func:`remember_failure`
    那种整条链一条来源都没有的情形才留空。
    """
    if not chain.primary:
        provider = provider_used or source_used
        _record(
            chain,
            primary_ok=None,
            fallback_in_use=False,
            source_used=source_used,
            provider_used=provider,
            role=role_from_chain(chain, provider),
        )
        return
    _record(
        chain,
        primary_ok=False,
        fallback_in_use=False,
        source_used=source_used,
        provider_used=provider_used or source_used,
        role=ROLE_PRIMARY,
    )


def remember_degraded(
    chain: SourceChain, *, source_used: str, provider_used: str = ""
) -> None:
    """降级段取到数时记一笔：主源没成，本次走的是降级源。

    前提是**降级源真的供了数**。主源自己只覆盖一部分、降级段一条都没跑的形态走
    :func:`remember_partial_primary`：那种取数里没有任何降级源在供数，写成
    ``fallback_in_use=True`` 与 ``last_provider`` 记的主源自相矛盾。

    降级段不是单个适配器（例如宏观的 akshare → 统计局两级），故由调用方给出
    实际用到的 ``provider_used``，不在这里猜。

    链上没有主源（``primary=""``）时同样不记降级：供数的这一级就是配置里的唯一来源，
    没有主源失手这件事，``primary_ok`` 记未知、``fallback_in_use`` 记假。
    """
    if not chain.primary:
        _record(
            chain,
            primary_ok=None,
            fallback_in_use=False,
            source_used=source_used,
            provider_used=provider_used or source_used,
            role=ROLE_FALLBACK,
        )
        return
    _record(
        chain,
        primary_ok=False,
        fallback_in_use=True,
        source_used=source_used,
        provider_used=provider_used or source_used,
        role=ROLE_FALLBACK,
    )


def module_state(module: str) -> Dict[str, Any]:
    """模块的运行态；``primary_ok`` 为 ``None`` 表示「主源成不成」无从谈起。

    两种情形会读到 ``None``：还没取过数；以及这条链没有配主源（``primary=""``）——
    那种配置下没有任何主源可成，记成 ``False`` 会被读成「主源失手」。

    ``fetched_primary`` / ``fetched_fallbacks`` 是产生这份事实的那条链的主源与降级清单，
    没有取数记录时分别是空串与空表。读侧拿这一对与当前链比：主源要相同，记下的来源也要
    都还在当前链上（判据见 ``api/fusion/router.py`` 的 ``_same_chain``）。只比主源不够——
    ``primary=""`` 时「还没取过数」与「真取过」的主源都是空串，判据分不开这两种状态，
    另一条降级链跑出来的旧事实会被当成当前链的读数。
    """
    with _state_lock:
        entry = _STATE.get(module)
        if entry is None:
            return {
                "primary_ok": None,
                "fallback_in_use": False,
                "last_source": "",
                "last_provider": "",
                "last_role": "",
                "fetched_primary": "",
                "fetched_fallbacks": [],
            }
        return dict(entry)


def reset_state() -> None:
    """清空运行态（供测试与手动复位；不改配置、不动适配器）。"""
    with _state_lock:
        _STATE.clear()


# ---------------------------------------------------------------------------
# 链式取数
# ---------------------------------------------------------------------------

def _registry_getter(registry: Any, chain: SourceChain) -> Callable[[str], Any]:
    """取注册表的 ``get``：没有它就是调用方契约错误，不当成「每个源都没注册」。

    ``hasattr(registry, "get")`` 那种写法会把「传错对象」降级成「链上每一级都未注册」：
    整条链照样跑完，调用方最后收到 ``FUSION_PROVIDER_UNAVAILABLE``（数据源全部不可用），
    真正的原因——注册表不满足 ``get(name) -> adapter`` 的契约——一个字都不会留下。
    """
    getter = getattr(registry, "get", None)
    if not callable(getter):
        raise FusionError(
            FusionErrorCode.INVALID_PARAM,
            f"{chain.module} 的适配器注册表没有 get()，无法按链取数（收到 {type(registry).__name__}）",
            details={"module": chain.module, "registry": type(registry).__name__},
        )
    return getter


def _level_failure(
    module: str, name: str, role: str, exc: BaseException, *, stage: str = "取数"
) -> Dict[str, Any]:
    """一级失败（查表取用或取数抛出同一类异常）的尝试记录：两处只写一份。

    「查注册表就抛」与「适配器取数抛」对整条链是同一件事：本级没拿到数，继续降级。
    只有一条不许省——非上游类的异常必须按缺陷留完整栈，不能被一行 warning 埋掉。
    """
    unexpected = not isinstance(exc, UPSTREAM_EXCEPTIONS)
    item: Dict[str, Any] = {
        "provider": name,
        "role": role,
        "code": str(getattr(exc, "code", "") or FusionErrorCode.UPSTREAM_ERROR.code),
        # 裁定表第 22 行（任务 I-7）：尝试记录的 message 按出口分级——运营端读原文（排障），
        # 用户端读「摘要 + request_id」。完整栈照旧各自留在下面的 logger 里。
        "message": error_text(exc),
    }
    if unexpected:
        item["unexpected"] = True
        logger.exception(
            "%s 主/降级源 %s %s时抛出非上游类异常（%s），已按本级失败处理，属适配器缺陷",
            module,
            name,
            stage,
            type(exc).__name__,
        )
    else:
        logger.warning(
            "%s 主/降级源 %s %s时抛出上游异常（%s）：%s",
            module,
            name,
            stage,
            type(exc).__name__,
            exc,
        )
    return item


def auto_failover_enabled() -> bool:
    """主源失败是否自动切到备用源：默认开启，与注册表默认值同口径。

    关闭后 :func:`run_chain` 只跑链上第一级（主源），失败即报错、不再降级——
    龙虎榜 / 宏观 / 盯盘三条链共用这一个开关，关一次三条链同时生效。
    """
    from fusion.config import get_config

    return get_config().get_bool("FUSION_AUTO_FAILOVER", True)


def run_chain(
    registry: Any,
    chain: SourceChain,
    *args: Any,
    **kwargs: Any,
) -> ChainOutcome:
    """按链依次取数：首个成功即返回，全链失败抛 ``FUSION_PROVIDER_UNAVAILABLE``。

    ``FUSION_AUTO_FAILOVER`` 关闭时只尝试第一级：主源留空（「只跑降级链」）的旧形态下
    第一级就是降级链的第一条，同样只跑它一条。
    """
    names = chain.names()
    if not names:
        raise FusionError(FusionErrorCode.INVALID_PARAM, f"{chain.module} 的降级链为空")
    skipped: Tuple[str, ...] = ()
    if not auto_failover_enabled():
        skipped, names = names[1:], names[:1]
    lookup = _registry_getter(registry, chain)
    attempts: List[Dict[str, Any]] = []
    for name in names:
        role = chain.role_of(name) or ROLE_FALLBACK
        try:
            adapter = lookup(name)
        except Exception as exc:
            # 注册表取一次就抛，不许掐断整条链：抛出去既绕过 remember_failure（运行态
            # 停在上一轮），调用方收到的也是一段原样异常而不是 FusionError。
            attempts.append(
                _level_failure(chain.module, name, role, exc, stage="查注册表")
            )
            continue
        if adapter is None:
            attempts.append(
                {
                    "provider": name,
                    "role": role,
                    "code": "FUSION_PROVIDER_NOT_REGISTERED",
                    "message": "未注册",
                }
            )
            continue
        try:
            payload = adapter.fetch(*args, **kwargs)
        except FusionError as exc:
            defect = defect_cause(exc)
            gap = named_gap(exc.details)
            attempts.append(
                {
                    "provider": name,
                    "role": role,
                    "code": exc.code,
                    "message": exc.message,
                    **({"unexpected": True} if defect is not None else {}),
                    **({"gap": gap} if gap else {}),
                }
            )
            if defect is None:
                logger.warning(
                    "%s 主/降级源 %s 取数失败（%s）：%s", chain.module, name, role, exc.code
                )
            else:
                # 归一化会把类型信息压成错误码：包在里面的还是适配器自己的编程错误，
                # 就按缺陷留完整栈，别和「上游这次没取到」混成同一条 warning。
                logger.error(
                    "%s 主/降级源 %s 抛出编程错误（%s），已按本级失败处理，属适配器缺陷",
                    chain.module,
                    name,
                    type(defect).__name__,
                    exc_info=(type(defect), defect, defect.__traceback__),
                )
            continue
        except Exception as exc:  # 适配器里的库异常不能掐断整条链，按本级失败继续降级
            attempts.append(_level_failure(chain.module, name, role, exc))
            continue
        source_used = name
        if isinstance(payload, Mapping):
            source_used = str(payload.get("source") or name)
        outcome = ChainOutcome(
            chain=chain,
            payload=payload,
            provider_used=name,
            source_used=source_used,
            degraded=bool(chain.primary) and name != chain.primary,
            attempts=attempts,
            role=role,
        )
        remember(outcome)
        if outcome.degraded:
            logger.warning(
                "%s 主源 %s 未取到数，已降级到 %s（source_used=%s）",
                chain.module,
                chain.primary,
                name,
                source_used,
            )
        else:
            logger.info("%s 取数命中主源 %s（source_used=%s）", chain.module, name, source_used)
        return outcome
    remember_failure(chain)
    if skipped:
        logger.warning(
            "%s 第一级 %s 失败：FUSION_AUTO_FAILOVER 已关闭，不尝试降级链 %s",
            chain.module,
            names[0],
            ",".join(skipped),
        )
    detail = ",".join(names)
    raise FusionError(
        FusionErrorCode.PROVIDER_UNAVAILABLE,
        f"数据源链 {detail} 全部失败",
        details={"attempts": attempts, "module": chain.module, "chain": detail},
    )


def chain_health(modules: Optional[Sequence[str]] = None) -> Dict[str, Dict[str, Any]]:
    """健康检查用的链描述 + 运行态；未声明链的模块不出现。"""
    names = list(modules) if modules is not None else list(DEFAULT_CHAINS)
    result: Dict[str, Dict[str, Any]] = {}
    for module in names:
        chain = build_chain(module)
        entry = chain.describe()
        entry.update(module_state(module))
        result[module] = entry
    return result


__all__ = [
    "CHAIN_MEMBERS",
    "CHAIN_ORDER",
    "DEFAULT_CHAINS",
    "FACTORY_CHAIN",
    "SOURCE_POSITION",
    "global_chain",
    "resolve_sources",
    "ROLE_FALLBACK",
    "ROLE_PRIMARY",
    "ChainOutcome",
    "SourceChain",
    "auto_failover_enabled",
    "build_chain",
    "chain_from_csv",
    "chain_health",
    "defect_cause",
    "expand_tokens",
    "fallbacks_key",
    "NAMED_GAP_KEYS",
    "module_state",
    "named_gap",
    "primary_key",
    "remember",
    "remember_degraded",
    "remember_partial_primary",
    "role_from_chain",
    "remember_failure",
    "reset_state",
    "UPSTREAM_EXCEPTIONS",
    "run_chain",
    "split_names",
]
