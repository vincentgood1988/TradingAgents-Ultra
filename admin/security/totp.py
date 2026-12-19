"""动态口令（TOTP, RFC 6238）：签发种子、按 30 秒窗口校验、拼 otpauth 链接。

只用 hmac / base64 / struct，不引第三方库；窗口默认前后各一格，抗时钟漂移。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import struct
import time
from typing import Optional

DIGITS = 6
STEP_SEC = 30
DEFAULT_WINDOW = 1
SEED_BYTES = 20
ISSUER = "个人投研系统"


def generate_secret(bytes_len: int = SEED_BYTES) -> str:
    return base64.b32encode(secrets.token_bytes(bytes_len)).decode("ascii").rstrip("=")


def normalize_secret(secret: str) -> str:
    text = "".join(ch for ch in (secret or "").upper() if ch.isalnum())
    return text


def is_valid_secret(secret: str) -> bool:
    text = normalize_secret(secret)
    if len(text) < 16:
        return False
    try:
        base64.b32decode(text + "=" * (-len(text) % 8))
    except (ValueError, TypeError):
        return False
    return True


def code_at(secret: str, at: Optional[float] = None, step: int = STEP_SEC, digits: int = DIGITS) -> str:
    text = normalize_secret(secret)
    padded = text + "=" * (-len(text) % 8)
    key = base64.b32decode(padded)
    counter = int((time.time() if at is None else at) // step)
    digest = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    value = struct.unpack(">I", digest[offset:offset + 4])[0] & 0x7FFFFFFF
    return str(value % (10 ** digits)).zfill(digits)


def verify(secret: str, code: str, at: Optional[float] = None, window: int = DEFAULT_WINDOW) -> bool:
    """恒定时间比对；code 非纯数字或位数不对直接判否。"""
    candidate = (code or "").strip()
    if len(candidate) != DIGITS or not candidate.isdigit():
        return False
    now = time.time() if at is None else at
    matched = False
    for offset in range(-window, window + 1):
        expected = code_at(secret, now + offset * STEP_SEC)
        if hmac.compare_digest(expected, candidate):
            matched = True
    return matched


def provisioning_uri(secret: str, account: str, issuer: str = ISSUER) -> str:
    from urllib.parse import quote, urlencode

    label = quote(f"{issuer}:{account}")
    query = urlencode(
        {"secret": normalize_secret(secret), "issuer": issuer, "algorithm": "SHA1", "digits": DIGITS, "period": STEP_SEC}
    )
    return f"otpauth://totp/{label}?{query}"


def display_secret(secret: str, group: int = 4) -> str:
    """按视觉稿的四位分组显示，便于手抄。"""
    text = normalize_secret(secret)
    return " ".join(text[i:i + group] for i in range(0, len(text), group))


def seconds_left(at: Optional[float] = None, step: int = STEP_SEC) -> int:
    now = time.time() if at is None else at
    return int(step - (now % step))
