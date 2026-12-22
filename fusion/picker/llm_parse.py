"""自然语言选股条件解析：原句交给模型，输出结构化条件数组。

这是自然语言入口的**唯一**解析实现：模型不可用、超时、返回结构不符、字段越界，
一律抛 :class:`LLMParseError`，由调用方整单报错。

``fusion.picker.nlp`` 的正则解析器仍保留给内部其它用途（行业与排除词识别、历史调用），
**不是本模块的兜底**：模型失败时退回正则就可能漏掉条件，与「条件必须全部生效」冲突。

模型与凭据取自 ``fusion.config.registry.model_access()``：与全站同一份取值口径
（库 > .env > 默认值），这里不另读环境变量或配置表。

用户自带 Key 由调用方从 ``user_llm_configs`` 取来、经 ``model_overrides`` 传入，优先级最高
（与 ``api.main._build_runtime_config`` 同一口径）；用户 Key 未配 / 密文解不开，或调用时
鉴权失败（401），都改用系统兜底 Key。回落只发生在这些「用户 Key 不可用」的分支上，不是把
失败伪装成成功。
"""

from __future__ import annotations

import json
import math
from typing import Any, Dict, List, Mapping, NoReturn, Optional

from fusion.config import registry
from tradingagents.llm_clients import create_llm_client

from . import nlp
from .base import StrategyError

#: 单次模型解析的最长等待时间；失败不重试，直接整单报错。
MODEL_TIMEOUT_SEC = 20.0

#: 金额类字段：value 与 unit 一起换算成「元」。
MONEY_FIELDS = frozenset({"price", "market_cap", "turnover", "net_inflow"})
#: 百分比类字段：value 按百分数原值使用（30 表示 30%）。
PERCENT_FIELDS = frozenset({"dividend", "debt_ratio", "growth", "revenue_growth", "change_pct"})
#: 纯数值字段：市盈率 / 市净率。
NUMBER_FIELDS = frozenset({"pe", "pb"})

#: 单位别名：模型偶尔写全称，归一后再判白名单。
UNIT_ALIASES = {"万元": "万", "亿元": "亿", "块钱": "元", "x": "倍", "X": "倍"}
MONEY_UNITS = frozenset({"元", "万", "亿"})
PERCENT_UNITS = frozenset({"%", ""})
NUMBER_UNITS = frozenset({"", "倍"})

#: 比较符归一：只允许「小于 / 大于」两个方向，其余一律算结构不符。
OP_ALIASES = {
    "lt": "lt",
    "<": "lt",
    "<=": "lt",
    "≤": "lt",
    "小于": "lt",
    "低于": "lt",
    "不超过": "lt",
    "不大于": "lt",
    "gt": "gt",
    ">": "gt",
    ">=": "gt",
    "≥": "gt",
    "大于": "gt",
    "高于": "gt",
    "不低于": "gt",
    "不小于": "gt",
}

PROMPT = """你是选股条件解析器。把用户的条件子句转成 JSON 数组，不要输出任何解释或 Markdown。

每个数组元素必须且只能包含以下四个键：
- field：字段标识，只能是 {fields}
- op：比较符，只能是 "lt"（小于 / 低于 / 不超过）或 "gt"（大于 / 高于 / 不低于）
- value：纯数字
- unit：单位，可为 null；金额类用 元 / 万 / 亿，百分比类用 %，市盈率和市净率用 null

要求：
1. 原句里的每一个条件都要输出一项，不许丢弃。
2. 如果某个条件无法用上述 field 表达，就把 field 填成原句里的说法，不要省略。
3. change_pct 只表示近 5 日涨幅；原句写的是其它天数时，field 填原句里的说法。
4. 只输出 JSON 数组本身。

用户条件：{question}
"""


class LLMParseError(StrategyError):
    """模型解析失败：带原因上抛，由调用方整单报错，不退回正则。"""


def _fail(reason: str) -> NoReturn:
    raise LLMParseError(f"自然语言解析失败：{reason}")


def _allowed_fields() -> frozenset:
    """字段白名单与 ``service.NL_FILTER_RULES`` 同源，不另抄一份字段表。"""
    from .service import NL_FILTER_RULES

    return frozenset(NL_FILTER_RULES)


def _field_facets() -> Dict[str, str]:
    return {field: facet for field, facet, *_ in nlp.RULES}


def _snippet(value: Any, limit: int = 160) -> str:
    text = str(value).replace("\n", " ").strip()
    return text if len(text) <= limit else text[:limit] + "…"


