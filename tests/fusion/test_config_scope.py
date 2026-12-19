"""配置作用域：use_config 退出后当前上下文必须回到进入前的原值。

配置由 contextvars 承载（请求/作业级），任何只读请求临时套用的配置都不得留在
上下文里，否则同一作业后续步骤会读到别的调用方放进去的模型名与空密钥。
"""

from __future__ import annotations

import pytest

from tradingagents.dataflows import config as ta_config

#: 一份与默认值明显不同的模型配置，用来分辨"恢复了"和"没恢复"。
SCOPED_MODEL_CONFIG = {
    "quick_think_llm": "deepseek-flash",
    "deep_think_llm": "deepseek-flash",
    "backend_url": "https://api.deepseek.test/v1",
    "api_key": "sk-scoped-0001",
}


@pytest.fixture(autouse=True)
def _isolate_global_config():
    """逐条用例在独立的配置上下文里跑，收尾按句柄复位，避免用例互相污染。"""
    baseline = ta_config.get_config()
    token = ta_config.set_config(baseline)
    try:
        yield baseline
    finally:
        ta_config.reset_config(token)


def test_use_config_restores_every_key(_isolate_global_config):
    before = ta_config.get_config()
    with ta_config.use_config(SCOPED_MODEL_CONFIG):
        pass
    after = ta_config.get_config()
    assert set(after) == set(before)
    assert after == before
    for key, value in before.items():
        assert after[key] == value, key


def test_use_config_exposes_scoped_values(_isolate_global_config):
    with ta_config.use_config(SCOPED_MODEL_CONFIG):
        inside = ta_config.get_config()
        for key, value in SCOPED_MODEL_CONFIG.items():
            assert inside[key] == value, key


def test_use_config_restores_after_exception(_isolate_global_config):
    before = ta_config.get_config()
    with pytest.raises(RuntimeError):
        with ta_config.use_config(SCOPED_MODEL_CONFIG):
            raise RuntimeError("boom")
    after = ta_config.get_config()
    assert after == before
    assert after["deep_think_llm"] == before["deep_think_llm"]


def test_back_to_back_use_config_keeps_no_residue(_isolate_global_config):
    before = ta_config.get_config()
    with ta_config.use_config({"api_key": "sk-first-0001", "quick_think_llm": "first-model"}):
        assert ta_config.get_config()["quick_think_llm"] == "first-model"
    with ta_config.use_config({"backend_url": "https://second.test/v1"}):
        assert ta_config.get_config()["backend_url"] == "https://second.test/v1"
    after = ta_config.get_config()
    assert after == before
    assert after["quick_think_llm"] != "first-model"
    assert after["api_key"] == before["api_key"]
    assert after["backend_url"] == before["backend_url"]


def test_new_key_from_scoped_config_is_dropped(_isolate_global_config):
    probe_key = "scoped_probe_key_0001"
    assert probe_key not in ta_config.default_config.DEFAULT_CONFIG
    before = ta_config.get_config()
    assert probe_key not in before
    with ta_config.use_config({probe_key: "probe-value"}):
        assert ta_config.get_config()[probe_key] == "probe-value"
    assert probe_key not in ta_config.get_config()


def test_reader_shaped_config_does_not_replace_llm_settings(_isolate_global_config):
    """只读路由套用默认配置后，进程里的模型与密钥必须还是调用方原来那份。"""
    ta_config.set_config(
        {
            "quick_think_llm": "deepseek-v4-pro",
            "deep_think_llm": "deepseek-v4-pro",
            "backend_url": "https://api.deepseek.test/v1",
            "api_key": "sk-owner-0001",
        }
    )
    before = ta_config.get_config()
    default_like = ta_config.default_config.DEFAULT_CONFIG.copy()
    with ta_config.use_config(default_like):
        assert ta_config.get_config()["deep_think_llm"] == default_like["deep_think_llm"]
    after = ta_config.get_config()
    assert after["quick_think_llm"] == "deepseek-v4-pro"
    assert after["deep_think_llm"] == "deepseek-v4-pro"
    assert after["api_key"] == "sk-owner-0001"
    assert after == before


def test_kline_endpoint_keeps_global_llm_config(_isolate_global_config, monkeypatch):
    """公开行情端点在取数期间套用的默认配置，返回后不得留在全局里。"""
    from api import main as api_main

    owner_config = {
        "quick_think_llm": "deepseek-flash",
        "deep_think_llm": "deepseek-v4-pro",
        "backend_url": "https://api.deepseek.test/v1",
        "api_key": "sk-owner-0001",
    }
    ta_config.set_config(owner_config)
    before = ta_config.get_config()
    calls = []

    def _fake_route_to_vendor(vendor, *args, **kwargs):
        calls.append(vendor)
        return "Date,Open,High,Low,Close,Volume\n2026-10-20,1.0,2.0,0.5,1.5,100\n"

    monkeypatch.setattr(api_main, "route_to_vendor", _fake_route_to_vendor)
    response = api_main.get_kline(symbol="300394.SZ", start_date="2026-10-01", end_date="2026-10-20")

    assert calls == ["get_stock_data"]
    assert len(response.candles) == 1
    after = ta_config.get_config()
    assert after["deep_think_llm"] == "deepseek-v4-pro"
    assert after["quick_think_llm"] == "deepseek-flash"
    assert after["api_key"] == "sk-owner-0001"
    assert after == before
