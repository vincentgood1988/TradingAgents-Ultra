"""东财 / 问财请求的代理池：运营端落库配置 → 定时拉取 → 逐次随机注入。

取值口径（四项只读库，不读环境变量）：

- ``PROXY_ENABLED`` / ``PROXY_API_URL`` / ``PROXY_API_KEY`` / ``PROXY_FETCH_INTERVAL``
  由运营端 ``admin/sysconfig.py`` 声明，落在 ``fusion_config`` 与 ``admin_config`` 两张表里；
- 本模块通过 provider 凭据注入通道（:func:`registry.read_credential`）取值，源头仍是库，
  不新增第二套读取路径。

注入点只有两处，共用本模块的 :func:`proxy_for_request`：

- 问财：``patch_requests`` 打在被 pywencai 实际使用的会话上；
- 东财：``EastmoneyChannel.get`` 每次请求前取一个代理。

开关关闭时不读池、不拉取、不注入；池为空时直连并留一条日志；拉取失败保留上一批。
代理地址含密码时，日志与异常文案一律只出现打码后的地址。
拉取请求把密钥放在 ``X-API-Key`` 请求头；拉取地址与密钥都不写日志。
"""

from __future__ import annotations

import json
import logging
import random
import re
import threading
import time
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

import requests

logger = logging.getLogger(__name__)

#: 四项配置键：与 ``admin/sysconfig.py`` 的 ``PROXY_ITEMS`` 同名，不新造键。
CONFIG_ENABLED = "PROXY_ENABLED"
CONFIG_API_URL = "PROXY_API_URL"
CONFIG_API_KEY = "PROXY_API_KEY"
CONFIG_FETCH_INTERVAL = "PROXY_FETCH_INTERVAL"

#: 出厂拉取间隔（秒）：配了非法值或没配时用它。
DEFAULT_FETCH_INTERVAL_SEC = 300
#: 拉取服务商接口的超时（秒）。
FETCH_TIMEOUT_SEC = 10.0
#: 四项配置的进程内缓存有效期（秒）：运营端保存后最多等这么久自然生效。
SETTINGS_TTL_SEC = 30.0

#: 代理 URL 的形态：``scheme://[user:pass@]host:port``；IPv6 主机允许带方括号。
_PROXY_RE = re.compile(
    r"^(?P<scheme>[a-zA-Z][a-zA-Z0-9+.-]*)://"
    r"(?:(?P<user>[^:@/\s]+):(?P<password>[^@/\s]*)@)?"
    r"(?P<host>\[[0-9a-fA-F:]+\]|[A-Za-z0-9._-]+)"
    r":(?P<port>[0-9]{1,5})/?$"
)

#: 真实拉取用的 HTTP 入口；测试替换它即可挡住真实网络。
_http_get: Callable[..., Any] = requests.get

_lock = threading.RLock()
_pool: List[str] = []
_last_used: Optional[str] = None
_empty_warned = False
_settings_cache: Optional[Tuple[float, Dict[str, str]]] = None
_fetch_stop: Optional[threading.Event] = None
_fetch_thread: Optional[threading.Thread] = None


class ProxyRequestError(OSError):
    """经代理请求失败的归因错误；消息里只有打码后的代理地址。

    继承 ``OSError``：与 requests / 网络异常同属上游失败，不按适配器缺陷留栈。
    """


def _truthy(raw: Any) -> bool:
    return str(raw or "").strip().lower() in ("1", "true", "yes", "on")


def _read(name: str, default: str = "") -> str:
    """读一项配置：经 provider 凭据注入通道，源头是运营端库表，不读环境变量。"""
    try:
        from .providers.registry import read_credential

        return str(read_credential(name, default) or default)
    except Exception:  # noqa: BLE001 - 配置中心不可用时按默认值处理
        return default


def _settings() -> Dict[str, str]:
    """四项配置的进程内快照（带 TTL），避免每次请求都读一遍库。"""
    global _settings_cache
    now = time.monotonic()
    with _lock:
        cached = _settings_cache
    if cached is not None and (now - cached[0]) < SETTINGS_TTL_SEC:
        return dict(cached[1])
    values = {
        CONFIG_ENABLED: _read(CONFIG_ENABLED, "false"),
        CONFIG_API_URL: _read(CONFIG_API_URL, ""),
        CONFIG_API_KEY: _read(CONFIG_API_KEY, ""),
        CONFIG_FETCH_INTERVAL: _read(CONFIG_FETCH_INTERVAL, str(DEFAULT_FETCH_INTERVAL_SEC)),
    }
    with _lock:
        _settings_cache = (now, dict(values))
    return values


