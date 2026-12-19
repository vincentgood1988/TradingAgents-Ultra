"""换手率四级降级链：链序、来源标记、降级留痕、全挂报错与空表降级。

全部离线：链上的每一级都可以按 ``levels`` 换掉，真实源形态由下面的报文片段与常量断言覆盖。
"""

from __future__ import annotations

import json

import pandas as pd
import pytest
import requests

from fusion.activity import snapshot


def _ok(rate, calls, source):
    def _load(symbol=None):
        calls.append(source)
        return rate

    return _load


def _fail(exc, calls, source):
    def _load(symbol=None):
        calls.append(source)
        raise exc

    return _load


def _levels(*specs):
    return tuple((source, loader) for source, loader in specs)


class _ThsResponse:
    """同花顺逐只报价桥的最小响应：只给出代码与换手率两个字段。"""

    def __init__(self, code, rate):
        self.text = (
            'quotebridge_v6_realhead_hs_x_defer_last({"items":{"5":"%s","%s":"%s"},'
            '"stop":0})' % (code, snapshot.THS_TURNOVER_FIELD, rate)
        )

    def raise_for_status(self):
        return None


def test_chain_order_and_source_codes_are_fixed():
    assert [source for source, _ in snapshot.TURNOVER_CHAIN] == ["ths", "eastmoney", "tencent", "sina"]
    assert snapshot.TURNOVER_LABELS == {
        "ths": "同花顺",
        "eastmoney": "东方财富",
        "tencent": "腾讯",
        "sina": "新浪",
    }


def test_first_level_wins_and_leaves_no_degradation_note():
    calls = []
    levels = _levels(
        ("ths", _ok(3.11, calls, "ths")),
        ("eastmoney", _ok(2.5, calls, "eastmoney")),
        ("tencent", _ok(3.15, calls, "tencent")),
        ("sina", _ok(3.16, calls, "sina")),
    )
    body = snapshot.fetch_turnover("2026-10-28", levels=levels)
    assert body["turnover_rate"] == 3.11
    assert body["turnover_source"] == "ths"
    assert calls == ["ths"], "第一级出数后不得再往下试"
    assert snapshot.MISSING_KEY not in body


def test_second_level_takes_over_and_notes_the_degradation():
    calls = []
    levels = _levels(
        ("ths", _fail(ConnectionError("reset by peer"), calls, "ths")),
        ("eastmoney", _ok(2.5, calls, "eastmoney")),
        ("tencent", _ok(3.15, calls, "tencent")),
    )
    body = snapshot.fetch_turnover("2026-10-28", levels=levels)
    assert body["turnover_source"] == "eastmoney"
    assert body["turnover_rate"] == 2.5
    assert calls == ["ths", "eastmoney"]
    note = body[snapshot.MISSING_KEY][0]
    assert note["item"] == "换手率降级"
    assert "同花顺" in note["error"]
    assert "ConnectionError" in note["error"]
    assert note["error"].endswith("已用东方财富")


def test_fourth_level_takes_over_and_lists_three_failures_in_order():
    calls = []
    levels = _levels(
        ("ths", _fail(ConnectionError("ths down"), calls, "ths")),
        ("eastmoney", _fail(TimeoutError("eastmoney timeout"), calls, "eastmoney")),
        ("tencent", _fail(json.JSONDecodeError("tencent", "", 0), calls, "tencent")),
        ("sina", _ok(3.16, calls, "sina")),
    )
    body = snapshot.fetch_turnover("2026-10-28", levels=levels)
    assert body["turnover_source"] == "sina"
    assert body["turnover_rate"] == 3.16
    assert calls == ["ths", "eastmoney", "tencent", "sina"]
    note = body[snapshot.MISSING_KEY][0]
    positions = [note["error"].index(label) for label in ("同花顺", "东方财富", "腾讯")]
    assert positions == sorted(positions), "降级说明要按链序点名失败的三级"
    assert "已用新浪" in note["error"]


def test_all_levels_failing_raises_with_every_reason_and_lands_in_errors():
    calls = []
    levels = _levels(
        *[
            (source, _fail(ConnectionError(f"{source} down"), calls, source))
            for source in ("ths", "eastmoney", "tencent", "sina")
        ]
    )
    with pytest.raises(snapshot.DataUnavailable) as caught:
        snapshot.fetch_turnover("2026-10-28", levels=levels)
    message = str(caught.value)
    assert "4 级取数全部失败" in message
    for label in ("同花顺", "东方财富", "腾讯", "新浪"):
        assert f"{label} ConnectionError" in message
    assert calls == ["ths", "eastmoney", "tencent", "sina"]

    def _turnover(day, symbol=None, **_):
        return snapshot.fetch_turnover(day, symbol=symbol, levels=levels)

    outcome = snapshot.collect(trade_date="2026-10-28", fetchers={"turnover": _turnover})
    assert outcome["errors"] == [{"step": "turnover", "error": "DataUnavailable"}]
    assert "turnover_rate" not in outcome["values"], "四级全挂不得返回读得当成功"


def test_empty_frame_counts_as_a_failed_level(monkeypatch):
    """空 DataFrame 是「这一级没数」，不是「全市场换手率为 0」：要降级，不能当成有数。"""
    monkeypatch.setattr(snapshot, "_akshare_call", lambda method, **_: pd.DataFrame())
    calls = []
    levels = _levels(
        ("eastmoney", snapshot._turnover_eastmoney),
        ("tencent", _ok(3.15, calls, "tencent")),
    )
    body = snapshot.fetch_turnover("2026-10-28", levels=levels)
    assert body["turnover_source"] == "tencent"
    assert body["turnover_rate"] == 3.15
    note = body[snapshot.MISSING_KEY][0]
    assert "东方财富" in note["error"]
    assert "东财全市场快照无可用返回" in note["error"]


def test_level_returning_none_is_treated_as_missing():
    calls = []
    levels = _levels(("ths", _ok(None, calls, "ths")), ("sina", _ok(3.16, calls, "sina")))
    body = snapshot.fetch_turnover("2026-10-28", levels=levels)
    assert body["turnover_source"] == "sina"
    assert "空数据" in body[snapshot.MISSING_KEY][0]["error"]


def test_ths_full_market_level_skips_instead_of_using_the_index_reading():
    """同花顺只给指数换手率：全市场口径下必须放弃，不拿指数读数顶替。"""
    with pytest.raises(snapshot.TurnoverLevelSkipped) as caught:
        snapshot._turnover_ths()
    message = str(caught.value)
    assert "全市场" in message and "口径" in message
    assert "hexin-v" in message


def test_ths_payload_parser_reads_the_turnover_field():
    payload = (
        'quotebridge_v6_realhead_hs_600000_defer_last({"items":{"402":"33305838300.00",'
        '"13":"64727635.00","1968584":"0.194","5":"600000","name":"\u6d66\u53d1\u94f6\u884c"},'
        '"stop":0})'
    )
    items = snapshot._ths_items(payload)
    assert items["5"] == "600000"
    assert snapshot._number(items[snapshot.THS_TURNOVER_FIELD]) == 0.194


def test_ths_quote_marker_must_match_the_expected_exchange(monkeypatch):
    """裸六位入参也要按分段推出期望交易所：报价串带标记且对不上时判不一致。"""
    monkeypatch.setattr(snapshot.requests, "get", lambda *a, **k: _ThsResponse("sh000001", "0.91"))
    with pytest.raises(snapshot.DataUnavailable) as caught:
        snapshot._turnover_ths("000001")  # 分段口径下 000001 是深市个股
    assert "不一致" in str(caught.value)

    monkeypatch.setattr(snapshot.requests, "get", lambda *a, **k: _ThsResponse("sz000001", "0.87"))
    assert snapshot._turnover_ths("000001") == 0.87


def test_ths_quote_for_another_symbol_fails_the_level(monkeypatch):
    """报价串自带的代码与请求的不一致：这一级失败，不能把别的标的读数当这一只的。"""
    monkeypatch.setattr(snapshot.requests, "get", lambda *a, **k: _ThsResponse("601398", "0.31"))
    with pytest.raises(snapshot.DataUnavailable) as caught:
        snapshot._turnover_ths("600000.SH")
    assert "不一致" in str(caught.value)

    monkeypatch.setattr(snapshot.requests, "get", lambda *a, **k: _ThsResponse("600000", "0.194"))
    assert snapshot._turnover_ths("600000.SH") == 0.194

    monkeypatch.setattr(snapshot.requests, "get", lambda *a, **k: _ThsResponse("600000", "Infinity"))
    with pytest.raises(snapshot.DataUnavailable):
        snapshot._turnover_ths("600000.SH")


def test_ths_level_refuses_an_unclassifiable_symbol_exactly_like_the_tencent_level(monkeypatch):
    """判不出交易所时**不吞**：同花顺这一级与腾讯一级对同一代码的行为必须一致。

    吞掉 ``DataUnavailable`` 就等于把这层「同六位数字、不同交易所」的校验静默关掉，还会造成
    「同花顺这级读成 OK、到腾讯那级才抛错」的口径分裂。现在两级都在**发请求之前**报错，
    由降级链统一处理。
    """
    def _no_request(*args, **kwargs):
        raise AssertionError("判不出交易所时不该发出任何请求")

    monkeypatch.setattr(snapshot.requests, "get", _no_request)

    with pytest.raises(snapshot.DataUnavailable) as ths_caught:
        snapshot._turnover_ths("700001")  # 7 开头是申购配号段，三个所都取不到报价
    with pytest.raises(snapshot.DataUnavailable) as tencent_caught:
        snapshot._turnover_tencent("700001")

    ths_message, tencent_message = str(ths_caught.value), str(tencent_caught.value)
    assert "700001" in ths_message and "交易所" in ths_message
    assert "700001" in tencent_message and "沪深京" in tencent_message
    # 同花顺这一级把「哪只标的、判定不出哪个交易所」写进包装后的错误，腾讯的原始原因留在末尾
    assert "沪深京" in ths_message


def test_ths_parser_rejects_non_jsonp():
    with pytest.raises(snapshot.DataUnavailable):
        snapshot._ths_items("<html>502 Bad Gateway</html>")


def test_tencent_quote_parser_only_trusts_the_requested_symbol():
    """错配 / 批量响应里混进别的标的时，不能把它的换手率当成这一只的。"""
    def _quote(key, label, rate):
        fields = [""] * 50
        fields[1], fields[2], fields[38] = label, key[2:], rate
        return f'v_{key}="' + "~".join(fields) + '";'

    body = _quote("sz000001", "平安银行", "0.87") + _quote("sh000001", "上证指数", "0.91")
    assert snapshot._tencent_quote_rate(body, expect="sh000001") == 0.91
    assert snapshot._tencent_quote_rate(body, expect="sz000001") == 0.87
    assert snapshot._tencent_quote_rate(body, expect="sh600000") is None


def test_tencent_quote_parser_reads_turnover_at_the_documented_index():
    fields = [""] * 50
    fields[1], fields[2], fields[38] = "浦发银行", "600000", "0.19"
    text = 'v_sh600000="' + "~".join(fields) + '";'
    assert snapshot._tencent_quote_rate(text) == 0.19
    assert snapshot._tencent_quote_rate("v_sh600000=\"\";") is None
    fields[38] = "Infinity"  # 非有限值按「没有读数」处理，与其它几级的 _finite 同口径
    assert snapshot._tencent_quote_rate('v_sh600000="' + "~".join(fields) + '";') is None


def test_tencent_quote_fields_are_read_in_the_real_payload_layout():
    """真实报文第一段是 ``1`` 这个标志位：换手率就在第 38 段，不按「名称之后顺移」猜。"""
    fields = [""] * 88
    fields[0] = "1"  # 真实报文开头：市场 / 类型标志位
    fields[1], fields[2], fields[3] = "浦发银行", "600000", "9.85"
    fields[37], fields[38] = "63722", "0.19"  # 成交额（万元）、换手率（%）
    text = 'v_sh600000="' + "~".join(fields) + '";'
    assert snapshot._tencent_quote_rate(text, expect="sh600000") == 0.19

    # 同一组数字整体前移一段就读不到读数：位置是硬契约，不靠「第一段是名称」这类猜测
    shifted = [""] * 88
    shifted[0], shifted[1], shifted[2] = "浦发银行", "600000", "9.85"
    shifted[36], shifted[37] = "63722", "0.19"
    assert snapshot._tencent_quote_rate('v_sh600000="' + "~".join(shifted) + '";') is None


def test_symbol_normalisation_covers_suffix_and_prefix_forms():
    assert snapshot._plain_code("600000") == "600000"
    assert snapshot._plain_code("600000.SH") == "600000"
    assert snapshot._plain_code("sh600000") == "600000"
    assert snapshot._exchange_symbol("600000.SH") == "sh600000"
    assert snapshot._exchange_symbol("000001") == "sz000001"
    assert snapshot._exchange_symbol("920000") == "bj920000"
    with pytest.raises(snapshot.DataUnavailable):
        snapshot._exchange_symbol("60000")


def test_single_symbol_query_goes_through_the_same_chain():
    calls = []
    levels = _levels(
        ("ths", lambda symbol=None: calls.append(symbol) or 0.194),
        ("tencent", _ok(0.19, calls, "tencent")),
    )
    body = snapshot.fetch_turnover("2026-10-28", symbol="600000.SH", levels=levels)
    assert body["turnover_rate"] == 0.19
    assert body["turnover_source"] == "ths"
    assert calls == ["600000.SH"]


def test_sina_level_refuses_single_symbol_queries():
    with pytest.raises(snapshot.DataUnavailable):
        snapshot._turnover_sina("600000")


