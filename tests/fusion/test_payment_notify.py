"""支付宝 / 微信官方直连：下单拼装、公网回调免登录验签与幂等到账。

三段：

1. **纯函数**（不连库）：RSA2 待签串口径、签名与验签往返、篡改即拒、金额分转元、
   微信回执 AES-GCM 解密与时间窗。密钥全用现场生成的密钥对，代码里不落任何真实密钥。
2. **回调端点**（真 MySQL，无 ``MYSQL_TEST_URL`` 时整体 skip）：正确签名 200 并开通订阅、
   篡改签名 400、重放同一 ``trade_id`` 幂等只开通一次、微信加密回执解密到账。
3. **下单链接**：支付宝可离线拼出已签名链接；微信 Native / JSAPI 需联网换 ``code_url``，
   如实返回 ``None``，不伪造链接。
"""

from __future__ import annotations

import base64
import inspect
import json
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlparse
from uuid import uuid4

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text

from admin import channel_store, order_store, payment_signature
from api.fusion import pay_gateway

from admin_account_fixture import insert_user
from admin_billing_fixture import (  # noqa: F401 - 夹具在同名模块里复用
    billing_engine,
    insert_order,
    insert_plan,
)

ALIPAY_APP_ID = "2021000000000000"
ALIPAY_NOTIFY = "https://pay.example.com/v1/pay/notify/alipay"
WECHAT_V3_KEY = "0123456789abcdef0123456789abcdef"
WECHAT_NOTIFY = "https://pay.example.com/v1/pay/notify/wechatpay"


# ── 密钥与回调构造 ────────────────────────────────────────────

def rsa_pair() -> tuple:
    """现场生成一对 RSA-2048 密钥（PEM）：测试专用，不进任何配置。"""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    private_pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode("utf-8")
    public_pem = key.public_key().public_bytes(
        serialization.Encoding.PEM,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    ).decode("utf-8")
    return private_pem, public_pem


def configure_alipay(engine, private_pem: str, public_pem: str, *, seller_id: str = "") -> None:
    credentials = {
        "app_id": ALIPAY_APP_ID,
        "merchant_private_key": private_pem,
        "alipay_public_key": public_pem,
        "notify_url": ALIPAY_NOTIFY,
    }
    if seller_id:
        credentials["pid"] = seller_id
    channel_store.update_credentials(channel_store.CODE_ALIPAY, credentials, engine=engine)


def configure_wechat(engine, api_v3_key: str = WECHAT_V3_KEY) -> None:
    channel_store.update_credentials(
        channel_store.CODE_WECHATPAY,
        {"mch_id": "1900000000", "api_v3_key": api_v3_key, "cert_serial": "SERIAL-1", "notify_url": WECHAT_NOTIFY},
        engine=engine,
    )


def alipay_form(trade_id: str, amount_cents: int = 99900, **overrides) -> dict:
    """一张待支付的支付宝回执表单（未签名）；``overrides`` 供篡改用例改字段。"""
    params = {
        "app_id": ALIPAY_APP_ID,
        "out_trade_no": trade_id,
        "trade_no": f"2026{uuid4().hex[:16].upper()}",
        "trade_status": "TRADE_SUCCESS",
        "total_amount": pay_gateway.amount_text(amount_cents),
        "sign_type": "RSA2",
    }
    params.update(overrides)
    return params


def signed(params: dict, private_pem: str) -> dict:
    """给表单补上 RSA2 签名；签名算在补签之前的全部非空参数上。"""
    payload = dict(params)
    payload["sign"] = payment_signature.alipay_sign(payload, private_pem)
    return payload


#: 微信回执明文里的时间字段：落在密文内、受 AEAD 认证，是唯一可信的时间判据。
WECHAT_TIME_FIELD = payment_signature.WECHAT_TIME_FIELD


