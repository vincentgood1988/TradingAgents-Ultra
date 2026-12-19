"""把审计里的敏感取值替换成掩码，供日志列表与导出共用。

只处理键名像凭据的字段（口令、令牌、密钥、Cookie、Webhook、凭据），
掩码只替换非空字符串；计数与布尔一类取值保持原样。
"""

from __future__ import annotations

import json
from typing import Any, Dict, List

MASK = "\u2022" * 8

SECRET_KEYWORDS = (
    "secret",
    "password",
    "passwd",
    "token",
    "cookie",
    "webhook",
    "credential",
    "private",
    "access_key",
    "api_key",
    "session",
)

SECRET_SUFFIXES = ("_pass", "_pwd")


def is_secret_key(name: Any) -> bool:
    key = str(name or "").strip().lower()
    if not key:
        return False
    if key in ("pass", "pwd", "password", "secret"):
        return True
    if key.endswith(SECRET_SUFFIXES):
        return True
    return any(word in key for word in SECRET_KEYWORDS)


def redact(value: Any) -> Any:
    """递归替换敏感取值；结构原样保留，只换值。"""
    if isinstance(value, dict):
        return {
            key: (MASK if is_secret_key(key) and _keeps_mask(item) else redact(item))
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [redact(item) for item in value]
    return value


def _keeps_mask(item: Any) -> bool:
    """空值与零不掩码：它们表达的是「没配置」，掩掉反而看不出状态。"""
    return isinstance(item, str) and bool(item.strip())


def redact_json_text(text: Any) -> Any:
    """审计里的 before/after 是 JSON 文本：解析后掩码再序列化，坏数据原样返回。"""
    if text is None or text == "":
        return text
    if isinstance(text, (dict, list)):
        return redact(text)
    try:
        decoded = json.loads(str(text))
    except (TypeError, ValueError):
        return text
    return json.dumps(redact(decoded), ensure_ascii=False)


def redact_row(row: Dict[str, Any], keys: List[str]) -> Dict[str, Any]:
    """按列名掩码一行；未列出的列原样返回。"""
    result = dict(row)
    for key in keys:
        if key in result:
            result[key] = redact_json_text(result[key])
    return result


__all__ = ["MASK", "is_secret_key", "redact", "redact_json_text", "redact_row"]
