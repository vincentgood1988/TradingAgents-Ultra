"""席位识别与营业部画像的锁定用例。"""

from __future__ import annotations

from fusion.longhubang import seat


def _row(seat_name, buy, sell, symbol="600519", day="2025-06-10"):
    return {
        "trade_date": day,
        "symbol": symbol,
        "name": "示例标的",
        "seat": seat_name,
        "buy_amt": float(buy),
        "sell_amt": float(sell),
        "net_amt": float(buy) - float(sell),
        "reason": "日涨幅偏离值达7%的前5只证券",
    }


def test_institution_and_connect_seats_are_recognized():
    assert seat.seat_type_of("机构专用") == seat.INSTITUTION
    assert seat.seat_type_of("沪股通专用") == seat.CONNECT
    assert seat.seat_type_of("深股通专用") == seat.CONNECT
    assert seat.seat_type_of("") == seat.NORMAL


def test_known_youzi_alias_is_resolved():
    info = seat.classify_seat("中信证券股份有限公司上海溧阳路证券营业部")
    assert info.seat_type == seat.YOUZI
    assert info.alias == "章盟主"
    assert info.branch == "上海溧阳路"
    assert info.confidence >= 0.9
    assert seat.youzi_alias("国泰君安证券股份有限公司上海江苏路证券营业部") == "上海江苏路"


def test_renamed_broker_seat_still_matches_youzi():
    """券商改名、合并后主体名变化，席位仍按营业部名识别成游资。"""
    names = (
        "国泰君安证券股份有限公司上海江苏路证券营业部",
        "国泰海通证券股份有限公司上海江苏路证券营业部",
        "国泰海通证券股份有限公司上海长宁区江苏路证券营业部",
        "国泰海通证券股份有限公司长宁区江苏路证券营业部",
    )
    for name in names:
        info = seat.classify_seat(name)
        assert info.seat_type == seat.YOUZI, name
        assert info.alias == "上海江苏路", name


def test_youzi_keywords_are_branch_names_without_broker():
    """关键字只写营业部名 + 证券营业部，不写券商主体，也不是裸地名。"""
    brokers = (
        "国泰君安",
        "国泰海通",
        "中信证券",
        "中信建投",
        "华泰证券",
        "财通证券",
        "华鑫证券",
        "安信证券",
        "中国银河",
        "广发证券",
        "国盛证券",
    )
    for alias, keywords in seat.KNOWN_YOUZI:
        for keyword in keywords:
            assert keyword.endswith(("证券营业部", "上海分公司")), (alias, keyword)
            if keyword.endswith("上海分公司"):
                continue
            assert not any(broker in keyword for broker in brokers), (alias, keyword)


def test_bare_street_without_branch_suffix_is_not_youzi():
    """去掉券商主体后仍保留可定位后缀，裸地名不命中，避免误伤同名机构。"""
    for name in ("上海江苏路", "上海新闸路", "宁波桑田路", "上海溧阳路", "绍兴人民中路"):
        assert seat.classify_seat(name).seat_type == seat.NORMAL, name


def test_same_street_in_other_city_is_not_youzi():
    """城市名留在关键字里，同名街道的异地营业部不会被认成游资。"""
    names = (
        "国泰海通证券股份有限公司昆明人民中路证券营业部",
        "方正证券股份有限公司盐城人民中路证券营业部",
        "华鑫证券无锡人民中路证券营业部",
        "申万宏源证券靖江人民中路证券营业部",
        "天风证券十堰江苏路证券营业部",
    )
    for name in names:
        assert seat.classify_seat(name).seat_type == seat.NORMAL, name


def test_branch_level_name_needs_exact_broker():
    """「上海分公司」无法唯一定位席位，只有券商主体仍准确的全名才登记。"""
    for name in (
        "中信证券股份有限公司上海分公司",
        "中国国际金融股份有限公司上海分公司",
        "国泰海通证券股份有限公司上海分公司",
        "平安证券股份有限公司上海分公司",
    ):
        assert seat.classify_seat(name).seat_type == seat.NORMAL, name
    info = seat.classify_seat("华鑫证券有限责任公司上海分公司")
    assert info.seat_type == seat.YOUZI
    assert info.alias == "章盟主"