def test_snapshot_view_reports_the_level_that_produced_the_reading(activity_engine):
    body = snapshot.build(
        trade_date="2026-10-16",
        engine=activity_engine,
        fetchers={"turnover": lambda day, **_: {"turnover_rate": 3.15, "turnover_source": "tencent"}},
    )
    assert body["turnover"]["current"] == 3.15
    assert body["turnover"]["source"] == "tencent"
    stored = snapshot.load("2026-10-16", engine=activity_engine)
    assert stored["turnover_rate"] == 3.15
    assert "turnover_source" not in stored, "库表没有这一列：来源只随本次取数走，不新开列"


def test_degradation_note_reaches_the_endpoint_missing(activity_engine):
    calls = []
    levels = _levels(
        ("ths", _fail(ConnectionError("reset"), calls, "ths")),
        ("sina", _ok(3.16, calls, "sina")),
    )

    def _turnover(day, symbol=None, **_):
        return snapshot.fetch_turnover(day, symbol=symbol, levels=levels)

    body = snapshot.build(
        trade_date="2026-10-16",
        engine=activity_engine,
        fetchers={"turnover": _turnover},
    )
    note = [item for item in body["missing"] if item["step"] == "turnover"][0]
    assert note["item"] == "换手率降级"
    assert note["error"].endswith("已用新浪")
    assert body["turnover"]["source"] == "sina"
    # 换过源但三项都有读数：不算 partial，说明仍留在 missing 里供排障，提示语说「换了源」
    assert body["partial"] is False
    assert body["missing"] and body["message"].startswith("读数已由备用数据源接管")
    # 提示语要把失败原因摆出来，不能只重复一遍「换手率降级」这个项名
    assert "换手率降级：" not in body["message"]
    assert "ConnectionError" in body["message"]
    assert "已用新浪" in body["message"]


def test_single_symbol_sync_gets_its_5_day_average_without_looking_partial(activity_engine):
    """单只查询也要有 5 日均值：首次同步没有历史时按当日值算，不该报「5 日均值缺失」。"""
    def _turnover(day, symbol=None, **_):
        assert symbol == "600000.SH"
        return {"turnover_rate": 0.19, "turnover_source": "ths"}

    body = snapshot.build(
        trade_date="2026-10-16",
        symbol="600000.SH",
        engine=activity_engine,
        fetchers={"turnover": _turnover},
    )
    assert body["turnover"]["current"] == 0.19
    assert body["turnover"]["ma5"] == 0.19
    assert body["partial"] is False
    assert snapshot.load("2026-10-16", engine=activity_engine)["turnover_ma5"] == 0.19


def test_source_key_never_reaches_the_db_write(activity_engine):
    """``values`` 里带着来源键也不进库：落库按 FIELDS 投影，多出来的键不会变成绑参。"""
    stored = snapshot.record(
        trade_date="2026-10-16",
        values={"turnover_rate": 3.15, snapshot.TURNOVER_SOURCE_KEY: "tencent"},
        engine=activity_engine,
    )
    assert stored["turnover_rate"] == 3.15
    assert stored["turnover_ma5"] == 3.15
    assert snapshot.TURNOVER_SOURCE_KEY not in stored
    again = snapshot.load("2026-10-16", engine=activity_engine)
    assert again["turnover_rate"] == 3.15


def test_single_symbol_failure_does_not_pass_off_the_market_snapshot(activity_engine):
    """单只标的那一级全挂时，不能把库里那份全市场快照当成这只票的读数交出去。"""
    snapshot.record(
        trade_date="2026-10-16",
        values={"turnover_rate": 3.15, snapshot.TURNOVER_SOURCE_KEY: "tencent"},
        engine=activity_engine,
    )

    def _turnover(day, symbol=None, **_):
        raise snapshot.DataUnavailable("单只标的四级全挂")

    body = snapshot.build(
        trade_date="2026-10-16",
        symbol="600000.SH",
        engine=activity_engine,
        fetchers={"turnover": _turnover},
    )
    assert body["turnover"]["current"] is None
    assert body["stale"] is True
    assert body["partial"] is False
    assert body["message"] == snapshot.SYMBOL_MISSING
    # 库里那份全市场快照不动：单只查询既没覆盖它，也没拿它冒充
    assert snapshot.load("2026-10-16", engine=activity_engine)["turnover_rate"] == 3.15


def test_single_symbol_empty_view_keeps_every_failure_reason(activity_engine):
    """单只标的什么都没取到：失败原因一条都不许被过滤掉。"""

    def _turnover(day, symbol=None, **_):
        raise snapshot.DataUnavailable("单只标的四级全挂")

    body = snapshot.build(
        trade_date="2026-10-16",
        symbol="600000.SH",
        engine=activity_engine,
        fetchers={"turnover": _turnover},
    )
    assert body["message"] == snapshot.SYMBOL_MISSING
    assert body["errors"] == [{"step": "turnover", "error": "DataUnavailable"}]
    assert [item["item"] for item in body["missing"]] == ["取数失败"], "硬失败原因也要进 missing"
    assert body["partial"] is False, "整份回落不是部分成功"


def test_single_symbol_empty_view_does_not_swallow_a_soft_note(activity_engine):
    """防御性用例：即便这一支里出现软降级条目，也只能多一条说明，不能被静默吃掉。

    正常路径下软降级只在换手率出数时产生（那时 ``values`` 非空，走不到这一支），所以这条
    用例是用注入通道造出来的：它锁的是「不按调用方假设过滤掉原因」这个行为。
    """

    def _turnover(day, symbol=None, **_):
        return {
            snapshot.MISSING_KEY: [
                {"step": "turnover", "item": snapshot.TURNOVER_DEGRADED, "error": "已用新浪"}
            ]
        }

    body = snapshot.build(
        trade_date="2026-10-16",
        symbol="600000.SH",
        engine=activity_engine,
        fetchers={"turnover": _turnover},
    )
    assert [item["item"] for item in body["missing"]] == [snapshot.TURNOVER_DEGRADED]
    assert body["partial"] is False
    assert body["message"] == snapshot.SYMBOL_MISSING


def test_empty_view_leaves_the_turnover_source_blank():
    assert snapshot.empty_view("无快照")["turnover"]["source"] == ""
    assert snapshot.view_for({"trade_date": "2026-10-16"})["turnover"]["source"] == ""

def test_duplicate_pages_are_counted_once(monkeypatch):
    """同一只股票重复出现只算一次，否则分页重叠会把全市场均值带偏。"""
    monkeypatch.setattr(snapshot, "TURNOVER_MIN_UNIVERSE", 1)
    rows = [{"code": "sh600000", "hsl": "2"}, {"code": "sh600000", "hsl": "4"}, {"code": "sh600001", "hsl": "6"}]
    assert sorted(snapshot._distinct_rates(rows, "code", "hsl", "腾讯排行榜")) == [4.0, 6.0]


def test_empty_rows_say_there_was_no_quote_at_all():
    """空表与「有行但都没这个字段」是两种原因：空表要报「一行行情都没有」。"""
    with pytest.raises(snapshot.DataUnavailable) as caught:
        snapshot._distinct_rates([], "code", "hsl", "腾讯排行榜")
    assert "一行行情都没有" in str(caught.value)


def test_partial_universe_is_rejected_as_a_sample():
    rows = [{"code": f"sh60000{index}", "hsl": "2"} for index in range(3)]
    with pytest.raises(snapshot.DataUnavailable) as caught:
        snapshot._distinct_rates(rows, "code", "hsl", "腾讯排行榜")
    assert str(snapshot.TURNOVER_MIN_UNIVERSE) in str(caught.value)


def test_long_failure_reason_is_trimmed_in_the_note():
    calls = []
    levels = _levels(
        ("ths", _fail(ConnectionError("x" * 900), calls, "ths")),
        ("sina", _ok(3.16, calls, "sina")),
    )
    body = snapshot.fetch_turnover("2026-10-28", levels=levels)
    note = body[snapshot.MISSING_KEY][0]
    assert len(note["error"]) < snapshot.TURNOVER_NOTE_MAX + 20
    assert note["error"].endswith("已用新浪")


def test_level_implementations_return_the_market_mean(monkeypatch):
    """腾讯 / 新浪两级真实实现的出口必须是均值而不是明细，否则链上会被当成脏值降级。"""
    monkeypatch.setattr(snapshot, "TURNOVER_MIN_UNIVERSE", 2)
    monkeypatch.setattr(
        snapshot,
        "_tencent_page",
        lambda offset: {
            "total": 2,
            "rank_list": [{"code": "sh600000", "hsl": "2"}, {"code": "sz000001", "hsl": "4"}],
        },
    )
    assert snapshot._turnover_tencent() == 3.0
    monkeypatch.setattr(
        snapshot,
        "_sina_page",
        lambda page: (
            [{"symbol": "sh600000", "turnoverratio": 2}, {"symbol": "sz000001", "turnoverratio": "4"}]
            if page == 1
            else []
        ),
    )
    assert snapshot._turnover_sina() == 3.0


@pytest.mark.parametrize(
    "exc",
    [AttributeError("items 结构变了"), KeyError("turnoverratio"), TypeError("_rate_key 只认 str"), IndexError(38)],
)
def test_programming_errors_are_not_swallowed_as_a_downgrade(exc):
    """列名 / 结构改名这类编程错误必须冒泡，不能被降级链当成「这一级没数」。

    降级族只收 IO 与解析异常（``DEGRADABLE_ERRORS``）：类型 / 键名 / 下标这类错误一旦被当成
    降级，真实的结构改名会被「换一级就好了」掩盖过去。
    """
    calls = []
    levels = _levels(
        ("ths", _fail(exc, calls, "ths")),
        ("sina", _ok(3.16, calls, "sina")),
    )
    with pytest.raises(type(exc)):
        snapshot.fetch_turnover("2026-10-28", levels=levels)
    assert calls == ["ths"]


def test_symbol_is_not_interpolated_into_the_url_without_validation():
    with pytest.raises(snapshot.DataUnavailable):
        snapshot._turnover_ths("../../etc/passwd")
    with pytest.raises(snapshot.DataUnavailable):
        snapshot._six_digits("60000")
    assert snapshot._six_digits("600000.SH.extra") == "600000"


def test_tencent_paging_is_capped_when_total_is_absurd(monkeypatch):
    """``total`` 来自对端：异常大的 total 只能翻到上限页，并且因为凑不满而整级失败。"""
    monkeypatch.setattr(snapshot, "TENCENT_MAX_PAGES", 2)
    offsets = []

    def _page(offset):
        offsets.append(offset)
        return {"total": 10**6, "rank_list": [{"code": f"sh{offset:06d}", "hsl": "2"}]}

    monkeypatch.setattr(snapshot, "_tencent_page", _page)
    with pytest.raises(snapshot.DataUnavailable) as caught:
        snapshot._turnover_tencent()
    assert offsets == [0], "离谱大的 total 连页都不翻，只问首屏就判取不满"
    assert "1000000" in str(caught.value)


def test_tencent_missing_total_is_rejected(monkeypatch):
    """没有 total 就无法确认取满全市场：按抽样口径拒绝，不拿手里那点行数出数。"""
    monkeypatch.setattr(snapshot, "TURNOVER_MIN_UNIVERSE", 1)
    monkeypatch.setattr(
        snapshot, "_tencent_page", lambda offset: {"total": "abc", "rank_list": [{"code": "sh600000", "hsl": "2"}]}
    )
    with pytest.raises(snapshot.DataUnavailable) as caught:
        snapshot._turnover_tencent()
    assert "total" in str(caught.value)


def test_eastmoney_level_uses_the_same_universe_floor_and_dedupe(monkeypatch):
    monkeypatch.setattr(snapshot, "TURNOVER_MIN_UNIVERSE", 2)
    frame = pd.DataFrame({"代码": ["600000", "600000", "000001"], "换手率": [2.0, 4.0, 6.0]})
    monkeypatch.setattr(snapshot, "_akshare_call", lambda method, **_: frame)
    assert snapshot._turnover_eastmoney() == 5.0
    part = pd.DataFrame({"代码": ["600000"], "换手率": [2.0]})
    monkeypatch.setattr(snapshot, "_akshare_call", lambda method, **_: part)
    with pytest.raises(snapshot.DataUnavailable):
        snapshot._turnover_eastmoney()


def test_akshare_call_translates_a_vanished_interface_into_a_downgrade(monkeypatch):
    """接口检查与真正调用之间 provider 被换掉：不能冒出 AttributeError 把整组打死。"""

    class _Bare:
        pass

    monkeypatch.setattr(snapshot, "_akshare", lambda: _Bare())
    with pytest.raises(snapshot.DataUnavailable) as caught:
        snapshot._akshare_call("stock_zh_a_spot_em")
    assert "stock_zh_a_spot_em" in str(caught.value)


def test_partial_judgement_only_excuses_the_turnover_step():
    """软降级只对换手率这一组免 partial：别的组若用了同名条目，缺读数照样要算。"""
    gaps = [
        {"step": "turnover", "item": "换手率降级", "error": "已用腾讯"},
        {"step": "margin", "item": "换手率降级", "error": "别的组同名条目"},
        {"item": "换手率降级", "error": "没有 step 的软降级"},
    ]
    left = [gap.get("step") for gap in snapshot._short_of_reading(gaps)]
    assert left == ["margin"]


