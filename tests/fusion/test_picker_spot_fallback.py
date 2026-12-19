"""选股现价表接统一字段执行器的验收：注册、降级、空表判定与全链失败，全程不联网。"""

from __future__ import annotations

import asyncio
import logging

import pytest

from fusion.adapters.errors import FusionError, FusionErrorCode
from fusion.adapters.field_executor import fetch_field
from fusion.adapters.field_spec import get_field, registered_fields
from fusion.picker import sources

GTIMG_PAYLOAD = ";".join(
    [
        'v_sh600000="'
        '1~浦发银行~600000~10.35~10.28~10.30~0~0~0~0'
        '~0~0~0~0~0~0~0~0~0~0'
        '~0~0~0~0~0~0~0~0~0~0'
        '~20261027150000~0.07~0.68~10.41~10.22~0~1234567~98765.4321~1.23~5.67'
        '~0~0~0~0~1234.56~3035.06~0.62~0~0~1.05'
        '~0~0~5.55~5.80~0~0~0~0~0~0'
        '~0~0~0~0~0~0~0~0~0~0'
        '~0~0~0~0~0~0~0~0~0~0'
        '~0~0~0~0~0~0~0"',
        'v_sz000001="'
        '1~平安银行~000001~--~11.10~11.15~0~0~0~0'
        '~0~0~0~0~0~0~0~0~0~0'
        '~0~0~0~0~0~0~0~0~0~0'
        '~20261027150000~0~0~0~0~0~0~54321.0~0.88~4.44'
        '~0~0~0~0~2100.00~2175.20~0.55~0~0~0'
        '~0~0~0~0~0~0~0~0~0~0'
        '~0~0~0~0~0~0~0~0~0~0'
        '~0~0~0~0~0~0~0~0~0~0'
        '~0~0~0~0~0~0"',
        'v_sh000000="1~残缺记录~000000~1.00~1.00~1.00"',
    ]
)

#: 没被本轮指定的源一旦被请求就让用例失败，用来钉死降级链只走到该走的那一级。
_FORBIDDEN = object()


@pytest.fixture(autouse=True)
def _fresh_spot_field():
    """注册表可能被其它用例清空；熔断状态是进程级的，用例之间必须先归零。"""
    sources.register_spot_field()
    sources._spot_breaker().reset()
    yield
    sources._spot_breaker().reset()


def _install(monkeypatch, **outcomes):
    """把三个 loader 换成假实现；返回按请求顺序记录源名的列表。"""
    calls = []
    mapping = {}
    for name in sources.SPOT_SOURCES:
        outcome = outcomes.get(name, _FORBIDDEN)

        def _loader(name=name, outcome=outcome):
            calls.append(name)
            if outcome is _FORBIDDEN:
                pytest.fail(f"不该请求源 {name}")
            if isinstance(outcome, BaseException):
                raise outcome
            return outcome

        mapping[name] = _loader
    monkeypatch.setattr(sources, "_SPOT_LOADERS", mapping)
    return calls


def _complete_row(code, name, price):
    """一条覆盖 ``SPOT_COLUMNS`` 全部列的行：用来钉「首源列齐即停」。"""
    row = {"代码": code, "名称": name}
    for column in sources.SPOT_COLUMNS:
        row[column] = 0.0
    row["最新价"] = price
    return row


def _tencent_rows():
    return [_complete_row("000001", "平安银行", 11.20)]


def _sina_rows():
    return [_complete_row("600519", "贵州茅台", 1932.0)]


def test_spot_field_is_registered_as_one_wide_table_group():
    assert sources.FIELD_SPOT_TABLE in registered_fields()
    spec = get_field(sources.FIELD_SPOT_TABLE)
    assert spec.module == "picker"
    assert spec.sources == ("tencent", "sina")
    assert spec.local_tier is None, "既有裁定：现价表不建本地层"


def test_spot_field_declares_key_and_real_columns():
    """行键与列集都是三源实际返回的中文列名，列集不为凑缝合新造列。"""
    spec = get_field(sources.FIELD_SPOT_TABLE)
    assert spec.key == ("代码",)
    assert spec.columns == sources.SPOT_COLUMNS
    assert "涨跌幅" in spec.columns and "量比" in spec.columns
    assert spec.local_tier is None
    assert spec.write_local is None, "既有裁定：现价表只取不写，不落本地库"


def test_spot_missing_column_is_filled_by_next_source_without_persisting(monkeypatch):
    """腾讯缺涨跌幅 / 量比：新浪按列补涨跌幅，东财不参与轮转；全程不落库。"""
    tencent = [
        {
            "代码": "600000",
            "名称": "浦发银行",
            "最新价": 10.35,
            "成交额": 1.0e9,
            "换手率": 1.23,
            "市盈率-动态": 5.67,
            "市净率": 0.62,
            "总市值": 3.0e11,
        }
    ]
    sina = [
        {
            # 新浪真实返回带交易所前缀：与腾讯的纯六位必须按同一只票对齐。
            "代码": "sh600000",
            "名称": "浦发银行",
            "最新价": 99.0,
            "涨跌幅": 1.25,
            "换手率": 88.0,
        }
    ]
    calls = _install(
        monkeypatch,
        tencent=tencent,
        sina=sina,
    )

    frame = sources._default_spot_loader()

    rows = frame.to_dict(orient="records")
    assert calls == ["tencent", "sina"]
    assert len(rows) == 1
    row = rows[0]
    assert row["涨跌幅"] == 1.25, "缺列由下一源补"
    assert row["换手率"] == 1.23, "已有列不被下一源覆盖（先到优先）"
    assert row["最新价"] == 10.35
    spec = get_field(sources.FIELD_SPOT_TABLE)
    assert spec.local_tier is None and spec.write_local is None


