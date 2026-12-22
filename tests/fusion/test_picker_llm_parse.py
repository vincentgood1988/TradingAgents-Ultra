"""自然语言入口的模型解析验收：正常落地、三类失败、不退回正则。

模型调用全部用替身挡掉：既不读真实网络，也不依赖测试库里存着模型 Key。
"""

from __future__ import annotations

import pytest

from fusion.picker import llm_parse, nlp
from fusion.picker.base import StrategyError
from fusion.picker.service import StockPickerService, nl_filters


class _Response:
    def __init__(self, content):
        self.content = content


class _LLM:
    def __init__(self, content=None, error=None):
        self.content = content
        self.error = error
        self.messages = []

    def invoke(self, messages):
        self.messages = list(messages)
        if self.error is not None:
            raise self.error
        return _Response(self.content)


class _Client:
    def __init__(self, llm):
        self._llm = llm

    def get_llm(self):
        return self._llm


class _DownSource:
    name = "wencai"
    available = False

    async def fetch(self, question, limit):
        raise AssertionError("不可用的通道不应被调用")


def _stub_model(monkeypatch, content=None, error=None):
    """把模型配置与客户端换成替身，返回（客户端参数, 模型替身）。"""
    llm = _LLM(content=content, error=error)
    seen = {}

    def fake_create(**kwargs):
        seen["kwargs"] = kwargs
        return _Client(llm)

    settings = {
        "preset": "deepseek",
        "llm_provider": "openai",
        "base_url": "https://api.deepseek.com/v1",
        "base_url_problem": None,
        "quick_think_llm": "deepseek-chat",
        "deep_think_llm": "deepseek-chat",
        "api_key": "sk-test",
        "api_key_source": "admin_config",
    }
    monkeypatch.setattr(llm_parse.registry, "model_access", lambda: dict(settings))
    # 用户自带 Key 走的「系统非密层」也一并挡掉，避免用户层用例去读真实库。
    monkeypatch.setattr(llm_parse.registry, "model_config_values", lambda: dict(settings))
    monkeypatch.setattr(llm_parse, "create_llm_client", fake_create)
    return seen, llm


def test_model_array_becomes_filters_and_keeps_source_config(monkeypatch):
    """原句 → 模型返回 → 最终过滤器三者一一对应；模型与 Key 取自统一配置口径。"""
    seen, llm = _stub_model(
        monkeypatch,
        content=(
            '[{"field":"growth","op":"gt","value":30,"unit":"%"},'
            '{"field":"price","op":"lt","value":10,"unit":"元"},'
            '{"field":"market_cap","op":"lt","value":50,"unit":"亿"}]'
        ),
    )
    original = "净利增长30%以上，股价低于10元，总市值低于50亿"

    parsed = llm_parse.parse(original)
    filters = nl_filters(parsed)

    assert [(item.field, item.op, item.value) for item in parsed.conditions] == [
        ("growth", "gt", 30.0),
        ("price", "lt", 10.0),
        ("market_cap", "lt", 5e9),
    ]
    assert filters == {
        "净利润同比增长": 30.0,
        "max_price": 10.0,
        "max_market_cap": 5e9,
    }
    # 原句只把数值条件交给模型；模型请求带的是快模型与系统 Key，没有第二处配置来源。
    prompt = llm.messages[0].content
    assert original in prompt
    assert seen["kwargs"]["model"] == "deepseek-chat"
    assert seen["kwargs"]["provider"] == "openai"
    assert seen["kwargs"]["base_url"] == "https://api.deepseek.com/v1"
    assert seen["kwargs"]["api_key"] == "sk-test"
    assert seen["kwargs"]["max_retries"] == 0


def test_five_day_change_is_in_the_model_whitelist(monkeypatch):
    """近 5 日涨幅是既有支持字段（nl_filters 里单独判 period），不能被白名单漏掉。"""
    _stub_model(
        monkeypatch,
        content='[{"field":"change_pct","op":"lt","value":10,"unit":"%"}]',
    )
    parsed = llm_parse.parse("近5日涨幅小于10%")
    assert parsed.conditions[0].extra == {"period": 5}
    assert nl_filters(parsed) == {"区间涨幅": 10.0}


def test_service_adhoc_strategy_lands_model_conditions_into_filters(monkeypatch):
    """服务入口接上模型解析后，条件确实落到 StrategySpec.filters，而不只是解析层单测。"""
    _stub_model(
        monkeypatch,
        content='[{"field":"pe","op":"lt","value":30,"unit":null}]',
    )
    service = StockPickerService(source=_DownSource(), fallback=None)

    strategy = service.adhoc_strategy("市盈率低于30")

    assert strategy.spec.filters == {"max_pe": 30.0}
    assert [item.field for item in strategy.parsed.conditions] == ["pe"]


