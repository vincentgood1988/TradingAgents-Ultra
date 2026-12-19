"""板块资金流单位归一（B7）与缺因子重归一（B8）：两条口径的回归护栏。"""

from __future__ import annotations

import pathlib

import pytest

from fusion.sector import heat, rotation
from fusion.sector.rotation import SectorService

#: 同一数值的三处口径：东财按元给 9.6e9，同花顺按亿元给 96.0，折算后必须同为量级。
BANK_YUAN = 9.6e9
BANK_YI = 96.0


class _Frame:
    """降级链只用到 ``empty`` 与 ``to_dict``，不引入 pandas。"""

    def __init__(self, rows=None) -> None:
        self._rows = [dict(row) for row in (rows or [])]

    @property
    def empty(self) -> bool:
        return not self._rows

    def to_dict(self, orient: str = "records"):
        assert orient == "records"
        return [dict(row) for row in self._rows]


class _Loader:
    """按方法名挂假接口：没挂的方法调用即 ``AttributeError``，等价于源里没有这个函数。"""

    def __init__(self, **methods) -> None:
        self.calls = []
        for name, method in methods.items():
            setattr(self, name, self._record(name, method))

    def _record(self, name, method):
        def _call(*args, **kwargs):
            self.calls.append((name, kwargs))
            return method(*args, **kwargs)

        return _call

    def count(self, name: str) -> int:
        return sum(1 for called, _ in self.calls if called == name)


def _rows(rows):
    return lambda *args, **kwargs: _Frame(rows)


THS_SUMMARY = [
    {"板块": "银行", "涨跌幅": 1.34, "净流入": BANK_YI, "上涨家数": 40, "下跌家数": 1,
     "领涨股": "沪农商行", "领涨股-涨跌幅": 4.22},
    {"板块": "半导体", "涨跌幅": -4.56, "净流入": -86.86, "上涨家数": 11, "下跌家数": 179,
     "领涨股": "中芯国际", "领涨股-涨跌幅": 6.42},
]

THS_FIVE_DAY = [
    {"行业": "银行", "净额": -15.50, "阶段涨跌幅": "-0.29%"},
    {"行业": "半导体", "净额": 20.97, "阶段涨跌幅": "-4.89%"},
]

#: 新浪行业板块（49 行）：腾讯两路都挂时，涨跌幅由它接管；它没有换手率列。
SINA_SPOT = [
    {"label": "new_hy00", "板块": "银行", "涨跌幅": 1.34,
     "个股-涨跌幅": 4.22, "股票名称": "沪农商行"},
    {"label": "new_hy01", "板块": "半导体", "涨跌幅": -4.56,
     "个股-涨跌幅": 6.42, "股票名称": "中芯国际"},
]

EM_TODAY = [
    {"名称": "银行", "今日涨跌幅": 1.34, "今日主力净流入-净额": BANK_YUAN},
]

EM_WEEK = [{"名称": "银行", "5日主力净流入-净额": -15.5e8}]


def _flow_ths(fake: _Loader):
    return heat._load_flow_ths(fake)


# ---------------------------------------------------------------------------
# B7：同一数值两条通路进来，归一后量级一致
# ---------------------------------------------------------------------------

def test_ths_flow_is_converted_to_yuan_at_the_exit():
    rows = _flow_ths(_Loader(stock_board_industry_summary_ths=_rows(THS_SUMMARY)))

    by_name = {row["sector_name"]: row for row in rows}
    assert by_name["银行"]["net_inflow"] == pytest.approx(BANK_YUAN)
    assert by_name["半导体"]["net_inflow"] == pytest.approx(-86.86 * heat.YI)
    assert by_name["银行"]["net_inflow_unit"] == heat.UNIT_YUAN
    assert by_name["银行"]["net_inflow_source_unit"] == heat.UNIT_YI


def test_same_amount_from_two_sources_lands_in_the_same_magnitude(monkeypatch):
    ths = _flow_ths(_Loader(stock_board_industry_summary_ths=_rows(THS_SUMMARY)))
    monkeypatch.setattr(
        heat,
        "_tencent_rank_items",
        lambda: [{"name": "银行", "code": "pt01801120", "zljlr": BANK_YUAN / heat.WAN}],
    )
    tencent = heat._load_flow_tencent()

    ths_bank = next(row for row in ths if row["sector_name"] == "银行")["net_inflow"]
    tencent_bank = next(row for row in tencent if row["sector_name"] == "银行")["net_inflow"]
    ratio = max(abs(ths_bank), abs(tencent_bank)) / min(abs(ths_bank), abs(tencent_bank))
    assert ratio <= 2.0, f"两条通路归一口径应同量级，实测比值 {ratio:.3g}"
    assert tencent_bank == pytest.approx(BANK_YUAN)


