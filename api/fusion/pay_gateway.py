"""支付宝 / 微信官方直连：下单参数拼装 + 公网异步通知验签与到账开通。

三条口径：

1. **下单**：支付宝走「电脑网站支付」``alipay.trade.page.pay``，本地即可拼出带 RSA2 签名的
   跳转链接；微信 Native / JSAPI 必须先由服务端调微信接口换 ``code_url`` / ``prepay_id``，
   离线环境无法完成，这里如实返回 ``None``，不伪造链接。
2. **异步通知免登录**：``POST /v1/pay/notify/{channel}`` 公网可达、**不校验登录态**；安全性
   全部压在「签名/解密校验 + 幂等」上——支付宝用支付宝公钥验 RSA2 签名；微信用 APIv3 密钥
   做 AES-256-GCM 解密校验（AEAD 认证标签即篡改检测）并叠时间窗防重放。
3. **幂等**：到账统一走 ``order_store.mark_paid``，同一 ``trade_id`` 的重复通知只开通订阅一次。

密钥一律来自 ``channel_store`` 解密后的渠道凭据，本模块不读环境变量、不写死任何密钥。
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, Mapping, Optional
from urllib.parse import urlencode

from fastapi import APIRouter, Request, status
from fastapi.responses import JSONResponse, PlainTextResponse

from admin import channel_store, order_store, payment_signature
from admin.billing_store import InvalidPayload, NotFound

router = APIRouter(prefix="/v1/pay", tags=["payment-notify"])

ALIPAY_GATEWAY = "https://openapi.alipay.com/gateway.do"
ALIPAY_PAGE_PAY = "alipay.trade.page.pay"
#: 支付宝的绝对超时时间按 GMT+8 解释：本地 UTC 的 ``expires_at`` 要转成它那一口径。
ALIPAY_TZ = timezone(timedelta(hours=8))

#: 支付宝回执里视为「已收款」的交易态。
ALIPAY_PAID_STATES = ("TRADE_SUCCESS", "TRADE_FINISHED")
#: 微信回执里视为「已收款」的交易态。
WECHAT_PAID_STATE = "SUCCESS"

SIGN_FAILED = "签名校验失败"
CHANNEL_NOT_READY = "渠道凭据未就绪"
ORDER_UNKNOWN = "订单不存在"
AMOUNT_MISSING = "回调缺少金额"
AMOUNT_INVALID = order_store.AMOUNT_INVALID
APP_ID_MISMATCH = "回调 app_id 与渠道配置不一致"
SELLER_ID_MISMATCH = "回调 seller_id 与渠道配置不一致"
WECHAT_TIME_UNTRUSTED = "回执明文时间缺失或超出允许窗口"
WECHAT_TIMESTAMP_MISMATCH = "回执时间戳与明文时间不一致"

#: 支付宝回调校验真正需要的明文凭据字段：私钥与 notify_url 不参与验签，不取。
ALIPAY_NOTIFY_FIELDS = ("app_id", "pid", "alipay_public_key")

logger = logging.getLogger(__name__)


def amount_text(amount_cents: Any) -> str:
    """分 → 元字符串，用整数运算避免浮点误差。"""
    cents = int(amount_cents or 0)
    return f"{cents // 100}.{cents % 100:02d}"


def yuan_to_cents(value: Any) -> int:
    """支付宝的元字符串 → 分：只接受非负、最多两位小数，转不成分就报错。"""
    text = str(value if value is not None else "").strip()
    if not text:
        raise ValueError(AMOUNT_MISSING)
    try:
        amount = Decimal(text)
    except InvalidOperation as exc:
        raise ValueError(AMOUNT_INVALID) from exc
    if not amount.is_finite() or amount < 0:
        raise ValueError(AMOUNT_INVALID)
    cents = amount * 100
    if cents != cents.to_integral_value():
        raise ValueError(AMOUNT_INVALID)
    return int(cents)


def _alipay_identity_error(params: Mapping[str, Any], credentials: Mapping[str, Any]) -> Optional[str]:
    """配置了 app_id / seller_id(pid) 才校验；未配置时记一条日志再跳过。"""
    configured_app_id = str(credentials.get("app_id") or "").strip()
    if configured_app_id:
        if str(params.get("app_id") or "").strip() != configured_app_id:
            return APP_ID_MISMATCH
    else:
        logger.info("支付宝回调：渠道未配置 app_id，跳过 app_id 一致性校验")
    configured_seller_id = str(credentials.get("pid") or "").strip()
    if configured_seller_id:
        if str(params.get("seller_id") or "").strip() != configured_seller_id:
            return SELLER_ID_MISMATCH
    else:
        logger.info("支付宝回调：渠道未配置 seller_id(pid)，跳过 seller_id 一致性校验")
    return None


def alipay_time_expire(value: Any) -> Optional[str]:
    """UTC ISO 的 ``expires_at`` → 支付宝 ``time_expire``（GMT+8，yyyy-MM-dd HH:mm:ss）。"""
    text = str(value or "").strip()
    if not text:
        return None
    try:
        moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except (ValueError, TypeError, OverflowError):
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(ALIPAY_TZ).strftime("%Y-%m-%d %H:%M:%S")


def alipay_page_pay_url(
    *,
    trade_id: str,
    amount_cents: Any,
    subject: str,
    credentials: Mapping[str, Any],
    timestamp: Optional[str] = None,
    expires_at: Any = None,
    gateway: str = ALIPAY_GATEWAY,
) -> Optional[str]:
    """拼出「电脑网站支付」的已签名跳转链接；凭据不齐一律返回 ``None``。"""
    app_id = str(credentials.get("app_id") or "").strip()
    private_key = str(credentials.get("merchant_private_key") or "").strip()
    if not (app_id and private_key and trade_id):
        return None
    biz = {
        "out_trade_no": str(trade_id),
        "total_amount": amount_text(amount_cents),
        "subject": str(subject or "订阅套餐"),
        "product_code": "FAST_INSTANT_TRADE_PAY",
    }
    expire = alipay_time_expire(expires_at)
    if expire:
        # 渠道侧与本地 ``expires_at`` 同一个截止时刻：过期后支付宝不再收单。
        biz["time_expire"] = expire
    params: Dict[str, Any] = {
        "app_id": app_id,
        "method": ALIPAY_PAGE_PAY,
        "format": "JSON",
        "charset": "utf-8",
        "sign_type": "RSA2",
        "timestamp": timestamp or datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
        "version": "1.0",
        "notify_url": str(credentials.get("notify_url") or "").strip(),
        "biz_content": json.dumps(biz, ensure_ascii=False, separators=(",", ":")),
    }
    try:
        params["sign"] = payment_signature.alipay_sign(params, private_key)
    except payment_signature.SignatureError:
        return None
    return f"{gateway}?{urlencode(sorted(params.items()))}"


def build_pay_url(channel_code: str, order: Mapping[str, Any], credentials: Mapping[str, Any]) -> Optional[str]:
    """按渠道拼装支付链接：仅支付宝官方直连可离线拼出；其余返回 ``None``。"""
    if str(channel_code or "") == channel_store.CODE_ALIPAY:
        return alipay_page_pay_url(
            trade_id=str(order.get("trade_id") or ""),
            amount_cents=order.get("amount_cents"),
            subject=str(order.get("plan_name") or "订阅套餐"),
            credentials=credentials,
            expires_at=order.get("expires_at"),
        )
    return None


def _secret(code: str, field: str) -> Optional[str]:
    """按字段取解密后的渠道凭据；渠道未知或该字段没配都返回 ``None``。"""
    try:
        return channel_store.secret_value(code, field)
    except NotFound:
        return None


def alipay_notify_credentials() -> Optional[Dict[str, Optional[str]]]:
    """支付宝回调所需的三个字段；一个都没配视为渠道未就绪。"""
    credentials = {field: _secret(channel_store.CODE_ALIPAY, field) for field in ALIPAY_NOTIFY_FIELDS}
    if not any(str(value or "").strip() for value in credentials.values()):
        return None
    return credentials


# ── 异步通知（公网、免登录）──────────────────────────────────

@router.post("/notify/alipay")
async def alipay_notify(request: Request):
    """支付宝异步通知：验 RSA2 签名 → 按下单号幂等到账；回 ``success`` 让支付宝停止重试。"""
    form = await request.form()
    params = {str(key): str(value) for key, value in form.items()}
    credentials = alipay_notify_credentials()
    if credentials is None:
        return JSONResponse({"detail": CHANNEL_NOT_READY}, status_code=status.HTTP_400_BAD_REQUEST)
    if not payment_signature.alipay_verify(params, credentials.get("alipay_public_key")):
        return JSONResponse({"detail": SIGN_FAILED}, status_code=status.HTTP_400_BAD_REQUEST)
    if str(params.get("trade_status") or "") not in ALIPAY_PAID_STATES:
        return PlainTextResponse("success")
    identity_error = _alipay_identity_error(params, credentials)
    if identity_error:
        logger.warning(
            "支付宝回调身份校验失败：%s，out_trade_no=%s app_id=%s seller_id=%s",
            identity_error,
            params.get("out_trade_no"),
            params.get("app_id"),
            params.get("seller_id"),
        )
        return JSONResponse({"detail": identity_error}, status_code=status.HTTP_400_BAD_REQUEST)
    try:
        amount_cents = yuan_to_cents(params.get("total_amount"))
    except ValueError as exc:
        logger.warning(
            "支付宝回调金额不可用，拒绝置 paid：out_trade_no=%s total_amount=%r 原因=%s",
            params.get("out_trade_no"),
            params.get("total_amount"),
            exc,
        )
        return JSONResponse({"detail": str(exc)}, status_code=status.HTTP_400_BAD_REQUEST)
    try:
        order_store.mark_paid(
            str(params.get("out_trade_no") or ""),
            channel_txn_id=params.get("trade_no"),
            raw_payload=params,
            amount_cents=amount_cents,
            currency=params.get("currency"),
        )
    except NotFound:
        return JSONResponse({"detail": ORDER_UNKNOWN}, status_code=status.HTTP_400_BAD_REQUEST)
    except InvalidPayload as exc:
        return JSONResponse({"detail": str(exc)}, status_code=status.HTTP_400_BAD_REQUEST)
    return PlainTextResponse("success")


def _wechat_fail(message: str) -> JSONResponse:
    return JSONResponse({"code": "FAIL", "message": message}, status_code=status.HTTP_400_BAD_REQUEST)


def _wechat_amount_cents(amount: Any) -> int:
    """微信 ``amount.total`` 是分；只接受非负整数字面量，浮点或负数一律拒绝。"""
    if not isinstance(amount, dict):
        raise ValueError(AMOUNT_MISSING)
    total = amount.get("total")
    if isinstance(total, bool) or not isinstance(total, (int, str)):
        raise ValueError(AMOUNT_INVALID)
    text = str(total).strip()
    if not text.isdigit():
        raise ValueError(AMOUNT_INVALID)
    return int(text)


@router.post("/notify/wechatpay")
async def wechatpay_notify(request: Request):
    """微信 APIv3 异步通知：时间窗校验 → AEAD 解密回执 → 按下单号幂等到账。"""
    body = await request.body()
    try:
        envelope = json.loads(body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return _wechat_fail("回执不是合法 JSON")
    api_v3_key = _secret(channel_store.CODE_WECHATPAY, "api_v3_key")
    if not str(api_v3_key or "").strip():
        return _wechat_fail(CHANNEL_NOT_READY)
    resource = envelope.get("resource") if isinstance(envelope, dict) else None
    if not isinstance(resource, dict):
        return _wechat_fail("回执缺少 resource")
    try:
        data = payment_signature.wechat_decrypt_resource(resource, api_v3_key)
    except payment_signature.SignatureError as exc:
        return _wechat_fail(str(exc))
    # 时间判据只认密文内的明文时间；header 是未认证的 HTTP 头，只能拿来做交叉校验。
    if not payment_signature.wechat_plaintext_time_ok(data):
        return _wechat_fail(WECHAT_TIME_UNTRUSTED)
    if not payment_signature.wechat_timestamp_matches(request.headers.get("wechatpay-timestamp") or "", data):
        return _wechat_fail(WECHAT_TIMESTAMP_MISMATCH)
    if str(data.get("trade_state") or "") != WECHAT_PAID_STATE:
        return JSONResponse({"code": "SUCCESS", "message": "成功"})
    try:
        amount_cents = _wechat_amount_cents(data.get("amount"))
    except ValueError as exc:
        logger.warning(
            "微信回调金额不可用，拒绝置 paid：out_trade_no=%s amount=%r 原因=%s",
            data.get("out_trade_no"),
            data.get("amount"),
            exc,
        )
        return _wechat_fail(str(exc))
    try:
        order_store.mark_paid(
            str(data.get("out_trade_no") or ""),
            channel_txn_id=data.get("transaction_id"),
            raw_payload=data,
            amount_cents=amount_cents,
            currency=(data.get("amount") or {}).get("currency"),
        )
    except (NotFound, InvalidPayload) as exc:
        return _wechat_fail(str(exc))
    return JSONResponse({"code": "SUCCESS", "message": "成功"})


__all__ = [
    "ALIPAY_GATEWAY",
    "ALIPAY_NOTIFY_FIELDS",
    "ALIPAY_PAID_STATES",
    "AMOUNT_INVALID",
    "AMOUNT_MISSING",
    "APP_ID_MISMATCH",
    "CHANNEL_NOT_READY",
    "SELLER_ID_MISMATCH",
    "SIGN_FAILED",
    "WECHAT_PAID_STATE",
    "WECHAT_TIMESTAMP_MISMATCH",
    "WECHAT_TIME_UNTRUSTED",
    "alipay_notify_credentials",
    "alipay_page_pay_url",
    "alipay_time_expire",
    "amount_text",
    "build_pay_url",
    "router",
    "yuan_to_cents",
]
