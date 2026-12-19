"""字段取数唯一执行器：本地层优先，随后按全局链逐级降级。

入口函数叫 :func:`fetch_field`，不与 :func:`fusion.adapters.chain.run_chain` 同名，避免
import 歧义。异常分类沿用 ``chain.py`` 的 ``UPSTREAM_EXCEPTIONS`` / ``DEFECT_CAUSES``：
上游异常记一次失败继续降级；适配器自己的编程错误同样降级（不能掐断整条链），但尝试
记录里标 ``defect`` 并保留异常类型名，便于和「上游这次没取到」分开排查。
"""

from __future__ import annotations

import asyncio
import logging
import threading
from dataclasses import dataclass, field
from typing import Any, Coroutine, Dict, List, Mapping, Optional, Sequence, Tuple, TypeVar

from tradingagents.dataflows.providers.registry import read_credential

from .breaker import Breaker
from .chain import DEFECT_CAUSES, UPSTREAM_EXCEPTIONS, defect_cause, resolve_sources
from .local_tier import ensure_local_fresh

logger = logging.getLogger(__name__)

T = TypeVar("T")

#: 需要凭据的源 → 凭据键。只登记键名，凭据值不进日志、不进 attempts。
#: 未配凭据的源不构造适配器、不发请求、不计熔断：凭据缺失不是源故障。
SOURCE_CREDENTIALS: Mapping[str, Tuple[str, ...]] = {
    "wencai": ("FUSION_WENCAI_COOKIE",),
    "lhb_tushare": ("FUSION_TUSHARE_TOKEN",),
    "tushare": ("FUSION_TUSHARE_TOKEN",),
    "tdx": ("FUSION_TDX_ENDPOINT",),
}

#: 已告警过的「源 + 凭据键」：同一项每进程只打一次，避免每轮取数刷屏。
_warned_credentials: set = set()
_warn_lock = threading.Lock()


def _missing_credentials(name: str) -> List[str]:
    """该源缺失的凭据键名；不需要凭据的源返回空列表。"""
    keys = SOURCE_CREDENTIALS.get(name)
    if not keys:
        return []
    return [key for key in keys if not read_credential(key)]


def _log_unconfigured(spec: Any, name: str, keys: List[str]) -> None:
    """凭据缺失只告警一次；日志只打键名，绝不打值。"""
    with _warn_lock:
        fresh = [key for key in keys if (name, key) not in _warned_credentials]
        _warned_credentials.update((name, key) for key in fresh)
    for key in fresh:
        logger.warning(
            "%s 字段 %s 的源 %s 缺少凭据 %s，本次跳过（不构造适配器、不发请求、不计熔断）",
            getattr(spec, "module", ""),
            getattr(spec, "name", ""),
            name,
            key,
        )


def run_sync(coro: Coroutine[Any, Any, T], *, thread_name: str = "field-fetch") -> T:
    """同步跑一次异步字段执行器；已在事件循环内就另起线程，避免嵌套 ``asyncio.run``。

    端点跑在线程池时走第一条路径，被异步任务直接调用时走第二条；异常原样带回调用线程。
    ``thread_name`` 由调用方传入，线程转储里仍能看出是哪个模块在等取数。
    """
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    box: dict = {}

    def _worker() -> None:
        try:
            box["value"] = asyncio.run(coro)
        except BaseException as exc:  # noqa: BLE001 - 原样带回调用线程
            box["error"] = exc

    thread = threading.Thread(target=_worker, name=thread_name, daemon=True)
    thread.start()
    thread.join()
    if "error" in box:
        raise box["error"]
    return box.get("value")


@dataclass
class FieldOutcome:
    """一次字段取数的结果：全链失败也返回对象，不向调用方抛链异常。

    步 6 新增三个缝合字段，全部有默认值：旧调用方一行不改，行为与旧版一致。
    """

    ok: bool
    rows: List[dict] = field(default_factory=list)
    source: Optional[str] = None
    degraded: Tuple[str, ...] = ()
    attempts: List[dict] = field(default_factory=list)
    #: 列名 → 实际供数源；多源缝合时按列记账。
    column_sources: Dict[str, str] = field(default_factory=dict)
    #: 全链跑完后仍缺的列；``ok=True`` 且非空表示「部分成功」。
    missing_columns: Tuple[str, ...] = ()
    #: 实际参与缝合的源，按采纳顺序。
    stitched_from: Tuple[str, ...] = ()