def test_eastmoney_partial_snapshot_is_a_sample_not_a_market_mean(monkeypatch):
    """家数不足全市场下限的快照只是抽样：这一级判失败、退下一级，不能直接平均。

    家数下限是各级共用的口径判据（不只管翻页的两个 HTTP 源）：一次批量快照若被截断 / 过滤，
    它给出的就是抽样均值，伪装成「全市场」比降级更糟。
    """
    part = pd.DataFrame(
        {"代码": [f"{600000 + index}" for index in range(300)], "换手率": [2.0] * 300}
    )
    monkeypatch.setattr(snapshot, "_akshare_call", lambda method, **_: part)
    with pytest.raises(snapshot.DataUnavailable) as caught:
        snapshot._turnover_eastmoney()
    assert str(snapshot.TURNOVER_MIN_UNIVERSE) in str(caught.value)

    calls = []
    levels = _levels(
        ("eastmoney", lambda symbol=None: snapshot._turnover_eastmoney()),
        ("tencent", _ok(3.15, calls, "tencent")),
    )
    body = snapshot.fetch_turnover("2026-10-28", levels=levels)
    assert body["turnover_source"] == "tencent"
    assert "全市场" in body[snapshot.MISSING_KEY][0]["error"]


def test_sina_short_page_is_confirmed_by_the_next_empty_page(monkeypatch):
    """短页只是「可能到底」：要再问一页、拿到空页才算尾部（空页仍是尾部判据）。"""
    monkeypatch.setattr(snapshot, "TURNOVER_MIN_UNIVERSE", 2)
    seen: list[int] = []

    def _page(page):
        seen.append(page)
        if page == 1:
            return [{"symbol": "sh600000", "turnoverratio": 2}, {"symbol": "sz000001", "turnoverratio": 4}]
        return []

    monkeypatch.setattr(snapshot, "_sina_page", _page)
    assert snapshot._turnover_sina() == 3.0
    assert seen == [1, 2], "短页后必须再问一页，空页才算确认到底"


def test_sina_short_page_midstream_is_not_the_end_of_the_list(monkeypatch):
    """第 3 页只回 20 行、第 4 页还有数据：那一页被截断 / 限流了，不能当完整全市场。

    旧实现在「不满一页」处直接置 ``truncated=False`` 收工，于是 ``SINA_MAX_PAGES`` 守卫永远
    触发不了，只剩 ``_distinct_rates`` 的家数下限兜底 —— 家数够多时缺一块的均值照样出数。
    """
    monkeypatch.setattr(snapshot, "TURNOVER_MIN_UNIVERSE", 2)
    asked: list[int] = []

    def _full(page: int) -> list[dict]:
        base = 600000 + page * snapshot.SINA_PAGE_SIZE
        return [{"symbol": f"sh{base + index}", "turnoverratio": 2} for index in range(snapshot.SINA_PAGE_SIZE)]

    def _page(page):
        asked.append(page)
        if page < 3:
            return _full(page)
        if page == 3:
            return [{"symbol": f"sh{700000 + index}", "turnoverratio": 2} for index in range(20)]
        if page == 4:
            return _full(page)
        return []

    monkeypatch.setattr(snapshot, "_sina_page", _page)
    with pytest.raises(snapshot.DataUnavailable) as caught:
        snapshot._turnover_sina()
    assert "分页不连续" in str(caught.value)
    assert asked == [1, 2, 3, 4], "短页之后的那一页必须真的问过，不能凭空断尾"


def test_http_error_from_a_level_degrades_to_the_next_one():
    """4xx / 5xx 只该退一级：HTTPError 要落在 DEGRADABLE_ERRORS 里，不能把整组判死。"""
    calls = []
    levels = _levels(
        ("ths", _fail(requests.exceptions.HTTPError("401 Client Error"), calls, "ths")),
        ("sina", _ok(3.16, calls, "sina")),
    )
    assert issubclass(requests.exceptions.HTTPError, snapshot.DEGRADABLE_ERRORS)
    body = snapshot.fetch_turnover("2026-10-28", levels=levels)
    assert body["turnover_source"] == "sina"


def test_sina_repeated_page_fails_instead_of_truncating(monkeypatch):
    """分页没前进时后面的页是未知的：整级失败，不交半份全市场。"""
    monkeypatch.setattr(snapshot, "TURNOVER_MIN_UNIVERSE", 2)
    page_one = [
        {"symbol": f"sh{600000 + index}", "turnoverratio": 2} for index in range(snapshot.SINA_PAGE_SIZE)
    ]
    asked: list[int] = []

    def _page(page):
        asked.append(page)
        return page_one

    monkeypatch.setattr(snapshot, "_sina_page", _page)
    with pytest.raises(snapshot.DataUnavailable) as caught:
        snapshot._turnover_sina()
    assert "重复" in str(caught.value)
    assert asked == [1, 2]


def test_sina_repeated_page_in_another_spelling_is_still_a_repeat(monkeypatch):
    """同一页换了大小写再给一次：去重键与均值那边同一把，照样判「分页没有前进」。"""
    monkeypatch.setattr(snapshot, "TURNOVER_MIN_UNIVERSE", 1)
    full = [
        {"symbol": f"sh{600000 + index}", "turnoverratio": 2} for index in range(snapshot.SINA_PAGE_SIZE)
    ]
    asked: list[int] = []

    def _page(page):
        asked.append(page)
        if page == 1:
            return [dict(row) for row in full]
        return [{"symbol": row["symbol"].upper(), "turnoverratio": 2} for row in full]

    monkeypatch.setattr(snapshot, "_sina_page", _page)
    with pytest.raises(snapshot.DataUnavailable) as caught:
        snapshot._turnover_sina()
    assert "分页没有前进" in str(caught.value)
    assert asked == [1, 2]


def test_sina_page_key_is_the_six_digit_code_only(monkeypatch):
    """分页判重只看六位代码：同一只在一页有名称、另一页没名称，必须认成重复，不算两只。

    名称留给 ``_distinct_rates`` 那一层（同号不同所才需要它）：新浪 ``node=hs_a`` 只覆盖 A 股，
    六位代码在源内已唯一，名称进分页键只会多一个失败模式 —— 同一只票一页带名称、一页不带，
    分页说「这是新的」而均值那边说「这是同一只」，两层对同一只的结论就不一致了。
    """
    monkeypatch.setattr(snapshot, "TURNOVER_MIN_UNIVERSE", 1)
    monkeypatch.setattr(snapshot, "SINA_PAGE_SIZE", 2)
    monkeypatch.setattr(snapshot, "SINA_MAX_PAGES", 4)
    page_one = [
        {"symbol": "600000", "name": "浦发银行", "turnoverratio": 2},
        {"symbol": "600001", "name": "邯郸钢铁", "turnoverratio": 4},
    ]
    asked: list[int] = []

    def _repeat_without_names(page):
        asked.append(page)
        if page == 1:
            return [dict(row) for row in page_one]
        if page == 2:  # 同一页再来一次，这次一行名称都没有
            return [{"symbol": row["symbol"], "turnoverratio": 8} for row in page_one]
        return []

    monkeypatch.setattr(snapshot, "_sina_page", _repeat_without_names)
    with pytest.raises(snapshot.DataUnavailable) as caught:
        snapshot._turnover_sina()
    assert "分页没有前进" in str(caught.value), "名称的有无不能改变「这一页是重复」的结论"
    assert asked == [1, 2]

    # 部分重叠：重复那只只算一次，均值按去重后的家数算，读数取带名称那一行
    def _partial_overlap(page):
        if page == 1:
            return [dict(row) for row in page_one]
        if page == 2:
            return [{"symbol": "600000", "turnoverratio": 8}, {"symbol": "600002", "turnoverratio": 6}]
        return []

    monkeypatch.setattr(snapshot, "_sina_page", _partial_overlap)
    rates = snapshot._turnover_sina()
    assert float(rates) == pytest.approx((2 + 4 + 6) / 3), "600000 只算一次，读数取带名称那一行"
    assert rates.name_basis is False and "600002" in rates.note, "名称缺失仍要留痕"


def test_tencent_text_decoding_falls_back_to_gbk():
    assert snapshot._tencent_text("浦发银行".encode("gbk")) == "浦发银行"
    assert snapshot._tencent_text(b"v_sh600000=1~2") == "v_sh600000=1~2"


class _FakeResponse:
    """替身响应：只实现降级链用到的方法，用来喂异常响应体。"""

    def __init__(self, payload):
        self._payload = payload

    def raise_for_status(self):
        return None

    def json(self):
        return self._payload


def test_sina_non_list_body_is_an_error_not_the_end_of_the_list(monkeypatch):
    """200 + 非数组（限流 / 错误信封）不能被当成「翻到尾了」。"""
    monkeypatch.setattr(snapshot.requests, "get", lambda *a, **k: _FakeResponse({"error": "rate limit"}))
    with pytest.raises(snapshot.DataUnavailable):
        snapshot._sina_page(1)

    class _HtmlResponse:
        def raise_for_status(self):
            return None

        def json(self):
            raise ValueError("Expecting value: line 1 column 1 (char 0)")

    monkeypatch.setattr(snapshot.requests, "get", lambda *a, **k: _HtmlResponse())
    with pytest.raises(snapshot.DataUnavailable) as caught:
        snapshot._sina_page(1)
    assert "非 JSON" in str(caught.value)

    monkeypatch.setattr(snapshot.requests, "get", lambda *a, **k: _FakeResponse([]))
    assert snapshot._sina_page(1) == []


def test_tencent_rank_payload_structure_is_checked(monkeypatch):
    monkeypatch.setattr(snapshot, "_tencent_page", lambda offset: {"rank_list": None, "total": 10})
    with pytest.raises(snapshot.DataUnavailable):
        snapshot._turnover_tencent()
    monkeypatch.setattr(snapshot, "_tencent_page", lambda offset: [{"code": "sh600000"}])
    with pytest.raises(snapshot.DataUnavailable):
        snapshot._turnover_tencent()


def test_exchange_prefix_covers_star_market_funds_and_b_shares():
    assert snapshot._exchange_symbol("688111") == "sh688111"
    assert snapshot._exchange_symbol("510300") == "sh510300"
    assert snapshot._exchange_symbol("900901") == "sh900901"
    assert snapshot._exchange_symbol("300750") == "sz300750"
    assert snapshot._exchange_symbol("200002") == "sz200002"
    assert snapshot._exchange_symbol("430047") == "bj430047"


def test_exchange_segments_cover_every_board_that_really_exists():
    """分段按**实测的真实段位**判，不按「枚举到哪儿算哪儿」。

    北交所现段是 920xxx（北交所名单 353 只全部是 920xxx），8/4 首位是北交所与股转系统段 ——
    实测 43/83/87 的存量代码仍在报价（430047 诺思兰德、830799 艾融软件、870199 倍益康），
    所以这四类前缀（外加 82xxxx / 89xxxx 这两个同属 8 首位的段）一律判北交所，不再落进 ``raise``。
    820001 / 880001 / 890001 这三个号本身实测在沪深京三个前缀下都没有报价（不是真实代码），
    段位判定不管「这个号存不存在」：段位归北交所，真伪交给报价串那一层判。
    """
    for code in ("430047", "830799", "870199", "880001", "820001", "890001", "920000"):
        assert snapshot._exchange_symbol(code) == f"bj{code}"

    # 判不出来的段（7 开头是申购配号段，三个所都没有报价）必须报错，不许静默猜一个交易所
    for code in ("700001", "140001", "210001"):
        with pytest.raises(snapshot.DataUnavailable) as caught:
            snapshot._exchange_symbol(code)
        assert "沪深京" in str(caught.value)


def test_exchange_segment_table_is_one_copy_shared_with_the_picker_source():
    """分段表是单一真源：换手率链与选股现价表引用同一个常量、同一个函数。"""
    from fusion.picker import sources as picker_sources

    # 同一个函数对象：换手率链没有另抄一份分段表，改口径只可能改一处
    assert snapshot.exchange_marker_for is picker_sources.exchange_marker_for
    for code in (
        "600000",
        "688111",
        "510300",
        "900901",
        "204001",
        "000001",
        "300750",
        "200011",
        "159915",
        "113050",
        "430047",
        "830799",
        "920000",
    ):
        assert snapshot._exchange_symbol(code) == picker_sources._tencent_symbol(code)

    # 同一条表外代码：换手率链报错交给降级链，选股通道跳过这只票 —— 两个调用方各自的既定语义
    with pytest.raises(snapshot.DataUnavailable):
        snapshot._exchange_symbol("700001")
    assert picker_sources._tencent_symbol("700001") is None


def test_tencent_duplicates_do_not_fail_the_level_but_are_counted_once(monkeypatch):
    """跨页重复是价格排序翻页的常态：不算「少取」，但均值仍按去重后的代码算。

    完整性改按「收到的行数」对 ``total`` 核（页数取整后行数正好等于 total），去重只负责
    均值不被重复行带偏：旧口径拿「去重后的代码数 < total」判少取，任何一只票跨页重复都会
    把整级判失败。
    """
    monkeypatch.setattr(snapshot, "TURNOVER_MIN_UNIVERSE", 2)
    repeated = {
        "total": 3,
        "rank_list": [
            {"code": "sh600000", "hsl": "2"},
            {"code": "sz000001", "hsl": "4"},
            {"code": "sh600000", "hsl": "2"},
        ],
    }
    monkeypatch.setattr(snapshot, "_tencent_page", lambda offset: repeated)
    assert snapshot._turnover_tencent() == 3.0  # (2 + 4) / 2：重复行只算一次


