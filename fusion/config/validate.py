"""融合配置校验：类型归一、必填、长度、区间与跨项一致性。

校验不通过时抛 :class:`ConfigValidationError`，逐条带上键名与原因，
由端点统一转成 400；不做静默截断，也不把非法值写进覆盖层。
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Mapping, Optional, Sequence

from . import registry

_TRUTHY = ("1", "true", "yes", "on")
_FALSY = ("0", "false", "no", "off", "")

#: 三因子权重键；三者之和必须为 100。
WEIGHT_KEYS = (
    "FUSION_SENTIMENT_FLOW_WEIGHT",
    "FUSION_SENTIMENT_PLATFORM_WEIGHT",
    "FUSION_SENTIMENT_KEYWORD_WEIGHT",
)


class ConfigValidationError(ValueError):
    """校验失败；``errors`` 为 ``[{key, message}]`` 列表。"""

    def __init__(self, errors: List[Dict[str, str]]) -> None:
        self.errors = list(errors)
        super().__init__(self.summary())

    def summary(self) -> str:
        return summarize(self.errors)


def summarize(errors: Sequence[Mapping[str, str]]) -> str:
    """把逐条错误拼成一行文案。"""
    return "；".join(f"{item['key']}: {item['message']}" for item in errors)


def _raise(errors: List[Dict[str, str]], message: str, key: str = "") -> None:
    errors.append({"key": key or "-", "message": message})


def _normalize_bool(key: str, raw: Any, errors: List[Dict[str, str]]) -> Optional[str]:
    if isinstance(raw, bool):
        return "true" if raw else "false"
    text = str(raw).strip().lower()
    if text in _TRUTHY:
        return "true"
    if text in _FALSY:
        return "false"
    _raise(errors, "需要布尔值（true / false）", key)
    return None


def _normalize_number(key: str, raw: Any, spec: Mapping[str, Any], errors: List[Dict[str, str]]) -> Optional[str]:
    integer = spec.get("type") == "integer"
    try:
        number = float(str(raw).strip())
    except (TypeError, ValueError):
        _raise(errors, "需要数字", key)
        return None
    if integer and number != int(number):
        _raise(errors, "需要整数", key)
        return None
    low, high = spec.get("min"), spec.get("max")
    if low is not None and number < float(low):
        _raise(errors, f"不得小于 {low}", key)
        return None
    if high is not None and number > float(high):
        _raise(errors, f"不得大于 {high}", key)
        return None
    return str(int(number)) if integer else str(number)


def _normalize_select(key: str, raw: Any, spec: Mapping[str, Any], errors: List[Dict[str, str]]) -> Optional[str]:
    options = [str(option) for option in spec.get("options") or ()]
    text = "" if raw is None else str(raw).strip()
    if text not in options:
        _raise(errors, f"取值必须是 {', '.join(options)} 之一", key)
        return None
    return text


def _normalize_multiselect(key: str, raw: Any, spec: Mapping[str, Any], errors: List[Dict[str, str]]) -> Optional[str]:
    """多选枚举：值仍是逗号串（与存量格式一致），但每个名字都要在 ``options`` 里。

    去重保序：同一个名字写两遍对判定毫无影响，存两遍只会让界面拿同一项铺两行。
    未知名一律拒收，不做「悄悄丢掉再报成功」——那正是自由文本留下的坑。
    """
    options = [str(option) for option in spec.get("options") or ()]
    parts = raw if isinstance(raw, (list, tuple, set)) else str(raw or "").split(",")
    names: List[str] = []
    for part in parts:
        name = str(part).strip()
        if name and name not in names:
            names.append(name)
    unknown = [name for name in names if name not in options]
    if unknown:
        _raise(errors, f"取值只能是 {', '.join(options)} 之一；不认识：{', '.join(unknown)}", key)
        return None
    return ",".join(names)


def _normalize_text(key: str, raw: Any, spec: Mapping[str, Any], errors: List[Dict[str, str]]) -> Optional[str]:
    text = "" if raw is None else str(raw).strip()
    min_length = spec.get("min_length")
    if text and min_length and len(text) < int(min_length):
        _raise(errors, f"长度不得少于 {min_length} 位", key)
        return None
    if spec.get("required") and not text:
        _raise(errors, "必填项不能为空", key)
        return None
    return text


def normalize_value(key: str, raw: Any, spec: Mapping[str, Any]) -> Any:
    """按声明类型归一单个值；非法时抛 :class:`ConfigValidationError`。"""
    errors: List[Dict[str, str]] = []
    type_ = spec.get("type")
    if type_ == "boolean":
        value = _normalize_bool(key, raw, errors)
    elif type_ in ("integer", "number"):
        value = _normalize_number(key, raw, spec, errors)
    elif type_ == "select":
        value = _normalize_select(key, raw, spec, errors)
    elif type_ == "multiselect":
        value = _normalize_multiselect(key, raw, spec, errors)
    else:
        value = _normalize_text(key, raw, spec, errors)
    if errors:
        raise ConfigValidationError(errors)
    return value


def _check_weights(values: Mapping[str, Any], errors: List[Dict[str, str]]) -> None:
    if not all(key in values for key in WEIGHT_KEYS):
        return
    try:
        total = sum(int(values[key]) for key in WEIGHT_KEYS)
    except (TypeError, ValueError):
        _raise(errors, "三因子权重必须是整数", WEIGHT_KEYS[0])
        return
    if total != 100:
        _raise(errors, f"三因子权重之和必须为 100，当前 {total}", WEIGHT_KEYS[0])


#: 盯盘时段窗口的键；段落写成 ``HHMM-HHMM``，与逐段解析时的读法一致。
SESSION_KEY = "FUSION_MONITOR_SESSION"
_SESSION_PART = re.compile(r"^(\d{4})-(\d{4})$")
_SESSION_SEPARATORS = (",", "，", "；", ";")


def _session_problem(part: str) -> str:
    """单段的格式判定：认不出、越界、起止颠倒各给一句。"""
    if not part:
        return "交易时段里有空段，逗号之间不能留空"
    matched = _SESSION_PART.match(part)
    if not matched:
        return f"交易时段必须是逗号分隔的 HHMM-HHMM 段，无法识别：{part}"
    start, end = matched.group(1), matched.group(2)
    for stamp in (start, end):
        if int(stamp[:2]) > 23 or int(stamp[2:]) > 59:
            return f"交易时段的时分必须在 0000-2359 之间：{part}"
    if int(start) >= int(end):
        return f"交易时段的起始时刻必须早于结束时刻：{part}"
    return ""


def _check_monitor_session(values: Mapping[str, Any], errors: List[Dict[str, str]]) -> None:
    """盯盘窗口必须先能逐段解析：认不出的段落被运行期静默跳过，界面却照原样显示。"""
    if SESSION_KEY not in values:
        return
    text = "" if values.get(SESSION_KEY) is None else str(values[SESSION_KEY]).strip()
    if not text:
        _raise(errors, "交易时段不能为空，需写明 HHMM-HHMM 窗口", SESSION_KEY)
        return
    for separator in _SESSION_SEPARATORS[1:]:
        text = text.replace(separator, _SESSION_SEPARATORS[0])
    for part in text.split(_SESSION_SEPARATORS[0]):
        problem = _session_problem(part.strip())
        if problem:
            _raise(errors, problem, SESSION_KEY)
            return


def check_cross_keys(values: Mapping[str, Any]) -> List[Dict[str, str]]:
    """对整份生效取值跑完全部跨项判定：空列表表示通过。"""
    errors: List[Dict[str, str]] = []
    _check_weights(values, errors)
    _check_monitor_session(values, errors)
    return errors


def validate_update(values: Mapping[str, Any], engine: Any = None) -> Dict[str, str]:
    """校验一次写入；返回待落库的原始字符串（掩码占位符表示不改该项）。"""
    if not isinstance(values, Mapping):
        raise ConfigValidationError([{"key": "-", "message": "values 必须是对象"}])
    errors: List[Dict[str, str]] = []
    normalized: Dict[str, str] = {}
    for key, raw in values.items():
        spec = registry.item(str(key))
        if spec is None:
            _raise(errors, "未登记的配置项", str(key))
            continue
        if spec.get("readonly"):
            _raise(errors, "只读项不可写入", str(key))
            continue
        if spec.get("secret") and str(raw) == registry.MASK:
            continue
        # 不可配置项（注册表标了 ``unavailable``，如板块数据供应商链）同样拒收：
        # 收下写进覆盖层、运行期却没人读，等于假装接受后丢弃。掩码占位符不算写入，故排在它之后。
        if spec.get("unavailable"):
            _raise(errors, "该项不可配置，已下架", str(key))
            continue
        try:
            value = normalize_value(str(key), raw, spec)
        except ConfigValidationError as exc:
            errors.extend(exc.errors)
            continue
        if value is None:
            continue
        normalized[str(key)] = str(value)
    if errors:
        raise ConfigValidationError(errors)

    merged = dict(registry.resolve(engine))
    for key, value in normalized.items():
        spec = registry.item(key) or {}
        merged[key] = registry.coerce(spec, value)
    errors.extend(check_cross_keys(merged))
    if errors:
        raise ConfigValidationError(errors)
    return normalized
