"""D3-FIX23：r36 判红的两条逐条落地。

约定与 D3-FIX18/19/20/21/22 同：用例名一律 ``test_item_<编号>_`` 开头，定性表
（``docs/D3-FIX23-定性表.md``）逐条引用这些名字，并贴上退回修前代码跑出的读数。
"""

from __future__ import annotations

import logging
import os
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, Sequence

#: 工程根：子进程要用它把 ``fusion`` 放进 ``sys.path``（``python -c`` 的 ``sys.path[0]`` 是 cwd）。
ROOT = Path(__file__).resolve().parents[2]


def _run_in_fresh_interpreter(code: str) -> str:
    """在一个新解释器里跑一段代码并取回 stdout：包级导入的副作用不许被同进程里的别人带出来。"""
    env = dict(os.environ)
    env["PYTHONPATH"] = str(ROOT) + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    done = subprocess.run(
        [sys.executable, "-c", code], cwd=str(ROOT), env=env, capture_output=True, text=True
    )
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


# ---------------------------------------------------------------------------
# 条目 1：``__all__`` 是惰性名单，eager 的 ``scheduler`` 不许留在里面
# ---------------------------------------------------------------------------

def test_item_01_no_name_in_all_is_already_bound_by_importing_the_package():
    """``__all__`` 宣称「按需取用」：导入本包之后，名单里的名字一个都还没被绑定。

    修前 ``scheduler`` 同时在 ``__all__`` 里、又被尾部语句立即绑定成真实属性：名单说它可
    惰性取用，实际导入本包就已经加载 —— 名字早就绑好，``__getattr__`` 对它永不触发，
    惰性入口对它是死的。
    """
    bound = _run_in_fresh_interpreter(
        "import fusion.macro as macro; "
        "print(sorted(name for name in macro.__all__ if name in macro.__dict__))"
    )
    assert bound == "[]", f"``__all__`` 里有名字在导入时已被绑定：{bound}"


def test_item_01_the_eager_scheduler_import_is_still_on_the_import_chain():
    """口径锁：``scheduler`` 移出惰性名单不等于不导入它——登记必须仍发生在导入链上。

    任务类型登记晚一步就没有宏观日更这个任务类型，所以它照旧 eager：真属性、任务类型仍在。
    """
    result = _run_in_fresh_interpreter(
        "import sys, fusion.macro as macro; "
        "print('scheduler' in macro.__all__, "
        "'fusion.macro.scheduler' in sys.modules, "
        "isinstance(macro.__dict__.get('scheduler'), type(sys)), "
        "macro.scheduler.TASK_TYPE)"
    )
    assert result == "False True True fusion_macro_poll", result


def test_item_01_the_scheduler_is_still_importable_by_name():
    """``from fusion.macro import scheduler`` 照常可用：移出的是名单，不是属性。"""
    code = (
        "from fusion.macro import scheduler; "
        "print(scheduler.__name__)"
    )
    assert _run_in_fresh_interpreter(code) == "fusion.macro.scheduler"


# ---------------------------------------------------------------------------
# 条目 2：失败回执要留下消息，不能只剩类名
# ---------------------------------------------------------------------------

def _failed_payload(exc: BaseException) -> Dict[str, Any]:
    """跑一条必失败的序列，返回 ``collect_series`` 的回执。"""
    from fusion.macro import collect as macro_collect

    def boom(spec: Dict[str, Any]) -> Sequence[Dict[str, Any]]:
        raise exc

    return macro_collect.collect_series(
        [{"key": "gdp", "name": "国内生产总值"}],
        fetch_one=boom,
        skip_reason=lambda spec: "",
        source="nbs",
    )


def test_item_02_the_failure_receipt_keeps_the_exception_message(caplog):
    """回执里的失败明细要能读到异常自己那句话，不只是类名。

    修前只写 ``type(exc).__name__``：同一个 ``ConnectionError`` 背后的 DNS 解析失败、
    对端 502、字段解析错在回执里长得一模一样，逐条容错的账就没法复核。
    """
    message = "DNS 解析失败：nbs.example 无法解析"
    with caplog.at_level(logging.WARNING, logger="fusion.macro.collect"):
        payload = _failed_payload(ConnectionError(message))

    assert [item["series"] for item in payload["errors"]] == ["gdp"]
    detail = payload["errors"][0]["error"]
    assert message in detail, f"回执里读不到异常消息：{detail!r}"
    assert "ConnectionError" in detail, f"异常类名要留着：{detail!r}"


def test_item_02_the_warning_line_keeps_the_exception_message(caplog):
    """日志与回执同源：告警里也得有那句消息，不许只印类名。"""
    message = "对端 502 Bad Gateway（/api/easyquery）"
    with caplog.at_level(logging.WARNING, logger="fusion.macro.collect"):
        _failed_payload(ConnectionError(message))

    messages = [record.getMessage() for record in caplog.records]
    assert messages, "取数失败必须留痕"
    assert any(message in item for item in messages), messages


def test_item_02_a_multiline_message_is_one_line_and_capped_in_the_receipt(caplog):
    """上游把整页 HTML / 换行塞进消息时，回执里是单行且有上限，日志里仍是全文。

    回执会经 ``snapshot.compose`` 落进 ``raw_json``，也进 ``/v1/fusion/macro/stat`` 的响应体
    并在运维页上显示：多行原文把一处失败切成十几行，整页 HTML 把回执撑成几 KB。
    截断只发生在回执，日志照留全文，复核现场的那一份没丢。
    """
    from fusion.macro import collect as macro_collect

    body = "\n".join(f"第 {index} 行：对端 502" for index in range(1, 61))
    with caplog.at_level(logging.WARNING, logger="fusion.macro.collect"):
        payload = _failed_payload(ValueError(body))

    entry = payload["errors"][0]
    assert "\n" not in entry["error"], "回执里的失败文字必须是单行"
    assert len(entry["error"]) <= macro_collect.ERROR_TEXT_LIMIT, len(entry["error"])
    assert entry["error"].endswith("…"), entry["error"][-20:]

    logged = [record.getMessage() for record in caplog.records]
    assert logged, "取数失败必须留痕"
    assert "第 60 行" in logged[0], "日志里要留消息尾部：截断只作用于回执"
    assert "\n" not in logged[0], "日志里也不许留换行，一条告警就是一行"


def test_item_02_the_error_entry_keeps_its_three_key_shape(caplog):
    """形状契约不变：``errors`` 的元素仍是 ``series`` / ``name`` / ``error`` 三键。

    消息并进 ``error``，不另开字段：下游（``official_api`` 组装上游错误、调度回执）
    一律按这三个键读，加字段就得同步所有读取处。
    """
    with caplog.at_level(logging.WARNING, logger="fusion.macro.collect"):
        payload = _failed_payload(TimeoutError(""))

    entry = payload["errors"][0]
    assert set(entry) == {"series", "name", "error"}, entry
    assert entry["name"] == "国内生产总值"
    # 消息为空时不留一个悬空的「类名: 」尾巴。
    assert entry["error"] == "TimeoutError", entry["error"]
