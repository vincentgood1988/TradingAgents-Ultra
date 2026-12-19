"""国家统计局直连：指标码表、请求构造、解析、口径变换、重试与开关。

取数端点已是「国家数据」新版 ``esData``（旧 ``easyquery.htm`` 全站下线，现拉恒为 403），
故请求体、期间码与响应结构都按新接口钉：分类 id + 指标 id + 期间窗口。
"""

from __future__ import annotations

from datetime import datetime

import pytest

from fusion.adapters.errors import FusionError
from fusion.macro import nbs_api


class _Response:
    def __init__(self, payload, status_code=200):
        self._payload = payload
        self.status_code = status_code

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class _Session:
    def __init__(self, responses):
        self._responses = list(responses)
        self.calls = []

    def post(self, url, **kwargs):
        self.calls.append((url, kwargs))
        outcome = self._responses.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


def _payload(period="202602MM", value="101.7"):
    """一期「未发布」以外的正常响应：``data`` 是逐期一条，``values`` 带指标 id 与值。"""
    return {
        "data": [
            {
                "code": period,
                "name": "2026年2月",
                "values": [{"_id": "53180dfb9c14411ba4b762307c85920c", "value": value}],
            }
        ]
    }


def test_thirteen_series_with_unique_codes():
    assert len(nbs_api.NBS_SERIES) == 13
    keys = [item["key"] for item in nbs_api.NBS_SERIES]
    assert len(set(keys)) == 13
    codes = [
        (item["catalog_id"], item["indicator_id"])
        for item in nbs_api.NBS_SERIES
        if item["catalog_id"]
    ]
    assert len(set(codes)) == len(codes) == 12
    for item in nbs_api.NBS_SERIES:
        assert item["dataset"] in nbs_api.DATASET_MAP
        assert item["transform"] in ("none", "index_minus_100")
        assert item["root"] in (nbs_api.ROOT_MONTH, nbs_api.ROOT_QUARTER)
    # 统计局没有社融口径：这一条按缺口登记，不许凭空给它一个分类 id 去「取到」别的数。
    gap = nbs_api.SERIES_MAP["social_financing"]
    assert gap["catalog_id"] == "" and gap["indicator_id"] == ""
    assert [item["series"] for item in nbs_api.UNAVAILABLE] == ["social_financing"]


def test_gdp_series_matches_design_code():
    """GDP 三条是季度口径：挂在季度树根上，同一分类下三个指标 id。"""
    gdp = nbs_api.SERIES_MAP["gdp_yoy"]
    assert gdp["root"] == nbs_api.ROOT_QUARTER
    assert gdp["catalog_id"] == "f9b694c9b79e4ce5958bc88c6410fa67"
    assert gdp["indicator_id"] == "170e7f00f8c24ede863c0526b42ae81f"
    assert gdp["transform"] == "index_minus_100"
    ids = {nbs_api.SERIES_MAP[key]["indicator_id"] for key in ("gdp_yoy", "gdp_second_yoy", "gdp_third_yoy")}
    assert len(ids) == 3


def test_five_datasets_are_fixed():
    assert [item["key"] for item in nbs_api.DATASETS] == [
        "pmi",
        "cpi_ppi",
        "social_financing_m2",
        "gdp",
        "trade",
    ]


def test_transform_and_period_label():
    assert nbs_api.transform_value(101.7, "index_minus_100") == 1.7
    assert nbs_api.transform_value(50.8, "none") == 50.8
    assert nbs_api.transform_value(None, "none") is None
    assert nbs_api.period_label("202602") == "2026-02"
    assert nbs_api.period_label("2026") == "2026"
    assert nbs_api.period_label("2026B1") == "2026B1"


def test_parse_payload_applies_caliber():
    spec = nbs_api.SERIES_MAP["cpi_yoy"]
    rows = nbs_api.parse_payload(_payload(), spec)
    assert len(rows) == 1
    assert rows[0]["series_code"] == "cpi_yoy"
    assert rows[0]["period"] == "2026-02"
    assert rows[0]["value"] == 1.7
    assert rows[0]["indicator"] == "cpi"
    assert rows[0]["unit"] == "%"


def test_parse_payload_skips_broken_nodes():
    payload = {
        "data": [
            {"code": "no-match", "values": [{"value": "1"}]},
            {"code": "202613MM", "values": [{"value": "1"}]},  # 13 月不是合法期间
            {"code": "202602MM", "values": [{"value": ""}]},  # 未发布：不是 0
            {"code": "202601MM", "values": [{"value": "50.3"}]},
        ]
    }
    rows = nbs_api.parse_payload(payload, nbs_api.SERIES_MAP["pmi"])
    assert [row["period_code"] for row in rows] == ["202601"]


def test_build_request_shape():
    params = nbs_api.build_request(nbs_api.SERIES_MAP["pmi"], periods="LAST12", now=datetime(2026, 11, 10))
    assert params["cid"] == "93ffbb1aa85740d3aa2618371508b606"
    assert params["indicatorIds"] == ["a09aa989bdcf4cffa2021795722eb916"]
    assert params["das"] == [{"text": "", "value": "000000000000"}]
    assert params["rootId"] == nbs_api.ROOT_MONTH
    assert params["dts"] == ["202512MM-202611MM"]
    assert params["showType"] == "1" and params["daCatalogId"] == ""


