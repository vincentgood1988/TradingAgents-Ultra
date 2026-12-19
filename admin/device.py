"""把请求头里的 User-Agent 收成「浏览器 / 系统」这类可读描述。

个人中心的登录记录只展示描述，原始 UA 串不进入响应，
避免把一长串技术标识直接丢给运营人员看。
"""

from __future__ import annotations

from typing import Any, Tuple

UNKNOWN_DEVICE = "未知设备"
UNKNOWN_BROWSER = "未知浏览器"
UNKNOWN_SYSTEM = "未知系统"

#: 判定顺序即优先级：Edge 的 UA 里也带 Chrome，微信的 UA 里也带 Safari，先命中的先算。
BROWSER_MARKS: Tuple[Tuple[str, str], ...] = (
    ("Edg", "Edge"),
    ("Edge", "Edge"),
    ("OPR", "Opera"),
    ("Opera", "Opera"),
    ("YaBrowser", "Yandex"),
    ("MicroMessenger", "微信"),
    ("Firefox", "Firefox"),
    ("Chrome", "Chrome"),
    ("CriOS", "Chrome"),
    ("Safari", "Safari"),
    ("python-requests", "脚本"),
    ("curl", "curl"),
    ("HTTPie", "HTTPie"),
    ("Wget", "Wget"),
)

#: 安卓与 iOS 的 UA 里同样带 Linux 或 Mac OS X，因此移动端标记排在桌面端前面。
SYSTEM_MARKS: Tuple[Tuple[str, str], ...] = (
    ("Windows NT", "Windows"),
    ("Android", "Android"),
    ("iPhone", "iOS"),
    ("iPad", "iPadOS"),
    ("CrOS", "ChromeOS"),
    ("Mac OS X", "macOS"),
    ("Linux", "Linux"),
    ("X11", "Linux"),
)


def _first_mark(text: str, marks: Tuple[Tuple[str, str], ...]) -> str:
    for mark, label in marks:
        if mark in text:
            return label
    return ""


def browser_of(raw: Any) -> str:
    return _first_mark(str(raw or ""), BROWSER_MARKS)


def system_of(raw: Any) -> str:
    return _first_mark(str(raw or ""), SYSTEM_MARKS)


def describe(raw: Any) -> str:
    """一段 UA 换成一个可读的设备描述；两半都认不出时统一给「未知设备」。"""
    text = str(raw or "").strip()
    if not text:
        return UNKNOWN_DEVICE
    browser = browser_of(text)
    system = system_of(text)
    if not browser and not system:
        return UNKNOWN_DEVICE
    return f"{browser or UNKNOWN_BROWSER} / {system or UNKNOWN_SYSTEM}"


__all__ = ["UNKNOWN_DEVICE", "browser_of", "describe", "system_of"]