def test_tencent_rows_short_of_total_are_a_sample(monkeypatch):
    """页数取整后收到的行数少于对端声明的 total：有页被限流成短页，按抽样口径拒绝。"""
    monkeypatch.setattr(snapshot, "TENCENT_RANK_PAGE", 2)
    monkeypatch.setattr(snapshot, "TENCENT_MAX_PAGES", 5)
    monkeypatch.setattr(snapshot, "TURNOVER_MIN_UNIVERSE", 1)

    def _page(offset):
        if offset == 0:
            return {
                "total": 6,
                "rank_list": [{"code": "sh600000", "hsl": "2"}, {"code": "sz000001", "hsl": "4"}],
            }
        if offset == 2:
            return {
                "total": 6,
                "rank_list": [{"code": "sh600002", "hsl": "6"}, {"code": "sh600003", "hsl": "8"}],
            }
        return {"total": 6, "rank_list": [{"code": "sh600004", "hsl": "2"}]}  # 最后一页少一行

    monkeypatch.setattr(snapshot, "_tencent_page", _page)
    with pytest.raises(snapshot.DataUnavailable) as caught:
        snapshot._turnover_tencent()
    assert "1/2" in str(caught.value), "短页按 offset 逐页核，报出这一页少了几行"


def _rank_page(total, offset, rows=None, page_size=None):
    """按 offset 造一页腾讯排行榜报文：默认给满「这个 offset 本该有的行数」。"""
    page_size = page_size or snapshot.TENCENT_RANK_PAGE
    count = min(page_size, total - offset) if rows is None else rows
    return {
        "total": total,
        "rank_list": [
            {"code": f"sh{600000 + offset + index:06d}", "hsl": "2"} for index in range(count)
        ],
    }


def test_tencent_last_page_truncated_is_rejected_with_its_offset(monkeypatch):
    """末页少行也是不齐：``total=5576`` 的末页只回一半，不能当「到底了」放过去。

    完整性按每个 offset 该得的行数核，末页也一样 —— 这一条直接跑真实实现，不改判据。
    """
    total = 5576
    page_size = snapshot.TENCENT_RANK_PAGE
    last_offset = (total - 1) // page_size * page_size
    want = total - last_offset
    assert 0 < want < page_size, "前提：末页不是整页（否则这条用例测不到截断）"

    def _page(offset):
        rows = want // 2 if offset == last_offset else None
        return _rank_page(total, offset, rows=rows)

    monkeypatch.setattr(snapshot, "_tencent_page", _page)
    with pytest.raises(snapshot.DataUnavailable) as caught:
        snapshot._turnover_tencent()
    message = str(caught.value)
    assert f"offset={last_offset}" in message, "要报出是哪一页少了行"
    assert f"{want // 2}/{want}" in message, "要报出这一页只回了几行 / 该有几行"


def test_tencent_middle_page_truncated_is_rejected_with_its_offset(monkeypatch):
    """中间页只回 50 行同样判失败：短页不是只有末页才有，后面再翻也补不回来。"""
    total = 5576
    page_size = snapshot.TENCENT_RANK_PAGE
    middle = 2000
    assert middle % page_size == 0 and middle < total, "前提：中间页的 offset 落在页边界上"

    def _page(offset):
        return _rank_page(total, offset, rows=50 if offset == middle else None)

    monkeypatch.setattr(snapshot, "_tencent_page", _page)
    with pytest.raises(snapshot.DataUnavailable) as caught:
        snapshot._turnover_tencent()
    message = str(caught.value)
    assert f"offset={middle}" in message
    assert f"50/{page_size}" in message


def test_tencent_page_repeating_the_previous_page_fails_the_level(monkeypatch):
    """整页都是前面出现过的代码：分页没有前进，当场判失败，不留给家数下限兜。"""
    page_size = snapshot.TENCENT_RANK_PAGE
    total = page_size * 2
    first = _rank_page(total, 0)["rank_list"]

    def _page(offset):
        # 第 1 页与第 2 页一模一样：分页卡在同一个位置
        return {"total": total, "rank_list": list(first)}

    monkeypatch.setattr(snapshot, "_tencent_page", _page)
    with pytest.raises(snapshot.DataUnavailable) as caught:
        snapshot._turnover_tencent()
    message = str(caught.value)
    assert f"offset={page_size}" in message
    assert "分页没有前进" in message


def test_tencent_partial_overlap_between_pages_is_a_full_market(monkeypatch):
    """零星跨页重复是价格排序翻页的常态：只去重，不判失败，均值按去重后的代码算。"""
    monkeypatch.setattr(snapshot, "TURNOVER_MIN_UNIVERSE", 2)
    page_size = snapshot.TENCENT_RANK_PAGE
    total = page_size + 10
    first = [{"code": f"sh{600000 + index:06d}", "hsl": "2"} for index in range(page_size)]
    tail = [
        # 前 5 行是上一页出现过的代码（翻页期间价格变动导致的重叠），后 5 行是新的
        *[{"code": f"sh{600000 + index:06d}", "hsl": "2"} for index in range(5)],
        *[{"code": f"sh{600000 + page_size + index:06d}", "hsl": "4"} for index in range(5)],
    ]

    def _page(offset):
        return {"total": total, "rank_list": list(first if offset == 0 else tail)}

    monkeypatch.setattr(snapshot, "_tencent_page", _page)
    assert snapshot._turnover_tencent() == pytest.approx((page_size * 2 + 5 * 4) / (page_size + 5))


def test_tencent_short_first_page_fails_before_paging(monkeypatch):
    """首屏就短了（限流 / 抖动）：不能白翻后面几十页再降级，先判这一级失败。"""
    monkeypatch.setattr(snapshot, "TENCENT_RANK_PAGE", 3)
    monkeypatch.setattr(snapshot, "TENCENT_MAX_PAGES", 5)
    asked: list[int] = []

    def _page(offset):
        asked.append(offset)
        if offset == 0:
            return {"total": 9, "rank_list": [{"code": "sh600000", "hsl": "2"}]}
        return {"total": 9, "rank_list": [{"code": f"sh{600000 + index}", "hsl": "2"} for index in range(3)]}

    monkeypatch.setattr(snapshot, "_tencent_page", _page)
    with pytest.raises(snapshot.DataUnavailable) as caught:
        snapshot._turnover_tencent()
    assert "首屏" in str(caught.value)
    assert asked == [0], "首屏不足就不能继续翻页"


def test_degradation_note_keeps_every_level_in_order_when_reasons_are_long():
    """四条长原因也要按链序看得见：单条截断，整条说明另有上限。"""
    calls = []
    levels = _levels(
        ("ths", _fail(ConnectionError("同花顺" + "x" * 300), calls, "ths")),
        ("eastmoney", _fail(ConnectionError("东方财富" + "y" * 300), calls, "eastmoney")),
        ("tencent", _fail(ConnectionError("腾讯" + "z" * 300), calls, "tencent")),
        ("sina", _ok(3.16, calls, "sina")),
    )
    body = snapshot.fetch_turnover("2026-10-28", levels=levels)
    note = body[snapshot.MISSING_KEY][0]["error"]
    assert len(note) <= snapshot.TURNOVER_NOTE_MAX + 20
    for label in ("同花顺", "东方财富", "腾讯"):
        assert label in note
    assert note.endswith("已用新浪")


def test_tencent_rows_that_are_not_objects_are_a_structure_error(monkeypatch):
    monkeypatch.setattr(snapshot, "_tencent_page", lambda offset: {"total": 1, "rank_list": ["sh600000"]})
    with pytest.raises(snapshot.DataUnavailable) as caught:
        snapshot._turnover_tencent()
    assert "行情对象" in str(caught.value)


def test_sina_cap_page_is_confirmed_by_one_more_page(monkeypatch):
    """上限页也照样确认：上限管的是取数页数，确认页只是问一句有没有下一页。"""
    monkeypatch.setattr(snapshot, "TURNOVER_MIN_UNIVERSE", 1)
    monkeypatch.setattr(snapshot, "SINA_MAX_PAGES", 2)
    asked: list[int] = []

    def _page(page):
        asked.append(page)
        base = 600000 + page * snapshot.SINA_PAGE_SIZE
        if page == 2:  # 上限页只回 5 行，下一页确实空了：这就是完整全市场
            return [{"symbol": f"sh{base + index}", "turnoverratio": 2} for index in range(5)]
        if page == 1:
            return [{"symbol": f"sh{base + index}", "turnoverratio": 2} for index in range(snapshot.SINA_PAGE_SIZE)]
        return []

    monkeypatch.setattr(snapshot, "_sina_page", _page)
    assert snapshot._turnover_sina() == 2.0
    assert asked == [1, 2, 3], "上限页之后仍要问一次空页来确认到底"


def test_sina_cap_page_with_data_after_it_is_still_rejected(monkeypatch):
    """上限页不满一页、下一页却还有数据：分页不连续，照旧不交数。"""
    monkeypatch.setattr(snapshot, "TURNOVER_MIN_UNIVERSE", 1)
    monkeypatch.setattr(snapshot, "SINA_MAX_PAGES", 2)
    asked: list[int] = []

    def _page(page):
        asked.append(page)
        base = 600000 + page * snapshot.SINA_PAGE_SIZE
        rows = snapshot.SINA_PAGE_SIZE if page == 1 else 5
        return [{"symbol": f"sh{base + index}", "turnoverratio": 2} for index in range(rows)]

    monkeypatch.setattr(snapshot, "_sina_page", _page)
    with pytest.raises(snapshot.DataUnavailable) as caught:
        snapshot._turnover_sina()
    assert "分页不连续" in str(caught.value)
    assert asked == [1, 2, 3]


def test_sina_exact_multiple_of_the_page_size_is_complete(monkeypatch):
    """家数是页长整数倍（例 5000 = 50 页整）：第 51 页的空页就是「到底」的证据，不该判死。"""
    asked: list[int] = []

    def _page(page):
        asked.append(page)
        base = 600000 + page * snapshot.SINA_PAGE_SIZE
        rows = snapshot.SINA_PAGE_SIZE if page <= 50 else 0
        return [{"symbol": f"sh{base + index}", "turnoverratio": 2} for index in range(rows)]

    monkeypatch.setattr(snapshot, "_sina_page", _page)
    assert snapshot._turnover_sina() == 2.0
    assert asked == list(range(1, 52)), "满页之后仍要问一页空页来确认到底"


def test_sina_market_that_exactly_fills_the_cap_is_complete(monkeypatch):
    """市场正好装在上限页里（2 页 × 100 行）：上限页之后那次空页确认它是完整的。"""
    monkeypatch.setattr(snapshot, "TURNOVER_MIN_UNIVERSE", 1)
    monkeypatch.setattr(snapshot, "SINA_MAX_PAGES", 2)
    asked: list[int] = []

    def _page(page):
        asked.append(page)
        if page == 3:
            return []
        base = 600000 + page * snapshot.SINA_PAGE_SIZE
        return [
            {"symbol": f"sh{base + index}", "turnoverratio": 2} for index in range(snapshot.SINA_PAGE_SIZE)
        ]

    monkeypatch.setattr(snapshot, "_sina_page", _page)
    assert snapshot._turnover_sina() == 2.0
    assert asked == [1, 2, 3]


def test_sina_market_one_row_beyond_the_cap_is_rejected(monkeypatch):
    """上限页之后还有数据（哪怕一行）：市场比上限大，按取不完拒绝，不拿前 2 页凑数。"""
    monkeypatch.setattr(snapshot, "TURNOVER_MIN_UNIVERSE", 1)
    monkeypatch.setattr(snapshot, "SINA_MAX_PAGES", 2)
    asked: list[int] = []

    def _page(page):
        asked.append(page)
        base = 600000 + page * snapshot.SINA_PAGE_SIZE
        rows = 1 if page == 3 else snapshot.SINA_PAGE_SIZE
        return [{"symbol": f"sh{base + index}", "turnoverratio": 2} for index in range(rows)]

    monkeypatch.setattr(snapshot, "_sina_page", _page)
    with pytest.raises(snapshot.DataUnavailable) as caught:
        snapshot._turnover_sina()
    assert "上限" in str(caught.value)
    assert asked == [1, 2, 3]


def test_sina_paging_hitting_the_cap_is_rejected_as_a_sample(monkeypatch):
    """撞到翻页上限时列表还没完：不能把「取到上限为止」当全市场。"""
    monkeypatch.setattr(snapshot, "TURNOVER_MIN_UNIVERSE", 1)
    monkeypatch.setattr(snapshot, "SINA_MAX_PAGES", 2)
    counter = {"n": 0}

    def _page(page):
        counter["n"] += 1
        base = 600000 + counter["n"] * snapshot.SINA_PAGE_SIZE
        return [{"symbol": f"sh{base + index}", "turnoverratio": 2} for index in range(snapshot.SINA_PAGE_SIZE)]

    monkeypatch.setattr(snapshot, "_sina_page", _page)
    with pytest.raises(snapshot.DataUnavailable) as caught:
        snapshot._turnover_sina()
    assert "上限" in str(caught.value)


def test_tencent_codeless_page_is_reported_as_a_structure_error_not_as_a_repeat(monkeypatch):
    """中间页整页没有代码：当场报「没有代码」并点名 offset，不能被重复页判据抢走原因。"""
    monkeypatch.setattr(snapshot, "TENCENT_RANK_PAGE", 2)
    monkeypatch.setattr(snapshot, "TENCENT_MAX_PAGES", 5)
    asked: list[int] = []

    def _page(offset):
        asked.append(offset)
        if offset == 0:
            return {"total": 4, "rank_list": [{"code": "sh600000", "hsl": "2"}, {"code": "sh600001", "hsl": "2"}]}
        return {"total": 4, "rank_list": [{"code": "", "hsl": "2"}, {"hsl": "2"}]}

    monkeypatch.setattr(snapshot, "_tencent_page", _page)
    with pytest.raises(snapshot.DataUnavailable) as caught:
        snapshot._turnover_tencent()
    message = str(caught.value)
    assert "没有代码" in message
    assert "offset=2" in message
    assert "分页没有前进" not in message
    assert asked == [0, 2], "整页没有代码当场判失败，不再往后翻"