def _classify_failure(exc: BaseException) -> Tuple[str, str]:
    """把一次取数异常分成 ``upstream`` / ``defect`` / ``error``，并给出异常类型名。"""
    if isinstance(exc, UPSTREAM_EXCEPTIONS):
        return "upstream", type(exc).__name__
    defect = defect_cause(exc)
    if defect is not None:
        return "defect", type(defect).__name__
    if isinstance(exc, DEFECT_CAUSES):
        return "defect", type(exc).__name__
    for candidate in (getattr(exc, "cause", None), exc.__cause__, exc.__context__):
        if isinstance(candidate, UPSTREAM_EXCEPTIONS):
            return "upstream", type(candidate).__name__
    return "error", type(exc).__name__


def _is_blank(value: Any) -> bool:
    """单元格是否为空：``None``、空串、``NaN`` / ``pd.NA`` / ``NaT`` 都算空。

    0 与 ``False`` 是真值；字符串 ``"nan"`` 也是真值（它是一段文本，不是缺失标记）。
    pandas 可用时先走它的缺失判定：``pd.NA`` 的 ``!=`` 返回它自身、``numpy.nan`` 的
    返回 ``numpy.bool_``，靠自比较虽能判出来，但走的是「不可布尔化」的边角分支；
    显式判定更稳。容器/数组的 ``pd.isna`` 结果是数组，不是「这一格空不空」的答案，
    此时再退回逐值自比较。
    """
    if value is None:
        return True
    if isinstance(value, str):
        return value == ""
    try:
        import pandas as pd
    except ImportError:  # pragma: no cover - 项目依赖 pandas，仅防御
        pd = None
    if pd is not None:
        try:
            missing = pd.isna(value)
        except (TypeError, ValueError):
            missing = None
        # 标量判定（Python bool 或 numpy.bool_）才是本格的答案；数组形状的判定跳过。
        if isinstance(missing, bool) or getattr(missing, "shape", None) == ():
            return bool(missing)
    try:
        unequal = value != value
    except (TypeError, ValueError):
        return False
    except Exception:  # noqa: BLE001 - 不可比较的对象按「非空」处理，不把它当缺口
        return False
    if unequal is value:  # 兜底：没有 pandas 时 ``pd.NA != pd.NA`` 仍返回它自身
        return True
    try:
        return bool(unequal)  # NaN 不等于自身
    except (TypeError, ValueError):
        return False


def _row_key(row: Mapping[str, Any], key: Sequence[str]) -> Tuple[Any, ...]:
    """按声明列取行标识；缺列记 ``None``，不可哈希的整格值转成 ``repr``。

    键列正常都是代码/日期这类标量；上游回一格 list/ndarray 时不能让它把整次取数炸掉。
    """
    values = []
    for name in key:
        value = row.get(name)
        try:
            hash(value)
        except TypeError:
            value = repr(value)
        values.append(value)
    return tuple(values)


