"""支付宝 / 微信官方直连的签名与验签：纯函数，不碰库、不联网、不读任何密钥来源。

口径：

1. **支付宝 RSA2（``SHA256withRSA``）**：待签串 = 除 ``sign`` 与 ``sign_type`` 外、
   取值非空的参数按参数名升序拼 ``k=v``，再以 ``&`` 相连；下单用商户私钥签，
   异步通知用支付宝公钥验。控制台常给裸 base64 单行串，这里按 PKCS#8 补 PEM 头尾，
   补不出再试 PKCS#1。
2. **微信 APIv3**：支付回执的 ``resource`` 用 APIv3 密钥做 AES-256-GCM 解密。
   解密成功即证明密文由持同一密钥的渠道发出且未被篡改（AEAD 自带认证标签）；
   这是「凭据只含 ``api_v3_key``、不含平台证书公钥」约束下能做的一致性校验。
   防重放的时间判据只认**密文内的明文时间字段**：``Wechatpay-Timestamp`` 是 HTTP 头，
   不在 AEAD 认证范围内，只能拿来与明文时间交叉校验，单独不足以放行。
3. **密钥一律由调用方传入**：本模块不读环境变量、不写死任何密钥，测试用自生成密钥对。
"""

from __future__ import annotations

import base64
import binascii
import json
import time
from datetime import datetime
from typing import Any, Dict, Mapping, Optional

from cryptography.exceptions import InvalidSignature, InvalidTag
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

#: 参与签名的键本身（不参与待签串）。
SIGN_FIELDS = ("sign", "sign_type")

#: 微信回执时间戳允许的时钟偏移（秒）：超出即判过期，防重放。
WECHAT_TOLERANCE_SECONDS = 300

#: 微信文档规定的 ``resource.associated_data`` 字面量：只认这一个值，
#: 报文自带的其它值一律拒收（它随明文传输，不是可信输入）。
WECHAT_ASSOCIATED_DATA = "transaction"

#: 微信回执明文里用于重放判定的时间字段（RFC3339 带时区，形如 2026-11-22T10:00:00+08:00）。
WECHAT_TIME_FIELD = "success_time"


class SignatureError(ValueError):
    """密钥无法解析、算法入参不合法：由调用方转成 400。"""


def _as_pem(value: Any, label: str) -> str:
    """已是 PEM 就原样返回；裸 base64 单行串按 ``label`` 补头尾。"""
    text = str(value or "").strip()
    if not text:
        raise SignatureError("密钥为空")
    if text.startswith("-----BEGIN"):
        return text
    body = "".join(text.split())
    lines = [body[index : index + 64] for index in range(0, len(body), 64)]
    return f"-----BEGIN {label}-----\n" + "\n".join(lines) + f"\n-----END {label}-----"


def load_private_key(pem: Any) -> rsa.RSAPrivateKey:
    try:
        return serialization.load_pem_private_key(_as_pem(pem, "PRIVATE KEY").encode(), password=None)
    except (ValueError, TypeError) as first:
        for label in ("RSA PRIVATE KEY", "EC PRIVATE KEY"):
            try:
                return serialization.load_pem_private_key(_as_pem(pem, label).encode(), password=None)
            except (ValueError, TypeError):
                continue
        raise SignatureError("私钥无法解析：请粘贴完整 PEM（PKCS#8 或 PKCS#1）") from first


def load_public_key(pem: Any) -> rsa.RSAPublicKey:
    try:
        return serialization.load_pem_public_key(_as_pem(pem, "PUBLIC KEY").encode())
    except (ValueError, TypeError) as exc:
        raise SignatureError("公钥无法解析：请粘贴完整 PEM") from exc


# ── 支付宝 RSA2 ────────────────────────────────────────────────

def sign_content(params: Mapping[str, Any]) -> str:
    """待签串：跳过 ``sign``/``sign_type`` 与空值，参数名升序拼 ``k=v``。"""
    pairs = []
    for key in sorted(params):
        if key in SIGN_FIELDS:
            continue
        value = params[key]
        if value is None:
            continue
        text = str(value)
        if not text:
            continue
        pairs.append(f"{key}={text}")
    return "&".join(pairs)


