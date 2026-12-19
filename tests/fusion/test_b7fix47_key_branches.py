"""系统 Key 两种失败的各自处置：解密失败与读库失败各有分支，都不许漏成未捕获异常。

钉三件事：
① ``ModelKeyDecryptError`` 与 ``ModelKeyReadError``（后者是 ``ModelKeyMissing`` 的子类）各有自己的分支，
   非 strict 路径各自留痕、都不把 .env 的 Key 借过来顶上；
② strict 路径两种都报 400（``ModelConfigUnavailable`` 是 ``HTTPException`` 的子类，原有契约不变）；
③ 读库失败是父类的子类：按实际类型分开，别把它说成「没配 Key」。
"""

from __future__ import annotations

import inspect
import logging

import pytest
from fastapi import HTTPException

from fusion.config import registry

#: 两个互不相交的子类各来一份：文案里带着能认出来的根因。
DECRYPT_ERROR = registry.ModelKeyDecryptError("系统模型 Key 解密失败：坏密文")
READ_ERROR = registry.ModelKeyReadError("系统模型 Key 读取失败：database is locked")
MISSING_ERROR = registry.ModelKeyMissing("未配置模型 Key")


def _runtime_layer_raising(exc: BaseException):
    """库里的 Key 坏了：取值那一步抛 ``exc``；``skip_key=True`` 时照常给一份没有 Key 的运行层。"""

    def _layer(engine=None, *, skip_key: bool = False):
        if skip_key:
            return {
                "llm_provider": "openai",
                "backend_url": None,
                "quick_think_llm": "q",
                "deep_think_llm": "d",
                "api_key": "sk-must-be-dropped",
            }
        raise exc

    return _layer


@pytest.mark.parametrize(
    "exc,cause",
    ((DECRYPT_ERROR, "解不开密文"), (READ_ERROR, "读不出来"), (MISSING_ERROR, "未配置")),
)
def test_non_strict_path_keeps_going_and_names_the_cause(monkeypatch, caplog, exc, cause):
    """三条子类都各自接住：不打 500、不把 .env 的 Key 借过来，日志里看得出是哪一种。"""
    from admin import sysconfig as admin_sysconfig
    from api import main as api_main

    monkeypatch.setattr(admin_sysconfig, "model_runtime_layer", _runtime_layer_raising(exc))
    with caplog.at_level(logging.INFO):
        layer = api_main._system_model_layer()

    assert layer["api_key"] == ""
    messages = [record.getMessage() for record in caplog.records]
    assert any(cause in message for message in messages), messages


@pytest.mark.parametrize("exc", (DECRYPT_ERROR, READ_ERROR, MISSING_ERROR))
def test_strict_path_reports_400_with_the_original_text(monkeypatch, exc):
    """strict 路径仍是 400 + 原文：两个子类都不许漏成未捕获异常。"""
    from admin import sysconfig as admin_sysconfig
    from api import main as api_main

    monkeypatch.setattr(admin_sysconfig, "model_runtime_layer", _runtime_layer_raising(exc))
    with pytest.raises(api_main.ModelConfigUnavailable) as info:
        api_main._system_model_layer(strict_key=True)

    assert isinstance(info.value, HTTPException)
    assert info.value.status_code == 400
    assert info.value.detail == str(exc)


def test_the_read_failure_is_split_off_its_parent_class():
    """``ModelKeyReadError`` 是 ``ModelKeyMissing`` 的子类：按实际类型分开，读库失败不说成「未配置」。"""
    from api import main as api_main

    assert issubclass(registry.ModelKeyReadError, registry.ModelKeyMissing)
    assert not issubclass(registry.ModelKeyDecryptError, registry.ModelKeyMissing)
    body = inspect.getsource(api_main._system_model_layer)
    # 解密失败自己一条分支，不与「没有 Key」混在一起
    assert "except admin_sysconfig.ModelKeyDecryptError" in body
    assert "except admin_sysconfig.ModelKeyMissing" in body
    assert 'cause = "未配置" if type(exc) is admin_sysconfig.ModelKeyMissing else "读不出来"' in body
