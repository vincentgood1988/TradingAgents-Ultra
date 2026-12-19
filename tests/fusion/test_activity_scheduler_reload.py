"""任务登记对重复导入幂等（D4-FIX27）。

缺陷：``fusion/activity/scheduler.py`` 末尾那句无条件 ``register()`` 在模块被重复导入
（``importlib.reload``）时抛 ``ValueError``，而且抛在包导入链上——重载这一步直接失败。

底座 ``scheduler/__init__.py`` 只认对象同一性：``importlib.reload`` 会重新定义 ``run_daily``，
新对象 ``is not`` 旧对象，于是第二次导入被判成注册冲突。

前四条用例：重载不许抛（缺陷主证）、重载后登记项指向重载后的新函数（不是靠「拒绝更新」蒙混）、
别的模块登记了同名的任务类型时仍然要抛（反向断言，防止把真冲突一并吞掉）、
不可调用的值不许借同源支路混进登记表。

后两条用例拿假 registry 盯同源支路写表这一步：写表要在 registry 的锁内（锁探针记 enter/write/exit），
假 registry 没有锁属性时退化为直接写、仍然完成登记。

重载这类动作会改进程级注册表，所以前四条都在独立子进程里跑，不污染同进程里的其它用例；
后两条只碰假 registry，同进程内跑，不改进程级登记表。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]

#: 重载一次并回报登记表前后两个处理函数。两次重载都记下来：只重载一次也可能「蒙对」。
RELOAD_PROBE = """
import importlib, json
import fusion.activity.scheduler as mod
import scheduler as base

before = base.get_task_handler(mod.TASK_TYPE)
importlib.reload(mod)
after_first = base.get_task_handler(mod.TASK_TYPE)
rebound_first = after_first is mod.run_daily
importlib.reload(mod)
after_second = base.get_task_handler(mod.TASK_TYPE)
print(json.dumps({
    "before": repr(before),
    "after_first": repr(after_first),
    "after_second": repr(after_second),
    "callable_first": callable(after_first),
    "rebound_first": rebound_first,
    "rebound_second": after_second is mod.run_daily,
    "same_object_first": after_first is before,
}))
"""

#: 别人先登记了同名的任务类型（不同模块、不同函数名），再调本模块的 register()。
FOREIGN_PROBE = """
import json
import fusion.activity.scheduler as mod
import scheduler as base

def foreign(**kwargs):
    return {}

foreign.__module__ = "fusion.other.scheduler"
foreign.__qualname__ = "run_daily"
base.TASK_HANDLERS[mod.TASK_TYPE] = foreign
try:
    mod.register()
except ValueError as exc:
    print(json.dumps({
        "error": type(exc).__name__,
        "message": str(exc),
        "kept_foreign": base.get_task_handler(mod.TASK_TYPE) is foreign,
    }))
else:
    print(json.dumps({
        "error": None,
        "message": "",
        "kept_foreign": base.get_task_handler(mod.TASK_TYPE) is foreign,
    }))
"""


#: ``run_daily`` 被换成不可调用的东西时的登记结果：底座那条「handler 必须可调用」的校验不许被绕过。
NON_CALLABLE_PROBE = """
import json
from types import SimpleNamespace
import fusion.activity.scheduler as mod
import scheduler as base

before = base.get_task_handler(mod.TASK_TYPE)
stub = SimpleNamespace()
stub.__module__ = mod.run_daily.__module__
stub.__qualname__ = mod.run_daily.__qualname__
mod.run_daily = stub
try:
    mod.register()
except ValueError as exc:
    print(json.dumps({
        "error": type(exc).__name__,
        "message": str(exc),
        "kept_real": base.get_task_handler(mod.TASK_TYPE) is before,
    }))
else:
    print(json.dumps({
        "error": None,
        "message": "",
        "kept_real": base.get_task_handler(mod.TASK_TYPE) is before,
    }))
