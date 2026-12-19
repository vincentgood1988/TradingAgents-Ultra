"""运行期配置读取：运营端落库的值优先，调用方给的默认值兜底。

取值顺序固定三层，逐层向下回落：

    1) admin_config 里的 ``sysconfig.<键>`` 行（密文行先解密）
    2) fusion_config 覆盖层
    3) 调用方给的默认值

同一层内按别名列表顺序取第一个有值的键；层与层之间是「上层有值就不看下层」，
所以后台把 MAIL_HOST 改成新值后，旧值不再生效。**不读环境变量**：``.env`` 只承载
启动期基础设施（库连接、超管引导、主密钥、运行环境），业务配置只认数据库。

``allow_empty=False`` 跳过空串（空串算未配置，与通知路由的历史口径一致）；
``allow_empty=True`` 只要取到非 ``None`` 就返回，空串是显式清空（与邮件报告服务的历史口径一致）。

读库、解密与引擎解析失败一律降级到下一层并留 warning，不抛异常：配置中心坏了不能让发信停摆。
读取结果进进程内 TTL 缓存，运营端保存配置后调 :func:`invalidate_cache` 立即生效。
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Any, Dict, Sequence, Tuple

LOGGER = logging.getLogger(__name__)

#: 缓存有效期（秒）：运营改完配置最多等这么久自然生效，不需要重启进程。
CACHE_TTL_SEC = 30.0

#: 密文项在 admin_config 里的键前缀，与运营端配置中心的写入口径一致。
SECRET_PREFIX = "sysconfig."

#: 「三层都没取到值」与「取到了值但就是空串」必须分开，否则默认值会被误吞。
_ABSENT: Any = object()

#: 「缓存里没有这一条」的哨兵，同样不能与 ``_ABSENT`` 混用。
_MISS: Any = object()

#: 「拿不到引擎」的哨兵：与调用方显式传 ``None`` 区分开，后者仍按「跟随默认引擎」处理。
_NO_ENGINE: Any = object()

#: 读 ``admin_config`` 时要取的三列：``key`` 是 MySQL 的保留字，拼进语句前一律加反引号。
CONFIG_FIELDS: Tuple[str, ...] = ("key", "value", "is_secret")

#: 谓词里要用的那一列（单列，拼语句时配 ``quote_ident``；列表形态配 ``quote_columns``）。
CONFIG_KEY = "key"

_cache: Dict[Tuple[Tuple[str, ...], bool], Tuple[float, Any]] = {}
_cache_lock = threading.Lock()

#: 命中统计：``db_reads`` 只在真正读库时增长，供「缓存第二次不再查库」的验证使用。
_stats: Dict[str, int] = {
    "db_reads": 0,
    "hits": 0,
    "misses": 0,
    "decrypt_errors": 0,
    "read_errors": 0,
}


def _bump(name: str) -> None:
    with _cache_lock:
        _stats[name] = _stats.get(name, 0) + 1


def stats() -> Dict[str, int]:
    """当前累计计数；返回副本，调用方改不动内部状态。"""
    with _cache_lock:
        return dict(_stats)


def reset_stats() -> None:
    """清零计数，便于在同一进程里重复验证缓存命中。"""
    with _cache_lock:
        for name in _stats:
            _stats[name] = 0


def invalidate_cache() -> int:
    """清空全部缓存，返回被清掉的条目数。"""
    with _cache_lock:
        dropped = len(_cache)
        _cache.clear()
    return dropped


def _default_engine() -> Any:
    """读库用的引擎：运营端注入过就用它，否则跟随融合层的引擎。"""
    from admin import store as admin_store

    override = admin_store.engine_override()
    if override is not None:
        return override
    from fusion import db as fusion_db

    return fusion_db.get_engine()


def _engine_or_skip() -> Any:
    """取默认引擎；解析失败只记一次 warning 并返回「拿不到引擎」哨兵。"""
    try:
        return _default_engine()
    except Exception as exc:  # noqa: BLE001 - 引擎解析失败只降级，不能让调用方炸掉
        _bump("read_errors")
        LOGGER.warning("[runtime] 引擎解析失败，按未配置处理：%s", exc)
        return _NO_ENGINE


def _admin_values(keys: Sequence[str], engine: Any) -> Dict[str, str]:
    """第一层：admin_config 里 ``sysconfig.<键>`` 的行，密文行先解密。"""
    from admin import store as admin_store
    from api.services import auth_service

    from fusion import db as fusion_db

    names = [SECRET_PREFIX + key for key in keys]
    placeholders = ", ".join(f":k{index}" for index in range(len(names)))
    params = {f"k{index}": name for index, name in enumerate(names)}
    _bump("db_reads")
    rows = admin_store.fetch_all(
        f"SELECT {fusion_db.quote_columns(CONFIG_FIELDS)} FROM {admin_store.CONFIG_TABLE} "
        f"WHERE {fusion_db.quote_ident(CONFIG_KEY)} IN ({placeholders})",
        params,
        engine=engine,
    )
    values: Dict[str, str] = {}
    for row in rows:
        name = str(row.get("key") or "")
        if not name.startswith(SECRET_PREFIX):
            continue
        short = name[len(SECRET_PREFIX):]
        raw = "" if row.get("value") is None else str(row.get("value"))
        if not row.get("is_secret"):
            values[short] = raw
            continue
        plain = auth_service.decrypt_secret(raw)
        if plain is None:
            if raw:
                _bump("decrypt_errors")
                LOGGER.warning(
                    "[runtime] %s 解密失败（密文长度 %d），按未配置回落下一层", short, len(raw)
                )
            continue
        values[short] = plain
    return values


def _overlay_values(keys: Sequence[str], engine: Any) -> Dict[str, str]:
    """第二层：fusion_config 覆盖层里的非密文项。"""
    from fusion.config import registry

    _bump("db_reads")
    overrides = registry.load_overrides(engine=engine)
    return {key: str(overrides[key]) for key in keys if key in overrides}


def _pick(values: Dict[str, str], keys: Sequence[str], allow_empty: bool) -> Any:
    for key in keys:
        if key not in values:
            continue
        value = values[key]
        if not allow_empty and not value.strip():
            continue
        return value if allow_empty else value.strip()
    return _ABSENT


def _lookup(keys: Sequence[str], allow_empty: bool, engine: Any) -> Any:
    """三层依次取值；返回字符串，或 ``_ABSENT`` 表示三层都没有。"""
    layers = () if engine is _NO_ENGINE else (_admin_values, _overlay_values)
    for layer in layers:
        try:
            values = layer(keys, engine)
        except Exception as exc:  # noqa: BLE001 - 读库失败只降级，不能让调用方炸掉
            _bump("read_errors")
            LOGGER.warning("[runtime] %s 读取失败，按未配置回落下一层：%s", layer.__name__, exc)
            continue
        found = _pick(values, keys, allow_empty)
        if found is not _ABSENT:
            return found
    return _ABSENT


def _cache_get(cache_key: Tuple[Tuple[str, ...], bool]) -> Any:
    with _cache_lock:
        entry = _cache.get(cache_key)
        if entry is None:
            return _MISS
        deadline, value = entry
        if deadline <= time.monotonic():
            _cache.pop(cache_key, None)
            return _MISS
        _stats["hits"] = _stats.get("hits", 0) + 1
        return value


def _cache_put(cache_key: Tuple[Tuple[str, ...], bool], value: Any) -> None:
    with _cache_lock:
        _stats["misses"] = _stats.get("misses", 0) + 1
        _cache[cache_key] = (time.monotonic() + float(CACHE_TTL_SEC), value)


def runtime_value(
    keys: Sequence[str],
    default: str = "",
    *,
    allow_empty: bool = False,
    engine: Any = None,
) -> str:
    """按别名列表取一个运行期取值，三层回落，取不到返回 ``default``。

    显式传 ``engine`` 时直读不缓存：那条路径归测试与运维脚本，读到的必须是当下真值。
    """
    alias = tuple(dict.fromkeys(str(key) for key in keys if str(key)))
    if not alias:
        return default
    try:
        return _resolve(alias, default, bool(allow_empty), engine)
    except Exception as exc:  # noqa: BLE001 - 契约是「取不到返回默认值」，不向调用方抛
        _bump("read_errors")
        LOGGER.warning("[runtime] 取值失败，返回默认值：%s", exc)
        return default


def _resolve(alias: Tuple[str, ...], default: str, allow_empty: bool, engine: Any) -> str:
    target = _engine_or_skip() if engine is None else engine
    if engine is not None:
        found = _lookup(alias, allow_empty, target)
        return default if found is _ABSENT else found
    cache_key = (alias, allow_empty)
    cached = _cache_get(cache_key)
    if cached is not _MISS:
        return default if cached is _ABSENT else cached
    found = _lookup(alias, allow_empty, target)
    if target is not _NO_ENGINE:
        _cache_put(cache_key, found)
    return default if found is _ABSENT else found


__all__ = [
    "CACHE_TTL_SEC",
    "SECRET_PREFIX",
    "invalidate_cache",
    "reset_stats",
    "runtime_value",
    "stats",
]