def test_tencent_page_of_unreadable_codes_is_a_structure_error_not_a_repeat(monkeypatch):
    """整页代码都认不出六位：报「不可读」，不是「分页没有前进」。

    旧口径让「不可读」与「没有代码」共用空串，第一行之后的不可读行全被当成前页出现过的代码，
    整页不可读就被归因成「分页卡住了」—— 报错方向错，排查的人会去找对端分页而不是数据形态。
    """
    monkeypatch.setattr(snapshot, "TENCENT_RANK_PAGE", 2)
    monkeypatch.setattr(snapshot, "TENCENT_MAX_PAGES", 5)
    asked: list[int] = []

    def _page(offset):
        asked.append(offset)
        if offset == 0:
            return {
                "total": 4,
                "rank_list": [{"code": "sh600000", "hsl": "2"}, {"code": "sh600001", "hsl": "2"}],
            }
        return {"total": 4, "rank_list": [{"code": "6000001", "hsl": "2"}, {"code": "600001X", "hsl": "2"}]}

    monkeypatch.setattr(snapshot, "_tencent_page", _page)
    with pytest.raises(snapshot.DataUnavailable) as caught:
        snapshot._turnover_tencent()
    message = str(caught.value)
    assert "认不出六位" in message and "offset=2" in message
    assert "分页没有前进" not in message
    assert asked == [0, 2], "整页不可读当场判失败，不继续翻页"


def test_tencent_first_page_of_unreadable_codes_is_a_structure_error(monkeypatch):
    """首屏整屏都认不出六位：当场报「不可读」，不留到家数下限兜成「可用换手率只有 0 只」。"""
    monkeypatch.setattr(snapshot, "TENCENT_RANK_PAGE", 2)
    monkeypatch.setattr(snapshot, "TENCENT_MAX_PAGES", 5)
    page = {"total": 2, "rank_list": [{"code": "6000001", "hsl": "2"}, {"code": "600001X", "hsl": "4"}]}
    monkeypatch.setattr(snapshot, "_tencent_page", lambda offset: page)
    with pytest.raises(snapshot.DataUnavailable) as caught:
        snapshot._turnover_tencent()
    message = str(caught.value)
    assert "首屏 2 行的代码都认不出六位" in message
    assert "家数下限" not in message, "原因不能报成可用家数不足"
    assert "分页没有前进" not in message


def test_tencent_page_mixing_blank_and_unreadable_codes_names_both(monkeypatch):
    """一页里空代码与读不出的代码混在一起：原因按两种分别点名，不统称「认不出六位」。"""
    monkeypatch.setattr(snapshot, "TENCENT_RANK_PAGE", 2)
    monkeypatch.setattr(snapshot, "TENCENT_MAX_PAGES", 5)

    def _page(offset):
        if offset == 0:
            return {
                "total": 4,
                "rank_list": [{"code": "sh600000", "hsl": "2"}, {"code": "sh600001", "hsl": "4"}],
            }
        return {"total": 4, "rank_list": [{"code": None, "hsl": "2"}, {"code": "6000001", "hsl": "4"}]}

    monkeypatch.setattr(snapshot, "_tencent_page", _page)
    with pytest.raises(snapshot.DataUnavailable) as caught:
        snapshot._turnover_tencent()
    message = str(caught.value)
    assert "2 行里 1 行没有代码、1 行代码认不出六位" in message
    assert "都认不出六位" not in message


def test_tencent_first_page_mixing_blank_and_unreadable_codes_names_both(monkeypatch):
    """首屏同样按两种原因点名：混着空单元格时不能说成「都认不出六位」。"""
    monkeypatch.setattr(snapshot, "TENCENT_RANK_PAGE", 2)
    monkeypatch.setattr(snapshot, "TENCENT_MAX_PAGES", 5)
    page = {"total": 2, "rank_list": [{"code": None, "hsl": "2"}, {"code": "6000001", "hsl": "4"}]}
    monkeypatch.setattr(snapshot, "_tencent_page", lambda offset: page)
    with pytest.raises(snapshot.DataUnavailable) as caught:
        snapshot._turnover_tencent()
    message = str(caught.value)
    assert "首屏 2 行里 1 行没有代码、1 行代码认不出六位" in message
    assert "都认不出六位" not in message


def test_tencent_blank_code_on_a_middle_page_still_fails_the_level(monkeypatch):
    """中间页的空代码行照样按「无法确认取满」整级失败：两类读不出来的处置差别不许丢。"""
    monkeypatch.setattr(snapshot, "TENCENT_RANK_PAGE", 2)
    monkeypatch.setattr(snapshot, "TENCENT_MAX_PAGES", 5)

    def _page(offset):
        if offset == 0:
            return {
                "total": 4,
                "rank_list": [{"code": "sh600000", "hsl": "2"}, {"code": "sh600001", "hsl": "4"}],
            }
        return {"total": 4, "rank_list": [{"code": "", "hsl": "2"}, {"code": "sh600002", "hsl": "6"}]}

    monkeypatch.setattr(snapshot, "_tencent_page", _page)
    with pytest.raises(snapshot.DataUnavailable) as caught:
        snapshot._turnover_tencent()
    assert "有 1 行没有代码" in str(caught.value)


def test_tencent_partially_unreadable_page_keeps_the_readable_rows(monkeypatch):
    """同页混着不可读行：可读行照常参与分页与均值，不可读行不进 ``seen``、不进家数。"""
    monkeypatch.setattr(snapshot, "TENCENT_RANK_PAGE", 2)
    monkeypatch.setattr(snapshot, "TENCENT_MAX_PAGES", 5)
    monkeypatch.setattr(snapshot, "TURNOVER_MIN_UNIVERSE", 1)

    def _page(offset):
        if offset == 0:
            return {
                "total": 4,
                "rank_list": [{"code": "sh600000", "hsl": "2"}, {"code": "sh600001", "hsl": "4"}],
            }
        return {"total": 4, "rank_list": [{"code": "6000001", "hsl": "9"}, {"code": "sh600002", "hsl": "6"}]}

    monkeypatch.setattr(snapshot, "_tencent_page", _page)
    rates = snapshot._turnover_tencent()
    assert float(rates) == pytest.approx((2 + 4 + 6) / 3), "不可读行的读数不进均值"


def test_dropped_unreadable_rows_are_counted_in_a_warning(monkeypatch, caplog):
    """不可读行不是静默丢的：两层各自把丢了几行写进 WARNING，不把它留给下一层去猜。"""
    monkeypatch.setattr(snapshot, "TURNOVER_MIN_UNIVERSE", 1)
    monkeypatch.setattr(snapshot, "TENCENT_RANK_PAGE", 2)
    monkeypatch.setattr(snapshot, "TENCENT_MAX_PAGES", 5)

    def _page(offset):
        if offset == 0:
            return {
                "total": 4,
                "rank_list": [{"code": "sh600000", "hsl": "2"}, {"code": "sh600001", "hsl": "4"}],
            }
        return {"total": 4, "rank_list": [{"code": "6000001", "hsl": "9"}, {"code": "sh600002", "hsl": "6"}]}

    monkeypatch.setattr(snapshot, "_tencent_page", _page)
    with caplog.at_level("WARNING"):
        snapshot._turnover_tencent()
    assert "腾讯排行榜 offset=2 有 0 行没有代码、1 行代码认不出六位" in caplog.text

    monkeypatch.setattr(snapshot, "SINA_PAGE_SIZE", 2)
    monkeypatch.setattr(snapshot, "SINA_MAX_PAGES", 2)

    def _sina(page):
        if page == 1:
            return [{"symbol": "600000", "turnoverratio": 2}, {"symbol": "600001X", "turnoverratio": 9}]
        return []

    caplog.clear()
    monkeypatch.setattr(snapshot, "_sina_page", _sina)
    with caplog.at_level("WARNING"):
        snapshot._turnover_sina()
    assert "新浪列表第 1 页 有 0 行没有代码、1 行代码认不出六位" in caplog.text


def test_partial_banner_names_each_soft_downgrade_without_calling_it_a_source_swap():
    """部分失败横幅里，去重缺名称依据要按自己的项名说清，不能被统称成「换源」。"""
    gaps = [
        {"step": "margin", "item": "融资余额缺失", "error": "empty"},
        {"step": "turnover", "item": snapshot.TURNOVER_NAME_BASIS, "error": "本次去重缺名称依据：1 只标的只有六位代码"},
    ]
    message = snapshot.partial_message(gaps)
    assert "融资余额缺失" in message
    assert "本次去重缺名称依据" in message
    assert "换源" not in message, "缺名称依据不是换源：说成换源会让人去找降级链"
    assert snapshot._short_of_reading(gaps) == [gaps[0]], "软降级仍不进缺读数清单"


def test_tencent_rows_without_a_code_are_rejected(monkeypatch):
    """没有代码的行对不上 total：宁可报「无法确认取满」，也不拿它填完整性。"""
    monkeypatch.setattr(snapshot, "TURNOVER_MIN_UNIVERSE", 2)
    page = {
        "total": 3,
        "rank_list": [
            {"code": "sh600000", "hsl": "2"},
            {"code": "sz000001", "hsl": "4"},
            {"code": "", "hsl": "9"},
        ],
    }
    monkeypatch.setattr(snapshot, "_tencent_page", lambda offset: page)
    with pytest.raises(snapshot.DataUnavailable) as caught:
        snapshot._turnover_tencent()
    assert "没有代码" in str(caught.value)


def test_eastmoney_single_symbol_does_not_mistake_an_index_for_a_stock(monkeypatch):
    """``000001.SH`` 是上证指数，东财个股快照里只有 000001（平安银行）：不能拿它顶替。"""
    frame = pd.DataFrame({"代码": ["000001"], "换手率": [4.0]})
    monkeypatch.setattr(snapshot, "_akshare_call", lambda method, **_: frame)
    with pytest.raises(snapshot.DataUnavailable) as caught:
        snapshot._turnover_eastmoney("000001.SH")
    assert "000001.SH" in str(caught.value)
    assert snapshot._turnover_eastmoney("000001.SZ") == 4.0


def test_eastmoney_single_symbol_without_turnover_says_so(monkeypatch):
    frame = pd.DataFrame({"代码": ["600000"], "换手率": [None]})
    monkeypatch.setattr(snapshot, "_akshare_call", lambda method, **_: frame)
    with pytest.raises(snapshot.DataUnavailable) as caught:
        snapshot._turnover_eastmoney("600000.SH")
    assert "缺换手率" in str(caught.value)


def test_blank_symbol_is_treated_as_not_provided(monkeypatch):
    """``?symbol=`` 留空的历史语义就是「取全市场」，不能因为它是空串就整步失败。"""
    calls = []
    levels = _levels(("sina", _ok(3.16, calls, "sina")))
    body = snapshot.fetch_turnover("2026-10-28", symbol="  ", levels=levels)
    assert body["turnover_source"] == "sina"
    assert calls == ["sina"]


def test_eastmoney_level_checks_the_interface_exists(monkeypatch):
    monkeypatch.setattr(snapshot, "_akshare_available", lambda method: False)
    with pytest.raises(snapshot.DataUnavailable) as caught:
        snapshot._turnover_eastmoney()
    assert "stock_zh_a_spot_em" in str(caught.value)


def test_degradation_note_gives_every_level_a_share_of_the_budget():
    """每条原因按级分预算：链尾那一级也要在说明里出现。"""
    calls = []
    levels = _levels(
        ("ths", _fail(ConnectionError("同花顺" + "x" * 300), calls, "ths")),
        ("eastmoney", _fail(ConnectionError("东方财富" + "y" * 300), calls, "eastmoney")),
        ("tencent", _fail(ConnectionError("腾讯" + "z" * 300), calls, "tencent")),
        ("sina", _ok(3.16, calls, "sina")),
    )
    body = snapshot.fetch_turnover("2026-10-28", levels=levels)
    note = body[snapshot.MISSING_KEY][0]["error"]
    assert len(note) <= snapshot.TURNOVER_NOTE_MAX + 20
    for label in ("同花顺", "东方财富", "腾讯"):
        assert label in note
    assert note.endswith("已用新浪")


@pytest.mark.parametrize("raw", ["abc", 0, -5, float("inf"), float("nan"), 1e30])
def test_rank_total_rejects_junk_without_raising(raw):
    assert snapshot._rank_total(raw) == 0


def test_tencent_infinite_total_is_rejected_instead_of_overflowing(monkeypatch):
    monkeypatch.setattr(snapshot, "_tencent_page", lambda offset: {"total": float("inf"), "rank_list": []})
    with pytest.raises(snapshot.DataUnavailable):
        snapshot._turnover_tencent()


def test_ths_items_tolerates_a_non_mapping_payload():
    assert snapshot._ths_items("quotebridge_x([1, 2, 3])") == {}
    assert snapshot._ths_items("quotebridge_x(42)") == {}


def test_tencent_total_beyond_the_page_cap_is_rejected(monkeypatch):
    total = snapshot.TENCENT_MAX_PAGES * snapshot.TENCENT_RANK_PAGE + 1
    monkeypatch.setattr(snapshot, "_tencent_page", lambda offset: {"total": total, "rank_list": []})
    with pytest.raises(snapshot.DataUnavailable) as caught:
        snapshot._turnover_tencent()
    assert str(total) in str(caught.value)


def test_sina_confirmation_page_failure_keeps_the_same_logging_path(monkeypatch, caplog):
    """确认页也会失败：走和正页同一条取数路径，原异常上抛前同样留下「白取了几页」的日志。"""
    def _page(page):
        if page == 1:
            return [{"symbol": "sh600000", "turnoverratio": 2}]
        raise requests.exceptions.ConnectionError("probe down")

    monkeypatch.setattr(snapshot, "_sina_page", _page)
    with caplog.at_level("WARNING", logger=snapshot.logger.name):
        with pytest.raises(requests.exceptions.ConnectionError):
            snapshot._turnover_sina()
    logged = [record.message for record in caplog.records if "取数失败" in record.message]
    assert logged and "第 2 页" in logged[0] and "丢弃已取到的 1 页" in logged[0]


