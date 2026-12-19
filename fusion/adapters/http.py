"""融合适配层的 HTTP 取数公共实现：状态码判定、JSON 解析、异常归一。

各家适配器只关心「拿回来的响应 / 解析后的载荷」，HTTP 状态 >= 400 与「响应不是 JSON」
两种失败在这里统一归一成 :class:`FusionError`，错误码固定为 ``FUSION_UPSTREAM_ERROR``。
超时、UA、Referer 由调用方逐次传入，不在这层给默认值——不同上游的取值口径不同。
"""

from __future__ import annotations

import json
from typing import Any, List, Mapping, Optional, Tuple

from .errors import FusionError, FusionErrorCode

#: 未显式给超时时的兜底值（秒）。
DEFAULT_TIMEOUT_SEC = 10.0

#: ``requests`` 在没有 charset 时填进来的默认编码：它不代表上游声明过什么编码。
#: 这几个值出现在 ``encoding`` 上时按「没声明」处置，解码顺序交给正文探测结果。
DEFAULT_GUESS_ENCODINGS: Tuple[str, ...] = ("iso-8859-1", "latin-1", "iso8859-1", "ascii")


def request(
    http: Any,
    url: str,
    params: Optional[Mapping[str, Any]] = None,
    *,
    headers: Optional[Mapping[str, str]] = None,
    timeout: Optional[float] = None,
    provider: str = "",
) -> Any:
    """发一次 GET 并返回原始响应；HTTP 状态 >= 400 归一成上游错误。"""
    response = http.get(
        url,
        params=dict(params or {}),
        headers=dict(headers or {}),
        timeout=DEFAULT_TIMEOUT_SEC if timeout is None else timeout,
    )
    status = int(getattr(response, "status_code", 200) or 200)
    if status >= 400:
        raise FusionError(FusionErrorCode.UPSTREAM_ERROR, f"HTTP {status}", provider=provider)
    return response


def text_of(response: Any) -> str:
    """响应的 ``text`` 原样取回（缺这个属性时按空串处理）。

    这里保留 ``requests`` 自己猜出来的解码结果，只供对照与用例当「猜错的那一份」；
    取数路径一律走 :func:`response_text`——中文正文碰到无 charset 的响应会被猜成
    ISO-8859-1，正则一条也匹配不上，失败还会静默退化成「上游没数据」。
    """
    return str(getattr(response, "text", "") or "")


def _decode_candidates(declared: Any, guessed: Any) -> Tuple[str, ...]:
    """解码候选顺序：``utf-8`` 打头，其余按「这一次编码有没有被真正声明过」排。

    上游声明了具体编码就先用它，再退探测结果；``encoding`` 只是 ``requests`` 的默认值
    （见 :data:`DEFAULT_GUESS_ENCODINGS`）时反过来——那种默认值对任意字节都解得动，
    排在探测结果前面就会把 GBK 正文解成乱码。
    """
    order: List[str] = ["utf-8"]
    declared_text = str(declared or "").strip()
    trustworthy = bool(declared_text) and declared_text.lower() not in DEFAULT_GUESS_ENCODINGS
    rest = (declared, guessed) if trustworthy else (guessed, declared)
    for candidate in rest:
        text = str(candidate or "").strip()
        if text and text.lower() not in {item.lower() for item in order}:
            order.append(text)
    return tuple(order)


def response_text(response: Any) -> str:
    """按实测编码解正文：默认 ``encoding`` 对无 charset 的 HTML 会猜成 ISO-8859-1。

    五条边界：正文已经是 ``str`` 就直接用（不再走 ``bytes()``，那一转会抛 ``TypeError``）；
    候选顺序见 :func:`_decode_candidates`——**先试 ``utf-8``**，其后按「编码有没有被真正
    声明过」排：声明过的先用声明值、没声明过的先用正文探测结果；全解不出来才用替换字符。
    绝不用 ``errors="ignore"`` 静默丢字节，也不能把 ``bytes`` 的 repr（``b'...'``）当成
    正文交给下游正则。

    ``utf-8`` 排在最前是因为猜出来的单字节编码（``ISO-8859-1`` / ``Windows-1252``）对任意
    字节都能解成功：先信它，合法 UTF-8 中文会在第一轮就被解成乱码，``utf-8`` 那一轮永远
    走不到。乱码正文再进 ``json.loads`` 就变成一条假的「响应不是 JSON」，上游明明给了合法 JSON。
    """
    body = getattr(response, "content", None)
    if body is None:
        return str(getattr(response, "text", "") or "")
    if isinstance(body, str):
        return body
    try:
        raw = bytes(body)
    except (TypeError, ValueError):
        return str(getattr(response, "text", "") or body)
    for candidate in _decode_candidates(
        getattr(response, "encoding", None), getattr(response, "apparent_encoding", None)
    ):
        if not candidate:
            continue
        try:
            return raw.decode(candidate)
        except (LookupError, UnicodeDecodeError):
            continue
    return raw.decode("utf-8", "replace")


def get_json(
    http: Any,
    url: str,
    params: Optional[Mapping[str, Any]] = None,
    *,
    headers: Optional[Mapping[str, str]] = None,
    timeout: Optional[float] = None,
    provider: str = "",
) -> Any:
    """发一次 GET 并把正文按 JSON 解析；正文不是 JSON 归一成上游错误。

    解码走 :func:`response_text`，不走 ``response.text``：后者对没有 charset 的响应
    按 ``requests`` 猜出来的编码解（HTML 常被猜成 ISO-8859-1），中文 JSON 会解成乱码，
    再 ``json.loads`` 就变成一条假的「响应不是 JSON」——上游明明给了合法 JSON。
    """
    response = request(
        http, url, params, headers=headers, timeout=timeout, provider=provider
    )
    # 解码与解析分成两步，捕的也只剩解析那一步：``response_text`` 自己已经把 ``bytes(body)``
    # 的 ``TypeError`` 吞掉了（见它的边界说明），从解码里再漏出 ``TypeError`` 就说明响应对象
    # 本身不满足契约——那是适配器侧的编程错误。归成「上游返回的不是 JSON」会把它埋成一次
    # 普通降级，下次真的换了个坏上游时也分辨不出来。
    text = response_text(response)
    try:
        return json.loads(text)
    except ValueError as exc:
        raise FusionError(
            FusionErrorCode.UPSTREAM_ERROR, "响应不是 JSON", provider=provider
        ) from exc


__all__ = [
    "DEFAULT_GUESS_ENCODINGS",
    "DEFAULT_TIMEOUT_SEC",
    "get_json",
    "request",
    "response_text",
    "text_of",
]