"""


def _run(code: str) -> subprocess.CompletedProcess:
    """在干净的子进程里跑一段探测脚本：子进程从仓库根导入，拿不到 pytest 进程里的残留状态。"""
    env = dict(os.environ, PYTHONPATH=str(REPO_ROOT))
    return subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=120,
        env=env,
    )


def _payload(done: subprocess.CompletedProcess) -> dict:
    assert done.returncode == 0, f"子进程退出码 {done.returncode}：\n{done.stdout}\n{done.stderr}"
    return json.loads(done.stdout.strip().splitlines()[-1])


def test_item_01_reload_does_not_raise_and_keeps_a_callable_handler():
    """缺陷主证：重复导入不许抛，重载后登记表里仍有一个可调用的处理函数。"""
    done = _run(RELOAD_PROBE)
    assert done.returncode == 0, f"重载抛穿了导入链：\n{done.stderr}"
    payload = _payload(done)
    assert payload["callable_first"] is True, "重载后登记项丢了，派发会拿到 None"


def test_item_02_reload_rebinds_the_handler_to_the_new_function():
    """重载后登记项必须指向重载后的新函数：留着旧对象等于重载后仍在跑旧代码。"""
    payload = _payload(_run(RELOAD_PROBE))
    assert payload["same_object_first"] is False, "重载前后的处理函数是同一个对象，说明这一轮根本没重新定义"
    assert payload["rebound_first"] is True, "登记项还指向重载前的旧对象：这是拒绝更新，不是幂等登记"
    assert payload["rebound_second"] is True, "第二次重载也要跟着换成那一次定义的函数，幂等不是只认第一次"


def test_item_03_foreign_handler_on_the_same_task_type_still_raises():
    """反向断言：同名的任务类型被别人登记了，register() 必须原样抛出，不许静默吞掉。"""
    payload = _payload(_run(FOREIGN_PROBE))
    assert payload["error"] == "ValueError", "真冲突被吞了：别的模块的同名任务从此无人察觉"
    assert "fusion_activity_daily" in payload["message"]
    assert payload["kept_foreign"] is True, "抛出之后登记表不许被本模块改写"


def test_item_04_a_non_callable_handler_never_lands_in_the_registry():
    """同源分支自己写表，底座那条「handler 必须可调用」的校验也得跟着带上，不能绕过。"""
    payload = _payload(_run(NON_CALLABLE_PROBE))
    assert payload["error"] == "ValueError", "不可调用的值被写进了底座登记表：派发时会当场炸"
    assert "可调用" in payload["message"], "抛的应当是底座那条校验，不是同源冲突"
    assert payload["kept_real"] is True, "抛出之后登记项必须还是原来那个真函数"


class _RecordingHandlers(dict):
    """登记表替身：每次写入按顺序记一笔，用来核对写入发生在锁内还是锁外。"""

    def __init__(self, events):
        super().__init__()
        self.events = events

    def __setitem__(self, key, value):
        self.events.append(("write", key))
        super().__setitem__(key, value)


class _ProbeLock:
    """锁探针：进入与退出各记一笔，替身 registry 用它盯住 register() 有没有拿这把锁。"""

    def __init__(self, events):
        self.events = events

    def __enter__(self):
        self.events.append(("enter", None))
        return self

    def __exit__(self, *exc_info):
        self.events.append(("exit", None))
        return False


class _FakeRegistry:
    """假 registry：登记一律按同名冲突抛，留出同源支路给被测代码走。"""

    def __init__(self, handlers, current, lock=None):
        self.TASK_HANDLERS = handlers
        self.handler_for_test = current
        if lock is not None:
            self._LOCK = lock

    def register_task_handler(self, task_type, handler):
        raise ValueError(f"任务类型 {task_type} 已登记，不可重复登记")

    def get_task_handler(self, task_type):
        return self.handler_for_test


def _previous_run_daily(mod):
    """站到同源支路上：模块名与限定名跟当前 ``run_daily`` 一模一样，只是对象不是它。"""

    def previous(**kwargs):
        return {}

    previous.__module__ = mod.run_daily.__module__
    previous.__qualname__ = mod.run_daily.__qualname__
    return previous


def test_item_05_same_source_rebind_happens_inside_the_registry_lock():
    """同源支路写表必须与底座同锁：锁探针要看到 enter → write → exit 这个顺序。"""
    import fusion.activity.scheduler as mod

    events = []
    handlers = _RecordingHandlers(events)
    registry = _FakeRegistry(handlers, _previous_run_daily(mod), lock=_ProbeLock(events))

    mod.register(registry)

    assert handlers[mod.TASK_TYPE] is mod.run_daily, "同源支路没有把登记项改指重载后的新函数"
    assert events == [("enter", None), ("write", mod.TASK_TYPE), ("exit", None)], (
        f"写表没有发生在 registry 的锁内：实际顺序 {events}"
    )


def test_item_06_same_source_rebind_still_completes_without_a_lock_attribute():
    """假 registry 没有 ``_LOCK`` 时退化为直接写：同源支路仍要完成登记，不抛异常。"""
    import fusion.activity.scheduler as mod

    handlers = {}
    registry = _FakeRegistry(handlers, _previous_run_daily(mod))
    assert not hasattr(registry, "_LOCK"), "这条用例要的是没有锁属性的假 registry"

    assert mod.register(registry) is registry, "拿不到锁属性不代表登记失败，register() 必须正常返回"
    assert handlers[mod.TASK_TYPE] is mod.run_daily, "退化路径也要把登记项改指重载后的新函数"