def test_money_unit_is_scaled_to_yuan(monkeypatch):
    _stub_model(
        monkeypatch,
        content='[{"field":"net_inflow","op":"gt","value":5000,"unit":"万"}]',
    )
    parsed = llm_parse.parse("主力净流入大于5000万")
    assert nl_filters(parsed) == {"主力净流入": pytest.approx(5e7)}


def test_industry_and_exclude_clauses_are_not_sent_to_the_model(monkeypatch):
    _stub_model(
        monkeypatch,
        content='[{"field":"pe","op":"lt","value":30,"unit":null}]',
    )
    parsed = llm_parse.parse("市盈率低于30，非ST，行业为半导体")

    assert parsed.industries == ["半导体"]
    assert parsed.excludes == ["ST"]
    assert nl_filters(parsed) == {
        "max_pe": 30.0,
        "exclude_st": True,
        "industries": ("半导体",),
    }


def test_non_five_day_change_is_not_silently_treated_as_five_day(monkeypatch):
    """其它天数的涨幅没有字段可表达：模型按提示词回填原词，白名单直接拒收。"""
    _stub_model(
        monkeypatch,
        content='[{"field":"change_pct_10","op":"lt","value":10,"unit":"%"}]',
    )
    with pytest.raises(llm_parse.LLMParseError) as excinfo:
        llm_parse.parse("近10日涨幅小于10%")
    assert "字段越界" in str(excinfo.value)
    assert "change_pct_10" in str(excinfo.value)


def test_field_outside_whitelist_is_a_parse_failure(monkeypatch):
    _stub_model(
        monkeypatch,
        content='[{"field":"chairman","op":"gt","value":1,"unit":null}]',
    )
    with pytest.raises(llm_parse.LLMParseError) as excinfo:
        llm_parse.parse("董事长持股比例大于1%")

    message = str(excinfo.value)
    assert "字段越界" in message
    assert "chairman" in message
    # 仍是用户侧参数错：服务层按 StrategyError 处理，接口回 400。
    assert isinstance(excinfo.value, StrategyError)


def test_non_structured_text_is_a_parse_failure(monkeypatch):
    _stub_model(monkeypatch, content="好的，我的理解是市盈率低于30。")
    with pytest.raises(llm_parse.LLMParseError) as excinfo:
        llm_parse.parse("市盈率低于30")

    assert "不是 JSON 数组" in str(excinfo.value)


def test_model_exception_is_reported_with_reason(monkeypatch):
    _stub_model(monkeypatch, error=TimeoutError("timed out"))
    with pytest.raises(llm_parse.LLMParseError) as excinfo:
        llm_parse.parse("市盈率低于30")

    message = str(excinfo.value)
    assert "模型调用失败" in message
    assert "TimeoutError" in message
    assert "timed out" in message


def test_service_does_not_fall_back_to_regex(monkeypatch):
    """模型失败时整单报错，正则解析器一次也不被调用。"""
    _stub_model(monkeypatch, error=ConnectionError("拒绝连接"))

    def forbidden(text):
        raise AssertionError("模型失败时不许退回正则解析")

    monkeypatch.setattr(nlp, "parse", forbidden)
    service = StockPickerService(source=_DownSource(), fallback=None)

    with pytest.raises(StrategyError) as excinfo:
        service.adhoc_strategy("市盈率低于30")

    assert "模型调用失败" in str(excinfo.value)
    assert "拒绝连接" in str(excinfo.value)


def test_endpoint_returns_400_with_the_model_failure_reason(monkeypatch):
    from conftest import authed_fusion_client
    from api.fusion import stock_picker as picker_module

    _stub_model(monkeypatch, error=ConnectionError("连接被拒绝"))
    service = StockPickerService(source=_DownSource(), fallback=None)
    client = authed_fusion_client(
        overrides={picker_module.get_picker_service: lambda: service}
    )

    response = client.post("/v1/fusion/picker/run", json={"text": "市盈率低于30"})

    assert response.status_code == 400
    detail = response.json()["detail"]
    assert "模型调用失败" in detail
    assert "连接被拒绝" in detail


# ── 用户自带 Key：优先使用、未配回落、401 自动回落 ────────────


