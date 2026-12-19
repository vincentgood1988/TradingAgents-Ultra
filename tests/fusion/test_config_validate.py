"""配置校验：类型归一、必填、长度、区间、只读与跨项权重一致性。"""

from __future__ import annotations

import pytest

from fusion.config import registry, validate


def _errors(payload):
    with pytest.raises(validate.ConfigValidationError) as info:
        validate.validate_update(payload)
    return info.value.errors


def test_boolean_and_number_coercion():
    normalized = validate.validate_update(
        {
            "FUSION_ENABLE_PICKER": True,
            "FUSION_MARKET_LIVE": "false",
            "FUSION_MACRO_RETRIES": 5,
            "FUSION_NEWS_INTERVAL_SEC": "1.5",
        }
    )
    assert normalized["FUSION_ENABLE_PICKER"] == "true"
    assert normalized["FUSION_MARKET_LIVE"] == "false"
    assert normalized["FUSION_MACRO_RETRIES"] == "5"
    assert normalized["FUSION_NEWS_INTERVAL_SEC"] == "1.5"


def test_integer_type_rejects_fraction():
    errors = _errors({"FUSION_MACRO_RETRIES": 3.7})
    assert errors[0]["key"] == "FUSION_MACRO_RETRIES"
    assert "整数" in errors[0]["message"]


def test_numeric_range_is_enforced():
    errors = _errors({"FUSION_MONITOR_INTERVAL_SEC": 5})
    assert "不得小于 10" in errors[0]["message"]
    errors = _errors({"FUSION_MACRO_RETRIES": 99})
    assert "不得大于 10" in errors[0]["message"]


def test_text_length_rule_applies_to_tokens():
    errors = _errors({"FUSION_TUSHARE_TOKEN": "short"})
    assert errors[0]["key"] == "FUSION_TUSHARE_TOKEN"
    assert "长度不得少于 20" in errors[0]["message"]


def test_unknown_key_is_rejected():
    errors = _errors({"FUSION_UNKNOWN_KEY": "x"})
    assert errors[0]["key"] == "FUSION_UNKNOWN_KEY"
    assert "未登记" in errors[0]["message"]


def test_model_key_is_no_longer_a_readonly_item():
    """缺陷 4：TA_API_KEY 去掉只读，改为密文项；写入由运营端密文表承接。"""
    spec = registry.item("TA_API_KEY")
    assert spec["readonly"] is False
    assert spec["secret"] is True
    normalized = validate.validate_update({"TA_API_KEY": "sk-live-1234567890"})
    assert normalized == {"TA_API_KEY": "sk-live-1234567890"}


def test_mask_placeholder_keeps_existing_value():
    assert validate.validate_update({"FUSION_TUSHARE_TOKEN": registry.MASK}) == {}
    assert validate.validate_update({"FUSION_NOTIFY_WECOM_WEBHOOK": registry.MASK}) == {}


def test_weights_must_sum_to_hundred():
    errors = _errors({"FUSION_SENTIMENT_FLOW_WEIGHT": 60})
    assert "之和必须为 100" in errors[0]["message"]
    normalized = validate.validate_update(
        {
            "FUSION_SENTIMENT_FLOW_WEIGHT": 50,
            "FUSION_SENTIMENT_PLATFORM_WEIGHT": 30,
            "FUSION_SENTIMENT_KEYWORD_WEIGHT": 20,
        }
    )
    assert normalized["FUSION_SENTIMENT_KEYWORD_WEIGHT"] == "20"


def test_error_summary_lists_every_problem():
    with pytest.raises(validate.ConfigValidationError) as info:
        validate.validate_update({"FUSION_MONITOR_INTERVAL_SEC": 1, "FUSION_MACRO_RETRIES": "x"})
    assert len(info.value.errors) == 2
    assert "FUSION_MONITOR_INTERVAL_SEC" in info.value.summary()


def test_payload_must_be_mapping():
    errors = _errors(["FUSION_ENABLE_PICKER"])  # type: ignore[list-item]
    assert errors[0]["message"] == "values 必须是对象"


