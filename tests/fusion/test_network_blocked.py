"""测试禁真实出网：不打标记直接联外网必须被拦下，本机回环照旧放行。

四条口径：
1. 默认拦：``socket.connect`` 打到非回环地址直接抛 ``NetworkBlockedError``，一个字节都不发；
2. 同样拦 ``socket.create_connection``，别让上层换口子绕过去；
3. 本机回环必须放行——测试库就跑在 ``127.0.0.1:3307``；
4. 真需要联网的用例打 ``@pytest.mark.allow_network`` 才放行，且拦截时账要记下来。
"""

from __future__ import annotations

import os
import socket

import pytest

from conftest import NetworkBlockedError

#: 公网地址常量：一律在 connect 之前就被拦下，不会有真流量出门。
EXAMPLE_COM = "93.184.216.34"


def _close(sock):
    try:
        sock.close()
    finally:
        pass


def test_external_socket_connect_is_blocked():
    sock = socket.socket()
    try:
        with pytest.raises(NetworkBlockedError) as caught:
            sock.connect((EXAMPLE_COM, 80))
    finally:
        _close(sock)
    assert "测试禁真实出网" in str(caught.value)
    assert "allow_network" in str(caught.value), "错误里要写明豁免通道"


def test_create_connection_to_outside_is_blocked():
    with pytest.raises(NetworkBlockedError) as caught:
        socket.create_connection((EXAMPLE_COM, 443), timeout=1)
    assert "create_connection" in str(caught.value)


def test_loopback_is_not_blocked():
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    port = server.getsockname()[1]
    client = socket.socket()
    try:
        client.connect(("127.0.0.1", port))
        accepted, _ = server.accept()
        accepted.close()
    finally:
        _close(client)
        _close(server)


def test_http_client_cannot_reach_the_internet():
    """经代理也不行：会话里代理变量被摘掉，requests 直连目标主机同样被拦下。"""
    import requests

    with pytest.raises(requests.exceptions.RequestException) as caught:
        requests.get("http://example.com", timeout=2)
    assert "测试禁真实出网" in str(caught.value)


def test_proxy_environment_is_cleared_for_the_case():
    """回环代理会把外部请求放出去：用例里这六个代理变量一律不在。"""
    from conftest import PROXY_ENV_KEYS

    for name in PROXY_ENV_KEYS:
        assert name not in os.environ, name


def test_blocked_attempt_is_recorded(blocked_network_calls):
    sock = socket.socket()
    try:
        with pytest.raises(NetworkBlockedError):
            sock.connect(("10.255.255.1", 80))
    finally:
        _close(sock)
    assert blocked_network_calls == ["connect 10.255.255.1"], "拦下的账要留给用例自己核"
    assert socket.create_connection.__module__ == "conftest", "默认就要装拦截，没有开关"


@pytest.mark.allow_network
def test_allow_network_marker_bypasses_the_guard():
    """标了 marker 的用例名下不装拦截：socket 出口仍是标准库那一份。"""
    assert socket.create_connection.__module__ == "socket"