def _error_text(exc: BaseException) -> str:
    text = str(exc).strip()
    return f"{type(exc).__name__}: {text}" if text else type(exc).__name__


#: 用户层可覆盖的模型接入项；``api.main._user_config_overrides`` 产出 ``backend_url``，
#: 这里归一成 ``base_url``（与 ``registry.model_access`` 的键名一致），消费侧只认一种写法。
_USER_LAYER_FIELDS = (
    "llm_provider",
    "base_url",
    "backend_url",
    "quick_think_llm",
    "deep_think_llm",
)


def _user_layer(model_overrides: Optional[Mapping[str, Any]]) -> Dict[str, str]:
    """调用方传入的用户自带接入项：只保留非空值，``backend_url`` 归一成 ``base_url``。"""
    layer: Dict[str, str] = {}
    if not model_overrides:
        return layer
    for field in (*_USER_LAYER_FIELDS, "api_key"):
        value = str(model_overrides.get(field) or "").strip()
        if value:
            layer["base_url" if field == "backend_url" else field] = value
    return layer


def _system_settings() -> Dict[str, Any]:
    """系统兜底模型接入：系统 Key 缺失 / 解不开一律按「配置不可用」判失败。"""
    try:
        return dict(registry.model_access())
    except Exception as exc:  # noqa: BLE001 - 配置不可读也是解析失败的一种原因
        _fail(f"模型配置不可用（{_error_text(exc)}）")