def test_normalize_single_value_returns_typed_result():
    spec = registry.item("FUSION_MARKET_ARBR_PERIOD") or {}
    assert validate.normalize_value("FUSION_MARKET_ARBR_PERIOD", "30", spec) == "30"
    with pytest.raises(validate.ConfigValidationError):
        validate.normalize_value("FUSION_MARKET_ARBR_PERIOD", "abc", spec)


#: 运行时用 ``_positive()`` / ``_state_int()`` 兜底的四道上限：0 会被静默换成出厂值。
AMOUNT_LIMIT_KEYS = (
    "FUSION_TRADE_MAX_ORDER",
    "FUSION_TRADE_MAX_DAILY",
    "FUSION_AUTO_POSITION_SIZE_PCT_MAX",
    "FUSION_AUTO_DAILY_ORDER_LIMIT",
)


def test_amount_limits_refuse_zero_because_runtime_drops_it():
    """0 存得进去但运行期按出厂值执行：保存时就必须拒收，不能只靠界面显示。"""
    for key in AMOUNT_LIMIT_KEYS:
        errors = _errors({key: 0})
        assert errors[0]["key"] == key
        assert "不得小于 1" in errors[0]["message"]
        assert float(validate.validate_update({key: 1})[key]) == 1.0
    assert float(validate.validate_update({"FUSION_TRADE_MAX_ORDER": 10000})["FUSION_TRADE_MAX_ORDER"]) == 10000.0


def test_trade_mode_is_a_select_with_two_declared_options():
    spec = registry.item("FUSION_TRADE_MODE") or {}
    assert spec["type"] == "select"
    assert tuple(spec.get("options") or ()) == ("sim", "live")
    assert validate.validate_update({"FUSION_TRADE_MODE": "live"})["FUSION_TRADE_MODE"] == "live"
    assert validate.validate_update({"FUSION_TRADE_MODE": "sim"})["FUSION_TRADE_MODE"] == "sim"


def test_trade_mode_refuses_anything_outside_the_options():
    """写成别的字样运行期一律按模拟盘处理：运营端以为开了实盘，实际没开。"""
    for raw in ("实盘", "lvie", "true"):
        errors = _errors({"FUSION_TRADE_MODE": raw})
        assert errors[0]["key"] == "FUSION_TRADE_MODE"
        assert "sim" in errors[0]["message"] and "live" in errors[0]["message"]
    assert _errors({"FUSION_TRADE_MODE": ""})[0]["key"] == "FUSION_TRADE_MODE"


#: 合法的盯盘窗口：出厂值本身必须能过同一条规则。
SESSION_OK = "0915-1130,1300-1500"
SESSION_BAD = ("930~1130", "abc", "0930-1130-1500", "2500-1130", "1130-0915")


def test_monitor_session_accepts_the_factory_window():
    assert validate.validate_update({"FUSION_MONITOR_SESSION": SESSION_OK})["FUSION_MONITOR_SESSION"] == SESSION_OK
    assert validate.validate_update({"FUSION_MONITOR_SESSION": "0930-1130"})["FUSION_MONITOR_SESSION"] == "0930-1130"
    assert validate.check_cross_keys(registry.resolve()) == []


def test_monitor_session_refuses_values_the_runtime_silently_ignores():
    """认不出的片段运行期被跳过、一段不剩就回出厂窗口：保存时必须拒收。"""
    for raw in SESSION_BAD:
        errors = _errors({"FUSION_MONITOR_SESSION": raw})
        assert errors[0]["key"] == "FUSION_MONITOR_SESSION", raw


def test_monitor_session_rule_runs_on_the_merged_view():
    """跨键校验拿整份生效取值判：默认值本身也要被同一条规则验过。"""
    errors = validate.check_cross_keys({"FUSION_MONITOR_SESSION": "930~1130"})
    assert errors[0]["key"] == "FUSION_MONITOR_SESSION"


def test_every_select_item_declares_its_options():
    """select 没有 options 就等于谁都写不进去，声明阶段就要拦住。"""
    selects = {key: spec for key, spec in registry.CONFIG_ITEMS.items() if spec["type"] == "select"}
    assert selects
    for key, spec in selects.items():
        assert spec.get("options"), key