def test_sina_confirmation_page_after_the_cap_counts_data_pages_only(monkeypatch, caplog):
    """上限页之后那次确认也算「确认页」：失败日志里数的是收下的数据页，不是请求过的页数。"""
    monkeypatch.setattr(snapshot, "TURNOVER_MIN_UNIVERSE", 1)
    monkeypatch.setattr(snapshot, "SINA_MAX_PAGES", 2)

    def _page(page):
        if page == 3:
            raise requests.exceptions.ConnectionError("probe down")
        base = 600000 + page * snapshot.SINA_PAGE_SIZE
        rows = snapshot.SINA_PAGE_SIZE if page == 1 else 5  # 第 2 页是上限页，且是短页
        return [{"symbol": f"sh{base + index}", "turnoverratio": 2} for index in range(rows)]

    monkeypatch.setattr(snapshot, "_sina_page", _page)
    with caplog.at_level("WARNING", logger=snapshot.logger.name):
        with pytest.raises(requests.exceptions.ConnectionError):
            snapshot._turnover_sina()
    logged = [record.message for record in caplog.records if "取数失败" in record.message]
    assert logged and "第 3 页" in logged[0]
    assert f"丢弃已取到的 2 页共 {snapshot.SINA_PAGE_SIZE + 5} 行" in logged[0]


def test_sina_structural_failure_still_reports_how_much_was_discarded(monkeypatch, caplog):
    """结构异常也要留下「白取了多少行」：那是这个 helper 存在的理由，只是不混成网络报错。"""
    class _HtmlResponse:
        def raise_for_status(self):
            return None

        def json(self):
            raise ValueError("Expecting value")

    monkeypatch.setattr(snapshot.requests, "get", lambda *a, **k: _HtmlResponse())
    with caplog.at_level("INFO", logger=snapshot.logger.name):
        with pytest.raises(snapshot.DataUnavailable):
            snapshot._sina_page_or_fail(3, kept_pages=2, kept_rows=200)
    messages = [record.message for record in caplog.records]
    assert messages and "丢弃已取到的 2 页共 200 行" in messages[0]
    assert not [record for record in caplog.records if record.levelname == "WARNING"]


def test_sina_page_without_symbols_is_a_structure_error(monkeypatch):
    monkeypatch.setattr(snapshot, "TURNOVER_MIN_UNIVERSE", 1)
    monkeypatch.setattr(snapshot, "_sina_page", lambda page: [{"symbol": "", "turnoverratio": 2}] if page == 1 else [])
    with pytest.raises(snapshot.DataUnavailable) as caught:
        snapshot._turnover_sina()
    assert "结构异常" in str(caught.value)


def test_sina_page_of_unreadable_codes_is_a_structure_error_not_a_repeat(monkeypatch):
    """新浪整页代码都认不出六位：报「不可读」，不归因到分页。"""
    monkeypatch.setattr(snapshot, "TURNOVER_MIN_UNIVERSE", 1)
    monkeypatch.setattr(snapshot, "SINA_PAGE_SIZE", 2)
    monkeypatch.setattr(snapshot, "SINA_MAX_PAGES", 4)

    def _page(page):
        if page == 1:
            return [{"symbol": "600000", "turnoverratio": 2}, {"symbol": "600001", "turnoverratio": 2}]
        if page == 2:
            return [{"symbol": "6000001", "turnoverratio": 2}, {"symbol": "600001X", "turnoverratio": 2}]
        return []

    monkeypatch.setattr(snapshot, "_sina_page", _page)
    with pytest.raises(snapshot.DataUnavailable) as caught:
        snapshot._turnover_sina()
    message = str(caught.value)
    assert "认不出六位" in message and "第 2 页" in message
    assert "重复" not in message


def test_sina_partially_unreadable_page_keeps_the_readable_rows(monkeypatch):
    """同页混着不可读行：可读行照常参与分页与均值，不可读行连读数一起不进均值。"""
    monkeypatch.setattr(snapshot, "TURNOVER_MIN_UNIVERSE", 1)
    monkeypatch.setattr(snapshot, "SINA_PAGE_SIZE", 2)
    monkeypatch.setattr(snapshot, "SINA_MAX_PAGES", 4)

    def _page(page):
        if page == 1:
            return [
                {"symbol": "600000", "turnoverratio": 2},
                {"symbol": "600001X", "name": "残值", "turnoverratio": 9},
            ]
        if page == 2:
            return [{"symbol": "600002", "turnoverratio": 6}, {"symbol": "600003", "turnoverratio": 8}]
        return []

    monkeypatch.setattr(snapshot, "_sina_page", _page)
    rates = snapshot._turnover_sina()
    assert float(rates) == pytest.approx((2 + 6 + 8) / 3), "不可读行那 9 不进均值"


def test_tencent_rows_all_without_codes_is_a_structure_error(monkeypatch):
    monkeypatch.setattr(snapshot, "_tencent_page", lambda offset: {"total": 1, "rank_list": [{"hsl": "2"}]})
    with pytest.raises(snapshot.DataUnavailable) as caught:
        snapshot._turnover_tencent()
    assert "没有代码" in str(caught.value)


def test_skipping_a_level_by_policy_does_not_look_like_a_degradation():
    """口径跳过不是取数失败：不该让每轮全市场同步都背一条降级说明。"""
    calls = []

    def _skip(symbol=None):
        calls.append("ths")
        raise snapshot.TurnoverLevelSkipped("同花顺只有指数口径")

    levels = _levels(("ths", _skip), ("tencent", _ok(3.15, calls, "tencent")))
    body = snapshot.fetch_turnover("2026-10-28", levels=levels)
    assert body["turnover_source"] == "tencent"
    assert snapshot.MISSING_KEY not in body
    assert calls == ["ths", "tencent"]


def test_skipped_level_is_named_in_the_all_failed_message():
    def _skip(symbol=None):
        raise snapshot.TurnoverLevelSkipped("同花顺只有指数口径")

    calls = []
    levels = _levels(("ths", _skip), ("sina", _fail(ConnectionError("down"), calls, "sina")))
    with pytest.raises(snapshot.DataUnavailable) as caught:
        snapshot.fetch_turnover("2026-10-28", levels=levels)
    assert "按口径跳过" in str(caught.value)


def test_all_levels_skipped_by_policy_says_so_without_a_failure_count():
    """全部按口径跳过时没有失败原因可列：提示语不能写成「0 级取数全部失败」。"""

    def _skip(symbol=None):
        raise snapshot.TurnoverLevelSkipped("只有指数口径")

    levels = _levels(("ths", _skip))
    with pytest.raises(snapshot.DataUnavailable) as caught:
        snapshot.fetch_turnover("2026-10-28", levels=levels)
    message = str(caught.value)
    assert "0 级" not in message
    assert "按口径跳过" in message


def test_numeric_eastmoney_codes_are_padded_before_comparison(monkeypatch):
    """akshare 的东财快照可能按数值型回代码：1 与 000001 必须是同一只票。"""
    monkeypatch.setattr(snapshot, "TURNOVER_MIN_UNIVERSE", 2)
    frame = pd.DataFrame({"代码": [1, 1, 2], "换手率": [2.0, 4.0, 6.0]})
    monkeypatch.setattr(snapshot, "_akshare_call", lambda method, **_: frame)
    assert snapshot._turnover_eastmoney() == 5.0
    single = pd.DataFrame({"代码": [1], "换手率": [2.0]})
    monkeypatch.setattr(snapshot, "_akshare_call", lambda method, **_: single)
    assert snapshot._turnover_eastmoney("000001.SZ") == 2.0


def test_rows_without_any_rate_field_say_the_field_is_missing(monkeypatch):
    """整列换手率都没有是「字段改名 / 接口换了字段」，不能套「抽样截断」的说法。"""
    rows = [{"code": "sh600000"}, {"code": "sz000001"}]
    with pytest.raises(snapshot.DataUnavailable) as caught:
        snapshot._distinct_rates(rows, "code", "hsl", "腾讯排行榜")
    assert "字段" in str(caught.value)
    assert "抽样" not in str(caught.value)


def test_rows_missing_the_rate_field_are_rejected_as_a_sample(monkeypatch):
    """行在但换手率缺一大片，同样是抽样口径。"""
    monkeypatch.setattr(snapshot, "TURNOVER_MIN_UNIVERSE", 2)
    rows = [{"code": "sh600000", "hsl": "2"}, {"code": "sz000001", "hsl": ""}, {"code": "sz000002", "hsl": None}]
    with pytest.raises(snapshot.DataUnavailable) as caught:
        snapshot._distinct_rates(rows, "code", "hsl", "腾讯排行榜")
    assert "带换手率的行" in str(caught.value)


def test_plain_code_accepts_suffix_markers():
    assert snapshot._plain_code("600000SH") == "600000"
    assert snapshot._plain_code("000001sz") == "000001"
    assert snapshot._code_key("1") == "000001"


def test_plain_code_accepts_dotted_prefix_marker():
    """``SH.600000`` 的六位数字在后半段：按「哪一段是数字」取，不能无脑取前半段。"""
    assert snapshot._plain_code("SH.600000") == "600000"
    assert snapshot._plain_code("sz.000001") == "000001"
    assert snapshot._plain_code("600000.SH.extra") == "600000"
    assert snapshot._exchange_hint("SH.600000") == "sh"
    assert snapshot._exchange_symbol("SH.600000") == "sh600000"
    assert snapshot._six_digits("SH.600000") == "600000"


def test_identity_key_is_the_six_digit_code_plus_the_chinese_name():
    """身份键 = 「六位代码补零, 归一化中文名」：名称判只、代码判号，三条口径逐条锁死。"""
    assert snapshot._rate_key("000001", "平安银行") != snapshot._rate_key("000001", "上证指数"), (
        "同号不同所，靠名称分开"
    )
    assert snapshot._rate_key("000001", "平安银行") == snapshot._rate_key("sz000001", "平安银行"), (
        "东财裸六位与腾讯带前缀是同一只，跨源自动合并"
    )
    assert snapshot._rate_key("sh000001", "上证指数") != snapshot._rate_key("sz000001", "平安银行"), (
        "带标记的更不能混"
    )
    assert snapshot._rate_key("000001", "平安银行") == "000001|平安银行"
    assert snapshot._rate_key(1, "平安银行") == "000001|平安银行", "数值型六位代码照样补零"


def test_name_normalization_folds_fullwidth_and_drops_every_whitespace():
    """归一化：全角转半角（含全角空格）→ 去所有空白（首尾与内部）；不做大小写折叠。"""
    assert snapshot._name_key("\u3000平安 银行\u3000") == "平安银行"
    assert snapshot._name_key("  平安\t银行\n") == "平安银行"
    assert snapshot._name_key("ＳＴ平安") == "ST平安", "全角字母按半角算，两个源写成全角半角也合并"
    assert snapshot._name_key("ＳＴ　平安") == snapshot._name_key("ST平安")
    assert snapshot._name_key("st平安") != snapshot._name_key("ST平安"), "不做大小写折叠：英文简称保持原样"
    assert snapshot._name_key(None) == "" and snapshot._name_key("   ") == ""


def test_name_key_takes_the_first_four_characters_so_source_truncation_aligns():
    """新浪把长名截到四五个字、腾讯给全名：取前四字后两边是同一把键，同一只票不再算成两只。"""
    assert snapshot._rate_key("001248", "华润新能源") == snapshot._rate_key("001248", "华润新能"), (
        "新浪的「华润新能」是「华润新能源」被源内截断的形态，首四字相同"
    )
    assert snapshot._rate_key("001660", "粤芯半导体-U") == snapshot._rate_key("001660", "粤芯半导")
    assert snapshot._rate_key("300295", "*ST三六五") == snapshot._rate_key("300295", "*ST三六")
    assert snapshot._name_key("华润新能源") == "华润新能" == snapshot._name_key("华润新能")
    assert snapshot._name_key("华润 新能源") == "华润新能", "先去掉空白再截取，空白不占字符位"
    assert snapshot._name_key("华润\u3000新能源") == "华润新能", "全角空格同样先去掉再截取"


def test_truncated_names_still_keep_same_code_on_two_exchanges_apart():
    """截到前四字之后，「同号不同所」仍然分得开：平安银行与上证指数的首四字本来就不同。"""
    assert snapshot._rate_key("000001", "平安银行") != snapshot._rate_key("000001", "上证指数")
    assert snapshot._rate_key("000001", "平安银行") == "000001|平安银行"
    assert snapshot._rate_key("000001", "上证指数") == "000001|上证指数"


def test_names_shorter_than_four_characters_are_kept_whole():
    """不足四字的名称原样保留：不补位、不截空。"""
    assert snapshot._name_key("TCL") == "TCL"
    assert snapshot._name_key("ST中安") == "ST中安"
    assert snapshot._name_key("平安银行") == "平安银行", "正好四字不被截"
    assert snapshot._name_key("　TCL ") == "TCL", "短名同样先去掉空白"
    assert snapshot._rate_key("000001", "TCL") == "000001|TCL"