def _stitch(
    current: Sequence[Mapping[str, Any]],
    partial: Sequence[Mapping[str, Any]],
    key: Sequence[str],
    columns: Sequence[str],
    *,
    source: Optional[str] = None,
    new_row_columns: Optional[Sequence[str]] = None,
) -> Tuple[List[dict], Dict[str, str]]:
    """把 ``partial`` 缝进 ``current``：先到为准，只填空，不覆盖已有真值。

    纯函数：不读 IO，也不改入参——``current`` 与 ``partial`` 里的行对象在调用后逐格不变；
    合并都在副本上做。语义：

    - 行按 ``key`` 对齐；当前没有的行键直接补出一条新行（是否允许补新行由执行器按
      ``FieldSpec.extend_keys`` 过滤后再传进来）；
    - 只填 ``columns`` 里当前为 ``None`` / ``NaN`` / 空串的单元格，已有值不覆盖；
    - 新行还可以从 ``new_row_columns`` 取值（缺省等于 ``columns``）。这一路只填新行，
      不参与 ``filled`` 记账：列来源仍归首次供该列的源；
    - 返回 ``(合并后的行列表, 本次新增的列 → 来源映射)``；``source`` 为空时映射值是空串。
    """
    merged = _dedupe_rows(current, key)  # 出参行一律是副本，先在这里复制一层
    index = {_row_key(row, key): row for row in merged}
    filled: Dict[str, str] = {}
    fill_columns = tuple(columns)
    new_columns = tuple(new_row_columns) if new_row_columns is not None else fill_columns
    data_columns = set(fill_columns) | set(new_columns)
    for row in partial:
        row_key = _row_key(row, key)
        target = index.get(row_key)
        is_new = target is None
        if is_new:
            target = {name: row.get(name) for name in key}
        else:
            # 已有行也在副本上改：入参行对象一个字段都不动。
            target = dict(target)
            index[row_key] = target
        newly: Dict[str, str] = {}
        for column in fill_columns:
            value = row.get(column)
            if _is_blank(value) or not _is_blank(target.get(column)):
                continue
            target[column] = value
            newly[column] = source or ""
        if is_new:
            for column in new_columns:
                if column in fill_columns:
                    continue
                value = row.get(column)
                if _is_blank(value) or not _is_blank(target.get(column)):
                    continue
                target[column] = value
            if not any(not _is_blank(target.get(column)) for column in data_columns):
                # 只有键、没有任何数据：不新增空行（否则会把上游噪声写进库和返回体）。
                continue
            index[row_key] = target
        filled.update(newly)
    return list(index.values()), filled


def _dedupe_rows(rows: Sequence[Mapping[str, Any]], key: Sequence[str]) -> List[dict]:
    """按行键去重，先到为准；保证 ``index`` 与返回行始终一一对应。

    上游重复键（含键列为空导致的同一个 ``(None, ...)``）若不去重，索引只能指向最后
    一行，补齐会落到那一行而更早的同键行永远补不上。
    """
    seen = set()
    unique: List[dict] = []
    for row in rows:
        row_key = _row_key(row, key)
        if row_key in seen:
            continue
        seen.add(row_key)
        unique.append(dict(row))
    return unique


def _key_extension_allowed(
    row_key: Tuple[Any, ...],
    index: Mapping[Tuple[Any, ...], dict],
    key: Sequence[str],
    extend_keys: Optional[Sequence[str]],
) -> bool:
    """后续源能否用这个行键补出新行。

    ``extend_keys`` 是允许变化的键列名子集：其余键列必须与已采纳的某一行一致。
    ``None`` 表示不允许补新行；空集合同样不允许。全部键列都可扩展时，任何新键都收。
    """
    if extend_keys is None:
        return False
    extendable = set(extend_keys)
    if not extendable:
        return False
    fixed = [(position, name) for position, name in enumerate(key) if name not in extendable]
    if not fixed:
        return True
    for existing in index:
        if all(existing[position] == row_key[position] for position, _ in fixed):
            return True
    return False


def _adoptable_rows(
    rows: Sequence[Mapping[str, Any]],
    index: Mapping[Tuple[Any, ...], dict],
    key: Sequence[str],
    extend_keys: Optional[Sequence[str]],
) -> List[Mapping[str, Any]]:
    """后续源能参与缝合的行：已有行键，或落在 ``extend_keys`` 允许的补行范围。"""
    accepted: List[Mapping[str, Any]] = []
    for row in rows:
        row_key = _row_key(row, key)
        if row_key in index or _key_extension_allowed(row_key, index, key, extend_keys):
            accepted.append(row)
    return accepted


def _persist(spec: Any, rows: Sequence[Mapping[str, Any]]) -> Optional[str]:
    """把已采纳的行交给 ``write_local``；返回写入异常类型名，正常返回 ``None``。

    写库失败不撤销已取数据、不阻断下一源（设计 5.5 第 6 条），只在调用方留痕。
    传副本：写入方不能反向改执行器手里的行。
    """
    writer = getattr(spec, "write_local", None)
    if writer is None or not rows:
        return None
    # 只有键、没有任何声明列值的行先不落库：后续源可能补上，收尾再按真实缺口写 NULL。
    columns = tuple(getattr(spec, "columns", None) or ())
    if columns:
        rows = [
            row for row in rows if any(not _is_blank(row.get(column)) for column in columns)
        ]
        if not rows:
            return None
    # 只捕 Exception：CancelledError / KeyboardInterrupt 是取消信号，吞掉会让任务停不下来。
    try:
        writer([dict(row) for row in rows])
    except Exception as exc:  # noqa: BLE001 - 落库失败是持久化问题，不是取数门槛
        logger.warning(
            "%s 字段 %s 落库失败（%s），已取数据保留并继续补下一源",
            getattr(spec, "module", ""),
            getattr(spec, "name", ""),
            type(exc).__name__,
            exc_info=(type(exc), exc, exc.__traceback__),
        )
        return type(exc).__name__
    return None


