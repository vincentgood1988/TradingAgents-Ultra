"""Base URL 的内网判定：换个写法也拦得住，正常外网地址照旧放行。

用例钉的三件事：
① 十进制整数 / 十六进制 / 八进制 / 两段简写 / IPv4-mapped IPv6 都是同一个地址，判网段前先归一；
② 正常外网地址照旧放行，域名不做 DNS 解析（解析结果可被 rebinding 改掉，拿它当门禁是假的安全感）；
③ 归一与判定都挂在同一个 ``base_url_problem()`` 之下，没有第二份判据。
"""

from __future__ import annotations

import inspect
from urllib.parse import urlsplit

import pytest

from admin_billing_fixture import auth_headers, billing_engine, client, super_account  # noqa: F401 - 夹具在同名模块里复用
from fusion import db as fusion_db
from fusion.config import registry

@pytest.fixture
def model_engine(billing_engine):  # noqa: F811 - 依赖上面导入的同名夹具
    """把融合配置层（fusion_config）与运营端库（admin_config）钉在同一个临时库上。"""
    fusion_db.set_engine(billing_engine)
    fusion_db.ensure_schema(registry.DDL, billing_engine)
    try:
        yield billing_engine
    finally:
        fusion_db.set_engine(None)


#: 老式 IPv4 写法与 IPv6 映射写法：前端 / curl / 任意 HTTP 客户端都会把 url 里这一串当同一个地址发出去。
BYPASS_FORMS = (
    ("十进制整数", "http://2130706433/v1", "127.0.0.1"),
    ("十六进制", "http://0x7f.0.0.1/v1", "127.0.0.1"),
    ("八进制", "http://0177.0.0.1/v1", "127.0.0.1"),
    ("IPv4-mapped IPv6", "http://[::ffff:127.0.0.1]/v1", "127.0.0.1"),
    ("云元数据服务", "http://169.254.169.254/latest/meta-data", "169.254.169.254"),
    ("单段十六进制", "http://0x7f000001/v1", "127.0.0.1"),
    ("两段简写", "http://127.1/v1", "127.0.0.1"),
)

#: 正常外网地址：归一之后不是内网段，必须放行，不能把外网域名误杀。
PUBLIC_URLS = (
    "https://api.openai.com/v1",
    "https://gateway.example.com/v1",
    "http://8.8.8.8/v1",
)


@pytest.mark.parametrize("label,url,address", BYPASS_FORMS)
def test_bypass_forms_are_normalized_to_the_real_address_and_blocked(label, url, address):
    """每一种写法都要归一到同一个地址，并按那个地址判成内网。"""
    host = urlsplit(url).hostname
    assert str(registry.literal_host_ip(host)) == address, label
    assert registry.base_url_problem(url) == registry.BASE_URL_BLOCKED, label


@pytest.mark.parametrize("url", PUBLIC_URLS)
def test_public_endpoints_still_pass(url):
    """反例的另一半：外网地址必须放行，否则这条校验会把正常网关一起挡掉。"""
    assert registry.base_url_problem(url) is None


def test_a_real_domain_is_left_alone_instead_of_resolved():
    """域名不查 DNS：解析不出来的名字原样放行，地址形态才判网段。"""
    assert registry.literal_host_ip("api.openai.com") is None
    assert registry.literal_host_ip("gateway.example.com") is None
    # 带字母的名字不是 IPv4 简写，不能被当成地址
    assert registry.literal_host_ip("127.1.example.com") is None


def test_the_loopback_blocker_still_sits_behind_the_same_single_validator():
    """归一与判定都挂在 ``_blocked_host_problem`` 之下，校验函数本身仍然只有一份。"""
    source = inspect.getsource(registry)
    assert source.count("def base_url_problem(") == 1
    assert source.count("def literal_host_ip(") == 1
    body = inspect.getsource(registry._blocked_host_problem)
    assert "literal_host_ip(name)" in body
    assert "ipaddress.ip_address(name)" not in body

# ── 写入侧同样挡住：保存与「测试连接」两条出口都不认这些写法 ─────────


def _custom_values(base_url):
    return {
        "TA_LLM_PROVIDER": registry.PRESET_CUSTOM,
        "TA_BASE_URL": base_url,
        "TA_LLM_QUICK": "quick-model",
        "TA_LLM_DEEP": "deep-model",
        "TA_API_KEY": "sk-form-key",
    }


@pytest.mark.parametrize("label,url,_address", BYPASS_FORMS)
def test_save_and_probe_refuse_every_bypass_form(model_engine, client, auth_headers, label, url, _address):
    """运营端两条出口共用同一份校验：换了写法也拦，且一个字都不写进库。"""
    values = _custom_values(url)

    saved = client.put("/admin/api/config/model", json={"values": values}, headers=auth_headers)
    probed = client.post("/admin/api/config/model/test", json={"values": values}, headers=auth_headers)

    assert saved.status_code == 400, (label, saved.text)
    assert probed.status_code == 400, (label, probed.text)
    assert saved.json()["detail"] == registry.BASE_URL_BLOCKED
    assert probed.json()["detail"] == registry.BASE_URL_BLOCKED
    # 没写进库：覆盖层里不该出现这条地址
    assert registry.stored_base_url(model_engine) != url


def test_a_public_endpoint_is_still_accepted_on_the_write_path(model_engine, client, auth_headers):
    """反例的另一半：外网地址照旧能存进去，别把正常网关一起挡掉。"""
    public = "https://gateway.example.com/v1"
    saved = client.put(
        "/admin/api/config/model", json={"values": _custom_values(public)}, headers=auth_headers
    )

    assert saved.status_code == 200, saved.text
    assert registry.stored_base_url(model_engine) == public
