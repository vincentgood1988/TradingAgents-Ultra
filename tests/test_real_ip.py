"""真实 IP 信任边界（Q-11 / AUD-05）：未配置不信任、命中才读头、非法值按未提供。"""

from starlette.requests import Request

from api.real_ip import get_client_ip

DIRECT = "203.0.113.9"
FORGED_CF = "1.2.3.4"
FORGED_XFF = "5.6.7.8"


def _request(peer, **headers) -> Request:
    return Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/",
            "headers": [
                (name.lower().encode("latin-1"), value.encode("latin-1"))
                for name, value in headers.items()
            ],
            "client": (peer, 54321) if peer else None,
        }
    )


def test_unconfigured_trusts_nobody(monkeypatch):
    monkeypatch.delenv("TA_TRUSTED_PROXIES", raising=False)
    request = _request(DIRECT, **{"CF-Connecting-IP": FORGED_CF, "X-Forwarded-For": FORGED_XFF})
    assert get_client_ip(request) == DIRECT


def test_blank_config_trusts_nobody(monkeypatch):
    monkeypatch.setenv("TA_TRUSTED_PROXIES", "   ")
    assert get_client_ip(_request(DIRECT, **{"CF-Connecting-IP": FORGED_CF})) == DIRECT


def test_trusted_peer_prefers_cf_connecting_ip(monkeypatch):
    monkeypatch.setenv("TA_TRUSTED_PROXIES", "127.0.0.1/32,10.0.0.0/8")
    request = _request("127.0.0.1", **{"CF-Connecting-IP": FORGED_CF, "X-Forwarded-For": FORGED_XFF})
    assert get_client_ip(request) == FORGED_CF


def test_trusted_peer_without_cf_uses_leftmost_xff(monkeypatch):
    monkeypatch.setenv("TA_TRUSTED_PROXIES", "127.0.0.1/32")
    request = _request("127.0.0.1", **{"X-Forwarded-For": "1.2.3.4, 10.0.0.1, 10.0.0.2"})
    assert get_client_ip(request) == "1.2.3.4"


def test_untrusted_peer_ignores_forged_headers(monkeypatch):
    monkeypatch.setenv("TA_TRUSTED_PROXIES", "127.0.0.1/32")
    request = _request(DIRECT, **{"CF-Connecting-IP": FORGED_CF, "X-Forwarded-For": FORGED_XFF})
    assert get_client_ip(request) == DIRECT


def test_invalid_header_values_treated_as_absent(monkeypatch):
    monkeypatch.setenv("TA_TRUSTED_PROXIES", "127.0.0.1/32")
    request = _request("127.0.0.1", **{"CF-Connecting-IP": "not-an-ip", "X-Forwarded-For": "also-bad"})
    assert get_client_ip(request) == "127.0.0.1"


def test_invalid_leftmost_xff_is_not_skipped(monkeypatch):
    monkeypatch.setenv("TA_TRUSTED_PROXIES", "127.0.0.1/32")
    request = _request("127.0.0.1", **{"X-Forwarded-For": "not-an-ip, 1.2.3.4"})
    assert get_client_ip(request) == "127.0.0.1"


def test_invalid_config_entry_is_ignored(monkeypatch):
    monkeypatch.setenv("TA_TRUSTED_PROXIES", "not-a-cidr,127.0.0.1/32")
    assert get_client_ip(_request("127.0.0.1", **{"CF-Connecting-IP": FORGED_CF})) == FORGED_CF
    assert get_client_ip(_request(DIRECT, **{"CF-Connecting-IP": FORGED_CF})) == DIRECT


def test_bare_ip_without_mask_is_trusted(monkeypatch):
    monkeypatch.setenv("TA_TRUSTED_PROXIES", "10.1.2.3")
    assert get_client_ip(_request("10.1.2.3", **{"CF-Connecting-IP": FORGED_CF})) == FORGED_CF


def test_ipv4_mapped_peer_matches_ipv4_whitelist(monkeypatch):
    monkeypatch.setenv("TA_TRUSTED_PROXIES", "127.0.0.1/32")
    assert get_client_ip(_request("::ffff:127.0.0.1", **{"CF-Connecting-IP": FORGED_CF})) == FORGED_CF


def test_ipv6_header_is_accepted(monkeypatch):
    monkeypatch.setenv("TA_TRUSTED_PROXIES", "127.0.0.1/32")
    assert get_client_ip(_request("127.0.0.1", **{"CF-Connecting-IP": "2001:db8::1"})) == "2001:db8::1"


def test_no_client_address_returns_none(monkeypatch):
    monkeypatch.setenv("TA_TRUSTED_PROXIES", "127.0.0.1/32")
    assert get_client_ip(_request(None, **{"CF-Connecting-IP": FORGED_CF})) is None