def test_quarter_window_uses_the_ss_suffix():
    """季度序列的期间码带 ``SS`` 后缀、第二段是季度序号，不是月份。"""
    params = nbs_api.build_request(
        nbs_api.SERIES_MAP["gdp_yoy"], periods="LAST12", now=datetime(2026, 11, 10)
    )
    assert params["rootId"] == nbs_api.ROOT_QUARTER
    assert params["dts"] == ["202601SS-202604SS"]
    assert nbs_api.period_code_of("202603SS") == "2026Q3"
    assert nbs_api.period_code_of("202605SS") == ""  # 没有第五季度


def test_fetch_series_retries_then_succeeds():
    session = _Session([RuntimeError("boom"), _Response(_payload())])
    rows = nbs_api.fetch_series(
        nbs_api.SERIES_MAP["cpi_yoy"], retries=1, retry_delay=0.0, session=session
    )
    assert len(session.calls) == 2
    assert rows[0]["value"] == 1.7
    assert session.calls[0][0] == nbs_api.NBS_URL


def test_fetch_series_raises_unified_error_after_budget():
    session = _Session([RuntimeError("boom"), RuntimeError("boom")])
    with pytest.raises(FusionError) as excinfo:
        nbs_api.fetch_series(
            nbs_api.SERIES_MAP["pmi"], retries=1, retry_delay=0.0, session=session
        )
    assert excinfo.value.code == "FUSION_PROVIDER_UNAVAILABLE"
    assert excinfo.value.provider == "nbs"
    assert excinfo.value.details["series"] == "pmi"
    assert len(session.calls) == 2


def test_live_switch_defaults_on_and_needs_both_flags(monkeypatch):
    from fusion.config import FusionConfig

    # 模块开关与实采开关（FUSION_MACRO_LIVE）都默认开启，但联网仍要两个都开。
    assert FusionConfig().enabled("macro") is True
    assert FusionConfig().get_bool("FUSION_MACRO_LIVE") is True

    class _Config:
        def __init__(self, module_on, live_on):
            self._module_on = module_on
            self._live_on = live_on

        def enabled(self, module):
            return bool(self._module_on)

        def get_bool(self, key, default=False):
            return bool(self._live_on) if key == "FUSION_MACRO_LIVE" else default

        def get_int(self, key, default=0):
            return default

        def get_float(self, key, default=0.0):
            return default

    monkeypatch.setattr(nbs_api, "get_config", lambda: _Config(False, True))
    assert nbs_api.live_enabled() is False
    monkeypatch.setattr(nbs_api, "get_config", lambda: _Config(True, False))
    assert nbs_api.live_enabled() is False
    monkeypatch.setattr(nbs_api, "get_config", lambda: _Config(True, True))
    assert nbs_api.live_enabled() is True


def test_fetch_all_without_live_never_touches_network():
    def _boom(spec):
        raise AssertionError("未开启实采时不得发起请求")

    result = nbs_api.fetch_all(fetch_one=_boom, live=False)
    assert result["live"] is False
    assert result["series"] == [] and result["errors"] == []
    # B3c 口径反转（Boss 2026-10-24 定：用户可见文案不得含后端环境变量名）。
    # 本用例由『断言变量名存在』反转为『断言原因语义存在 + 变量名不存在』，强度不低于原断言。
    assert "实采开关未开启" in result["message"]
    assert "FUSION_" not in result["message"]


def test_fetch_all_collects_per_series_errors():
    def _fake(spec):
        if spec["key"] == "pmi":
            raise RuntimeError("timeout")
        return [
            {
                "series_code": spec["key"],
                "dataset": spec["dataset"],
                "indicator": spec["indicator"],
                "period_code": "202602",
                "period": "2026-02",
                "value": 1.0,
                "unit": spec["unit"],
                "transform": spec["transform"],
            }
        ]

    result = nbs_api.fetch_all(fetch_one=_fake, live=True)
    assert result["live"] is True
    assert [item["series"] for item in result["errors"]] == ["pmi"]
    assert len(result["series"]) == 11  # 13 条里 1 条失败、1 条无统计局口径
    # 社融没有统计局口径：按缺口登记，既不记错误也不产出行。
    assert [item["series"] for item in result["missing"]] == ["social_financing"]
    assert "人民银行" in result["missing"][0]["reason"]


def test_demo_series_and_counts_match_visual_draft():
    rows = nbs_api.demo_series()
    assert len(rows) == 6
    assert {item["indicator"] for item in rows} == {
        "cpi",
        "ppi",
        "pmi",
        "m2",
        "social_financing",
        "sales_area",
    }
    datasets = nbs_api.dataset_counts(rows, demo=True)
    assert [item["count"] for item in datasets] == [118, 96, 72, 0, 48]
    assert [item["status_label"] for item in datasets] == ["已同步", "已同步", "已同步", "待同步", "已同步"]


def test_indicator_overrides_pick_latest_period():
    rows = [
        {"indicator": "cpi", "period_code": "202601", "value": 0.4},
        {"indicator": "cpi", "period_code": "202602", "value": 0.7},
        {"indicator": "", "period_code": "202603", "value": 9.9},
    ]
    assert nbs_api.indicator_overrides(rows) == {"cpi": 0.7}
