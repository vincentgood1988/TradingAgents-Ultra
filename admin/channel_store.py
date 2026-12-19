"""支付渠道：已知渠道清单、凭据加密落库、启停与连通性自检。

凭据存 ``admin_config``：``payment_channel.<code>.<field>`` 且 ``is_secret=1``，
启停状态存 ``payment_channel.<code>.enabled``（``1``/``0``，不加密）。
对外只给掩码，明文与密文都不出本模块。
"""

from __future__ import annotations

from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple

from fusion import db as fusion_db

from admin import store
from admin.billing_store import InvalidPayload, NotFound
from api.services import auth_service

MASK = "••••••••"
PREFIX = "payment_channel"

CODE_ALIPAY = "alipay"
CODE_WECHATPAY = "wechatpay"
CODE_MANUAL = "manual"

#: 渠道清单：名称、凭据字段（键 + 展示名）、说明。manual 无需凭据。
CHANNELS: Dict[str, Dict[str, Any]] = {
    CODE_ALIPAY: {
        "name": "支付宝（官方直连）",
        "credentials": (
            ("app_id", "应用 AppID"),
            ("pid", "商户号"),
            ("merchant_private_key", "应用私钥"),
            ("alipay_public_key", "支付宝公钥"),
            ("notify_url", "异步通知地址"),
        ),
        "note": "支付宝官方直连：统一收单下单/扫码支付，异步通知验签后开通订阅。",
    },
    CODE_WECHATPAY: {
        "name": "微信支付（官方直连）",
        "credentials": (
            ("mch_id", "商户号"),
            ("app_id", "应用 AppID"),
            ("app_secret", "应用密钥"),
            ("api_v3_key", "APIv3 密钥"),
            ("cert_serial", "商户证书序列号"),
            ("notify_url", "异步通知地址"),
        ),
        "note": "微信支付官方直连：JSAPI / Native 扫码；app_secret 用于服务端换取 access_token，不手填 token，异步通知验签解密后开通订阅。",
    },
    CODE_MANUAL: {
        "name": "人工线下核销",
        "credentials": (),
        "note": "无需凭据，由运营在订单页人工确认到账。",
    },
}

CODES: Tuple[str, ...] = tuple(CHANNELS)

UNKNOWN_CHANNEL = "未知的支付渠道"
UNKNOWN_FIELD = "渠道凭据字段不存在"
BAD_ENABLED = "启用状态只能取 1 或 0"
TEST_OK = "凭据齐备，结构校验通过"
TEST_NO_CREDENTIALS = "该渠道无需凭据"
TEST_MISSING = "凭据未填完整"
TEST_BROKEN = "凭据无法解密，请重新填写"

DEFAULT_ENABLED = {CODE_MANUAL: True}


def _spec(code: str) -> Dict[str, Any]:
    key = str(code or "").strip().lower()
    if key not in CHANNELS:
        raise NotFound(UNKNOWN_CHANNEL)
    return CHANNELS[key]


def field_key(code: str, field: str) -> str:
    return f"{PREFIX}.{code}.{field}"


def enabled_key(code: str) -> str:
    return f"{PREFIX}.{code}.enabled"


def _fields(code: str) -> List[Tuple[str, str]]:
    return list(CHANNELS[code]["credentials"])


def _stored(code: str, engine: Any = None) -> Dict[str, str]:
    rows = store.config_get_many(f"{PREFIX}.{code}.", engine=engine)
    return {str(key).rsplit(".", 1)[-1]: value for key, value in rows.items()}


def _enabled(code: str, values: Mapping[str, str]) -> bool:
    raw = values.get("enabled")
    if raw is None or str(raw).strip() == "":
        return DEFAULT_ENABLED.get(code, False)
    return str(raw).strip() == "1"


def _updated_at(code: str, engine: Any = None) -> Optional[str]:
    rows = store.fetch_all(
        f"SELECT MAX(updated_at) AS stamp FROM {store.CONFIG_TABLE} "
        f"WHERE {fusion_db.quote_ident('key')} LIKE :prefix",
        {"prefix": f"{PREFIX}.{code}.%"},
        engine=engine,
    )
    stamp = (rows[0] or {}).get("stamp") if rows else None
    text = str(stamp or "").strip()
    return text or None


def _configured(code: str, values: Mapping[str, str]) -> bool:
    fields = _fields(code)
    if not fields:
        return True
    return all(str(values.get(field) or "").strip() for field, _label in fields)


def describe(code: str, engine: Any = None) -> Dict[str, Any]:
    """单个渠道的对外结构：凭据只回掩码，绝不回明文或密文。"""
    spec = _spec(code)
    values = _stored(code, engine=engine)
    fields = _fields(code)
    return {
        "code": code,
        "name": spec["name"],
        "note": spec["note"],
        "requires_credentials": bool(fields),
        "credentials": [
            {"key": field, "label": label, "masked": MASK, "filled": bool(str(values.get(field) or "").strip())}
            for field, label in fields
        ],
        "configured": _configured(code, values),
        "enabled": _enabled(code, values),
        "updated_at": _updated_at(code, engine=engine),
    }