def _model_settings(model_overrides: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
    """模型接入取值口径：用户自带 Key 最高优先，无可用用户 Key 时才用系统兜底 Key。

    用户给了 Key 就完全不碰库里密文（坏密文不牵连这类用户）：非密的 provider / 端点 /
    模型名以用户层优先、未给的沿用系统层；用户没给可用 Key（未配置 / 密文解不开）就整层
    走系统兜底 Key，缺 Key / 解不开在这里判失败。
    """
    layer = _user_layer(model_overrides)
    if "api_key" in layer:
        try:
            values = dict(registry.model_config_values())
        except Exception as exc:  # noqa: BLE001
            _fail(f"模型配置不可用（{_error_text(exc)}）")
        for field in ("llm_provider", "base_url", "quick_think_llm", "deep_think_llm"):
            if field in layer:
                values[field] = layer[field]
        if "base_url" in layer:
            # 用户自带端点后，库里那份地址是否合法与本次无关
            values["base_url_problem"] = None
        values["api_key"] = layer["api_key"]
        values["api_key_source"] = "user_key"
    else:
        values = _system_settings()
    problem = str(values.get("base_url_problem") or "").strip()
    if problem:
        _fail(f"模型配置不可用（{problem}）")
    if not str(values.get("quick_think_llm") or "").strip():
        _fail("模型配置不可用（未配置快模型 TA_LLM_QUICK）")
    if not str(values.get("api_key") or "").strip():
        _fail("模型配置不可用（未配置模型 Key）")
    return values


def _normalize_op(raw: Any) -> str:
    key = str(raw or "").strip()
    op = OP_ALIASES.get(key) or OP_ALIASES.get(key.lower())
    if op is None:
        _fail(f"比较符不支持：{key or '<空>'}")
    return op


def _normalize_unit(field: str, raw: Any) -> str:
    if raw is None:
        return ""
    if not isinstance(raw, str):
        _fail(f"单位不是字符串：{_snippet(raw)}")
    unit = UNIT_ALIASES.get(raw.strip(), raw.strip())
    if field in MONEY_FIELDS:
        allowed = MONEY_UNITS | {""}
    elif field in PERCENT_FIELDS:
        allowed = PERCENT_UNITS
    else:
        allowed = NUMBER_UNITS
    if unit not in allowed:
        _fail(f"单位不支持：{unit or '<空>'}")
    return unit


def _normalize_value(raw: Any) -> float:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        _fail(f"数值不是数字：{_snippet(raw)}")
    value = float(raw)
    if not math.isfinite(value):
        _fail("数值不是有限数")
    return value


def _condition_from_item(item: Any) -> nlp.Condition:
    if not isinstance(item, dict):
        _fail(f"条件项不是对象：{_snippet(item)}")
    missing = [key for key in ("field", "op", "value") if key not in item]
    if missing:
        _fail("条件项缺少字段：" + "、".join(missing))
    field = str(item.get("field") or "").strip()
    if field not in _allowed_fields():
        _fail(f"字段越界：{field or '<空>'} 不在支持集合内")
    op = _normalize_op(item.get("op"))
    value = _normalize_value(item.get("value"))
    unit = _normalize_unit(field, item.get("unit"))
    if field in MONEY_FIELDS:
        scale = {"": 1.0, "元": 1.0, "万": 1e4, "亿": 1e8}[unit]
        value *= scale
    extra: Dict[str, Any] = {"period": 5} if field == "change_pct" else {}
    condition = nlp.Condition(
        facet=_field_facets().get(field, "fund"),
        field=field,
        op=op,
        value=value,
        unit=unit,
        raw="",
        extra=extra,
    )
    # 模型不返回原句片段：用同一份 display() 生成可读文案，错误信息与徽标口径一致。
    condition.raw = condition.display()
    return condition


def _conditions_from_payload(raw: Any) -> List[nlp.Condition]:
    text = raw if isinstance(raw, str) else str(raw)
    if not text.strip():
        _fail("模型返回为空")
    try:
        payload = json.loads(text)
    except (TypeError, ValueError):
        _fail(f"模型返回不是 JSON 数组：{_snippet(text)}")
    if not isinstance(payload, list):
        _fail(f"模型返回不是 JSON 数组：{_snippet(text)}")
    if not payload:
        _fail("模型返回空条件数组")
    return [_condition_from_item(item) for item in payload]


def _is_auth_failure(exc: BaseException) -> bool:
    """是不是鉴权失败（401/403）：用户 Key 这类失败要回落系统兜底 Key 再试一次。"""
    if getattr(exc, "status_code", None) in (401, 403):
        return True
    name = type(exc).__name__
    return "AuthenticationError" in name or "PermissionDeniedError" in name


def _call_model(values: Mapping[str, Any], prompt: str) -> Any:
    """按给定接入项发一次请求；本身不重试（回落重试语义由 :func:`_invoke_model` 管）。"""
    from langchain_core.messages import HumanMessage

    client = create_llm_client(
        provider=values["llm_provider"],
        model=values["quick_think_llm"],
        base_url=values["base_url"] or None,
        api_key=values["api_key"],
        timeout=MODEL_TIMEOUT_SEC,
        max_retries=0,
    )
    return client.get_llm().invoke([HumanMessage(content=prompt)])


def _invoke_model(
    question: str, model_overrides: Optional[Mapping[str, Any]] = None
) -> List[nlp.Condition]:
    values = _model_settings(model_overrides)
    prompt = PROMPT.format(
        fields="、".join(sorted(_allowed_fields())),
        question=question,
    )
    try:
        response = _call_model(values, prompt)
    except Exception as exc:  # noqa: BLE001 - 连接 / 超时 / 鉴权都算模型不可用
        # 用户自带 Key 鉴权失败（401/403）时改用系统兜底 Key 再试一次；其余失败原样整单报错。
        if values.get("api_key_source") != "user_key" or not _is_auth_failure(exc):
            _fail(f"模型调用失败（{_error_text(exc)}）")
        try:
            response = _call_model(_system_settings(), prompt)
        except Exception as retry_exc:  # noqa: BLE001
            _fail(f"模型调用失败（{_error_text(retry_exc)}）")
    content = getattr(response, "content", response)
    return _conditions_from_payload(content)


def parse(
    text: str, *, model_overrides: Optional[Mapping[str, Any]] = None
) -> nlp.ParsedQuery:
    """把用户原句解析成结构化条件；模型失败直接抛 :class:`LLMParseError`。

    行业、排除词与市场范围先按 ``nlp`` 的规则从句子里摘出（模型只负责数值条件），
    其余子句原样交给模型；模型失败时不会回落到正则解析。

    ``model_overrides`` 是调用方取来的用户自带模型接入（含解密后的 Key）：有可用用户 Key
    时以它为准，否则用系统兜底 Key；用户 Key 调用被拒（401）时自动改用系统兜底 Key 重试。
    """
    raw_text = str(text or "").strip()
    if not raw_text:
        raise LLMParseError("选股条件不能为空")
    industries, excludes, clauses = nlp.extract_scope(raw_text)
    conditions: List[nlp.Condition] = []
    if clauses:
        conditions = _invoke_model("，".join(clauses), model_overrides)
    if not conditions and not industries:
        _fail(f"无法从条件串解析出可用条件：{raw_text}")
    return nlp.ParsedQuery(
        raw=raw_text,
        conditions=conditions,
        excludes=excludes,
        industries=industries,
    )
