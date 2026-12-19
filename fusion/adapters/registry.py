"""融合 provider 注册表。

职责：统一 provider 注册与 route_to_vendor 兜底（注册见 `FusionAdapterRegistry.register`，兜底见 `FusionAdapterRegistry.route_to_vendor`）：
- **统一 provider 注册**：业务模块把适配器注册进来，不再各自维护 if-else 分支；
- **统一 ``route_to_vendor`` 兜底**：按声明式 vendor 链依次尝试，全链失败才报错；
- **统一错误码**：整链失败抛 ``FUSION_PROVIDER_UNAVAILABLE``，并附每次尝试的成因。

本任务只建注册表与兜底机制，不注册任何 provider（各业务任务按需注册）。
"""

from __future__ import annotations

import threading
from typing import Any, Dict, List, Optional, Sequence, Union

from .base import FusionAdapter
from .errors import FusionError, FusionErrorCode

VendorChain = Union[str, Sequence[str]]


class FusionAdapterRegistry:
    """融合适配器注册表（进程级，线程安全）。"""

    def __init__(self) -> None:
        self._adapters: Dict[str, FusionAdapter] = {}
        self._lock = threading.Lock()

    def register(self, adapter: FusionAdapter) -> FusionAdapter:
        """注册适配器；同名重复注册视为配置错误（同一实例重复注册幂等）。"""
        if not isinstance(adapter, FusionAdapter):
            raise FusionError(
                FusionErrorCode.INVALID_PARAM,
                "adapter 必须是 FusionAdapter 实例",
            )
        name = (adapter.name or "").strip()
        if not name:
            raise FusionError(FusionErrorCode.INVALID_PARAM, "adapter.name 不能为空")
        with self._lock:
            existing = self._adapters.get(name)
            if existing is not None and existing is not adapter:
                raise FusionError(
                    FusionErrorCode.INVALID_PARAM,
                    f"provider {name} 已注册，不可重复注册",
                    provider=name,
                )
            self._adapters[name] = adapter
        return adapter

    def get(self, name: str) -> Optional[FusionAdapter]:
        return self._adapters.get((name or "").strip())

    def list_names(self) -> List[str]:
        return sorted(self._adapters)

    def list_for_module(self, module: str) -> List[FusionAdapter]:
        return [a for _, a in sorted(self._adapters.items()) if a.module == module]

    def resolve_chain(self, chain: VendorChain) -> List[str]:
        """把 ``"a,b,c"`` 或 ``["a", "b"]`` 规范化为 provider 名列表。"""
        if isinstance(chain, str):
            names = [part.strip() for part in chain.split(",")]
        else:
            names = [str(part).strip() for part in chain]
        names = [name for name in names if name]
        if not names:
            raise FusionError(FusionErrorCode.INVALID_PARAM, "vendor 链不能为空")
        return names

    def route_to_vendor(self, chain: VendorChain, *args: Any, **kwargs: Any) -> Any:
        """按链依次取数，返回首个成功结果；全链失败抛统一错误码。"""
        names = self.resolve_chain(chain)
        attempts: List[Dict[str, Any]] = []
        for name in names:
            adapter = self.get(name)
            if adapter is None:
                attempts.append(
                    {"provider": name, "code": "FUSION_PROVIDER_NOT_REGISTERED", "message": "未注册"}
                )
                continue
            try:
                return adapter.fetch(*args, **kwargs)
            except FusionError as exc:
                attempts.append({"provider": name, "code": exc.code, "message": exc.message})
        detail_chain = ",".join(names)
        raise FusionError(
            FusionErrorCode.PROVIDER_UNAVAILABLE,
            f"数据源链 {detail_chain} 全部失败",
            details={"attempts": attempts},
        )

    def health(self) -> Dict[str, Any]:
        """注册表快照：provider 数量与逐项启用状态。"""
        return {
            "providers": self.list_names(),
            "total": len(self._adapters),
            "adapters": {name: a.health() for name, a in sorted(self._adapters.items())},
        }


_DEFAULT_REGISTRY = FusionAdapterRegistry()


def get_default_registry() -> FusionAdapterRegistry:
    """进程级默认注册表。"""
    return _DEFAULT_REGISTRY


def build_default_registry() -> FusionAdapterRegistry:
    """构建默认注册表；本任务不注册 provider，后续任务在此逐步追加。"""
    return FusionAdapterRegistry()