def _read_local(spec: Any, ctx: Mapping[str, Any], attempts: List[dict]) -> Optional[List[dict]]:
    """第 0 级：本地新鲜时读本地；不新鲜时投递后台补数后仍返回 ``None`` 继续走网络链。

    本地层是加速层，不是唯一来源：判定或读取抛异常时按本级失败降级，不能把整次取数掐断。
    落后只投递补数、立即返回，不等待补数完成；``ctx["backfill_scheduler"]`` 可注入
    受控调度器，缺省用进程内共享调度器。
    ``ctx["skip_local"]`` 为真时跳过这一级：显式刷新要按链实取，不能被已有快照顶替。
    """
    tier = getattr(spec, "local_tier", None)
    if tier is None:
        return None
    if ctx.get("skip_local"):
        attempts.append({"provider": "local", "ok": False, "reason": "skipped"})
        return None
    try:
        freshness = ensure_local_fresh(tier, scheduler=ctx.get("backfill_scheduler"))
    except Exception as exc:  # noqa: BLE001 - 本地判定失败也必须降级到网络链
        reason, error = _classify_failure(exc)
        _log_failure(spec, "local", reason, exc)
        attempts.append(
            {"provider": "local", "ok": False, "reason": reason, "error": error}
        )
        return None
    if freshness.state != "fresh":
        attempts.append(
            {
                "provider": "local",
                "ok": False,
                "reason": freshness.state,
                "backfill_scheduled": freshness.backfill_scheduled,
            }
        )
        return None
    reader = getattr(spec, "read_local", None)
    if reader is None:
        logger.warning(
            "%s 字段 %s 声明了本地层但没有 read_local，第 0 级按无读取器跳过",
            getattr(spec, "module", ""),
            getattr(spec, "name", ""),
        )
        attempts.append({"provider": "local", "ok": False, "reason": "no_reader"})
        return None
    try:
        rows = reader(ctx)
    except Exception as exc:  # noqa: BLE001 - 本地读取失败也必须降级到网络链
        reason, error = _classify_failure(exc)
        _log_failure(spec, "local", reason, exc)
        attempts.append(
            {"provider": "local", "ok": False, "reason": reason, "error": error}
        )
        return None
    if rows:
        attempts.append({"provider": "local", "ok": True, "reason": "fresh"})
        return list(rows)
    attempts.append({"provider": "local", "ok": False, "reason": "empty"})
    return None