def test_heat_does_not_scale_the_amount_a_second_time(monkeypatch):
    ths_rows = _flow_ths(_Loader(stock_board_industry_summary_ths=_rows(THS_SUMMARY)))
    monkeypatch.setattr(
        heat,
        "_tencent_rank_items",
        lambda: [{"name": "银行", "code": "pt01801120", "zljlr": BANK_YUAN / heat.WAN}],
    )
    tencent_rows = heat._load_flow_tencent()
    ths_scored = {
        row["sector_name"]: row
        for row in heat.compute_heat(heat.merge_cross_section([], ths_rows))
    }
    tencent_scored = {
        row["sector_name"]: row
        for row in heat.compute_heat(heat.merge_cross_section([], tencent_rows))
    }

    assert ths_scored["银行"]["factors"]["net_inflow"] == pytest.approx(
        tencent_scored["银行"]["factors"]["net_inflow"]
    )



def test_every_flow_row_carries_a_unit_field():
    ths = _flow_ths(_Loader(stock_board_industry_summary_ths=_rows(THS_SUMMARY)))
    assert {row["net_inflow_unit"] for row in ths} == {heat.UNIT_YUAN}
    merged = heat.merge_cross_section([], ths)
    assert {row["net_inflow_unit"] for row in merged} == {heat.UNIT_YUAN}


def test_unit_conversion_has_a_single_call_site():
    source = pathlib.Path(heat.__file__).read_text(encoding="utf-8")
    assert source.count("* YI") == 1, "换算点必须唯一，下游不得再补乘 1e8"


# ---------------------------------------------------------------------------
# B8：同花顺 5 日口径接进来；接不到就留空
# ---------------------------------------------------------------------------

def test_ths_five_day_inflow_comes_from_the_five_day_rank_page():
    fake = _Loader(
        stock_board_industry_summary_ths=_rows(THS_SUMMARY),
        stock_fund_flow_industry=_rows(THS_FIVE_DAY),
    )

    by_name = {row["sector_name"]: row for row in _flow_ths(fake)}

    assert by_name["银行"]["net_inflow_5d"] == pytest.approx(-15.50 * heat.YI)
    assert by_name["半导体"]["net_inflow_5d"] == pytest.approx(20.97 * heat.YI)
    assert by_name["银行"]["net_inflow_5d_source"] == "ths_fund_flow_industry_5d"
    assert fake.calls[0][1] == {"symbol": "5日排行"}, "5 日口径必须取同花顺 5 日排行这一页"


def test_ths_five_day_stays_empty_when_the_page_is_absent(caplog):
    fake = _Loader(stock_board_industry_summary_ths=_rows(THS_SUMMARY))

    with caplog.at_level("WARNING", logger="fusion.sector.heat"):
        rows = _flow_ths(fake)

    assert [row["net_inflow_5d"] for row in rows] == [None, None]
    assert all(row["net_inflow"] is not None for row in rows), "5 日取不到不影响今日口径"
    assert any("5 日资金流取数失败" in record.getMessage() for record in caplog.records)


def test_ths_five_day_failure_does_not_break_the_today_level():
    fake = _Loader(
        stock_board_industry_summary_ths=_rows(THS_SUMMARY),
        stock_fund_flow_industry=lambda **kwargs: (_ for _ in ()).throw(RuntimeError("5 日页超时")),
    )

    rows = _flow_ths(fake)

    assert len(rows) == 2 and rows[0]["net_inflow"] == pytest.approx(BANK_YUAN)


def test_conclusion_never_reports_a_fake_zero_without_five_day_data():
    rows = heat.compute_heat(heat.merge_cross_section([], _flow_ths(
        _Loader(stock_board_industry_summary_ths=_rows(THS_SUMMARY))
    )))
    payload = rotation.analyze_payload("2026-10-28", rotation.enrich(rows))

    assert payload["conclusion"]["net_inflow_5d"] is None
    flow_agent = payload["agents"][2]
    assert "缺值" in flow_agent["summary"]
    assert "+0.0 亿" not in flow_agent["summary"]


