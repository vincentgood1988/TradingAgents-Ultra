"""真实客户端 IP 判定（Q-11 / AUD-05）。

裁定（`docs/2026-11-26全量业务审计-复核结论.md` · Q-11）：新增 ``TA_TRUSTED_PROXIES``，
**直连来源命中可信代理列表**时才读 ``CF-Connecting-IP`` / ``X-Forwarded-For``，否则一律用
``request.client.host``。反代层清洗（卡E 的 ``proxy_set_header X-Forwarded-For $remote_addr``）
同时保留 —— 两层缺一不可：应用层判信任边界，反代层负责把外部伪造头覆盖掉。

安全默认值：``TA_TRUSTED_PROXIES`` 为空（未配置）时等于「谁都不信任」，所有请求都取
直连来源。**不许**反过来把「未配置」当「信任全部」。

配错后果：把不可信来源（例如 ``0.0.0.0/0``、公网网段）误配进白名单，等于重新打开
伪造口子 —— 任何人仍可自带 ``CF-Connecting-IP`` / ``X-Forwarded-For`` 冒充他人 IP，
限流计数与审计日志会再次失真。白名单只写真正会改写这两个头的反代地址
（如本机 nginx：``127.0.0.1/32``；内网反代：具体网段）。

取值规则：
- 头里的值必须能解析成合法 IP 才采信；解析失败按「未提供」处理，不把原始字符串塞回去。
- ``CF-Connecting-IP`` 优先，其次 ``X-Forwarded-For``。
- ``X-Forwarded-For`` 多段（``a, b, c``）只取最左一段：最左是原始客户端；最左段非法
  即视为未提供（不跳段找后面的值）。
"""

from __future__ import annotations

import ipaddress
import logging
import os
from functools import lru_cache
from typing import Optional, Sequence, Tuple, Union

from starlette.requests import Request

logger = logging.getLogger(__name__)

#: 可信反代列表：逗号分隔的 IP 或 CIDR。
TRUSTED_PROXIES_ENV = "TA_TRUSTED_PROXIES"
CF_CONNECTING_IP_HEADER = "CF-Connecting-IP"
X_FORWARDED_FOR_HEADER = "X-Forwarded-For"

IPAddress = Union[ipaddress.IPv4Address, ipaddress.IPv6Address]
IPNetwork = Union[ipaddress.IPv4Network, ipaddress.IPv6Network]


def _parse_ip(raw: Optional[str]) -> Optional[IPAddress]:
    """把字符串解析成 IP；空值、带端口、域名、非法值一律返回 None。"""
    if not raw:
        return None
    try:
        return ipaddress.ip_address(raw.strip())
    except ValueError:
        return None


def _canonical(ip: IPAddress) -> IPAddress:
    """双栈监听时对端可能显示成 ``::ffff:127.0.0.1``，按 IPv4 判白名单。"""
    mapped = getattr(ip, "ipv4_mapped", None)
    return mapped or ip


@lru_cache(maxsize=8)
def _parse_trusted_proxies(raw: str) -> Tuple[IPNetwork, ...]:
    """解析逗号分隔的 IP/CIDR；非法项记警告后忽略（该来源不获得信任）。"""
    networks: list[IPNetwork] = []
    for token in raw.split(","):
        token = token.strip()
        if not token:
            continue
        try:
            networks.append(ipaddress.ip_network(token, strict=False))
        except ValueError:
            logger.warning(
                "%s 中的 %r 不是合法 IP/CIDR，已忽略；该来源不会被信任",
                TRUSTED_PROXIES_ENV,
                token,
            )
    return tuple(networks)


def trusted_proxies() -> Tuple[IPNetwork, ...]:
    """读取当前进程的可信代理列表；未配置或全为非法项时返回空元组。"""
    return _parse_trusted_proxies((os.getenv(TRUSTED_PROXIES_ENV) or "").strip())


def _is_trusted(ip: IPAddress, networks: Sequence[IPNetwork]) -> bool:
    peer = _canonical(ip)
    return any(peer in network for network in networks if network.version == peer.version)


def _header_ip(value: Optional[str], *, leftmost: bool) -> Optional[IPAddress]:
    if not value:
        return None
    if leftmost:
        value = value.split(",")[0]
    return _parse_ip(value)


def get_client_ip(request: Optional[Request]) -> Optional[str]:
    """返回真实客户端 IP；直连来源不可信时头里的值一律当不存在。"""
    if request is None:
        return None
    direct = request.client.host if request.client else None
    if not direct:
        return None

    peer = _parse_ip(direct)
    if peer is None or not _is_trusted(peer, trusted_proxies()):
        return direct

    for header, leftmost in (
        (CF_CONNECTING_IP_HEADER, False),
        (X_FORWARDED_FOR_HEADER, True),
    ):
        candidate = _header_ip(request.headers.get(header), leftmost=leftmost)
        if candidate is not None:
            return str(candidate)
    return direct