def test_blank_cell_names_from_pandas_count_as_missing(monkeypatch):
    """pandas 的空名称是 ``nan``：按名称缺失处理，不把它当成一个共用名称把同号两行并成一只。"""
    assert snapshot._name_key(float("nan")) == ""
    assert snapshot._name_key(pd.NA) == ""
    assert snapshot._name_key(None) == "" and snapshot._name_key("   ") == ""
    monkeypatch.setattr(snapshot, "TURNOVER_MIN_UNIVERSE", 2)
    frame = pd.DataFrame({"代码": ["600000", "000001"], "名称": [None, None], "换手率": [2.0, 4.0]})
    monkeypatch.setattr(snapshot, "_akshare_call", lambda method, **_: frame)
    records = frame.to_dict(orient="records")
    assert snapshot._turnover_eastmoney() == 3.0, "缺名称不挡出数，本级照常求均值"
    rates = snapshot._distinct_rates(records, "代码", "换手率", "东财全市场快照", name_key="名称")
    assert rates.name_basis is False and snapshot.NAME_BASIS_MISSING in rates.note


def test_distinct_rates_keeps_same_code_on_two_exchanges_apart_by_name(monkeypatch):
    """sh000001（上证指数）与 sz000001（平安银行）不是同一只：靠中文名分开，不是靠标记。"""
    monkeypatch.setattr(snapshot, "TURNOVER_MIN_UNIVERSE", 2)
    rows = [
        {"code": "sh000001", "name": "上证指数", "hsl": "2"},
        {"code": "sz000001", "name": "平安银行", "hsl": "4"},
    ]
    assert sorted(snapshot._rate_key(row["code"], row["name"]) for row in rows) == [
        "000001|上证指数",
        "000001|平安银行",
    ]
    assert sorted(snapshot._distinct_rates(rows, "code", "hsl", "腾讯排行榜", name_key="name")) == [2.0, 4.0]
    assert snapshot._rate_key(1) == "000001", "名称缺失时退化成六位单键"


def test_rate_key_ignores_the_marker_spelling_and_only_keeps_code_and_name():
    """``600000SH`` 与 ``sh600000`` 是同一只：标记的写法与有无都不进键，同一只票不会被算成两只。"""
    assert snapshot._rate_key("600000SH") == "600000"
    assert snapshot._rate_key("sh600000") == "600000"
    assert snapshot._rate_key("sh600000", "浦发银行") == "600000|浦发银行"
    assert snapshot._rate_key("600000SH", "浦发银行") == snapshot._rate_key("sh600000", "浦发银行")
    assert snapshot._rate_key("000001.SH", "上证指数") != snapshot._rate_key("000001.SZ", "平安银行")


def test_suffix_marker_codes_are_deduped_with_prefix_marker_codes(monkeypatch):
    monkeypatch.setattr(snapshot, "TURNOVER_MIN_UNIVERSE", 2)
    rows = [
        {"code": "sh600000", "name": "浦发银行", "hsl": "2"},
        {"code": "600000SH", "name": "浦发银行", "hsl": "4"},
        {"code": "sz000001", "name": "平安银行", "hsl": "6"},
    ]
    assert sorted(snapshot._distinct_rates(rows, "code", "hsl", "腾讯排行榜", name_key="name")) == [4.0, 6.0]


def test_missing_names_degrade_to_the_six_digit_key_and_leave_a_note(monkeypatch):
    """名称缺失可以退化，但要留痕：返回值里能读出差了几只的名称依据，日志里也有一句。"""
    monkeypatch.setattr(snapshot, "TURNOVER_MIN_UNIVERSE", 2)
    rows = [{"code": "sh600000", "hsl": "2"}, {"code": "600001", "hsl": "4"}]
    rates = snapshot._distinct_rates(rows, "code", "hsl", "腾讯排行榜", name_key="name")
    assert sorted(rates) == [2.0, 4.0], "键退化成六位代码后照样出数，不因为缺名称整级失败"
    assert rates.name_basis is False
    assert rates.unnamed_codes == ("600000", "600001")
    assert snapshot.NAME_BASIS_MISSING in rates.note
    assert "600000" in rates.note
    named = snapshot._distinct_rates(
        [{"code": "sh600000", "name": "浦发银行", "hsl": "2"}, {"code": "600001", "name": "邯郸钢铁", "hsl": "4"}],
        "code",
        "hsl",
        "腾讯排行榜",
        name_key="name",
    )
    assert named.name_basis is True and named.note == "" and named.unnamed_codes == ()


def test_a_source_without_any_name_field_degrades_and_says_so(monkeypatch):
    """源根本不提供名称字段（``name_key=None``）同样是退化，不能装成有名称依据。"""
    monkeypatch.setattr(snapshot, "TURNOVER_MIN_UNIVERSE", 2)
    rates = snapshot._distinct_rates([{"code": "sh600000", "hsl": "2"}, {"code": "600001", "hsl": "4"}], "code", "hsl", "腾讯排行榜")
    assert rates.name_basis is False
    assert snapshot.NAME_BASIS_MISSING in rates.note


def test_name_basis_note_reaches_the_caller_missing(monkeypatch):
    """部分行缺名称：读数照常出，但「本次去重缺名称依据」必须出现在调用方可见的 missing 里。

    只落 WARNING 日志就是静默降级：调用方只拿到一个 float，看不出这次均值缺名称依据。
    """
    monkeypatch.setattr(snapshot, "TURNOVER_MIN_UNIVERSE", 2)
    frame = pd.DataFrame({"代码": ["600000", "000001"], "名称": ["浦发银行", None], "换手率": [2.0, 4.0]})
    monkeypatch.setattr(snapshot, "_akshare_call", lambda method, **_: frame)
    body = snapshot.fetch_turnover("2026-10-28")
    assert body["turnover_rate"] == 3.0 and body["turnover_source"] == "eastmoney"
    notes = [item for item in body[snapshot.MISSING_KEY] if item["item"] == snapshot.TURNOVER_NAME_BASIS]
    assert notes, "去重留痕必须进 missing，不许只落 WARNING 日志"
    assert notes[0]["step"] == "turnover"
    assert snapshot.NAME_BASIS_MISSING in notes[0]["error"]
    assert "000001" in notes[0]["error"], "点名缺名称的那只标的"
    # 读数在、只是口径让了一步：软降级不参与「缺读数」判定，但仍留在 missing 里供排障
    assert snapshot._short_of_reading(body[snapshot.MISSING_KEY]) == []


def test_name_basis_note_reaches_the_view_without_marking_partial(activity_engine, monkeypatch):
    """视图层同样要看得见这条留痕，且不把「读数在、口径让一步」标成 partial。"""
    monkeypatch.setattr(snapshot, "TURNOVER_MIN_UNIVERSE", 2)
    frame = pd.DataFrame({"代码": ["600000", "000001"], "名称": ["浦发银行", None], "换手率": [2.0, 4.0]})
    monkeypatch.setattr(snapshot, "_akshare_call", lambda method, **_: frame)
    body = snapshot.build(
        trade_date="2026-10-16",
        engine=activity_engine,
        fetchers={"turnover": lambda day, **_: snapshot.fetch_turnover(day)},
    )
    items = [item for item in body["missing"] if item["item"] == snapshot.TURNOVER_NAME_BASIS]
    assert items and snapshot.NAME_BASIS_MISSING in items[0]["error"]
    assert body["turnover"]["current"] == 3.0
    assert body["partial"] is False, "读数在，只是口径让了一步：不算缺读数"
    assert snapshot.NAME_BASIS_MISSING in body["message"], "提示语里也要能看到"


def test_unnamed_rows_on_two_exchanges_fail_the_level_and_name_the_code(monkeypatch):
    """退化后仍分不开：同六位、两个交易所标记、都没名称 —— 判该级失败并点名冲突的代码。"""
    monkeypatch.setattr(snapshot, "TURNOVER_MIN_UNIVERSE", 1)
    rows = [{"code": "sh000001", "hsl": "2"}, {"code": "sz000001", "hsl": "4"}]
    with pytest.raises(snapshot.DataUnavailable) as caught:
        snapshot._distinct_rates(rows, "code", "hsl", "腾讯排行榜", name_key="name")
    message = str(caught.value)
    assert "000001" in message and snapshot.NAME_BASIS_MISSING in message
    assert "失败" in message, "冲突要判失败，不许把两行合并成一个读数"


def test_an_unnamed_row_merges_into_the_named_row_of_the_same_code(monkeypatch):
    """同一六位代码里有一行缺名称：标记不冲突时并入带名称那只，只算一次并留痕。"""
    monkeypatch.setattr(snapshot, "TURNOVER_MIN_UNIVERSE", 1)
    rows = [
        {"code": "sh600000", "name": "浦发银行", "hsl": "2"},
        {"code": "sh600000", "hsl": "4"},
        {"code": "600000", "hsl": "8"},
    ]
    rates = snapshot._distinct_rates(rows, "code", "hsl", "腾讯排行榜", name_key="name")
    assert list(rates) == [2.0], "同一只只算一次，读数以带名称那一行为准"
    assert rates.name_basis is False, "有行缺名称依据就是退化，不能报成有依据"
    assert "并入" in rates.note and snapshot.NAME_BASIS_MISSING in rates.note


def test_an_unnamed_row_contradicting_the_exchange_fails_the_level(monkeypatch):
    """缺名称那行的交易所标记与带名称那只对不上：分不清是同一只还是两只，判失败并点名代码。"""
    monkeypatch.setattr(snapshot, "TURNOVER_MIN_UNIVERSE", 1)
    rows = [
        {"code": "sh600000", "name": "浦发银行", "hsl": "2"},
        {"code": "sz600000", "hsl": "4"},
    ]
    with pytest.raises(snapshot.DataUnavailable) as caught:
        snapshot._distinct_rates(rows, "code", "hsl", "腾讯排行榜", name_key="name")
    message = str(caught.value)
    assert "600000" in message and snapshot.NAME_BASIS_MISSING in message and "失败" in message


def test_an_unnamed_row_with_two_name_candidates_fails_the_level(monkeypatch):
    """同号真有两只（指数 + 个股），缺名称那行没有任何依据挑一只：判失败并点名代码。"""
    monkeypatch.setattr(snapshot, "TURNOVER_MIN_UNIVERSE", 1)
    rows = [
        {"code": "sh000001", "name": "上证指数", "hsl": "2"},
        {"code": "sz000001", "name": "平安银行", "hsl": "4"},
        {"code": "000001", "hsl": "6"},
    ]
    with pytest.raises(snapshot.DataUnavailable) as caught:
        snapshot._distinct_rates(rows, "code", "hsl", "腾讯排行榜", name_key="name")
    assert "000001" in str(caught.value) and "失败" in str(caught.value)


def test_unnamed_rows_with_mixed_marker_shapes_fail_the_level(monkeypatch):
    """无名行里既有带标记的、又有不带标记的：同一个六位号码无从下手，判失败并点名代码。"""
    monkeypatch.setattr(snapshot, "TURNOVER_MIN_UNIVERSE", 1)
    for rows in (
        [{"code": "sz000001", "hsl": "2"}, {"code": "000001", "hsl": "4"}],
        [{"code": "sh000001", "hsl": "2"}, {"code": "sz000001", "hsl": "4"}, {"code": "000001", "hsl": "6"}],
    ):
        with pytest.raises(snapshot.DataUnavailable) as caught:
            snapshot._distinct_rates(rows, "code", "hsl", "腾讯排行榜", name_key="name")
        message = str(caught.value)
        assert "000001" in message and snapshot.NAME_BASIS_MISSING in message and "失败" in message
    # 全部不带标记的无名行是同一只：退化成六位单键，照常出数
    rates = snapshot._distinct_rates(
        [{"code": "000001", "hsl": "2"}, {"code": "000001", "hsl": "4"}],
        "code",
        "hsl",
        "腾讯排行榜",
        name_key="name",
    )
    assert list(rates) == [4.0] and rates.name_basis is False


def test_rows_whose_code_is_not_six_digits_are_not_an_instrument(monkeypatch):
    """代码认不出六位（空单元格的 nan、七位残值）不是标的：整行跳过，不当成一只票进均值。"""
    monkeypatch.setattr(snapshot, "TURNOVER_MIN_UNIVERSE", 1)
    assert snapshot._rate_key(float("nan")) == ""
    assert snapshot._rate_key("6000001") == ""
    rows = [
        {"code": "sh600000", "name": "浦发银行", "hsl": "2"},
        {"code": float("nan"), "name": None, "hsl": "9"},
        {"code": "6000001", "name": "残值", "hsl": "9"},
    ]
    rates = snapshot._distinct_rates(rows, "code", "hsl", "腾讯排行榜", name_key="name")
    assert list(rates) == [2.0], "假代码不进均值，也不进家数"


def test_rank_codes_use_the_same_identity_as_the_mean(monkeypatch):
    """分页前进判据与均值去重用同一把键：带上名称，同号不同所的两行不会被当成同一只。"""
    rows = [{"code": "sh000001", "name": "上证指数"}, {"code": "sz000001", "name": "平安银行"}]
    assert snapshot._rank_codes(rows) == ["000001|上证指数", "000001|平安银行"]
    assert snapshot._rank_codes(["sh600000", {"hsl": "2"}]) == ["", ""]


def test_blank_code_cells_are_missing_codes_not_unreadable_ones():
    """空代码与「认不出六位」是两态：pandas 的 NA / nan / 缺值写法都算没有代码，也不抛布尔异常。"""
    assert snapshot._page_key(None) == "" and snapshot._page_key("  ") == ""
    assert snapshot._page_key(float("nan")) == "" and snapshot._page_key(pd.NA) == ""
    assert snapshot._page_key(pd.NaT) == "", "NaT 也是空单元格：str(NaT) 回 'NaT'，按缺值写法处理"
    for token in ("nan", "NaN", "<NA>", "None", "null"):
        assert snapshot._page_key(token) == "", token
    assert snapshot._split_code(pd.NA) == ("", ""), "空单元格的真假判定会抛异常，必须按没有代码处理"
    assert snapshot._identity(pd.NA).digits == "" and snapshot._identity(pd.NA).key == ""
    assert snapshot._page_key("6000001") == snapshot.UNREADABLE_KEY, "真正的残值仍算不可读"