def test_conclusion_sums_five_day_inflow_in_yi():
    fake = _Loader(
        stock_board_industry_summary_ths=_rows(THS_SUMMARY),
        stock_fund_flow_industry=_rows(THS_FIVE_DAY),
    )
    rows = heat.compute_heat(heat.merge_cross_section([], _flow_ths(fake)))
    payload = rotation.analyze_payload("2026-10-28", rotation.enrich(rows))

    assert payload["conclusion"]["net_inflow_5d"] == pytest.approx(-15.50 + 20.97, abs=0.01)


# ---------------------------------------------------------------------------
# B8：缺因子按可用因子重归一
# ---------------------------------------------------------------------------

def test_missing_turnover_renormalizes_instead_of_scoring_fifty():
    row = {"sector_name": "缺换手", "change_pct": 3.0, "net_inflow": 5.0e8, "turnover": None}

    scored = heat.score_sector(row, 1.0e9)

    assert scored["missing_factors"] == ["turnover"]
    assert scored["factors"]["turnover"] is None
    weights = scored["weights_used"]
    assert sum(weights.values()) == pytest.approx(1.0)
    assert weights["change_pct"] / weights["net_inflow"] == pytest.approx(
        heat.WEIGHTS["change_pct"] / heat.WEIGHTS["net_inflow"], rel=1e-3
    )
    expected = (
        weights["change_pct"] * 75.0
        + weights["net_inflow"] * heat.inflow_score(5.0e8, 1.0e9)
    )
    assert scored["heat"] == pytest.approx(expected, abs=0.05)
    assert scored["heat"] != pytest.approx(
        0.47 * 75.0 + 0.35 * heat.inflow_score(5.0e8, 1.0e9) + 0.18 * 50.0, abs=0.05
    ), "缺因子不得按 50 分参与"


def test_complete_row_uses_the_declared_weights():
    row = {"sector_name": "全量", "change_pct": 3.0, "net_inflow": 5.0e8, "turnover": 4.0}

    scored = heat.score_sector(row, 1.0e9)

    assert scored["missing_factors"] == []
    assert scored["weights_used"] == pytest.approx(dict(heat.WEIGHTS))


def test_row_without_any_factor_stays_neutral_and_lists_them_all():
    scored = heat.score_sector({"sector_name": "全缺"}, 1.0)

    assert scored["missing_factors"] == list(heat.WEIGHTS)
    assert scored["heat"] == heat.NEUTRAL_HEAT
    assert scored["weights_used"] == {}
    assert set(scored["factors"].values()) == {None}


def test_heat_stays_in_range_with_any_mixture_of_missing_factors():
    rows = [
        {"sector_name": "A", "change_pct": 2.0, "net_inflow": 3.0e8, "turnover": 3.0},
        {"sector_name": "B", "change_pct": -3.0, "net_inflow": None, "turnover": 2.0},
        {"sector_name": "C", "change_pct": None, "net_inflow": -9.0e8, "turnover": None},
        {"sector_name": "D", "change_pct": None, "net_inflow": None, "turnover": None},
    ]

    scored = heat.compute_heat(rows)

    assert all(0.0 <= item["heat"] <= 100.0 for item in scored)
    assert {item["sector_name"]: item["missing_factors"] for item in scored} == {
        "A": [],
        "B": ["net_inflow"],
        "C": ["change_pct", "turnover"],
        "D": ["change_pct", "net_inflow", "turnover"],
    }


def test_payload_lists_missing_factors_per_sector_and_for_the_cross_section():
    rows = heat.compute_heat(
        [
            {"sector_name": "有换手", "change_pct": 2.0, "net_inflow": 3.0e8, "turnover": 3.0},
            {"sector_name": "缺换手", "change_pct": 1.0, "net_inflow": 1.0e8, "turnover": None},
        ]
    )

    payload = rotation.build_payload("2026-10-28", rows)

    report = payload["missing_factors"]
    assert report["missing"] == ["turnover"]
    assert report["total"] == 2
    assert report["factors"]["turnover"] == {"missing": 1, "present": 1}
    cards = {card["sector_name"]: card for card in payload["sectors"]}
    assert cards["缺换手"]["missing_factors"] == ["turnover"]
    assert cards["有换手"]["missing_factors"] == []
    assert cards["有换手"]["weights_used"]["change_pct"] == pytest.approx(
        heat.WEIGHTS["change_pct"], rel=1e-3
    )