def test_private_spot_chain_is_removed():
    assert not hasattr(sources, "SPOT_LOADERS")
    assert not hasattr(sources, "_breaker_for")


def test_tencent_success_skips_sina_and_eastmoney(monkeypatch):
    calls = _install(monkeypatch, tencent=_tencent_rows())

    frame = sources._default_spot_loader()

    assert frame.to_dict(orient="records") == _tencent_rows()
    assert calls == ["tencent"]


def test_tencent_failure_falls_back_to_sina(monkeypatch):
    calls = _install(
        monkeypatch, tencent=RuntimeError("RemoteDisconnected"), sina=_sina_rows()
    )

    frame = sources._default_spot_loader()

    assert frame.to_dict(orient="records") == _sina_rows()
    assert calls == ["tencent", "sina"]


def test_eastmoney_adapter_is_kept_but_out_of_rotation(monkeypatch):
    """东财 push2 适配器不删，但不再列入可用源；腾讯、新浪都失败时直接报错。"""
    assert sources.SPOT_SOURCE_EASTMONEY not in sources.SPOT_SOURCES
    assert sources._SPOT_LOADERS[sources.SPOT_SOURCE_EASTMONEY] is sources._load_eastmoney_spot
    assert "push2" in sources._load_eastmoney_spot.__doc__

    calls = _install(
        monkeypatch,
        tencent=RuntimeError("腾讯超时"),
        sina=RuntimeError("新浪断连"),
    )

    with pytest.raises(FusionError) as excinfo:
        sources._default_spot_loader()

    assert excinfo.value.code == FusionErrorCode.PROVIDER_UNAVAILABLE.code
    assert calls == ["tencent", "sina"]


def test_empty_tencent_table_falls_back_to_sina(monkeypatch):
    calls = _install(monkeypatch, tencent=[], sina=_sina_rows())

    frame = sources._default_spot_loader()

    assert frame.to_dict(orient="records") == _sina_rows()
    assert calls == ["tencent", "sina"]

    outcome = asyncio.run(fetch_field(get_field(sources.FIELD_SPOT_TABLE), {}))
    assert outcome.ok is True
    assert outcome.source == "sina"
    assert {"provider": "tencent", "ok": False, "reason": "empty"} in outcome.attempts


def test_all_available_sources_failing_raise_fusion_error(monkeypatch):
    _install(
        monkeypatch,
        tencent=RuntimeError("腾讯超时"),
        sina=RuntimeError("新浪空表"),
    )

    with pytest.raises(FusionError) as excinfo:
        sources._default_spot_loader()

    assert excinfo.value.code == FusionErrorCode.PROVIDER_UNAVAILABLE.code
    message = str(excinfo.value)
    for name in ("tencent", "sina"):
        assert name in message


def test_degradation_logs_warning(monkeypatch, caplog):
    _install(
        monkeypatch,
        tencent=RuntimeError("RemoteDisconnected"),
        sina=_sina_rows(),
    )

    with caplog.at_level(logging.WARNING, logger="fusion.picker.sources"):
        sources._default_spot_loader()

    warnings = [record.getMessage() for record in caplog.records if record.levelno == logging.WARNING]
    assert any("tencent" in text and "RemoteDisconnected" in text for text in warnings), warnings


def test_fallback_source_reads_the_whole_chain(monkeypatch):
    _install(
        monkeypatch,
        tencent=RuntimeError("腾讯断连"),
        sina=_sina_rows(),
    )

    assert sources.AkshareSource()._load() == _sina_rows()


def test_tencent_payload_is_parsed_into_chinese_columns():
    rows = sources._parse_tencent_payload(GTIMG_PAYLOAD)

    assert len(rows) == 2
    first = rows[0]
    assert first["代码"] == "600000"
    assert first["名称"] == "浦发银行"
    assert first["最新价"] == 10.35
    assert first["市净率"] == 0.62
    assert first["总市值"] == 303506000000.0
    assert first["成交额"] == 987654321.0
    assert first["市盈率-动态"] == 5.67
    assert first["换手率"] == 1.23


def test_tencent_payload_keeps_unparsable_numbers_as_none():
    rows = sources._parse_tencent_payload(GTIMG_PAYLOAD)

    second = rows[1]
    assert second["代码"] == "000001"
    assert second["名称"] == "平安银行"
    assert second["最新价"] is None
    assert second["市净率"] == 0.55


def test_tencent_symbols_carry_exchange_prefix():
    assert sources._tencent_symbol("600000") == "sh600000"
    assert sources._tencent_symbol("510300") == "sh510300"
    assert sources._tencent_symbol("000001") == "sz000001"
    assert sources._tencent_symbol("300750") == "sz300750"
    assert sources._tencent_symbol("830799") == "bj830799"
    assert sources._tencent_symbol("430047") == "bj430047"
    assert sources._tencent_symbol(" 000001 ") == "sz000001"
    assert sources._tencent_symbol("") is None
    assert sources._tencent_symbol("600000.SH") is None


def test_tencent_symbol_maps_920_to_beijing_exchange():
    """920xxx 是北交所新代码段，必须拼 bj，不能被首位 9 判成沪市 sh。"""
    assert sources._tencent_symbol("920000") == "bj920000"
    assert sources._tencent_symbol("920001") == "bj920001"


def test_tencent_symbol_keeps_900_b_share_and_legacy_paths():
    """回归保护：900 开头是沪市 B 股，不能被 920 特判吃掉；其余既有路径不回退。"""
    assert sources._tencent_symbol("900901") == "sh900901"
    assert sources._tencent_symbol("600519") == "sh600519"
    assert sources._tencent_symbol("000001") == "sz000001"
    assert sources._tencent_symbol("830799") == "bj830799"