def alipay_sign(params: Mapping[str, Any], private_key_pem: Any) -> str:
    """用商户私钥对 ``params`` 做 RSA2 签名，返回 base64 签名串。"""
    key = load_private_key(private_key_pem)
    signature = key.sign(sign_content(params).encode("utf-8"), padding.PKCS1v15(), hashes.SHA256())
    return base64.b64encode(signature).decode("ascii")


def alipay_verify(params: Mapping[str, Any], public_key_pem: Any) -> bool:
    """用支付宝公钥校验 ``params['sign']``；缺签名、乱码或验不过一律 ``False``。"""
    signature = str(params.get("sign") or "").strip()
    if not signature:
        return False
    try:
        raw = base64.b64decode(signature, validate=True)
        key = load_public_key(public_key_pem)
    except (binascii.Error, ValueError, SignatureError):
        return False
    try:
        key.verify(raw, sign_content(params).encode("utf-8"), padding.PKCS1v15(), hashes.SHA256())
    except InvalidSignature:
        return False
    return True


# ── 微信 APIv3 ─────────────────────────────────────────────────

def wechat_decrypt_resource(resource: Mapping[str, Any], api_v3_key: Any) -> Dict[str, Any]:
    """AES-256-GCM 解回执 ``resource``：密钥错或密文被改都会抛 ``SignatureError``。"""
    key = str(api_v3_key or "").encode("utf-8")
    if len(key) != 32:
        raise SignatureError("APIv3 密钥必须是 32 字节")
    nonce = str(resource.get("nonce") or "").encode("utf-8")
    if str(resource.get("associated_data") or "") != WECHAT_ASSOCIATED_DATA:
        raise SignatureError("回执附加数据不是微信规定的字面量")
    associated = WECHAT_ASSOCIATED_DATA.encode("utf-8")
    try:
        ciphertext = base64.b64decode(str(resource.get("ciphertext") or ""))
    except (binascii.Error, ValueError) as exc:
        raise SignatureError("回执密文不是合法 base64") from exc
    try:
        plain = AESGCM(key).decrypt(nonce, ciphertext, associated)
    except (InvalidTag, ValueError) as exc:
        raise SignatureError("回执解密失败：密钥不匹配或密文被篡改") from exc
    try:
        return json.loads(plain.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise SignatureError("回执明文不是合法 JSON") from exc


def _wechat_time(value: Any) -> Optional[int]:
    """RFC3339 时间 → epoch 秒；空值、解析不出、无时区一律 ``None``（不可信）。"""
    text = str(value or "").strip()
    if not text:
        return None
    try:
        stamp = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if stamp.tzinfo is None:
        return None
    return int(stamp.timestamp())


def wechat_plaintext_time_ok(
    data: Mapping[str, Any], now: Optional[int] = None, tolerance: int = WECHAT_TOLERANCE_SECONDS
) -> bool:
    """明文时间字段是否可信且落在允许窗口内；缺字段或格式不可信一律 ``False``。"""
    stamp = _wechat_time(data.get(WECHAT_TIME_FIELD))
    if stamp is None:
        return False
    return abs((int(time.time()) if now is None else int(now)) - stamp) <= tolerance


def wechat_timestamp_matches(
    timestamp: Any, data: Mapping[str, Any], tolerance: int = WECHAT_TOLERANCE_SECONDS
) -> bool:
    """header ``Wechatpay-Timestamp`` 是否与明文时间一致；header 单独不作为放行依据。"""
    try:
        header = int(str(timestamp).strip())
    except (TypeError, ValueError):
        return False
    stamp = _wechat_time(data.get(WECHAT_TIME_FIELD))
    if stamp is None:
        return False
    return abs(header - stamp) <= tolerance


__all__ = [
    "SIGN_FIELDS",
    "WECHAT_ASSOCIATED_DATA",
    "WECHAT_TIME_FIELD",
    "WECHAT_TOLERANCE_SECONDS",
    "SignatureError",
    "alipay_sign",
    "alipay_verify",
    "load_private_key",
    "load_public_key",
    "sign_content",
    "wechat_decrypt_resource",
    "wechat_plaintext_time_ok",
    "wechat_timestamp_matches",
]