def test_old_rows_without_recorded_missing_factors_are_inferred_from_values():
    rows = rotation.build_payload(
        "2026-10-28",
        [{"sector_name": "旧行", "change_pct": 1.0, "net_inflow": 1.0e8, "turnover": None}],
    )

    assert rows["sectors"][0]["missing_factors"] == ["turnover"]


# ---------------------------------------------------------------------------
# B8：concentration 改名 leader_pct 并退出热度
# ---------------------------------------------------------------------------

def test_leader_pct_is_carried_through_the_tencent_rank_loader(monkeypatch):
    monkeypatch.setattr(
        heat,
        "_tencent_rank_items",
        lambda: [
            {
                "name": "银行",
                "code": "pt01801120",
                "zdf": 1.34,
                "hsl": 2.0,
                "lzg": {"name": "沪农商行", "zdf": 4.22},
            }
        ],
    )

    rows = heat._load_board_tencent()

    assert rows[0]["sector_name"] == "银行"
    assert rows[0]["leader_pct"] == pytest.approx(4.22)
    assert "concentration" not in rows[0]



def test_leader_pct_does_not_move_the_heat_score():
    base = {"change_pct": 2.0, "net_inflow": 3.0e8, "turnover": 3.0}

    low = heat.score_sector({**base, "leader_pct": 0.5}, 1.0e9)
    high = heat.score_sector({**base, "leader_pct": 9.9}, 1.0e9)

    assert low["heat"] == high["heat"]
    assert "concentration" not in low["weights_used"]


def test_sector_card_exposes_leader_pct_not_concentration():
    merged = heat.merge_cross_section(
        [{"sector_name": "银行", "change_pct": 1.34, "leader_pct": 4.22}],
        [{"sector_name": "银行", "net_inflow": 1.0e9, "net_inflow_unit": heat.UNIT_YUAN}],
    )
    rows = heat.compute_heat(merged)

    card = rotation.sector_card(rotation.enrich(rows)[0])

    assert card["leader_pct"] == pytest.approx(4.22)
    assert "concentration" not in card
    assert card["missing_factors"] == ["turnover"]
    assert card["net_inflow_unit"] == heat.UNIT_YUAN


def test_sector_card_reads_leader_pct_back_from_stored_detail():
    card = rotation.sector_card(
        {
            "sector_name": "银行",
            "heat": 77.7,
            "detail": {"leader_pct": 4.22, "missing_factors": ["turnover"]},
        }
    )

    assert card["leader_pct"] == pytest.approx(4.22)
    assert card["missing_factors"] == ["turnover"]
    assert card["net_inflow_unit"] == heat.UNIT_UNKNOWN, "落库行没记单位，不按元报"


# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# 端到端：行情降级到新浪、资金流降到同花顺时，端点不再给 0.0
# ---------------------------------------------------------------------------

def test_analyze_after_degraded_refresh_reports_real_five_day_flow(
    sector_engine, monkeypatch
):
    from fusion.config import registry, reload_config

    def _down(*args, **kwargs):
        raise RuntimeError("腾讯板块接口断连")

    monkeypatch.setattr(heat, "_load_board_tencent", _down)
    monkeypatch.setattr(heat, "_load_board_tencent_pt", _down)
    monkeypatch.setattr(heat, "_load_flow_tencent", _down)
    fake = _Loader(
        stock_board_industry_summary_ths=_rows(THS_SUMMARY),
        stock_fund_flow_industry=_rows(THS_FIVE_DAY),
        stock_sector_spot=_rows(SINA_SPOT),
    )
    service = SectorService(loader=fake, engine=sector_engine)
    registry.save_overrides({"FUSION_SECTOR_LIVE": "true", "FUSION_ENABLE_SECTOR": "true"})
    reload_config()
    try:
        refreshed = service.refresh("2026-10-28")
        body = rotation.analyze_payload("2026-10-28", rotation.enrich(heat.load_day(
            "2026-10-28", engine=sector_engine
        )))
    finally:
        registry.clear_overrides()
        reload_config()

    assert refreshed["status"] == heat.STATUS_SUCCESS
    assert body["conclusion"]["net_inflow_5d"] == pytest.approx(-15.50 + 20.97, abs=0.01)
    assert body["conclusion"]["net_inflow_5d"] != 0.0
    assert all(0.0 <= item["heat"] <= 100.0 for item in body["items"])
    assert body["missing_factors"]["missing"] == ["turnover"]
    stored = heat.load_day("2026-10-28", engine=sector_engine)
    assert stored[0]["net_inflow"] is not None and abs(stored[0]["net_inflow"]) > heat.YI
