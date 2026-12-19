"""自然语言条件串解析验收。"""

from __future__ import annotations

import pytest

from fusion.picker import nlp


UI_SAMPLE = "主力资金净流入大于 5000 万，5 日涨幅小于 10%，市盈率低于 30，非 ST，行业为半导体与消费"


def test_ui_sample_is_split_into_five_facets():
    parsed = nlp.parse(UI_SAMPLE)
    assert parsed.badges() == [
        "资金面：主力净流入 > 5000 万",
        "技术面：5 日涨幅 < 10%",
        "估值面：市盈率 < 30",
        "排除：ST",
        "行业：半导体、消费",
    ]
    assert parsed.industries == ["半导体", "消费"]
    assert parsed.unmatched == []


def test_money_unit_is_scaled_to_yuan():
    parsed = nlp.parse("主力资金净流入大于 1.2 亿")
    condition = parsed.conditions[0]
    assert condition.field == "net_inflow"
    assert condition.value == pytest.approx(1.2e8)
    assert condition.op == "gt"


def test_valuation_and_growth_rules_are_matched():
    parsed = nlp.parse("市盈率低于 20，市净率小于 1.5，股息率高于 3%，资产负债率低于 30%，净利润增长率大于 50%")
    fields = {item.field: item.value for item in parsed.conditions}
    assert fields == {
        "pe": 20.0,
        "pb": 1.5,
        "dividend": 3.0,
        "debt_ratio": 30.0,
        "growth": 50.0,
    }


def test_market_cap_rule_uses_yi_unit():
    parsed = nlp.parse("总市值低于 50 亿")
    assert parsed.conditions[0].field == "market_cap"
    assert parsed.conditions[0].value == pytest.approx(5e9)


def test_unknown_clause_is_rejected_instead_of_being_dropped():
    with pytest.raises(ValueError) as excinfo:
        nlp.parse("市盈率低于 30，最近有券商调研")
    assert "最近有券商调研" in str(excinfo.value)


def test_price_rule_accepts_stock_price_and_plain_price():
    for text in ("股价<10元", "价格低于 10 元"):
        parsed = nlp.parse(text)
        condition = parsed.conditions[0]
        assert condition.field == "price"
        assert condition.op == "lt"
        assert condition.value == pytest.approx(10.0)


def test_profit_growth_rule_accepts_common_wordings():
    for text in ("净利增长≥100%", "净利润增长≥100%", "净利增速≥100%", "净利润增速≥100%", "净利润增长率≥100%"):
        parsed = nlp.parse(text)
        condition = parsed.conditions[0]
        assert condition.field == "growth", text
        assert condition.value == pytest.approx(100.0), text


def test_revenue_growth_rule_accepts_common_wordings():
    for text in ("营收增长≥10%", "收入增长≥10%", "营收增速≥10%", "营业收入增速≥10%", "营收增长率≥10%"):
        parsed = nlp.parse(text)
        condition = parsed.conditions[0]
        assert condition.field == "revenue_growth", text
        assert condition.value == pytest.approx(10.0), text


def test_market_scope_clause_is_not_treated_as_unknown_condition():
    parsed = nlp.parse("股价<10元，净利润增长率≥100%，沪深A股")
    assert [item.field for item in parsed.conditions] == ["price", "growth"]
    assert parsed.unmatched == []


def test_wencai_query_appends_market_scope_and_exclusion():
    parsed = nlp.parse("市盈率低于 30，非 ST")
    query = parsed.to_wencai()
    assert query.endswith("沪深A股")
    assert "非ST" in query


def test_empty_text_is_rejected():
    with pytest.raises(ValueError):
        nlp.parse("   ")


def test_unsupported_sentence_is_reported():
    with pytest.raises(ValueError):
        nlp.parse("今天天气不错")


def test_exclude_rules_cover_star_market_and_delisting():
    parsed = nlp.parse("排除科创板，剔除北交所，排除退市股，市盈率低于 20")
    assert set(parsed.excludes) == {"科创板", "北交所", "退市风险"}