def wechat_time(offset_seconds: int = 0) -> str:
    """造一个 RFC3339 带时区的时间串（默认东八区，与微信回执一致）。"""
    zone = timezone(timedelta(hours=8))
    stamp = datetime.now(zone) + timedelta(seconds=offset_seconds)
    return stamp.isoformat(timespec="seconds")


def wechat_body(
    trade_id: str,
    api_v3_key: str = WECHAT_V3_KEY,
    *,
    trade_state: str = "SUCCESS",
    amount_cents: int | None = 99900,
    currency: str = "CNY",
    success_time: str | None = None,
    include_time: bool = True,
    associated: str = payment_signature.WECHAT_ASSOCIATED_DATA,
) -> dict:
    """用 APIv3 密钥造一份加密回执：密文由 ``resource`` 的 nonce / 附加数据一起认证。

    ``amount_cents=None`` 时故意不写 ``amount``，用于「回调缺少金额」用例；
    ``include_time=False`` 时故意不写明文时间，用于「明文缺时间字段」用例；
    ``associated`` 可换成白名单外的字面量，用于「附加数据越界」用例。
    """
    nonce = "abcdefghijkl"
    payload = {
        "out_trade_no": trade_id,
        "transaction_id": f"WX{uuid4().hex[:12].upper()}",
        "trade_state": trade_state,
    }
    if include_time:
        payload[WECHAT_TIME_FIELD] = success_time or wechat_time()
    if amount_cents is not None:
        payload["amount"] = {"total": int(amount_cents), "currency": currency}
    plaintext = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    ciphertext = AESGCM(api_v3_key.encode("utf-8")).encrypt(nonce.encode("utf-8"), plaintext, associated.encode("utf-8"))
    return {
        "id": uuid4().hex,
        "event_type": "TRANSACTION.SUCCESS",
        "resource": {
            "algorithm": "AEAD_AES_256_GCM",
            "nonce": nonce,
            "associated_data": associated,
            "ciphertext": base64.b64encode(ciphertext).decode("ascii"),
        },
    }


def pending_order(engine, channel_code: str, *, amount_cents: int = 99900) -> dict:
    """一张待支付订单 + 对应账号与套餐：回调到账要能反查到 email 并开通订阅。"""
    plan_id = insert_plan(engine, price_cents=amount_cents)
    user_id = insert_user(engine, email=f"buyer-{uuid4().hex[:8]}@example.com")
    trade_id = f"PAY-{channel_code.upper()}-{uuid4().hex[:10].upper()}"
    order_id = insert_order(
        engine,
        user_id=user_id,
        plan_id=plan_id,
        trade_id=trade_id,
        channel_code=channel_code,
        amount_cents=amount_cents,
        status="pending",
        paid_at=None,
    )
    return {"plan_id": plan_id, "user_id": user_id, "trade_id": trade_id, "order_id": order_id}


def order_row(engine, order_id: str):
    with engine.begin() as conn:
        return conn.execute(
            text("SELECT status, channel_txn_id FROM payment_order WHERE id = :id"), {"id": order_id}
        ).fetchone()


def subscription_count(engine, user_id: str) -> int:
    with engine.begin() as conn:
        return conn.execute(
            text("SELECT COUNT(*) FROM user_subscription WHERE user_id = :user_id"), {"user_id": user_id}
        ).scalar()


@pytest.fixture
def notify_client():
    """只挂支付回调路由的小应用：公网入口不挂订阅闸门，安全性靠验签与幂等。"""
    app = FastAPI()
    app.include_router(pay_gateway.router)
    return TestClient(app)


# ── 一、纯函数：待签串、金额、签名与验签 ──────────────────────

def test_sign_content_skips_sign_fields_and_blank_values():
    content = payment_signature.sign_content(
        {"b": "2", "sign": "x", "a": "1", "sign_type": "RSA2", "c": "", "d": None, "e": 0}
    )
    assert content == "a=1&b=2&e=0"


