"""T13 · W9 结构化输出：`extract_structured_data` 的优先链路与兜底链路。

优先链路把 `StructuredReport` 的 JSON Schema 下推到生成端（`with_structured_output`）；
模型不支持 function calling、调用异常或结构不符时，回落原有 prompt → `json_repair` → 正则链路。
两条链路都失败时仍返回 `None`（失败语义不变）。
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from api.services import report_service
from api.services.report_service import StructuredReport, extract_structured_data


class _StructuredResult:
    def __init__(self, payload):
        self._payload = payload

    def invoke(self, messages):  # noqa: D401 - 模拟 StructuredOutput 的调用面
        return self._payload


class _FakeLLM:
    def __init__(self, payload=None, chat_reply="", structured_raises=False, chat_raises=False):
        self.payload = payload
        self.chat_reply = chat_reply
        self.structured_raises = structured_raises
        self.chat_raises = chat_raises

    def with_structured_output(self, schema):
        if self.structured_raises:
            raise RuntimeError("provider does not support tool calling")
        return _StructuredResult(self.payload)

    def invoke(self, messages):
        if self.chat_raises:
            raise RuntimeError("llm down")
        return SimpleNamespace(content=self.chat_reply)


class _FakeClient:
    def __init__(self, llm):
        self._llm = llm

    def get_llm(self):
        return self._llm


@pytest.fixture
def fake_llm(monkeypatch):
    """把 `create_llm_client` 换成可控桩，测试不触网、不读真实 key。"""

    def _install(llm):
        import tradingagents.llm_clients as llm_clients

        monkeypatch.setattr(llm_clients, "create_llm_client", lambda **kwargs: _FakeClient(llm))
        return llm

    return _install


def test_structured_output_path_returns_schema_instance(fake_llm):
    fake_llm(
        _FakeLLM(
            payload={
                "decision": "BUY",
                "confidence": 72,
                "target_price": 34.5,
                "stop_loss_price": 31.0,
                "risks": [{"name": "估值偏高", "level": "HIGH", "description": "PE 高于行业中位数"}],
                "key_metrics": [{"name": "ROE", "value": "15.2%", "status": "good"}],
            }
        )
    )
    result = extract_structured_data("决策：BUY，置信度: 72%，目标价: 34.5，止损价: 31.0", "基本面：ROE 15.2%")

    assert isinstance(result, StructuredReport)
    assert result.decision == "BUY"
    assert result.confidence == 72
    assert result.target_price == 34.5
    assert result.stop_loss_price == 31.0
    assert result.risks[0].level == "high"
    assert result.key_metrics[0].status == "good"


def test_structured_output_dict_result_is_wrapped(fake_llm):
    fake_llm(_FakeLLM(payload={"decision": "持有", "confidence": 55}))
    result = extract_structured_data("决策：持有")

    assert isinstance(result, StructuredReport)
    assert result.decision == "持有"
    assert result.confidence == 55


def test_falls_back_to_prompt_chain_when_tool_calling_unsupported(fake_llm):
    fake_llm(
        _FakeLLM(
            structured_raises=True,
            chat_reply='```json\n{"decision":"SELL","confidence":130,"target_price":[28.0,27.0],"risks":[],"key_metrics":[]}\n```',
        )
    )
    result = extract_structured_data("决策：SELL")

    assert isinstance(result, StructuredReport)
    assert result.decision == "SELL"
    # 越界置信度由原有语义置空，数组目标价由 field_validator 取首值
    assert result.confidence is None
    assert result.target_price == 28.0


def test_returns_none_when_both_paths_fail(fake_llm):
    fake_llm(_FakeLLM(payload=None, chat_raises=True))
    assert extract_structured_data("决策：BUY") is None


def test_empty_input_returns_none():
    assert extract_structured_data("") is None


def test_regex_fallbacks_are_preserved():
    text = "置信度: 68%，目标价: 21.5，止损价: 19.0"
    assert report_service._extract_confidence_regex(text) == 68
    assert report_service._extract_price_regex(text, "target") == 21.5
    assert report_service._extract_price_regex(text, "stop_loss") == 19.0
    assert report_service._extract_verdict('<!-- VERDICT: {"direction": "BUY", "reason": "动量"} -->') == {
        "direction": "BUY",
        "reason": "动量",
    }