def invalidate_settings() -> None:
    """丢弃配置缓存：运营端刚保存完配置时调用，下一次读取即按新值。"""
    global _settings_cache
    with _lock:
        _settings_cache = None


def enabled() -> bool:
    return _truthy(_settings().get(CONFIG_ENABLED))


def fetch_interval() -> int:
    raw = str(_settings().get(CONFIG_FETCH_INTERVAL) or "").strip()
    try:
        value = int(float(raw))
    except (TypeError, ValueError):
        return DEFAULT_FETCH_INTERVAL_SEC
    return value if value > 0 else DEFAULT_FETCH_INTERVAL_SEC


def _normalize_proxy(raw: Any) -> Optional[str]:
    """把一行或一个地址片段收成标准代理 URL；不像地址的返回 ``None``。"""
    text = str(raw or "").strip()
    if not text:
        return None
    if "://" not in text:
        text = "http://" + text
    match = _PROXY_RE.match(text)
    if not match:
        return None
    try:
        port = int(match.group("port"))
    except (TypeError, ValueError):
        return None
    if not 0 < port < 65536:
        return None
    return text.rstrip("/")


def _from_json_item(item: Any) -> Optional[str]:
    if isinstance(item, str):
        return _normalize_proxy(item)
    if not isinstance(item, Mapping):
        return None
    host = item.get("ip") or item.get("host")
    port = item.get("port")
    if not host or port in (None, ""):
        return None
    return _normalize_proxy(f"{host}:{port}")


def parse_proxy_payload(text: Any) -> List[str]:
    """解析服务商返回：每行一条地址的纯文本，或带 ``ip`` / ``port`` 字段的 JSON 数组。

    解析不出来返回空列表；JSON 是对象而非数组时抛 ``ValueError``，由调用方保留上一批。
    """
    raw = str(text or "").strip()
    if not raw:
        return []
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError):
        payload = None
    if isinstance(payload, list):
        items = [_from_json_item(item) for item in payload]
    elif payload is not None:
        raise ValueError("JSON 不是数组")
    else:
        items = [_normalize_proxy(line) for line in raw.splitlines()]
    result: List[str] = []
    for item in items:
        if item and item not in result:
            result.append(item)
    return result


def mask_proxy(proxy: Any) -> str:
    """代理地址打码：``user:pass@`` 里的密码换成 ``***``；非代理串原样返回。"""
    text = str(proxy or "").strip()
    match = _PROXY_RE.match(text)
    if not match or match.group("password") is None:
        return text
    user = match.group("user")
    return f"{match.group('scheme')}://{user}:***@{match.group('host')}:{match.group('port')}"


def mask_text(text: Any, proxy: Any) -> str:
    """把文本里出现的代理串（连同密码）替换成打码地址。"""
    raw = str(proxy or "").strip()
    masked = mask_proxy(raw)
    result = str(text or "")
    if raw:
        result = result.replace(raw, masked)
    return re.sub(r"://([^/@\s:]+):([^@/\s]*)@", r"://\1:***@", result)


def proxy_for_request(source: str = "") -> Optional[Dict[str, str]]:
    """为一次请求取一个代理；开关关闭或池为空时返回 ``None``（直连）。

    同一个进程里连续两次取到的地址不同（池里至少两个时）：每次随机取，并排除上一次
    刚用过的那个，满足「不粘性」。
    """
    global _last_used, _empty_warned
    if not enabled():
        return None
    start_fetch_task()
    with _lock:
        pool = list(_pool)
    if not pool:
        with _lock:
            first = not _empty_warned
            _empty_warned = True
        if first:
            logger.warning(
                "代理池为空，%s 请求直连（%s=true 但池里没有可用代理）",
                source or "外部",
                CONFIG_ENABLED,
            )
        return None
    with _lock:
        candidates = [item for item in pool if item != _last_used] or pool
        chosen = random.choice(candidates)
        _last_used = chosen
    logger.debug("%s 请求使用代理 %s", source or "外部", mask_proxy(chosen))
    return {"http": chosen, "https": chosen}


