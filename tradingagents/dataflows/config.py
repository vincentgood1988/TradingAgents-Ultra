import contextlib
from contextvars import ContextVar, Token
from typing import Any, Dict, Optional

import tradingagents.default_config as default_config

#: 进程级基线配置：上下文里没有设置时读这一份，作业不再写它。
_base_config: Optional[Dict[str, Any]] = None

#: 请求/作业级配置上下文。每个 asyncio 任务、每个线程池任务各持一份，
#: 并发作业各改各的，不会再出现「后构造的图把前一个作业的模型与密钥改掉」。
_config_var: ContextVar[Optional[Dict[str, Any]]] = ContextVar(
    "tradingagents_config", default=None
)


def initialize_config():
    """Initialize the process-level baseline with default values."""
    global _base_config
    if _base_config is None:
        _base_config = default_config.DEFAULT_CONFIG.copy()


def _current_snapshot() -> Dict[str, Any]:
    current = _config_var.get()
    if current is None:
        initialize_config()
        return dict(_base_config or default_config.DEFAULT_CONFIG)
    return dict(current)


def set_config(config: Dict[str, Any]) -> Token:
    """把配置叠加进当前请求/作业上下文，返回复位句柄。

    只写 ContextVar，不改进程级基线：入口处调用本函数，出口处必须用返回的
    ``Token`` 调 :func:`reset_config` 复位（``use_config`` 已经封好了这一对）。
    """
    merged = _current_snapshot()
    merged.update(config)
    return _config_var.set(merged)


def reset_config(token: Token) -> None:
    """按 :func:`set_config` 返回的句柄复位到设置前的上下文值。"""
    _config_var.reset(token)


@contextlib.contextmanager
def use_config(config: Dict[str, Any]):
    """临时使用给定配置，退出时按 contextvars 句柄复位到进入前的上下文值。

    读路由此类与 LLM 无关的请求不应该改变本请求/作业之外任何地方的模型配置；
    复位走 ``Token.reset``，内层 ``set_config`` 叠加的值也一并丢弃。
    """
    token = set_config(config)
    try:
        yield
    finally:
        reset_config(token)


def get_config() -> Dict:
    """Get the current request/job configuration (a copy)."""
    return _current_snapshot()


# Initialize with default config
initialize_config()
