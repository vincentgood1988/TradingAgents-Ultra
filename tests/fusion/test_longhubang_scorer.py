"""游资打分公式的回归锁定（T-M2-01）。"""

from __future__ import annotations

from fusion.longhubang import score

DAY = "2025-06-10"
YOUZI_SEAT = "中信证券股份有限公司上海溧阳路证券营业部"
QUANT_SEAT = "东方财富证券股份有限公司拉萨东环路第二证券营业部"
YOUZI_SEAT_2 = "国泰君安证券股份有限公司上海江苏路证券营业部"
SELL_SEAT = "华泰证券股份有限公司深圳益田路荣超商务中心证券营业部"
REASON = "日涨幅偏离值达7%的前5只证券"


def _seat(seat_name, buy, sell):
    return {
        "trade_date": DAY,
        "symbol": "600519",
        "name": "贵州茅台",
        "seat": seat_name,
        "buy_amt": float(buy),
        "sell_amt": float(sell),
        "net_amt": float(buy) - float(sell),
        "reason": REASON,
    }


def _fixture_seats():
    return [
        _seat(YOUZI_SEAT, 186_000_000, 0),
        _seat("机构专用", 120_000_000, 30_000_000),
        _seat(QUANT_SEAT, 40_000_000, 38_000_000),
        _seat(YOUZI_SEAT_2, 64_000_000, 0),
        _seat(SELL_SEAT, 0, 52_000_000),
    ]


def _fixture_meta():
    return {
        "name": "贵州茅台",
        "reason": REASON,
        "buy_amt": 410_000_000.0,
        "sell_amt": 120_000_000.0,
        "net_amt": 290_000_000.0,
        "pct_chg": 1.68,
        "turnover": 1.25,
    }


def test_known_input_scores_known_value():
    """五维手算：0.25×0.8683 + 0.30×0.7736 + 0.15×0.2875 + 0.20×0.8396 + 0.10×0.6 = 0.7202。"""
    result = score.score_stock(DAY, "600519", _fixture_seats(), _fixture_meta(), history_count=2)
    assert result.score == 72.02
    dims = result.detail["dims"]
    assert round(dims["capital_quality"]["value"], 4) == 0.8683
    assert round(dims["net_inflow"]["value"], 4) == 0.7736
    assert round(dims["sell_pressure"]["value"], 4) == 0.2875
    assert round(dims["institution"]["value"], 4) == 0.8396
    assert round(dims["bonus"]["value"], 4) == 0.6
    assert dims["bonus"]["hits"] == ["知名游资现身", "净买额占比达标"]


def test_scoring_is_deterministic():
    first = score.score_stock(DAY, "600519", _fixture_seats(), _fixture_meta())
    second = score.score_stock(DAY, "600519", _fixture_seats(), _fixture_meta())
    assert first.score == second.score
    assert first.detail["dims"] == second.detail["dims"]


def test_missing_seat_detail_falls_back_to_neutral_dimensions():
    result = score.score_stock(DAY, "920808", [], _fixture_meta(), history_count=0)
    dims = result.detail["dims"]
    assert dims["capital_quality"]["value"] == score.CAPITAL_NEUTRAL
    assert dims["sell_pressure"]["value"] == score.SELL_PRESSURE_NEUTRAL
    assert result.detail["seat_count"] == 0


def test_net_sell_pressure_lowers_score():
    winners = _fixture_seats()
    losers = [_seat("机构专用", 0, 200_000_000), _seat(YOUZI_SEAT, 10_000_000, 0)]
    meta = {"name": "示例", "reason": REASON, "buy_amt": 10_000_000.0, "sell_amt": 200_000_000.0,
            "net_amt": -190_000_000.0}
    assert score.score_stock(DAY, "600519", losers, meta).score < score.score_stock(
        DAY, "600519", winners, _fixture_meta()
    ).score


def test_score_day_ranks_in_descending_order():
    records = _fixture_seats() + [
        {
            "trade_date": DAY,
            "symbol": "000001",
            "name": "平安银行",
            "seat": QUANT_SEAT,
            "buy_amt": 10_000_000.0,
            "sell_amt": 9_000_000.0,
            "net_amt": 1_000_000.0,
            "reason": REASON,
        }
    ]
    results = score.score_day(DAY, records)
    assert [item.rank for item in results] == [1, 2]
    assert results[0].symbol == "600519"
    assert results[0].score >= results[1].score


def test_verdict_thresholds_are_monotonic():
    assert score.verdict_of(95) == "强关注"
    assert score.verdict_of(70) == "关注"
    assert score.verdict_of(50) == "中性"
    assert score.verdict_of(10) == "回避"


def test_explain_surfaces_quantitative_reasons():
    result = score.score_stock(DAY, "600519", _fixture_seats(), _fixture_meta(), history_count=4)
    reasons = score.explain(result)
    assert any("资金质量高" in item for item in reasons)
    assert any("机构专用席位净买入" in item for item in reasons)
    assert any("近 20 日累计上榜 4 次" in item for item in reasons)


def test_scores_round_trip_through_database():
    results = score.score_day(DAY, _fixture_seats(), [_fixture_meta()])
    assert score.replace_scores(DAY, results) == 1
    stored = score.load_scores(DAY)
    assert stored[0]["symbol"] == "600519"
    assert stored[0]["score"] == results[0].score
    assert stored[0]["verdict"] == score.verdict_of(results[0].score)
    assert stored[0]["detail"]["dims"]["net_inflow"]["weight"] == 0.30
    assert score.latest_trade_date() == DAY


def test_replace_scores_is_idempotent_for_same_day():
    first = score.score_day(DAY, _fixture_seats(), [_fixture_meta()])
    score.replace_scores(DAY, first)
    score.replace_scores(DAY, first)
    assert len(score.load_scores(DAY, limit=50)) == 1