def test_amount_text_uses_integer_math():
    assert pay_gateway.amount_text(99900) == "999.00"
    assert pay_gateway.amount_text(5) == "0.05"
    assert pay_gateway.amount_text(0) == "0.00"
    assert pay_gateway.amount_text(None) == "0.00"


def test_alipay_signature_round_trip_and_tamper_rejection():
    private_pem, public_pem = rsa_pair()
    payload = signed({"out_trade_no": "PAY-ALIPAY-1", "total_amount": "1.00", "trade_status": "TRADE_SUCCESS"}, private_pem)
    assert payment_signature.alipay_verify(payload, public_pem) is True
    tampered = {**payload, "total_amount": "9.99"}
    assert payment_signature.alipay_verify(tampered, public_pem) is False


def test_alipay_verify_rejects_missing_or_garbage_signature():
    _private, public_pem = rsa_pair()
    assert payment_signature.alipay_verify({"out_trade_no": "x"}, public_pem) is False
    assert payment_signature.alipay_verify({"out_trade_no": "x", "sign": "not-base64!!"}, public_pem) is False


def test_wechat_resource_round_trip_and_tamper_rejection():
    body = wechat_body("PAY-WECHATPAY-1")
    data = payment_signature.wechat_decrypt_resource(body["resource"], WECHAT_V3_KEY)
    assert data["out_trade_no"] == "PAY-WECHATPAY-1"
    assert data["trade_state"] == "SUCCESS"

    raw = base64.b64decode(body["resource"]["ciphertext"])
    broken = {**body["resource"], "ciphertext": base64.b64encode(b"\x00" + raw).decode("ascii")}
    with pytest.raises(payment_signature.SignatureError):
        payment_signature.wechat_decrypt_resource(broken, WECHAT_V3_KEY)


def test_wechat_decrypt_rejects_associated_data_outside_the_whitelist():
    """报文自带其它附加数据：即使密文按该值认证过，也必须拒收。"""
    body = wechat_body("PAY-WECHATPAY-1", associated="attacker-controlled")
    with pytest.raises(payment_signature.SignatureError, match="附加数据"):
        payment_signature.wechat_decrypt_resource(body["resource"], WECHAT_V3_KEY)


def test_wechat_decrypt_rejects_a_wrong_length_or_wrong_key():
    body = wechat_body("PAY-WECHATPAY-1")
    with pytest.raises(payment_signature.SignatureError):
        payment_signature.wechat_decrypt_resource(body["resource"], "short-key")
    with pytest.raises(payment_signature.SignatureError):
        payment_signature.wechat_decrypt_resource(body["resource"], "ffffffffffffffffffffffffffffffff")


def test_wechat_time_is_judged_from_authenticated_plaintext_only():
    """时间窗判据落在密文内的 ``success_time``；缺字段判红，不回落到 header。"""
    now = int(time.time())
    fresh = datetime.fromtimestamp(now, timezone.utc).isoformat()
    stale = datetime.fromtimestamp(now - 301, timezone.utc).isoformat()
    assert payment_signature.wechat_plaintext_time_ok({WECHAT_TIME_FIELD: fresh}, now=now) is True
    assert payment_signature.wechat_plaintext_time_ok({WECHAT_TIME_FIELD: stale}, now=now) is False
    assert payment_signature.wechat_plaintext_time_ok({}, now=now) is False


def test_wechat_header_alone_cannot_authorize():
    """``Wechatpay-Timestamp`` 只能与明文时间交叉校验，单独或对不上都不放行。"""
    now = int(time.time())
    data = {WECHAT_TIME_FIELD: datetime.fromtimestamp(now, timezone.utc).isoformat()}
    assert payment_signature.wechat_timestamp_matches(str(now), data) is True
    assert payment_signature.wechat_timestamp_matches(str(now - 301), data) is False
    assert payment_signature.wechat_timestamp_matches("not-a-number", data) is False
    assert payment_signature.wechat_timestamp_matches(str(now), {}) is False