def test_user_own_key_is_used_without_touching_the_system_key(monkeypatch):
    """配了用户自带 Key 时按用户 Key 与用户模型走，一次都不碰系统兜底 Key。"""
    seen, _ = _stub_model(
        monkeypatch,
        content='[{"field":"pe","op":"lt","value":30,"unit":null}]',
    )

    def forbidden_system_key():
        raise AssertionError("有用户自带 Key 时不许去读系统兜底 Key")

    monkeypatch.setattr(llm_parse.registry, "model_access", forbidden_system_key)

    parsed = llm_parse.parse(
        "市盈率低于30",
        model_overrides={
            "llm_provider": "openai",
            "base_url": "https://user.example/v1",
            "quick_think_llm": "user-quick",
            "api_key": "sk-user",
        },
    )

    assert [item.field for item in parsed.conditions] == ["pe"]
    assert seen["kwargs"]["api_key"] == "sk-user"
    assert seen["kwargs"]["model"] == "user-quick"
    assert seen["kwargs"]["base_url"] == "https://user.example/v1"


def test_user_key_auth_failure_falls_back_to_the_system_key(monkeypatch):
    """用户 Key 被拒（401）时改用系统兜底 Key 重试一次；客户端先收用户 Key 再收系统 Key。"""
    keys = []

    class _AuthError(Exception):
        status_code = 401

    class _RetryLLM:
        def __init__(self):
            self.calls = 0

        def invoke(self, messages):
            self.calls += 1
            if self.calls == 1:
                raise _AuthError(
                    "Error code: 401 - Authentication Fails, Your api key: ****f3b9 is invalid"
                )
            return _Response('[{"field":"pe","op":"lt","value":30,"unit":null}]')

    llm = _RetryLLM()

    def fake_create(**kwargs):
        keys.append(kwargs["api_key"])
        return _Client(llm)

    system = {
        "preset": "openai",
        "llm_provider": "openai",
        "base_url": "https://sys.example/v1",
        "base_url_problem": None,
        "quick_think_llm": "sys-quick",
        "deep_think_llm": "sys-deep",
        "api_key": "sk-system",
        "api_key_source": "admin_config",
    }
    monkeypatch.setattr(llm_parse, "create_llm_client", fake_create)
    monkeypatch.setattr(
        llm_parse.registry, "model_config_values", lambda: dict(system, api_key=None)
    )
    monkeypatch.setattr(llm_parse.registry, "model_access", lambda: dict(system))

    parsed = llm_parse.parse("市盈率低于30", model_overrides={"api_key": "sk-user-dead"})

    assert [item.field for item in parsed.conditions] == ["pe"]
    assert keys == ["sk-user-dead", "sk-system"]


def test_user_key_auth_failure_without_a_system_key_reports_config_unavailable(monkeypatch):
    """用户 Key 被拒、系统兜底 Key 又没配：回落无门时如实报配置不可用，不伪装成功。"""

    class _AuthError(Exception):
        status_code = 401

    def fake_create(**kwargs):
        return _Client(_LLM(error=_AuthError("Error code: 401 - Authentication Fails")))

    def missing_system_key():
        raise llm_parse.registry.ModelKeyMissing("未配置模型 Key")

    monkeypatch.setattr(llm_parse, "create_llm_client", fake_create)
    monkeypatch.setattr(llm_parse.registry, "model_config_values", lambda: {
        "preset": "openai",
        "llm_provider": "openai",
        "base_url": "",
        "base_url_problem": None,
        "quick_think_llm": "user-quick",
        "deep_think_llm": "user-quick",
    })
    monkeypatch.setattr(llm_parse.registry, "model_access", missing_system_key)

    with pytest.raises(llm_parse.LLMParseError) as excinfo:
        llm_parse.parse("市盈率低于30", model_overrides={"api_key": "sk-user-dead"})

    assert "模型配置不可用" in str(excinfo.value)


def test_run_endpoint_forwards_the_user_own_key(monkeypatch):
    """端点把当前用户的自带模型接入传给服务；服务再落到解析层。"""
    from conftest import authed_fusion_client
    from api.fusion import stock_picker as picker_module

    captured = {}

    class _SpyService:
        async def run(self, **kwargs):
            captured.update(kwargs)
            return {"strategy_id": "nlp", "status": "success", "count": 0, "items": []}

    monkeypatch.setattr(
        picker_module,
        "_user_model_overrides",
        lambda user: {"api_key": "sk-user-endpoint", "llm_provider": "openai"},
    )
    client = authed_fusion_client(
        overrides={picker_module.get_picker_service: lambda: _SpyService()}
    )

    response = client.post("/v1/fusion/picker/run", json={"text": "市盈率低于30"})

    assert response.status_code == 200
    assert captured["model_overrides"] == {
        "api_key": "sk-user-endpoint",
        "llm_provider": "openai",
    }