async def fetch_field(
    spec: Any,
    ctx: Mapping[str, Any],
    *,
    breaker: Optional[Breaker] = None,
) -> FieldOutcome:
    """唯一字段取数入口：本地层优先，随后按全局链顺序逐级尝试。

    未声明 ``key`` 的字段保持旧口径：首个成功源整表返回。声明了 ``key`` 的字段按
    ``spec.columns`` 逐源补齐：每源采纳后先落库，再进下一源；全链跑完后给出
    ``column_sources`` / ``missing_columns`` / ``stitched_from``。
    """
    active = breaker if breaker is not None else Breaker(getattr(spec, "breaker", None))
    attempts: List[dict] = []
    degraded: List[str] = []

    local_rows = _read_local(spec, ctx, attempts)
    if local_rows is not None:
        return FieldOutcome(
            ok=True, rows=local_rows, source="local", degraded=(), attempts=attempts
        )

    key = getattr(spec, "key", None)
    # 空元组没有行标识，按「未声明 key」处理；否则所有行会塌成同一个键。
    stitch = bool(key)
    columns = tuple(getattr(spec, "columns", None) or ())
    base_rows: List[dict] = []
    index: Dict[Tuple[Any, ...], dict] = {}
    remaining = set(columns)
    column_sources: Dict[str, str] = {}
    stitched_from: List[str] = []

    pending = resolve_sources(spec)
    #: 调用方注入的源：适配器对象是替身，凭据门槛不适用（源本身可能未配凭据）。
    credential_exempt = set(ctx.get("credential_exempt") or ())
    if stitch and not remaining and not getattr(spec, "extend_keys", None):
        # 本次开始就没有缺口（``columns`` 为空）：不进源循环，省掉一次多余迭代。
        pending = ()
    #: 调用方钉住的行键（如盯盘本轮要问的标的）：全部出现后即可停止扩展，不再为
    #: 「补新行」白跑后面的源。缺省 ``None`` 表示行集不设上限（宏观按序列求并集）。
    requested_keys = ctx.get("requested_keys")
    requested = (
        {_row_key(dict(zip(key, item)), key) for item in requested_keys}
        if requested_keys is not None and key
        else None
    )

    def _all_requested_present() -> bool:
        return requested is not None and all(item in index for item in requested)

    for name in pending:
        # 钉住的行键都拿到就停：即使还有可选列没齐，也不为此再问下一源（盯盘主源命中即停）。
        if stitch and base_rows and _all_requested_present():
            break
        # 列补齐完成就停；声明了非空 ``extend_keys`` 的字段还要继续找后续源的新行键。
        if stitch and base_rows and not remaining and not getattr(spec, "extend_keys", None):
            break
        missing = [] if name in credential_exempt else _missing_credentials(name)
        if missing:
            _log_unconfigured(spec, name, missing)
            attempts.append(
                {
                    "provider": name,
                    "ok": False,
                    "reason": "unconfigured",
                    "credential": missing,
                    # 本次没有向该源发过请求：与「问过了源没有」必须分开（9.3.2）。
                    "skipped_for_credential": True,
                }
            )
            degraded.append(name)
            continue

        allowed, note, grant = active.allow(name)
        if not allowed:
            attempts.append(
                {"provider": name, "ok": False, "reason": "breaker", "detail": note}
            )
            degraded.append(name)
            continue

        # 凭证在 finally 里兜底归还：本级若被 CancelledError / KeyboardInterrupt 打断，
        # 试探标记也不会挂到 probe_stale_sec 到期，期间该来源不会被误判「试探在途」。
        try:
            try:
                adapter = spec.make_adapter(name)
            except Exception as exc:  # noqa: BLE001 - 工厂写错也不能掐断整条链
                # 工厂失败不是来源失败：没有向来源发过请求，不记熔断失败，只归还试探。
                reason, error = _classify_failure(exc)
                _log_failure(spec, name, reason, exc)
                attempts.append(
                    {"provider": name, "ok": False, "reason": reason, "error": error}
                )
                degraded.append(name)
                continue

            if adapter is None:
                attempts.append(
                    {"provider": name, "ok": False, "reason": "unsupported"}
                )
                degraded.append(name)
                continue

            fetch_ctx: Mapping[str, Any] = ctx
            if stitch and base_rows:
                # 只把还缺的列与行键交给适配器；不能按列拆请求的源照旧返回整表，
                # 执行器只采纳 ``remaining`` 里的列（设计 5.6 第 1 条）。
                hints: Dict[str, Any] = {}
                if not getattr(spec, "extend_keys", None):
                    hints["only_columns"] = tuple(sorted(remaining))
                    hints["only_keys"] = tuple(
                        row_key
                        for row_key, row in index.items()
                        if any(_is_blank(row.get(column)) for column in remaining)
                    )
                elif requested is not None:
                    # 行集有上限时只把「还没出现的行键」交给适配器：补新行不该把
                    # 已经拿到的标的再问一遍（盯盘逐票补缺）。声明「行集可扩展」但
                    # 调用方没钉上限时不裁剪——宏观要的是整条链的并集。
                    hints["only_keys"] = tuple(
                        item for item in requested if item not in index
                    )
                fetch_ctx = {**ctx, **hints}
            try:
                rows = adapter.fetch(fetch_ctx)
            except Exception as exc:  # noqa: BLE001 - 上游异常与适配器缺陷都按本级失败降级
                reason, error = _classify_failure(exc)
                opening = active.record_failure(name, grant)
                _log_failure(spec, name, reason, exc)
                item = {"provider": name, "ok": False, "reason": reason, "error": error}
                if opening:
                    item["breaker"] = opening
                attempts.append(item)
                degraded.append(name)
                continue

            if not rows:
                opening = active.record_empty(name, grant)
                item = {"provider": name, "ok": False, "reason": "empty"}
                if opening:
                    item["breaker"] = opening
                attempts.append(item)
                degraded.append(name)
                continue

            if not stitch:
                active.record_success(name, grant)
                attempts.append({"provider": name, "ok": True, "reason": "ok"})
                return FieldOutcome(
                    ok=True,
                    rows=list(rows),
                    source=name,
                    degraded=tuple(degraded),
                    attempts=attempts,
                )

            if not base_rows:
                # 首源定基线：行集与已有列以它为准。重复键先到为准。
                active.record_success(name, grant)
                base_rows = _dedupe_rows(rows, key)
                index = {_row_key(row, key): row for row in base_rows}
                stitched_from.append(name)
                supplied = [
                    column
                    for column in columns
                    if any(not _is_blank(row.get(column)) for row in base_rows)
                ]
                for column in supplied:
                    column_sources[column] = name
                    remaining.discard(column)
                write_error = _persist(spec, base_rows)
                item = {
                    "provider": name,
                    "ok": True,
                    "reason": "ok",
                    "adopted": len(supplied),
                    "columns_left": sorted(remaining),
                }
                if write_error:
                    item["write_error"] = write_error
                attempts.append(item)
                if not remaining and not getattr(spec, "extend_keys", None):
                    break
                continue

            active.record_success(name, grant)
            accepted = _adoptable_rows(
                rows, index, key, getattr(spec, "extend_keys", None)
            )
            adopted = 0
            added = 0
            if accepted:
                before = len(base_rows)
                merged, filled = _stitch(
                    base_rows,
                    accepted,
                    key,
                    tuple(remaining),
                    source=name,
                    new_row_columns=columns,
                )
                base_rows = merged
                added = len(base_rows) - before
                index = {_row_key(row, key): row for row in base_rows}
                if filled:
                    column_sources.update(filled)
                    remaining.difference_update(filled)
                    adopted = len(filled)
            write_error = _persist(spec, base_rows) if (adopted or added) else None
            if adopted or added:
                stitched_from.append(name)
            item = {
                "provider": name,
                "ok": True,
                "reason": "ok",
                "adopted": adopted,
                "columns_left": sorted(remaining),
            }
            if write_error:
                item["write_error"] = write_error
            attempts.append(item)
            if not remaining and not getattr(spec, "extend_keys", None):
                break
            continue
        finally:
            active.abort(name, grant)

    if stitch and base_rows:
        return FieldOutcome(
            ok=True,
            rows=base_rows,
            source=(
                "+".join(stitched_from)
                if len(stitched_from) > 1
                else (stitched_from[0] if stitched_from else None)
            ),
            degraded=tuple(degraded),
            attempts=attempts,
            column_sources=dict(column_sources),
            missing_columns=tuple(sorted(remaining)),
            stitched_from=tuple(stitched_from),
        )

    return FieldOutcome(
        ok=False,
        rows=[],
        source=None,
        degraded=tuple(degraded),
        attempts=attempts,
        missing_columns=tuple(sorted(remaining)) if stitch else (),
    )


def _log_failure(spec: Any, name: str, reason: str, exc: BaseException) -> None:
    """缺陷留完整栈，上游失败只留一行 warning。"""
    module = getattr(spec, "module", "")
    field_name = getattr(spec, "name", "")
    if reason == "defect":
        logger.error(
            "%s 字段 %s 的源 %s 抛出编程错误（%s），已按本级失败降级",
            module,
            field_name,
            name,
            type(exc).__name__,
            exc_info=(type(exc), exc, exc.__traceback__),
        )
    else:
        logger.warning(
            "%s 字段 %s 的源 %s 取数失败（%s）：%s",
            module,
            field_name,
            name,
            type(exc).__name__,
            exc,
        )


__all__ = ["FieldOutcome", "fetch_field", "run_sync"]