def test_tencent_blank_code_rows_are_reported_as_missing_codes(monkeypatch):
    """空代码的行按「没有代码」报，不能报成「认不出六位」。"""
    monkeypatch.setattr(snapshot, "TENCENT_RANK_PAGE", 2)
    monkeypatch.setattr(snapshot, "TENCENT_MAX_PAGES", 5)
    page = {"total": 2, "rank_list": [{"code": "sh600000", "hsl": "2"}, {"code": None, "hsl": "4"}]}
    monkeypatch.setattr(snapshot, "_tencent_page", lambda offset: page)
    with pytest.raises(snapshot.DataUnavailable) as caught:
        snapshot._turnover_tencent()
    message = str(caught.value)
    assert "没有代码" in message and "认不出六位" not in message


def test_name_basis_only_banner_does_not_claim_a_source_swap(activity_engine, monkeypatch):
    """只有去重留痕时，提示语不能说「已由备用数据源接管」：读数还是原源给的。"""
    monkeypatch.setattr(snapshot, "TURNOVER_MIN_UNIVERSE", 2)
    frame = pd.DataFrame({"代码": ["600000", "000001"], "名称": ["浦发银行", None], "换手率": [2.0, 4.0]})
    monkeypatch.setattr(snapshot, "_akshare_call", lambda method, **_: frame)
    body = snapshot.build(
        trade_date="2026-10-16",
        engine=activity_engine,
        fetchers={"turnover": lambda day, **_: snapshot.fetch_turnover(day)},
    )
    assert snapshot.NAME_BASIS_NOTE in body["message"]
    assert snapshot.NAME_BASIS_MISSING in body["message"]
    assert "备用数据源" not in body["message"], "没有换源就别说换了源"


def test_degraded_banner_keeps_the_two_soft_kinds_apart():
    """换源与去重留痕各说各的：两类同时在时两句都要有。"""
    gaps = [
        {"step": "turnover", "item": snapshot.TURNOVER_DEGRADED, "error": "同花顺 ConnectionError，已用新浪"},
        {"step": "turnover", "item": snapshot.TURNOVER_NAME_BASIS, "error": "本次去重缺名称依据：1 只标的只有六位代码"},
    ]
    message = snapshot.degraded_message(gaps)
    assert snapshot.DEGRADED_NOTE in message and "已用新浪" in message
    assert snapshot.NAME_BASIS_NOTE in message and snapshot.NAME_BASIS_MISSING in message


def test_unreadable_rows_do_not_share_the_no_code_sentinel():
    """分页键三态：没有代码回空串、读不出六位回独立哨兵、其余是身份键。

    两种「读不出来」共用空串时，分页判重会把第一行之后的不可读行全当重复丢掉，整页不可读
    就报成「分页没有前进」；而 ``_distinct_rates`` 对同一批行是跳过处理 —— 两处结论相反。
    """
    assert snapshot._page_key(None) == "" and snapshot._page_key("   ") == ""
    assert snapshot._page_key(float("nan")) == "", "pandas 的空单元格是没有代码，不是读不出来"
    assert snapshot._page_key("6000001") == snapshot.UNREADABLE_KEY
    assert snapshot._page_key("600001X") == snapshot.UNREADABLE_KEY
    assert snapshot.UNREADABLE_KEY != "" and snapshot.UNREADABLE_KEY != snapshot._page_key("600000")
    assert snapshot._page_key("sh600000", "浦发银行") == "600000|浦发银行"
    assert snapshot._page_key("sh600000", "浦发银行", with_name=False) == "600000"
    assert snapshot._rank_codes(["sh600000", {"hsl": "2"}, {"code": "6000001"}]) == [
        "",
        "",
        snapshot.UNREADABLE_KEY,
    ]


def test_infinite_rates_do_not_poison_the_market_mean():
    rows = [{"code": "sh600000", "hsl": "2"}, {"code": "sz000001", "hsl": "Infinity"}]
    assert snapshot._finite("Infinity") is None
    assert snapshot._finite("2") == 2.0


def test_chain_treats_an_infinite_reading_as_missing():
    calls = []
    levels = _levels(("ths", _ok(float("inf"), calls, "ths")), ("sina", _ok(3.16, calls, "sina")))
    body = snapshot.fetch_turnover("2026-10-28", levels=levels)
    assert body["turnover_source"] == "sina"
    assert body["turnover_rate"] == 3.16


def test_exchange_hint_keeps_dotted_exchange_marker():
    """``000001.SH`` 是上证指数、``000001.SZ`` 是平安银行：标记丢了就会认成另一只票。"""
    assert snapshot._exchange_symbol("000001.SH") == "sh000001"
    assert snapshot._exchange_symbol("000001.SZ") == "sz000001"
    assert snapshot._exchange_symbol("sh000001") == "sh000001"
    assert snapshot._exchange_symbol("600000.SH") == "sh600000"
    assert snapshot._exchange_symbol("600000sh") == "sh600000"
    assert snapshot._exchange_hint("600000") == ""


def test_exchange_symbol_takes_the_hint_only_from_a_declared_source():
    """标记只认原始形态或显式 ``hint=``：规整过的六位代码里读不到标记。"""
    assert snapshot._exchange_hint("000001") == ""
    assert snapshot._exchange_symbol("000001", hint="sh") == "sh000001"
    assert snapshot._exchange_symbol("000001", hint="SH") == "sh000001"
    for bad in ("hk", "shsz", "沪深"):
        with pytest.raises(snapshot.DataUnavailable):
            snapshot._exchange_symbol("000001", hint=bad)


#: 三个源指向同一批股票时的真实形态：东财裸六位、腾讯与新浪带交易所前缀，四只票各带中文名。
_CROSS_SOURCE_UNIVERSE = (
    ("600000", "sh", "浦发银行", 1.0),
    ("000001", "sz", "平安银行", 2.0),
    ("300750", "sz", "宁德时代", 3.0),
    ("688111", "sh", "金山办公", 4.0),
)


def test_cross_source_shapes_count_each_stock_once(monkeypatch):
    """端到端：东财裸六位 + 腾讯带前缀 + 新浪带前缀指向同一批股票，去重后家数 == 实际只数。"""
    universe = _CROSS_SOURCE_UNIVERSE
    monkeypatch.setattr(snapshot, "TURNOVER_MIN_UNIVERSE", len(universe))
    monkeypatch.setattr(snapshot, "TENCENT_RANK_PAGE", len(universe))
    mean = sum(rate for *_, rate in universe) / len(universe)
    monkeypatch.setattr(
        snapshot,
        "_akshare_call",
        lambda method, **_: pd.DataFrame(
            {
                "代码": [code for code, _, _, _ in universe],
                "名称": [name for _, _, name, _ in universe],
                "换手率": [rate for *_, rate in universe],
            }
        ),
    )
    monkeypatch.setattr(
        snapshot,
        "_tencent_page",
        lambda offset: {
            "total": len(universe),
            "rank_list": [
                {"code": f"{mark}{code}", "name": name, "hsl": str(rate)}
                for code, mark, name, rate in universe
            ],
        },
    )
    monkeypatch.setattr(
        snapshot,
        "_sina_page",
        lambda page: (
            [
                {"symbol": f"{mark}{code}", "name": name, "turnoverratio": rate}
                for code, mark, name, rate in universe
            ]
            if page == 1
            else []
        ),
    )
    # 三个源各自出的均值必须一致：同一批股票、同一批读数，写法差异不许影响读数
    assert snapshot._turnover_eastmoney() == pytest.approx(mean), "东财：裸六位 + 名称"
    assert snapshot._turnover_tencent() == pytest.approx(mean), "腾讯：带前缀 + 名称"
    assert snapshot._turnover_sina() == pytest.approx(mean), "新浪：带前缀 + 名称"
    combined = [
        {"code": code, "name": name, "hsl": rate} for code, _, name, rate in universe
    ] + [
        {"code": f"{mark}{code}", "name": name, "hsl": rate} for code, mark, name, rate in universe
    ] * 2
    rates = snapshot._distinct_rates(combined, "code", "hsl", "跨源合并", name_key="name")
    assert len(rates) == len(universe), f"三源共 {len(combined)} 行去重后应是 {len(universe)} 家"
    assert rates.name_basis is True and rates.note == ""


def test_tencent_quote_string_puts_the_name_before_the_code():
    """报价串 ``fields[1]`` 是名称、``fields[2]`` 是代码：它与排行榜行落在同一把身份键上。"""
    fields = ["0"] * 46
    fields[1], fields[2], fields[38] = "平安银行", "000001", "0.87"
    payload = 'v_sz000001="' + "~".join(fields) + '";'
    assert snapshot._tencent_quote_rate(payload, expect="sz000001") == 0.87
    assert snapshot._rate_key(fields[2], fields[1]) == snapshot._rate_key("sz000001", "平安银行")
    assert snapshot._rate_key(fields[2], fields[1]) != snapshot._rate_key("sh000001", "上证指数")


def test_tencent_single_symbol_quotes_the_exchange_from_the_raw_value(monkeypatch):
    """单只查询必须按原始入参里的交易所拼报价串，不能把指数认成同号个股。"""
    asked: list[str] = []

    def _get(url, **_):
        asked.append(url)
        fields = [""] * 50
        fields[1], fields[2], fields[38] = "上证指数", "000001", "0.91"

        class _Quote:
            content = ('v_sh000001="' + "~".join(fields) + '";').encode("utf-8")

            def raise_for_status(self):
                return None

        return _Quote()

    monkeypatch.setattr(snapshot.requests, "get", _get)
    assert snapshot._turnover_tencent("000001.SH") == 0.91
    assert asked == [snapshot.TENCENT_QUOTE_URL + "sh000001"]


def test_tencent_mid_page_with_a_bad_shape_fails_the_level(monkeypatch):
    monkeypatch.setattr(snapshot, "TURNOVER_MIN_UNIVERSE", 1)
    monkeypatch.setattr(snapshot, "TENCENT_RANK_PAGE", 2)

    def _page(offset):
        if offset == 0:
            return {"total": 4, "rank_list": [{"code": "sh600000", "hsl": "2"}, {"code": "sz000001", "hsl": "4"}]}
        return {"error": "rate limit"}

    monkeypatch.setattr(snapshot, "_tencent_page", _page)
    with pytest.raises(snapshot.DataUnavailable) as caught:
        snapshot._turnover_tencent()
    assert "结构异常" in str(caught.value)


def test_levels_returning_none_are_empty_data_not_a_type_error():
    """某级回 None 只是「空数据」：链继续走，全部为空才报全挂，不能在 round 处炸 TypeError。"""
    levels = _levels(("ths", lambda symbol=None: None), ("tencent", lambda symbol=None: None))
    with pytest.raises(snapshot.DataUnavailable) as caught:
        snapshot.fetch_turnover("2026-10-28", levels=levels)
    assert "空数据" in str(caught.value)


def test_partial_message_does_not_list_a_degraded_but_present_reading():
    """有缺项时的横幅只点名缺的；换过源但有读数的换手率不该混在里面。"""
    gaps = [
        {"step": "margin", "item": "融资余额缺失", "error": "empty"},
        {"step": "turnover", "item": "换手率降级", "error": "同花顺 ConnectionError，已用腾讯"},
    ]
    message = snapshot.partial_message(gaps)
    assert "融资余额缺失" in message
    assert "换手率降级" not in message, "软降级不列进缺项清单"
    assert "已用腾讯" in message, "换源信息仍要在末尾说清，不能丢"
    assert snapshot._short_of_reading(gaps) == [gaps[0]]


def test_empty_usable_list_never_divides_by_zero(monkeypatch):
    monkeypatch.setattr(snapshot, "TURNOVER_MIN_UNIVERSE", 0)
    with pytest.raises(snapshot.DataUnavailable):
        snapshot._distinct_rates([], "code", "hsl", "腾讯排行榜")


def test_ths_items_tolerates_a_non_mapping_items_field():
    assert snapshot._ths_items('quotebridge_x({"items": [1, 2]})') == {}


def test_tencent_non_json_body_degrades_instead_of_aborting(monkeypatch):
    class _TextResponse:
        def raise_for_status(self):
            return None

        def json(self):
            raise ValueError("Expecting value")

    monkeypatch.setattr(snapshot.requests, "get", lambda *a, **k: _TextResponse())
    with pytest.raises(snapshot.DataUnavailable) as caught:
        snapshot._tencent_page(0)
    assert "非 JSON" in str(caught.value)


def test_whitespace_symbol_is_treated_as_not_provided(monkeypatch):
    calls = []
    levels = _levels(("sina", _ok(3.16, calls, "sina")))
    body = snapshot.fetch_turnover("2026-10-28", symbol="   ", levels=levels)
    assert body["turnover_source"] == "sina"


def test_note_budget_never_truncates_a_reason_twice():
    calls = []
    levels = _levels(
        ("ths", _fail(ConnectionError("同花顺" + "x" * 300), calls, "ths")),
        ("eastmoney", _fail(ConnectionError("东方财富" + "y" * 300), calls, "eastmoney")),
        ("tencent", _fail(ConnectionError("腾讯" + "z" * 300), calls, "tencent")),
        ("sina", _ok(3.16, calls, "sina")),
    )
    note = snapshot.fetch_turnover("2026-10-28", levels=levels)[snapshot.MISSING_KEY][0]["error"]
    # 「，已用某级」这段结论也要算在预算里：整条说明不得超过 TURNOVER_NOTE_MAX
    assert len(note) <= snapshot.TURNOVER_NOTE_MAX
    assert note.endswith("已用新浪")
    for label in ("同花顺", "东方财富", "腾讯"):
        assert label in note