# ── 二、下单链接：支付宝离线可拼、微信如实返回 None ────────────

def test_alipay_pay_url_carries_the_order_deadline_as_gmt8_time_expire():
    """本地 UTC 的 expires_at 进支付宝 biz_content 时要变成 GMT+8 的绝对时间。"""
    private_pem, _public = rsa_pair()
    credentials = {
        "app_id": ALIPAY_APP_ID,
        "merchant_private_key": private_pem,
        "notify_url": ALIPAY_NOTIFY,
    }
    url = pay_gateway.build_pay_url(
        channel_store.CODE_ALIPAY,
        {
            "trade_id": "PAY-ALIPAY-DEADLINE-1",
            "amount_cents": 99900,
            "plan_name": "月付套餐",
            "expires_at": "2026-11-27T02:30:00+00:00",
        },
        credentials,
    )
    biz = json.loads(parse_qs(urlparse(url).query)["biz_content"][0])
    assert biz["time_expire"] == "2026-11-27 10:30:00"
    assert pay_gateway.alipay_time_expire("2026-11-27T02:30:00Z") == "2026-11-27 10:30:00"
    assert pay_gateway.alipay_time_expire("") is None
    assert pay_gateway.alipay_time_expire("not-a-date") is None


def test_offline_pay_url_signs_alipay_and_returns_none_for_wechat():
    private_pem, _public = rsa_pair()
    url = pay_gateway.alipay_page_pay_url(
        trade_id="PAY-ALIPAY-1",
        amount_cents=99900,
        subject="月付套餐",
        credentials={"app_id": ALIPAY_APP_ID, "merchant_private_key": private_pem, "notify_url": ALIPAY_NOTIFY},
    )
    assert url and url.startswith(pay_gateway.ALIPAY_GATEWAY + "?")
    assert "sign=" in url and "alipay.trade.page.pay" in url
    # 凭据不齐不拼链接
    assert pay_gateway.alipay_page_pay_url(
        trade_id="t", amount_cents=1, subject="s", credentials={}
    ) is None
    # 微信下单要先联网换 code_url / prepay_id，离线一律 None，不伪造
    assert pay_gateway.build_pay_url(channel_store.CODE_WECHATPAY, {"trade_id": "t"}, {}) is None


# ── 三、回调端点：验签、幂等、解密 ────────────────────────────

def test_alipay_notify_accepts_valid_signature_and_activates_subscription(
    billing_engine, notify_client
):
    private_pem, public_pem = rsa_pair()
    configure_alipay(billing_engine, private_pem, public_pem)
    order = pending_order(billing_engine, channel_store.CODE_ALIPAY)

    response = notify_client.post(
        "/v1/pay/notify/alipay", data=signed(alipay_form(order["trade_id"]), private_pem)
    )
    assert response.status_code == 200
    assert response.text == "success"

    row = order_row(billing_engine, order["order_id"])
    assert row[0] == "paid"
    assert row[1]  # channel_txn_id 落了渠道流水号
    assert subscription_count(billing_engine, order["user_id"]) == 1


def test_alipay_notify_rejects_tampered_signature(billing_engine, notify_client):
    private_pem, public_pem = rsa_pair()
    configure_alipay(billing_engine, private_pem, public_pem)
    order = pending_order(billing_engine, channel_store.CODE_ALIPAY)

    form = signed(alipay_form(order["trade_id"]), private_pem)
    form["total_amount"] = "0.01"  # 签名之后再改金额：签名对不上
    response = notify_client.post("/v1/pay/notify/alipay", data=form)

    assert response.status_code == 400
    assert response.json()["detail"] == pay_gateway.SIGN_FAILED
    assert order_row(billing_engine, order["order_id"])[0] == "pending"
    assert subscription_count(billing_engine, order["user_id"]) == 0


