"""策略清单的条件串预览：展示模板去掉排序指令，请求串（query / fallbacks）保留。"""

from __future__ import annotations

from typing import Any, Dict, List, Mapping, Optional

from fusion.picker.base import StrategyError
from fusion.picker.registry import FACTORIES
from fusion.picker.service import StockPickerService

MAIN_FORCE_PREVIEW = "近5日涨幅小于10%，资金净流入大于5000万，市盈率低于30，非ST"
MAIN_FORCE_TEMPLATE = MAIN_FORCE_PREVIEW + "{industry_clause}"
# 请求串仍带排序指令：问财靠它返回「区间涨跌幅」列，order_by 才有数可排
MAIN_FORCE_REQUEST_TEMPLATE = MAIN_FORCE_PREVIEW + "，并计算区间涨跌幅{industry_clause}"


def _entries() -> List[Dict[str, Any]]:
    return StockPickerService().list_strategies()


def _entry(strategy_id: str) -> Dict[str, Any]:
    for item in _entries():
        if item["strategy_id"] == strategy_id:
            return item
    raise AssertionError(f"策略清单里没有 {strategy_id}")


def test_every_strategy_carries_brace_free_preview():
    entries = _entries()
    assert [item["strategy_id"] for item in entries] == list(FACTORIES)
    for item in entries:
        preview = item["query_preview"]
        assert isinstance(preview, str) and preview.strip()
        assert "{" not in preview and "}" not in preview


def test_main_force_preview_is_readable_full_query():
    assert _entry("main_force")["query_preview"] == MAIN_FORCE_PREVIEW


def test_query_template_is_the_display_template():
    entry = _entry("main_force")
    assert entry["query_template"] == MAIN_FORCE_TEMPLATE
    # 展示模板里只有行业占位符；默认预览不出现行业段，也不留花括号
    assert "{industry_clause}" in entry["query_template"]
    assert "并计算区间涨跌幅" not in entry["query_template"]
    assert "行业为" not in entry["query_preview"]


def test_request_template_keeps_the_ranking_instruction():
    spec = StockPickerService().strategies()["main_force"].spec
    assert spec.query == MAIN_FORCE_REQUEST_TEMPLATE
    assert "并计算区间涨跌幅" in spec.query
    assert "并计算区间涨跌幅" not in spec.display
    assert spec.fallbacks and all("并计算区间涨跌幅" in item for item in spec.fallbacks)


def test_main_force_preview_appends_industry_only_when_given():
    strategy = StockPickerService().strategies()["main_force"]
    assert strategy.build_display({"industry": "半导体"}) == MAIN_FORCE_PREVIEW + "，行业为半导体"
    assert strategy.build_display({"industry": ""}) == MAIN_FORCE_PREVIEW
    for text in (
        strategy.build_display(),
        strategy.build_display({"industry": "半导体"}),
        strategy.build_query(),
        strategy.build_query({"industry": "半导体"}),
    ):
        assert "***" not in text
    for text in (strategy.build_display(), strategy.build_display({"industry": "半导体"})):
        assert "并计算区间涨跌幅" not in text


class _BrokenQuery:
    """build_query / build_display 必定抛错的策略替身；spec 沿用真实策略。"""

    def __init__(self, spec: Any) -> None:
        self.spec = spec

    def build_query(self, params: Optional[Mapping[str, Any]] = None) -> str:
        raise StrategyError("条件串占位符参数缺失")

    def build_display(self, params: Optional[Mapping[str, Any]] = None) -> str:
        raise StrategyError("展示串占位符参数缺失")


def test_preview_falls_back_to_display_template_when_build_raises():
    service = StockPickerService()
    available = service.strategies()
    original = available["main_force"]
    available["main_force"] = _BrokenQuery(original.spec)
    try:
        entry = next(item for item in service.list_strategies() if item["strategy_id"] == "main_force")
    finally:
        available["main_force"] = original
    assert entry["query_preview"] == MAIN_FORCE_TEMPLATE
    assert entry["query_template"] == MAIN_FORCE_TEMPLATE


def test_strategies_endpoint_survives_broken_build_display():
    from conftest import authed_fusion_client

    from api.fusion import stock_picker as picker_module

    service = StockPickerService()
    available = service.strategies()
    available["main_force"] = _BrokenQuery(available["main_force"].spec)
    client = authed_fusion_client({picker_module.get_picker_service: lambda: service})

    response = client.get("/v1/fusion/picker/strategies")
    assert response.status_code == 200
    body = response.json()
    assert body["total"] == len(FACTORIES)
    previews = {item["strategy_id"]: item["query_preview"] for item in body["strategies"]}
    assert previews["main_force"] == MAIN_FORCE_TEMPLATE
    assert previews["low_price_bull"] == "股价<10元，净利润增长率≥100%，沪深A股"