def log_proxy_failure(source: str, proxy: Mapping[str, str], exc: BaseException) -> None:
    """按现有失败口径留一条可归因日志：哪一源、哪一代理、什么错误。"""
    address = str(proxy.get("http") or proxy.get("https") or "")
    logger.warning(
        "%s 请求经代理 %s 失败（%s）：%s",
        source or "外部",
        mask_proxy(address),
        type(exc).__name__,
        mask_text(exc, address),
    )


def refresh() -> Dict[str, Any]:
    """按服务商接口拉一批地址，整批替换池；失败时保留上一批。"""
    global _pool, _empty_warned
    settings = _settings()
    if not _truthy(settings.get(CONFIG_ENABLED)):
        return {"status": "disabled", "size": len(_pool)}
    url = str(settings.get(CONFIG_API_URL) or "").strip()
    if not url:
        logger.warning("代理池未配置拉取地址，保留上一批 %d 条", len(_pool))
        return {"status": "no_url", "size": len(_pool)}
    key = str(settings.get(CONFIG_API_KEY) or "").strip()
    headers = {"X-API-Key": key} if key else {}
    try:
        response = _http_get(url, headers=headers, timeout=FETCH_TIMEOUT_SEC)
        response.raise_for_status()
        text = response.text
    except Exception as exc:  # noqa: BLE001 - 拉取失败只影响本批，不能清空旧池
        logger.warning(
            "代理池拉取失败（%s），保留上一批 %d 条", type(exc).__name__, len(_pool)
        )
        return {"status": "error", "size": len(_pool)}
    try:
        proxies = parse_proxy_payload(text)
    except ValueError as exc:
        logger.warning("代理池返回无法解析（%s），保留上一批 %d 条", exc, len(_pool))
        return {"status": "invalid", "size": len(_pool)}
    if not proxies:
        logger.warning("代理池返回空批次，保留上一批 %d 条", len(_pool))
        return {"status": "empty", "size": len(_pool)}
    with _lock:
        _pool = proxies
        _empty_warned = False
    logger.info("代理池已更新：%d 条", len(proxies))
    return {"status": "ok", "size": len(proxies)}


def _fetch_loop(stop: threading.Event) -> None:
    while not stop.is_set():
        try:
            if not enabled():
                return
            refresh()
        except Exception as exc:  # noqa: BLE001 - 后台任务不能把线程炸掉
            logger.warning("代理池拉取任务异常（%s）", type(exc).__name__)
        if stop.wait(fetch_interval()):
            return


def start_fetch_task() -> None:
    """启动本进程的拉取任务（幂等）；关着不启动，运行中被关掉则下一轮自行退出。"""
    global _fetch_stop, _fetch_thread
    with _lock:
        if _fetch_thread is not None and _fetch_thread.is_alive():
            return
        stop = threading.Event()
        thread = threading.Thread(
            target=_fetch_loop, args=(stop,), name="proxy-pool-fetch", daemon=True
        )
        _fetch_stop = stop
        _fetch_thread = thread
        thread.start()


def stop_fetch_task() -> None:
    global _fetch_stop, _fetch_thread
    with _lock:
        stop, thread = _fetch_stop, _fetch_thread
        _fetch_stop = None
        _fetch_thread = None
    if stop is not None:
        stop.set()
    if thread is not None and thread.is_alive():
        thread.join(timeout=1.0)


def pool_size() -> int:
    with _lock:
        return len(_pool)


def reset() -> None:
    """清空进程内状态：供测试与进程重启复用，不碰库里的配置。"""
    global _pool, _last_used, _empty_warned
    stop_fetch_task()
    with _lock:
        _pool = []
        _last_used = None
        _empty_warned = False
    invalidate_settings()


__all__ = [
    "CONFIG_API_KEY",
    "CONFIG_API_URL",
    "CONFIG_ENABLED",
    "CONFIG_FETCH_INTERVAL",
    "ProxyRequestError",
    "enabled",
    "fetch_interval",
    "invalidate_settings",
    "log_proxy_failure",
    "mask_proxy",
    "mask_text",
    "parse_proxy_payload",
    "pool_size",
    "proxy_for_request",
    "refresh",
    "reset",
    "start_fetch_task",
    "stop_fetch_task",
]