def test_alipay_notify_rejects_an_expired_order(billing_engine, notify_client):
    """订单已过期：回调被拒，状态仍是 expired，不会重新激活成已支付、也不开订阅。"""
    private_pem, public_pem = rsa_pair()
    configure_alipay(billing_engine, private_pem, public_pem)
    user_id = insert_user(billing_engine, email="expired-notify@example.com")
    plan_id = insert_plan(billing_engine)
    trade_id = f"PAY-ALIPAY-EXPIRED-{uuid4().hex[:8].upper()}"
    order_id = insert_order(
        billing_engine,
        user_id=user_id,
        plan_id=plan_id,
        trade_id=trade_id,
        status="expired",
        expires_at=(datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat(),
        paid_at=None,
    )

    response = notify_client.post(
        "/v1/pay/notify/alipay", data=signed(alipay_form(trade_id), private_pem)
    )

    assert response.status_code == 400
    assert response.json()["detail"] == order_store.ORDER_EXPIRED
    assert order_row(billing_engine, order_id)[0] == "expired"
    assert subscription_count(billing_engine, user_id) == 0


def test_alipay_notify_is_idempotent_on_replay(billing_engine, notify_client):
    private_pem, public_pem = rsa_pair()
    configure_alipay(billing_engine, private_pem, public_pem)
    order = pending_order(billing_engine, channel_store.CODE_ALIPAY)
    form = signed(alipay_form(order["trade_id"]), private_pem)

    first = notify_client.post("/v1/pay/notify/alipay", data=form)
    second = notify_client.post("/v1/pay/notify/alipay", data=form)

    assert first.status_code == 200 and second.status_code == 200
    assert order_row(billing_engine, order["order_id"])[0] == "paid"
    # 重放同一 trade_id 只开通一次订阅
    assert subscription_count(billing_engine, order["user_id"]) == 1


def test_alipay_notify_unknown_order_is_rejected(billing_engine, notify_client):
    private_pem, public_pem = rsa_pair()
    configure_alipay(billing_engine, private_pem, public_pem)

    response = notify_client.post(
        "/v1/pay/notify/alipay", data=signed(alipay_form("PAY-ALIPAY-NOT-EXIST"), private_pem)
    )
    assert response.status_code == 400
    assert response.json()["detail"] == pay_gateway.ORDER_UNKNOWN


def test_alipay_notify_without_credentials_is_rejected(billing_engine, notify_client):
    private_pem, _public = rsa_pair()
    order = pending_order(billing_engine, channel_store.CODE_ALIPAY)
    response = notify_client.post(
        "/v1/pay/notify/alipay", data=signed(alipay_form(order["trade_id"]), private_pem)
    )
    assert response.status_code == 400
    assert response.json()["detail"] == pay_gateway.CHANNEL_NOT_READY


def test_wechatpay_notify_decrypts_and_activates_subscription(billing_engine, notify_client):
    configure_wechat(billing_engine)
    order = pending_order(billing_engine, channel_store.CODE_WECHATPAY)

    response = notify_client.post(
        "/v1/pay/notify/wechatpay",
        json=wechat_body(order["trade_id"]),
        headers={"Wechatpay-Timestamp": str(int(time.time()))},
    )
    assert response.status_code == 200
    assert response.json()["code"] == "SUCCESS"
    assert order_row(billing_engine, order["order_id"])[0] == "paid"
    assert subscription_count(billing_engine, order["user_id"]) == 1


def test_wechatpay_notify_rejects_tampered_ciphertext(billing_engine, notify_client):
    configure_wechat(billing_engine)
    order = pending_order(billing_engine, channel_store.CODE_WECHATPAY)

    body = wechat_body(order["trade_id"])
    raw = base64.b64decode(body["resource"]["ciphertext"])
    body["resource"]["ciphertext"] = base64.b64encode(b"\x00" + raw).decode("ascii")
    response = notify_client.post(
        "/v1/pay/notify/wechatpay", json=body, headers={"Wechatpay-Timestamp": str(int(time.time()))}
    )

    assert response.status_code == 400
    assert response.json()["code"] == "FAIL"
    assert order_row(billing_engine, order["order_id"])[0] == "pending"
    assert subscription_count(billing_engine, order["user_id"]) == 0


def test_wechatpay_notify_rejects_forged_header_timestamp(billing_engine, notify_client):
    """明文时间正常、header 被改：header 不在 AEAD 认证范围内，改了就必须拒收。"""
    configure_wechat(billing_engine)
    order = pending_order(billing_engine, channel_store.CODE_WECHATPAY)

    response = notify_client.post(
        "/v1/pay/notify/wechatpay",
        json=wechat_body(order["trade_id"]),
        headers={"Wechatpay-Timestamp": str(int(time.time()) - 3600)},
    )
    assert response.status_code == 400
    assert response.json()["message"] == pay_gateway.WECHAT_TIMESTAMP_MISMATCH
    assert order_row(billing_engine, order["order_id"])[0] == "pending"
    assert subscription_count(billing_engine, order["user_id"]) == 0


def test_wechatpay_notify_rejects_stale_plaintext_time(billing_engine, notify_client):
    """header 正常、密文内的 ``success_time`` 超窗：以明文时间为准拒收。"""
    configure_wechat(billing_engine)
    order = pending_order(billing_engine, channel_store.CODE_WECHATPAY)

    response = notify_client.post(
        "/v1/pay/notify/wechatpay",
        json=wechat_body(order["trade_id"], success_time=wechat_time(-3600)),
        headers={"Wechatpay-Timestamp": str(int(time.time()))},
    )
    assert response.status_code == 400
    assert response.json()["message"] == pay_gateway.WECHAT_TIME_UNTRUSTED
    assert order_row(billing_engine, order["order_id"])[0] == "pending"


def test_wechatpay_notify_rejects_missing_plaintext_time(billing_engine, notify_client):
    """明文没有时间字段：判红拒收，不回落到只看 header。"""
    configure_wechat(billing_engine)
    order = pending_order(billing_engine, channel_store.CODE_WECHATPAY)

    response = notify_client.post(
        "/v1/pay/notify/wechatpay",
        json=wechat_body(order["trade_id"], include_time=False),
        headers={"Wechatpay-Timestamp": str(int(time.time()))},
    )
    assert response.status_code == 400
    assert response.json()["message"] == pay_gateway.WECHAT_TIME_UNTRUSTED
    assert order_row(billing_engine, order["order_id"])[0] == "pending"


# ── 四、回调金额与身份校验 ────────────────────────────────────

def test_alipay_notify_rejects_amount_mismatch(billing_engine, notify_client):
    private_pem, public_pem = rsa_pair()
    configure_alipay(billing_engine, private_pem, public_pem)
    order = pending_order(billing_engine, channel_store.CODE_ALIPAY, amount_cents=99900)
    form = signed(alipay_form(order["trade_id"], amount_cents=100), private_pem)

    response = notify_client.post("/v1/pay/notify/alipay", data=form)

    assert response.status_code == 400
    assert order_store.AMOUNT_MISMATCH in response.json()["detail"]
    assert order_row(billing_engine, order["order_id"])[0] == "pending"
    assert subscription_count(billing_engine, order["user_id"]) == 0


def test_alipay_notify_rejects_missing_or_malformed_amount(billing_engine, notify_client):
    private_pem, public_pem = rsa_pair()
    configure_alipay(billing_engine, private_pem, public_pem)
    order = pending_order(billing_engine, channel_store.CODE_ALIPAY)

    missing = signed(alipay_form(order["trade_id"], total_amount=""), private_pem)
    assert notify_client.post("/v1/pay/notify/alipay", data=missing).json()["detail"] == pay_gateway.AMOUNT_MISSING

    malformed = signed(alipay_form(order["trade_id"], total_amount="9.999"), private_pem)
    assert notify_client.post("/v1/pay/notify/alipay", data=malformed).json()["detail"] == pay_gateway.AMOUNT_INVALID
    assert order_row(billing_engine, order["order_id"])[0] == "pending"


def test_alipay_notify_rejects_app_id_mismatch(billing_engine, notify_client):
    private_pem, public_pem = rsa_pair()
    configure_alipay(billing_engine, private_pem, public_pem)
    order = pending_order(billing_engine, channel_store.CODE_ALIPAY)
    form = signed(alipay_form(order["trade_id"], app_id="2021999999999999"), private_pem)

    response = notify_client.post("/v1/pay/notify/alipay", data=form)

    assert response.status_code == 400
    assert response.json()["detail"] == pay_gateway.APP_ID_MISMATCH
    assert order_row(billing_engine, order["order_id"])[0] == "pending"


def test_alipay_notify_checks_seller_id_only_when_configured(billing_engine, notify_client):
    private_pem, public_pem = rsa_pair()
    seller_id = "2088000000000000"
    configure_alipay(billing_engine, private_pem, public_pem, seller_id=seller_id)

    wrong = pending_order(billing_engine, channel_store.CODE_ALIPAY)
    wrong_form = signed(alipay_form(wrong["trade_id"], seller_id="2088999999999999"), private_pem)
    rejected = notify_client.post("/v1/pay/notify/alipay", data=wrong_form)
    assert rejected.status_code == 400
    assert rejected.json()["detail"] == pay_gateway.SELLER_ID_MISMATCH
    assert order_row(billing_engine, wrong["order_id"])[0] == "pending"

    right = pending_order(billing_engine, channel_store.CODE_ALIPAY)
    right_form = signed(alipay_form(right["trade_id"], seller_id=seller_id), private_pem)
    accepted = notify_client.post("/v1/pay/notify/alipay", data=right_form)
    assert accepted.status_code == 200
    assert order_row(billing_engine, right["order_id"])[0] == "paid"


def test_wechatpay_notify_rejects_amount_mismatch(billing_engine, notify_client):
    configure_wechat(billing_engine)
    order = pending_order(billing_engine, channel_store.CODE_WECHATPAY, amount_cents=99900)

    response = notify_client.post(
        "/v1/pay/notify/wechatpay",
        json=wechat_body(order["trade_id"], amount_cents=100),
        headers={"Wechatpay-Timestamp": str(int(time.time()))},
    )

    assert response.status_code == 400
    assert response.json()["code"] == "FAIL"
    assert order_store.AMOUNT_MISMATCH in response.json()["message"]
    assert order_row(billing_engine, order["order_id"])[0] == "pending"
    assert subscription_count(billing_engine, order["user_id"]) == 0


def test_wechatpay_notify_rejects_missing_amount_or_foreign_currency(billing_engine, notify_client):
    configure_wechat(billing_engine)
    order = pending_order(billing_engine, channel_store.CODE_WECHATPAY)
    headers = {"Wechatpay-Timestamp": str(int(time.time()))}

    missing = notify_client.post(
        "/v1/pay/notify/wechatpay", json=wechat_body(order["trade_id"], amount_cents=None), headers=headers
    )
    assert missing.status_code == 400
    assert missing.json()["message"] == pay_gateway.AMOUNT_MISSING

    foreign = notify_client.post(
        "/v1/pay/notify/wechatpay",
        json=wechat_body(order["trade_id"], amount_cents=99900, currency="USD"),
        headers=headers,
    )
    assert foreign.status_code == 400
    assert order_store.CURRENCY_MISMATCH in foreign.json()["message"]
    assert order_row(billing_engine, order["order_id"])[0] == "pending"


# ── 五、凭据入口收窄（M2）────────────────────────────────────

def test_pay_gateway_never_reads_the_whole_plaintext_bundle():
    """pay_gateway 必须按用途单字段取密，不能整包拿明文凭据。"""
    source = inspect.getsource(pay_gateway)
    assert "plain_credentials" not in source
