"""字段注册表：每个可降级字段一份 :class:`FieldSpec`，由所属模块登记。

本卡只落机制，不登记具体字段。注册按字段名唯一：同名同对象幂等，同名不同对象视为
配置错误（宁可启动即报错，也不让后注册的定义悄悄覆盖前一份）。
"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Callable, Dict, Optional, Tuple

from .local_tier import LocalTier

if TYPE_CHECKING:  # pragma: no cover - 仅供类型检查；运行期不依赖熔断器实现
    from .breaker import BreakerPolicy


@dataclass(frozen=True)
class FieldSpec:
    """一个字段的取数声明：支持哪些源、怎么造适配器、本地层与熔断参数。

    步 6 新增四个缝合字段，全部有默认值：不声明 ``key`` 的字段行为与旧版逐字一致
    （首源成功即整表返回，不缝合、不落库）。

    - ``key``：行标识列，缝合按它对齐行；
    - ``columns``：本字段关心的数据列，只有这些列参与列级补齐；
    - ``extend_keys``：允许由后续源补充的行键范围（列名子集，``None`` 表示不补新行）；
    - ``write_local``：每个源采纳后立即调用，缺列由写入方按 ``None`` 落 NULL。
    """

    name: str
    module: str
    sources: Tuple[str, ...]
    make_adapter: Callable[[str], Any]
    local_tier: Optional[LocalTier] = None
    read_local: Optional[Callable[[dict], list[dict]]] = None
    breaker: Optional[BreakerPolicy] = None
    key: Optional[Tuple[str, ...]] = None
    columns: Optional[Tuple[str, ...]] = None
    extend_keys: Optional[Tuple[str, ...]] = None
    write_local: Optional[Callable[[list[dict]], None]] = None


_FIELDS: Dict[str, FieldSpec] = {}
_LOCK = threading.Lock()


def register_field(spec: FieldSpec) -> None:
    """登记字段；同名同对象幂等，同名不同对象抛 ``ValueError``。"""
    with _LOCK:
        existing = _FIELDS.get(spec.name)
        if existing is spec:
            return
        if existing is not None:
            raise ValueError(
                f"字段 {spec.name} 已登记为另一份定义，不允许覆盖（原定义 module="
                f"{existing.module}）"
            )
        _FIELDS[spec.name] = spec


def get_field(name: str) -> FieldSpec:
    """取字段定义；未注册抛 ``KeyError``，消息里列出已登记字段名。"""
    with _LOCK:
        spec = _FIELDS.get(name)
        if spec is None:
            known = "、".join(_FIELDS) or "无"
            raise KeyError(f"字段 {name} 未注册（已登记：{known}）")
        return spec


def registered_fields() -> Tuple[str, ...]:
    """全部已登记字段名（按登记顺序）。"""
    with _LOCK:
        return tuple(_FIELDS)


def reset_registry() -> None:
    """清空注册表（测试用）。"""
    with _LOCK:
        _FIELDS.clear()


__all__ = [
    "FieldSpec",
    "get_field",
    "register_field",
    "registered_fields",
    "reset_registry",
]