def test_real_online_seat_names_are_recognized():
    """线上实采席位名：券商主体已改名、名称里带区名，仍要认出游资别名。"""
    samples = {
        "国泰海通证券股份有限公司上海长宁区江苏路证券营业部": "上海江苏路",
        "国泰海通证券股份有限公司长宁区江苏路证券营业部": "上海江苏路",
        "国泰海通证券股份有限公司上海静安区新闸路证券营业部": "上海新闸路",
        "国盛证券股份有限公司宁波桑田路证券营业部": "宁波桑田路",
        "中信证券股份有限公司上海虹口区溧阳路证券营业部": "章盟主",
        "华泰证券股份有限公司上海武定路证券营业部": "上海武定路",
    }
    for name, alias in samples.items():
        info = seat.classify_seat(name)
        assert info.seat_type == seat.YOUZI, name
        assert info.alias == alias, name


def test_quant_seat_is_not_mistaken_for_youzi():
    info = seat.classify_seat("东方财富证券股份有限公司拉萨东环路第二证券营业部")
    assert info.seat_type == seat.QUANT
    assert info.alias is None


def test_unknown_seat_falls_back_to_normal_branch():
    info = seat.classify_seat("广发证券股份有限公司盘锦泰山路营业部")
    assert info.seat_type == seat.NORMAL
    assert info.branch == "盘锦泰山路营业部"
    assert info.confidence < 0.6


def test_capital_weight_orders_youzi_above_quant():
    assert seat.capital_weight("机构专用") > seat.capital_weight("沪股通专用")
    assert seat.capital_weight("中信证券股份有限公司上海溧阳路证券营业部") == 1.0
    assert seat.capital_weight("东方财富证券股份有限公司拉萨东环路第二证券营业部") == 0.25


def test_profile_aggregates_by_seat_name():
    rows = [
        _row("机构专用", 100, 20, symbol="600519"),
        _row("机构专用", 50, 0, symbol="000001"),
        _row("东方财富证券股份有限公司拉萨东环路第二证券营业部", 10, 10),
    ]
    profiles = seat.profile(rows)
    institution = next(item for item in profiles if item["seat"] == "机构专用")
    assert institution["appearances"] == 2
    assert institution["symbol_count"] == 2
    assert institution["buy_amt"] == 150.0
    assert institution["net_amt"] == 130.0
    assert profiles[0]["seat"] == "机构专用"


def test_breakdown_and_summary_split_by_seat_type():
    rows = [
        _row("机构专用", 100, 40, symbol="600519"),
        _row("中信证券股份有限公司上海溧阳路证券营业部", 60, 0, symbol="600519"),
        _row("东方财富证券股份有限公司拉萨东环路第二证券营业部", 20, 20, symbol="000001"),
    ]
    stats = seat.breakdown(rows)
    assert stats[seat.INSTITUTION]["net_amt"] == 60.0
    assert stats[seat.YOUZI]["buy_amt"] == 60.0
    assert stats[seat.QUANT]["rows"] == 1
    summary = seat.summarize(rows)
    assert summary["listed_stocks"] == 2
    assert summary["institution_net"] == 60.0
    assert summary["youzi_net"] == 60.0


def test_summarize_uses_worst_symbol_net_for_sell_card():
    stocks = [
        {"symbol": "600519", "net_amt": 120.0},
        {"symbol": "000001", "net_amt": -340.0},
    ]
    assert seat.summarize([], stocks)["worst_net"] == -340.0
    assert seat.summarize([], stocks)["listed_stocks"] == 2


def test_seat_rows_for_symbol_is_sorted_by_net_amount():
    rows = [
        _row("机构专用", 10, 0),
        _row("中信证券股份有限公司上海溧阳路证券营业部", 90, 0),
        _row("机构专用", 0, 30),
    ]
    detail = seat.seat_rows_for_symbol(rows, "600519")
    assert detail[0]["net_amt"] == 90.0
    assert detail[-1]["net_amt"] == -30.0
    assert detail[0]["alias"] == "章盟主"
    assert seat.seat_rows_for_symbol(rows, "000001") == []


def test_frequency_merges_history_counts():
    rows = [_row("机构专用", 1, 0), _row("机构专用", 1, 0)]
    counts = seat.symbol_frequency(rows, {"600519": 3})
    assert counts["600519"] == 5