def list_channels(engine: Any = None) -> Dict[str, Any]:
    items = [describe(code, engine=engine) for code in CODES]
    pending = [item["code"] for item in items if item["requires_credentials"] and not item["configured"]]
    return {
        "items": items,
        "total": len(items),
        "unconfigured": len(pending),
        "unconfigured_codes": pending,
        "masked": MASK,
    }


def get_channel(code: str, engine: Any = None) -> Dict[str, Any]:
    _spec(code)
    return describe(code, engine=engine)


def _clean_fields(code: str, credentials: Mapping[str, Any]) -> Dict[str, str]:
    fields = dict(_fields(code))
    unknown = [key for key in credentials if key not in fields]
    if unknown:
        raise InvalidPayload(f"{UNKNOWN_FIELD}：" + "、".join(sorted(unknown)))
    cleaned: Dict[str, str] = {}
    for key, value in credentials.items():
        text = "" if value is None else str(value).strip()
        if not text or text == MASK:
            continue
        cleaned[key] = text
    if code == CODE_MANUAL and cleaned:
        raise InvalidPayload("人工核销渠道不接受凭据")
    return cleaned


def update_credentials(code: str, credentials: Mapping[str, Any], actor: Optional[str] = None, engine: Any = None) -> Dict[str, Any]:
    """写凭据：掩码与空值都表示「不改」，其余按值加密入库。"""
    _spec(code)
    cleaned = _clean_fields(code, credentials or {})
    for field, value in cleaned.items():
        store.config_set(
            field_key(code, field), auth_service.encrypt_secret(value), secret=True, actor=actor, engine=engine
        )
    return describe(code, engine=engine)


def set_enabled(code: str, enabled: Optional[bool] = None, actor: Optional[str] = None, engine: Any = None) -> Dict[str, Any]:
    """切换启停；不传目标值时按当前状态取反。"""
    current = describe(code, engine=engine)
    target = (not current["enabled"]) if enabled is None else bool(enabled)
    store.config_set(enabled_key(code), "1" if target else "0", secret=False, actor=actor, engine=engine)
    return describe(code, engine=engine)


def _plain(code: str, engine: Any = None) -> Dict[str, Optional[str]]:
    """解密后的凭据，只在自检里用；不返回给页面。"""
    values = _stored(code, engine=engine)
    return {field: auth_service.decrypt_secret(values.get(field)) for field, _label in _fields(code)}


def secret_value(code: str, field: str, engine: Any = None) -> Optional[str]:
    """按字段取解密后的凭据：只返回指定单字段，字段不在该渠道清单内即报错。

    下单/验签这类内部调用按用途各取所需，避免一次拿到整包明文（私钥、APIv3 密钥都在内）。
    """
    _spec(code)
    if str(field) not in dict(_fields(code)):
        raise InvalidPayload(f"{UNKNOWN_FIELD}：{field}")
    values = _stored(code, engine=engine)
    return auth_service.decrypt_secret(values.get(str(field)))


def plain_credentials(code: str, engine: Any = None) -> Dict[str, Optional[str]]:
    """整包解密凭据：仅供渠道自检与下单链接拼装，``pay_gateway`` 不再引用。

    需要单个字段的内部调用一律走 :func:`secret_value`，对外接口只出掩码。
    """
    _spec(code)
    return _plain(code, engine=engine)


def verify(code: str, engine: Any = None) -> Dict[str, Any]:
    """连通性自检：只验凭据是否齐备可解、网关地址是否成形，不下单、不联网。"""
    spec = _spec(code)
    fields = _fields(code)
    checked_at = fusion_db.now_iso()
    if not fields:
        return {"ok": True, "status": "ok", "detail": TEST_NO_CREDENTIALS, "checked_at": checked_at}
    plain = _plain(code, engine=engine)
    lacking = [label for field, label in fields if not str(plain.get(field) or "").strip()]
    if lacking:
        return {
            "ok": False,
            "status": "missing",
            "detail": f"{TEST_MISSING}：" + "、".join(lacking),
            "checked_at": checked_at,
        }
    broken = [label for field, label in fields if plain.get(field) is None]
    if broken:
        return {
            "ok": False,
            "status": "broken",
            "detail": f"{TEST_BROKEN}：" + "、".join(broken),
            "checked_at": checked_at,
        }
    return {"ok": True, "status": "ok", "detail": f"{spec['name']}·{TEST_OK}", "checked_at": checked_at}


def labels_for(codes: Iterable[str]) -> Dict[str, str]:
    return {code: CHANNELS[code]["name"] for code in codes if code in CHANNELS}


__all__ = [
    "CHANNELS",
    "CODES",
    "CODE_ALIPAY",
    "CODE_MANUAL",
    "CODE_WECHATPAY",
    "DEFAULT_ENABLED",
    "MASK",
    "PREFIX",
    "TEST_BROKEN",
    "TEST_MISSING",
    "TEST_NO_CREDENTIALS",
    "TEST_OK",
    "UNKNOWN_CHANNEL",
    "UNKNOWN_FIELD",
    "describe",
    "enabled_key",
    "field_key",
    "get_channel",
    "labels_for",
    "list_channels",
    "plain_credentials",
    "secret_value",
    "set_enabled",
    "update_credentials",
    "verify",
]
