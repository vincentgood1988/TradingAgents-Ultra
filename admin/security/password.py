"""运营端口令哈希：stdlib scrypt（内存硬化 KDF），不引第三方库。

存储格式 ``scrypt$n$r$p$salt_b64$hash_b64``；盐每次随机，比较走恒定时间。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
from typing import List

ALGORITHM = "scrypt"
_N = 2 ** 14
_R = 8
_P = 1
_DKLEN = 32
_SALT_BYTES = 16

MIN_LENGTH = 12
REQUIRED_CLASSES = ("大写字母", "小写字母", "数字", "符号")


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def hash_password(plain: str) -> str:
    salt = secrets.token_bytes(_SALT_BYTES)
    digest = hashlib.scrypt(plain.encode("utf-8"), salt=salt, n=_N, r=_R, p=_P, dklen=_DKLEN)
    return f"{ALGORITHM}${_N}${_R}${_P}${_b64(salt)}${_b64(digest)}"


def verify_password(plain: str, stored: str) -> bool:
    """比对口令；格式不认识或算法名不符一律判否，不抛异常。"""
    if not plain or not stored:
        return False
    parts = stored.split("$")
    if len(parts) != 6 or parts[0] != ALGORITHM:
        return False
    try:
        n, r, p = int(parts[1]), int(parts[2]), int(parts[3])
        salt = _unb64(parts[4])
        expected = _unb64(parts[5])
    except (TypeError, ValueError):
        return False
    try:
        digest = hashlib.scrypt(plain.encode("utf-8"), salt=salt, n=n, r=r, p=p, dklen=len(expected))
    except (ValueError, MemoryError):
        return False
    return hmac.compare_digest(digest, expected)


def password_problems(plain: str, *, current: str = "") -> List[str]:
    """逐条列出不满足项；空列表表示可用。"""
    problems: List[str] = []
    text = plain or ""
    if len(text) < MIN_LENGTH:
        problems.append(f"长度不足 {MIN_LENGTH} 位")
    if not any(ch.isupper() for ch in text):
        problems.append(f"缺少{REQUIRED_CLASSES[0]}")
    if not any(ch.islower() for ch in text):
        problems.append(f"缺少{REQUIRED_CLASSES[1]}")
    if not any(ch.isdigit() for ch in text):
        problems.append(f"缺少{REQUIRED_CLASSES[2]}")
    if not any(not ch.isalnum() for ch in text):
        problems.append(f"缺少{REQUIRED_CLASSES[3]}")
    if current and text == current:
        problems.append("不得与当前口令相同")
    return problems


def strength_percent(plain: str) -> int:
    """口令强度条用的百分比：长度与四类字符各占一份，封顶 100。"""
    text = plain or ""
    score = min(len(text) / MIN_LENGTH, 1.0) / 5
    score += sum(
        1 for check in (str.isupper, str.islower, str.isdigit, lambda ch: not ch.isalnum())
        if any(check(ch) for ch in text)
    ) / 5
    return int(round(score * 100))
