"""内容 hash 去重：入库前按规范化标题与链接算摘要，同一内容只留首条。

规范化只做「不影响语义」的三件事：全角转半角、去标点、压空白、转小写；
链接只保留主机与路径，丢弃追踪参数，避免同一篇文章因 utm 参数重复入库。
同一篇报道在不同平台有不同链接，摘要因此不同，跨平台传播分析不受影响。
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from typing import Any, Dict, Iterable, List, Mapping, Sequence, Tuple

#: 标题里可丢弃的标点与符号（保留文字、数字与英文单词内部字符）。
_PUNCT = re.compile(r"[\s·•…\.。,，、!！?？:：;；\"'“”‘’()（）\[\]【】<>《》\-—_/\\|*#~`+=&%$@^]+")

_URL_SCHEME = re.compile(r"^[a-z]+://", re.IGNORECASE)
_URL_HOST = re.compile(r"^([^/?#]+)(.*)$")

#: 摘要长度（sha256 十六进制）。
HASH_LENGTH = 64


def normalize_title(title: Any) -> str:
    """标题规范化：全角转半角、去标点、压空白、转小写。"""
    text = unicodedata.normalize("NFKC", str(title or ""))
    text = _PUNCT.sub("", text)
    return text.strip().lower()


def normalize_url(url: Any) -> str:
    """链接规范化：去协议、去查询串与锚点，只留主机与路径。"""
    text = unicodedata.normalize("NFKC", str(url or "")).strip()
    if not text:
        return ""
    text = _URL_SCHEME.sub("", text)
    text = text.split("#", 1)[0].split("?", 1)[0]
    match = _URL_HOST.match(text)
    if not match:
        return text.lower().rstrip("/")
    host, path = match.group(1).lower(), match.group(2).rstrip("/")
    return f"{host}{path}"


def content_hash(title: Any, url: Any = "") -> str:
    """内容摘要；标题为空时返回空串，调用方据此判为空内容。"""
    normalized = normalize_title(title)
    if not normalized:
        return ""
    payload = f"{normalized}|{normalize_url(url)}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def title_hash(title: Any) -> str:
    """仅按标题算摘要，用于跨平台同一事件的归并统计。"""
    normalized = normalize_title(title)
    if not normalized:
        return ""
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def with_hash(row: Mapping[str, Any]) -> Dict[str, Any]:
    """复制一行并补齐 ``content_hash``；已有摘要且内容未变则保留原值。"""
    item: Dict[str, Any] = dict(row)
    item["content_hash"] = content_hash(item.get("title"), item.get("url"))
    return item


def split_new(rows: Iterable[Mapping[str, Any]], seen: Sequence[str] = ()) -> Tuple[List[Dict[str, Any]], int]:
    """把一批行拆成「首见」与「重复」；批内重复与历史重复都算重复。"""
    known = {item for item in seen if item}
    fresh: List[Dict[str, Any]] = []
    duplicates = 0
    for row in rows:
        item = with_hash(row)
        if not item["content_hash"]:
            duplicates += 1
            continue
        if item["content_hash"] in known:
            duplicates += 1
            continue
        known.add(item["content_hash"])
        fresh.append(item)
    return fresh, duplicates


def dedupe(rows: Iterable[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    """批内去重，保留首条出现顺序。"""
    fresh, _ = split_new(rows)
    return fresh


__all__ = [
    "HASH_LENGTH",
    "content_hash",
    "dedupe",
    "normalize_title",
    "normalize_url",
    "split_new",
    "title_hash",
    "with_hash",
]
