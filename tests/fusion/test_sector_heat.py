"""板块热度：四因子口径、横截面排序、两段数据对齐与落库幂等。"""

from __future__ import annotations

import pytest

from fusion.sector import heat


def test_heat_scores_stay_in_range_and_ranked():
    scored = heat.compute_heat(heat.demo_rows())
    assert len(scored) == 18
    assert all(0.0 <= item["heat"] <= 100.0 for item in scored)
    assert [item["rank"] for item in scored] == list(range(1, 19))
    heats = [item["heat"] for item in scored]
    assert heats == sorted(heats, reverse=True)
    assert scored[0]["sector_name"] == "计算机"
    assert scored[0]["heat_level"] in {label for _, label in heat.HEAT_LEVELS}


def test_heat_rises_with_stronger_inputs():
    weak = {
        "sector_name": "弱势板块",
        "change_pct": -3.0,
        "net_inflow": -8.0e8,
        "turnover": 1.0,
        "leader_pct": 1.0,
    }
    strong = {
        "sector_name": "强势板块",
        "change_pct": 3.0,
        "net_inflow": 8.0e8,
        "turnover": 6.0,
        "leader_pct": 8.0,
    }
    scored = heat.compute_heat([weak, strong])
    assert scored[0]["sector_name"] == "强势板块"
    assert scored[0]["heat"] > scored[1]["heat"]
    assert scored[0]["factors"]["change_pct"] > 50.0 > scored[1]["factors"]["change_pct"]
    assert scored[0]["factors"]["net_inflow"] > 50.0 > scored[1]["factors"]["net_inflow"]


def test_heat_weights_sum_to_one():
    assert round(sum(heat.WEIGHTS.values()), 6) == 1.0
    assert set(heat.WEIGHTS) == {"change_pct", "net_inflow", "turnover"}
    assert "concentration" not in heat.WEIGHTS, "领涨股涨跌幅不是集中度，已改名 leader_pct 并退出权重"


def test_empty_cross_section_stays_empty():
    assert heat.compute_heat([]) == []
    assert heat.heat_level(None) == "寒冷"


def test_merge_aligns_two_sources_without_guessing():
    board = [
        {
            "sector_code": "BK0001",
            "sector_name": "半导体",
            "change_pct": 3.82,
            "turnover": 4.6,
            "up_count": 82,
            "down_count": 9,
            "leader": "中芯国际",
            "leader_pct": 8.1,
        },
        {
            "sector_code": "BK0002",
            "sector_name": "银行",
            "change_pct": 0.36,
            "turnover": 0.9,
            "up_count": 26,
            "down_count": 14,
            "leader": "招商银行",
            "leader_pct": 1.2,
        },
    ]
    flow = [{"sector_name": "半导体", "net_inflow": 1.5e9, "net_inflow_5d": 1.9e9}]
    merged = {item["sector_name"]: item for item in heat.merge_cross_section(board, flow)}
    assert merged["半导体"]["net_inflow"] == pytest.approx(1.5e9)
    assert merged["半导体"]["net_inflow_5d"] == pytest.approx(1.9e9)
    # 缺资金流的一段留空，不臆造 0 以外的猜测值
    assert merged["银行"]["net_inflow"] is None
    assert merged["半导体"]["breadth"] == pytest.approx(82 / 91 * 100, rel=1e-3)


def test_flow_only_row_keeps_missing_quote_fields_empty():
    merged = heat.merge_cross_section(
        [], [{"sector_name": "概念板块", "net_inflow": 1.0e8, "change_pct": 1.1}]
    )
    assert len(merged) == 1
    assert merged[0]["turnover"] is None and merged[0]["breadth"] is None
    assert merged[0]["change_pct"] == pytest.approx(1.1)


def test_replace_day_is_idempotent(sector_engine):
    rows = heat.compute_heat(heat.demo_rows())
    for item in rows:
        item["trade_date"] = "2026-03-03"
    first = heat.replace_day("2026-03-03", rows, engine=sector_engine)
    second = heat.replace_day("2026-03-03", rows, engine=sector_engine)
    assert first == second == 18
    stored = heat.load_day("2026-03-03", engine=sector_engine)
    assert len(stored) == 18
    assert stored[0]["sector_name"] == "计算机"
    assert stored[0]["detail"]["heat_level"] in {label for _, label in heat.HEAT_LEVELS}
    assert heat.latest_trade_date(engine=sector_engine) == "2026-03-03"


def test_load_recent_groups_by_day(sector_engine):
    for day in ("2026-03-02", "2026-03-03"):
        rows = heat.compute_heat(heat.demo_rows()[:2])
        for item in rows:
            item["trade_date"] = day
        heat.replace_day(day, rows, engine=sector_engine)
    grouped = heat.load_recent(5, engine=sector_engine)
    assert list(grouped) == ["2026-03-02", "2026-03-03"]
    assert len(grouped["2026-03-03"]) == 2


class _FakeFrame:
    def __init__(self, records):
        self._records = list(records)
        self.empty = not self._records

    def to_dict(self, orient="records"):
        return list(self._records)


class _FakeAkshare:
    def __init__(self, board=None, today=None, week=None):
        self.board = _FakeFrame(board or [])
        self.today = _FakeFrame(today or [])
        self.week = _FakeFrame(week or [])
        self.calls = 0

    def stock_board_industry_name_em(self):
        self.calls += 1
        return self.board

    def stock_sector_fund_flow_rank(self, indicator="今日", sector_type="行业资金流"):
        self.calls += 1
        return self.week if indicator == "5日" else self.today



def test_flow_adapter_falls_back_to_ths_summary(monkeypatch):
    """腾讯一取不到时，净流入换到同花顺汇总；出口折成元，5 日不拿今日顶替。"""
    monkeypatch.setattr(
        heat, "_load_flow_tencent", lambda: (_ for _ in ()).throw(RuntimeError("腾讯一断连"))
    )
    adapter = heat.SectorFlowAdapter(loader=_SectorFake(summary=_THS_ROWS))
    adapter.enabled = lambda: True

    rows = {row["sector_name"]: row for row in adapter.fetch()}

    assert rows["半导体"]["net_inflow"] == pytest.approx(13.27 * heat.YI)
    assert rows["银行"]["net_inflow"] == pytest.approx(-2.11 * heat.YI)
    assert rows["半导体"]["net_inflow_unit"] == heat.UNIT_YUAN
    assert rows["半导体"]["net_inflow_source_unit"] == heat.UNIT_YI
    assert rows["半导体"]["source"] == heat.THS_FLOW_SOURCE
    assert rows["半导体"]["net_inflow_5d"] is None, "同花顺汇总只有今日口径，5 日不得拿今日冒充"
    assert adapter.last_attempts
    assert heat.SOURCE_TENCENT_RANK in adapter.last_attempts[0]["message"]



def test_adapters_are_disabled_when_switch_off():
    """运营层显式关掉板块模块后适配器不取数；零配置下默认是开启的（B22）。"""
    from fusion.config import FusionConfig

    adapter = heat.SectorBoardAdapter(
        FusionConfig({"FUSION_ENABLE_SECTOR": "false"}), loader=_FakeAkshare()
    )
    assert adapter.enabled() is False
    with pytest.raises(Exception):
        adapter.fetch()
    assert heat.SectorBoardAdapter(loader=_FakeAkshare()).enabled() is True


def test_normalize_and_resolve_trade_date():
    assert heat.normalize_trade_date("20260303") == "2026-03-03"
    assert heat.normalize_trade_date("2026-03-03") == "2026-03-03"
    assert heat.normalize_trade_date("2026-03") == ""
    assert heat.resolve_trade_date("20260303") == "2026-03-03"
    assert len(heat.resolve_trade_date()) == 10


# ---------------------------------------------------------------------------
# 换手率断供：腾讯两路都没有换手率、合成级也没装配时必须留空，并让缺因子与落库一致
# ---------------------------------------------------------------------------

_REMOTE_CLOSED = (
    "('Connection aborted.', RemoteDisconnected('Remote end closed connection without response'))"
)

#: 同花顺行业汇总的真实列（样例值取自 2026-11-30 实测输出）：没有「换手率」字段。
_THS_ROWS = [
    {
        "序号": 1,
        "板块": "半导体",
        "涨跌幅": 5.59,
        "总成交量": 4570.87,
        "总成交额": 3082.02,
        "净流入": 13.27,
        "上涨家数": 184,
        "下跌家数": 6,
        "均价": 67.42,
        "领涨股": "华海诚科",
        "领涨股-最新价": 94.02,
        "领涨股-涨跌幅": 20.0,
    },
    {
        "序号": 2,
        "板块": "银行",
        "涨跌幅": 0.36,
        "总成交量": 512.10,
        "总成交额": 88.20,
        "净流入": -2.11,
        "上涨家数": 26,
        "下跌家数": 14,
        "均价": 7.11,
        "领涨股": "招商银行",
        "领涨股-最新价": 41.03,
        "领涨股-涨跌幅": 1.2,
    },
]


def test_degraded_board_day_keeps_turnover_empty_and_persists_the_gap(
    sector_engine, monkeypatch
):
    """腾讯两路都没换手率、合成级也没装配：落库 turnover 全空，缺因子按列值算。"""
    from sqlalchemy import text

    from fusion.sector import rotation

    def _down(*args, **kwargs):
        raise RuntimeError(_REMOTE_CLOSED)

    monkeypatch.setattr(heat, "_load_board_tencent", _down)
    monkeypatch.setattr(heat, "_load_board_tencent_pt", _down)
    monkeypatch.setattr(
        heat,
        "_load_board_sina",
        lambda loader: [
            {"sector_code": "new_hy00", "sector_name": "半导体", "change_pct": 5.59,
             "turnover": None, "up_count": None, "down_count": None,
             "leader": "华海诚科", "leader_pct": 20.0, "source": "sector_board_sina"},
            {"sector_code": "new_hy01", "sector_name": "银行", "change_pct": 0.36,
             "turnover": None, "up_count": None, "down_count": None,
             "leader": "招商银行", "leader_pct": 1.2, "source": "sector_board_sina"},
        ],
    )
    monkeypatch.setattr(heat, "_load_flow_tencent", _down)
    monkeypatch.setattr(
        heat,
        "_load_flow_ths",
        lambda loader: [
            {"sector_name": "半导体", "net_inflow": 1.327e9, "net_inflow_5d": 9.0e8,
             "net_inflow_unit": heat.UNIT_YUAN, "source": heat.THS_FLOW_SOURCE,
             "align_by_name": True},
            {"sector_name": "银行", "net_inflow": -2.11e8, "net_inflow_5d": -3.0e8,
             "net_inflow_unit": heat.UNIT_YUAN, "source": heat.THS_FLOW_SOURCE,
             "align_by_name": True},
        ],
    )

    board_adapter = heat.SectorBoardAdapter(loader=object())
    board_adapter.enabled = lambda: True
    board = board_adapter.fetch()
    flow_adapter = heat.SectorFlowAdapter(loader=object())
    flow_adapter.enabled = lambda: True
    flow = flow_adapter.fetch()

    day = "2026-03-05"
    scored = heat.compute_heat(heat.merge_cross_section(board, flow))
    for item in scored:
        item["trade_date"] = day
    heat.replace_day(day, scored, engine=sector_engine)

    stored = heat.load_day(day, engine=sector_engine)
    assert len(stored) == 2
    assert all(row["turnover"] is None for row in stored), "腾讯两路都没换手率，不得拿别的字段顶"
    assert all(row["detail"]["missing_factors"] == ["turnover"] for row in stored)
    board_messages = "；".join(item["message"] for item in board_adapter.last_attempts)
    assert heat.SOURCE_TENCENT_RANK in board_messages
    assert heat.SOURCE_TENCENT_PT in board_messages
    assert heat.SOURCE_SINA_MEMBERS in board_messages
    assert flow_adapter.last_attempts
    assert heat.SOURCE_TENCENT_RANK in flow_adapter.last_attempts[0]["message"]

    body = rotation.build_payload(day, stored)
    assert body["missing_factors"]["missing"] == ["turnover"]
    assert body["missing_factors"]["factors"]["turnover"] == {"missing": 2, "present": 0}
    with sector_engine.connect() as conn:
        null_rows = conn.execute(
            text(
                "SELECT COUNT(*) FROM fusion_sector_signal "
                "WHERE trade_date = :day AND turnover IS NULL"
            ),
            {"day": day},
        ).scalar()
    assert null_rows == body["missing_factors"]["factors"]["turnover"]["missing"]


def test_replace_day_makes_missing_factors_follow_the_stored_columns(sector_engine):
    """写库口按列值重算缺因子：调用方传的清单与列值不一致时，接口只认列值。"""
    from fusion.sector import rotation

    day = "2026-03-06"
    heat.replace_day(
        day,
        [
            {
                "sector_code": "A",
                "sector_name": "缺换手",
                "change_pct": 2.0,
                "net_inflow": 1.0e8,
                "turnover": None,
                "rank": 1,
                "missing_factors": [],
            },
            {
                "sector_code": "B",
                "sector_name": "有换手",
                "change_pct": 1.0,
                "net_inflow": 2.0e8,
                "turnover": 3.5,
                "rank": 2,
                "detail": {"missing_factors": ["turnover"]},
            },
        ],
        engine=sector_engine,
    )

    stored = {row["sector_name"]: row for row in heat.load_day(day, engine=sector_engine)}
    assert stored["缺换手"]["turnover"] is None
    assert stored["缺换手"]["detail"]["missing_factors"] == ["turnover"]
    assert stored["有换手"]["turnover"] == pytest.approx(3.5)
    assert stored["有换手"]["detail"]["missing_factors"] == []

    body = rotation.build_payload(day, list(stored.values()))
    assert body["missing_factors"]["factors"]["turnover"] == {"missing": 1, "present": 1}
    assert body["missing_factors"]["missing"] == ["turnover"]


# ---------------------------------------------------------------------------
# 净流入：同花顺行情层自带该列；跨命名体系不硬配，配不上必须留痕
# ---------------------------------------------------------------------------




def test_ths_flow_source_is_second_in_the_net_inflow_chain():
    """同花顺是 net_inflow 的二级源：出口折元，并按精确同名声明可挂接。"""
    spec = heat.get_field(heat.FIELD_NET_INFLOW)
    assert spec.sources == (heat.SOURCE_TENCENT_RANK, heat.SOURCE_THS_FLOW)

    rows = {
        row["sector_name"]: row
        for row in heat._load_flow_ths(_SectorFake(summary=_THS_ROWS))
    }

    assert rows["半导体"]["net_inflow"] == pytest.approx(13.27 * heat.YI)
    assert rows["银行"]["net_inflow"] == pytest.approx(-2.11 * heat.YI)
    assert rows["半导体"]["net_inflow_unit"] == heat.UNIT_YUAN
    assert rows["半导体"]["net_inflow_source_unit"] == heat.UNIT_YI
    assert rows["半导体"]["source"] == heat.THS_FLOW_SOURCE
    assert rows["半导体"]["align_by_name"] is True


def test_merge_same_source_family_pairs_net_inflow_and_records_the_trace():
    board = [
        {"sector_name": "半导体", "change_pct": 5.59, "source": "sector_board_ths",
         "net_inflow": 13.27 * heat.YI, "net_inflow_unit": heat.UNIT_YUAN},
        {"sector_name": "银行", "change_pct": 0.36, "source": "sector_board_ths",
         "net_inflow": -2.11 * heat.YI, "net_inflow_unit": heat.UNIT_YUAN},
    ]
    flow = [
        {"sector_name": "半导体", "net_inflow": 13.27 * heat.YI, "net_inflow_5d": 2.0e9,
         "net_inflow_unit": heat.UNIT_YUAN, "source": "sector_flow_ths"},
        {"sector_name": "银行", "net_inflow": -2.11 * heat.YI,
         "net_inflow_unit": heat.UNIT_YUAN, "source": "sector_flow_ths"},
    ]
    trace: dict = {}

    merged = {row["sector_name"]: row for row in heat.merge_cross_section(board, flow, trace)}

    assert merged["半导体"]["net_inflow"] == pytest.approx(13.27 * heat.YI)
    assert merged["半导体"]["net_inflow_5d"] == pytest.approx(2.0e9)
    assert merged["半导体"]["net_inflow_source"] == "sector_flow_ths"
    assert merged["半导体"]["net_inflow_gap"] == ""
    assert trace["aligned"] is True
    assert trace["board_source"] == "sector_board_ths"
    assert trace["flow_source"] == "sector_flow_ths"
    assert (trace["board_rows"], trace["flow_rows"], trace["matched"]) == (2, 2, 2)
    assert trace["unmatched_flow"] == 0 and trace["missing_net_inflow"] == 0


class _SectorFake:
    """新浪行情与同花顺汇总两张表的固定样本：列名与样例值取自 2026-11-30 实测。"""

    def __init__(self, spots=None, summary=None):
        self._spots = spots or []
        self._summary = summary or []

    def stock_sector_spot(self, indicator="新浪行业"):
        return _FakeFrame(self._spots)

    def stock_board_industry_summary_ths(self):
        return _FakeFrame(self._summary)





def test_missing_factor_report_keeps_each_field_gap_apart(sector_engine):
    """读接口只读库：净流入的「名字没配上」与「同名但源没给值」按字段留痕，互不冒充。"""
    from fusion.sector import rotation

    day = "2026-03-09"
    board = [
        {"sector_code": "new_hy00", "sector_name": "半导体", "change_pct": 5.59,
         "turnover": None, "source": "sector_board_sina"},
        {"sector_code": "new_hy01", "sector_name": "银行", "change_pct": 0.36,
         "turnover": None, "source": "sector_board_sina"},
        {"sector_code": "new_hy02", "sector_name": "煤炭", "change_pct": 1.42,
         "turnover": None, "source": "sector_board_sina"},
        {"sector_code": "new_hy03", "sector_name": "钢铁", "change_pct": -0.5,
         "turnover": None, "source": "sector_board_sina"},
    ]
    flow = [
        {"sector_name": "半导体", "net_inflow": 1.327e9, "source": heat.THS_FLOW_SOURCE,
         "align_by_name": True},
        {"sector_name": "银行", "net_inflow": None, "source": heat.THS_FLOW_SOURCE,
         "align_by_name": True},
    ]
    rows = heat.compute_heat(heat.merge_cross_section(board, flow))
    for item in rows:
        item["trade_date"] = day
    heat.replace_day(day, rows, engine=sector_engine)

    body = rotation.build_payload(day, heat.load_day(day, engine=sector_engine))
    gaps = body["missing_factors"]["gaps"]

    assert gaps["net_inflow"]["reasons"] == {
        heat.GAP_SOURCE_LACKS_FIELD: 1,
        heat.GAP_NAME_UNMATCHED: 2,
    }
    assert gaps["net_inflow"]["board_sources"] == {"sector_board_sina": 3}
    assert gaps["net_inflow"]["flow_sources"] == {heat.THS_FLOW_SOURCE: 3}
    assert "turnover" not in gaps, "换手率整段没取到时不编『源没有该字段』"
    assert body["missing_factors"]["missing"] == ["net_inflow", "turnover"]


def test_mixed_families_keep_board_net_inflow_and_do_not_pair_flow():
    """行情走同花顺、资金流走东财：保留行情行自带的净流入，资金流不硬配、5 日口径留空。"""
    board = [
        {"sector_name": "半导体", "change_pct": 5.59, "source": "sector_board_ths",
         "net_inflow": 13.27 * heat.YI, "net_inflow_unit": heat.UNIT_YUAN},
    ]
    flow = [
        {"sector_name": "半导体", "net_inflow": 1.34e9, "net_inflow_5d": 2.0e9,
         "source": "sector_flow"},
    ]
    trace: dict = {}

    merged = heat.merge_cross_section(board, flow, trace)

    assert len(merged) == 1
    assert merged[0]["net_inflow"] == pytest.approx(13.27 * heat.YI), "行情行保留自己的净流入"
    assert merged[0]["net_inflow_5d"] is None, "跨体系不拿另一套行业名的资金流硬配"
    assert merged[0]["net_inflow_gap"] == ""
    assert trace["aligned"] is False and trace["unmatched_flow"] == 1


def test_gap_codes_cover_flow_missing_name_missing_and_field_missing():
    """四个原因码各归各的：整段没取到 / 同名没命中 / 对上了但源没给值。"""
    board = [
        {"sector_name": "半导体", "change_pct": 5.59, "source": "sector_board"},
        {"sector_name": "煤炭", "change_pct": 1.42, "source": "sector_board"},
    ]

    no_flow = heat.merge_cross_section(board, [])
    assert {row["net_inflow_gap"] for row in no_flow} == {heat.GAP_FLOW_SEGMENT_EMPTY}

    partial = heat.merge_cross_section(
        board, [{"sector_name": "半导体", "net_inflow": 1.0e9, "source": "sector_flow"}]
    )
    by_name = {row["sector_name"]: row for row in partial}
    assert by_name["半导体"]["net_inflow"] == pytest.approx(1.0e9)
    assert by_name["半导体"]["net_inflow_gap"] == ""
    assert by_name["煤炭"]["net_inflow_gap"] == heat.GAP_NAME_UNMATCHED
    assert by_name["煤炭"]["flow_source"] == "sector_flow", "段级源回填，指出比对过哪一段"

    empty_field = heat.merge_cross_section(
        board, [{"sector_name": "煤炭", "net_inflow": None, "source": "sector_flow"}]
    )
    coal = next(row for row in empty_field if row["sector_name"] == "煤炭")
    assert coal["net_inflow"] is None
    assert coal["net_inflow_gap"] == heat.GAP_SOURCE_LACKS_FIELD


# ---------------------------------------------------------------------------
# 换手率合成：成分股流通市值加权、覆盖率门槛、合成标识与「直供 / 合成 / 缺失」三态
# ---------------------------------------------------------------------------

#: 两只成分股的固定行情：换手率与流通市值（万元）都来自同一个新浪快照口径。
_COMPOSITE_QUOTES = {
    "600519": {"turnover": 1.0, "nmc": 100.0, "change": 2.0, "name": "贵州茅台"},
    "000002": {"turnover": 5.0, "nmc": 300.0, "change": -1.0, "name": "万科A"},
}


def test_composite_turnover_is_float_cap_weighted():
    row = heat.composite_board_row("白酒", "BK0477", {"600519", "000002"}, _COMPOSITE_QUOTES)

    expected = (1.0 * 100.0 + 5.0 * 300.0) / (100.0 + 300.0)
    assert row["turnover"] == pytest.approx(expected)
    assert row["turnover_source"] == heat.COMPOSITE_SOURCE
    assert row["source"] == heat.COMPOSITE_SOURCE, "合成行不许沿用板块直供源名"
    assert row["turnover_coverage"] == pytest.approx(1.0)
    assert row["change_pct"] == pytest.approx((2.0 * 100.0 - 1.0 * 300.0) / 400.0)
    assert row["leader"] == "贵州茅台"


def test_composite_turnover_stays_empty_below_coverage():
    members = {"600519", "000002", "600000", "601398", "000001"}
    quotes = {code: _COMPOSITE_QUOTES[code] for code in ("600519", "000002")}

    row = heat.composite_board_row("银行", "BK0475", members, quotes)

    assert row["turnover"] is None, "覆盖率 2/5 不足阈值，不许交残缺样本的加权均值"
    assert row["turnover_gap"] == heat.GAP_COMPOSITE_COVERAGE
    assert row["turnover_source"] == heat.COMPOSITE_SOURCE, "值留空也要标出「合成口径样本不足」"
    assert row["turnover_coverage"] == pytest.approx(0.4)


def test_composite_board_without_members_records_the_gap():
    row = heat.composite_board_row("空白板块", "BK9999", set(), _COMPOSITE_QUOTES)

    assert row["turnover"] is None
    assert row["turnover_gap"] == heat.GAP_COMPOSITE_NO_MEMBERS
    assert row["turnover_source"] == heat.COMPOSITE_SOURCE
    assert row["turnover_members"] == 0





def test_composite_inflow_survives_cross_source_flow_and_keeps_its_source():
    """合成行自带的净流入不因资金流槽跨体系而丢，也不被改写成板块源。"""
    board = [
        {
            "sector_name": "银行",
            "source": heat.COMPOSITE_SOURCE,
            "change_pct": 1.0,
            "turnover": 4.0,
            "net_inflow": -2.11 * heat.YI,
            "net_inflow_unit": heat.UNIT_YUAN,
            "net_inflow_source": heat.THS_FLOW_SOURCE,
        }
    ]
    flow = [
        {"sector_name": "银行", "net_inflow": -2.11 * heat.YI, "net_inflow_5d": 1.0e9,
         "source": heat.THS_FLOW_SOURCE}
    ]

    merged = heat.merge_cross_section(board, flow)

    assert len(merged) == 1
    assert merged[0]["net_inflow"] == pytest.approx(-2.11 * heat.YI)
    assert merged[0]["net_inflow_source"] == heat.THS_FLOW_SOURCE
    assert merged[0]["net_inflow_gap"] == "", "有值就不该再写缺口原因"


def test_composite_row_gap_is_not_overwritten_by_the_flow_slot():
    """合成级按字段写下的具体原因，不被资金流槽的「两段没对齐」泛化原因覆盖。"""
    board = [
        {
            "sector_name": "白酒",
            "source": heat.COMPOSITE_SOURCE,
            "change_pct": 1.0,
            "turnover": 4.0,
            "net_inflow": None,
            "net_inflow_gap": heat.GAP_NAME_UNMATCHED,
            "flow_source": heat.THS_FLOW_SOURCE,
        }
    ]
    flow = [{"sector_name": "半导体", "net_inflow": 1.0e8, "source": heat.THS_FLOW_SOURCE}]

    merged = {row["sector_name"]: row for row in heat.merge_cross_section(board, flow)}

    assert merged["白酒"]["net_inflow_gap"] == heat.GAP_NAME_UNMATCHED


def test_missing_factor_report_carries_counts_per_factor():
    """``missing`` 保持名字列表；``missing_detail`` 带上数量，能分出缺多少。"""
    from fusion.sector import rotation

    rows = [
        {"sector_name": "全有", "change_pct": 1.0, "net_inflow": 1.0e8, "turnover": 3.0},
        {"sector_name": "缺资金", "change_pct": 1.0, "net_inflow": None, "turnover": 3.0},
        {"sector_name": "缺两样", "change_pct": 1.0, "net_inflow": None, "turnover": None},
    ]

    report = rotation.missing_factor_report(rows)

    assert report["missing"] == ["net_inflow", "turnover"]
    assert report["missing_detail"] == [
        {"factor": "net_inflow", "missing": 2, "present": 1},
        {"factor": "turnover", "missing": 1, "present": 2},
    ]


def test_composite_turnover_refuses_when_no_board_reaches_coverage(monkeypatch):
    """覆盖率不足时第三级换手率整级失败，交出空值让上层按缺因子留痕。"""
    monkeypatch.setattr(
        heat,
        "_load_industry_universe",
        lambda engine=None: {"银行": {"code": "BK0475", "members": {"600519", "000002", "000001"}}},
    )
    monkeypatch.setattr(
        heat,
        "_fetch_stock_quotes",
        lambda: {"600519": _COMPOSITE_QUOTES["600519"]},
    )

    with pytest.raises(RuntimeError):
        heat._load_turnover_composite(object())



def test_load_industry_universe_reads_local_tables(sector_engine):
    from sqlalchemy import text

    from fusion.picker import industry_map_store

    industry_map_store.ensure_schema(sector_engine)
    with sector_engine.begin() as conn:
        conn.execute(
            text("INSERT INTO fusion_industry_board (board_name, board_code) VALUES (:n, :c)"),
            {"n": "白酒", "c": "BK0477"},
        )
        conn.execute(
            text("INSERT INTO fusion_industry_member (board_name, symbol) VALUES (:n, :s)"),
            {"n": "白酒", "s": "600519"},
        )
        conn.execute(
            text("INSERT INTO fusion_industry_member (board_name, symbol) VALUES (:n, :s)"),
            {"n": "白酒", "s": "000002"},
        )

    universe = heat._load_industry_universe(engine=sector_engine)

    assert universe["白酒"]["code"] == "BK0477"
    assert universe["白酒"]["members"] == {"600519", "000002"}





def test_missing_factor_report_separates_direct_composite_and_missing():
    from fusion.sector import rotation

    rows = [
        {
            "sector_name": "直供",
            "change_pct": 1.0,
            "net_inflow": 1.0e8,
            "turnover": 4.0,
            "source": "sector_board",
            "turnover_source": "sector_board",
            "net_inflow_source": "sector_flow",
        },
        {
            "sector_name": "合成",
            "change_pct": 1.0,
            "net_inflow": 1.0e8,
            "turnover": 4.0,
            "source": heat.COMPOSITE_SOURCE,
            "turnover_source": heat.COMPOSITE_SOURCE,
            "net_inflow_source": "sector_flow",
        },
        {
            "sector_name": "缺失",
            "change_pct": 1.0,
            "net_inflow": 1.0e8,
            "turnover": None,
            "source": "sector_board_ths",
            "turnover_gap": heat.GAP_SOURCE_LACKS_FIELD,
            "net_inflow_source": "sector_flow",
        },
    ]

    report = rotation.missing_factor_report(rows)

    assert report["factors"]["turnover"] == {"missing": 1, "present": 2}
    assert report["present_sources"]["turnover"] == {"sector_board": 1, heat.COMPOSITE_SOURCE: 1}
    assert report["gaps"]["turnover"]["reasons"] == {heat.GAP_SOURCE_LACKS_FIELD: 1}


def test_composite_provenance_survives_replace_day(sector_engine):
    from fusion.sector import rotation

    day = "2026-03-10"
    row = heat.composite_board_row("白酒", "BK0477", {"600519", "000002"}, _COMPOSITE_QUOTES)
    row["trade_date"] = day
    heat.replace_day(day, [row], engine=sector_engine)

    stored = heat.load_day(day, engine=sector_engine)[0]
    assert stored["source"] == heat.COMPOSITE_SOURCE
    assert stored["detail"]["turnover_source"] == heat.COMPOSITE_SOURCE
    assert stored["detail"]["turnover_coverage"] == pytest.approx(1.0)

    card = rotation.sector_card(stored)
    assert card["source"] == heat.COMPOSITE_SOURCE
    assert card["turnover_source"] == heat.COMPOSITE_SOURCE


class _SpotResponse:
    def __init__(self, payload):
        self._payload = payload

    def raise_for_status(self):
        return None

    def json(self):
        return self._payload


def test_sina_spot_page_treats_null_as_empty_tail(monkeypatch):
    """新浪列表尾部可能回字面量 ``null``：要当成「没有下一页」，不能判成结构异常。"""
    import requests

    monkeypatch.setattr(requests, "get", lambda *args, **kwargs: _SpotResponse(None))

    assert heat._sina_spot_page(57) == []


def test_present_sources_counts_every_row_with_a_value():
    """有值但没记出处的旧行也要进 ``present_sources``，各档之和必须等于 present。"""
    from fusion.sector import rotation

    rows = [
        {
            "sector_name": "旧换手行",
            "change_pct": 1.0,
            "net_inflow": 1.0e8,
            "turnover": 4.0,
            "source": "sector_board",
        },
        {
            "sector_name": "旧资金行",
            "change_pct": 1.0,
            "net_inflow": 1.0e8,
            "turnover": None,
            "source": "sector_board_ths",
            "turnover_gap": heat.GAP_SOURCE_LACKS_FIELD,
        },
    ]

    report = rotation.missing_factor_report(rows)

    assert report["factors"]["turnover"] == {"missing": 1, "present": 1}
    assert report["present_sources"]["turnover"] == {"sector_board": 1}
    assert report["factors"]["net_inflow"] == {"missing": 0, "present": 2}
    assert report["present_sources"]["net_inflow"] == {rotation.UNRECORDED_SOURCE: 2}


def test_sina_spot_page_rejects_non_json_body(monkeypatch):
    """限流页 / 网关错误页是 HTML：要翻译成链内可降级的 RuntimeError，不是裸 ValueError。"""
    import requests

    class _BadResponse(_SpotResponse):
        def json(self):
            raise ValueError("Expecting value: line 1 column 1 (char 0)")

    monkeypatch.setattr(requests, "get", lambda *args, **kwargs: _BadResponse(None))

    with pytest.raises(RuntimeError, match="非 JSON"):
        heat._sina_spot_page(1)


def test_composite_board_pairs_eastmoney_flow_without_duplicates():
    """合成行用东财行业名：与东财资金流同体系时按名字对齐，净流入落回同一行。"""
    board = [
        {
            "sector_name": "白酒",
            "source": heat.COMPOSITE_SOURCE,
            "change_pct": 1.0,
            "turnover": 4.0,
        }
    ]
    flow = [
        {
            "sector_name": "白酒",
            "net_inflow": 1.0e8,
            "net_inflow_5d": 2.0e8,
            "source": "sector_flow",
        }
    ]

    merged = heat.merge_cross_section(board, flow)

    assert len(merged) == 1, "同名板块不许因资金流另起一行"
    assert merged[0]["net_inflow"] == pytest.approx(1.0e8)
    assert merged[0]["net_inflow_source"] == "sector_flow"





def test_composite_single_member_board_is_not_a_sector_reading():
    """单只成分股决定整个板块不算板块换手率，即使比例上是 100%。"""
    row = heat.composite_board_row("独苗板块", "BK9998", {"600519"}, _COMPOSITE_QUOTES)

    assert row["turnover"] is None
    assert row["turnover_gap"] == heat.GAP_COMPOSITE_COVERAGE
    assert row["turnover_matched"] == 1

# ---------------------------------------------------------------------------
# 字段级降级：涨跌幅 / 换手率 / 净流入各自换源，互不连坐
# ---------------------------------------------------------------------------

def _field_ctx(loader=None, **extra):
    ctx = {
        "trade_date": "2026-11-28",
        "loader": loader,
        "engine": None,
        "composite_loader": None,
        "skip_local": True,
    }
    ctx.update(extra)
    return ctx


def _boom(message="源断连"):
    def _raise(*args, **kwargs):
        raise RuntimeError(message)

    return _raise


def _tencent_rank_row(name="半导体", code="pt01801120"):
    return {
        "sector_code": code,
        "sector_name": name,
        "change_pct": 3.82,
        "turnover": 4.6,
        "turnover_source": "sector_board_tencent_rank",
        "up_count": None,
        "down_count": None,
        "leader": "中芯国际",
        "leader_pct": 8.1,
        "net_inflow": 1.5e9,
        "net_inflow_unit": heat.UNIT_YUAN,
        "net_inflow_source_unit": heat.UNIT_WAN,
        "source": "sector_board_tencent_rank",
    }


def _tencent_pt_row(name="半导体", code="pt01801120"):
    return {
        "sector_code": code,
        "sector_name": name,
        "change_pct": 5.59,
        "turnover": 4.2,
        "turnover_source": "sector_board_tencent_pt",
        "up_count": None,
        "down_count": None,
        "leader": "",
        "leader_pct": None,
        "source": "sector_board_tencent_pt",
    }


def _ths_flow_row(name="半导体", inflow=1.327e9):
    return {
        "sector_name": name,
        "net_inflow": inflow,
        "net_inflow_5d": 9.0e8,
        "net_inflow_unit": heat.UNIT_YUAN,
        "source": heat.THS_FLOW_SOURCE,
        "align_by_name": True,
    }


def test_tencent_rank_is_the_first_source_for_all_three_fields(monkeypatch):
    """腾讯一正常：三个字段都从同一份行业榜拿到，source 都是 tencent_rank。"""
    row = _tencent_rank_row()
    monkeypatch.setattr(heat, "_load_board_tencent", lambda: [row])
    monkeypatch.setattr(
        heat,
        "_load_flow_tencent",
        lambda: [dict(row, source="sector_flow_tencent_rank")],
    )

    change, turnover = heat._run_blocking(heat._fetch_board_fields(_field_ctx()))
    flow = heat._run_blocking(heat._fetch_net_inflow(_field_ctx()))

    assert change.ok and change.source == heat.SOURCE_TENCENT_RANK
    assert turnover.ok and turnover.source == heat.SOURCE_TENCENT_RANK
    assert flow.ok and flow.source == heat.SOURCE_TENCENT_RANK
    assert change.rows[0]["change_pct"] == pytest.approx(3.82)
    assert turnover.rows[0]["turnover"] == pytest.approx(4.6)
    assert flow.rows[0]["net_inflow"] == pytest.approx(1.5e9)


def test_tencent_pt_takes_board_fields_and_ths_takes_net_inflow(monkeypatch):
    """腾讯一失败、腾讯二正常：行情两字段降级到腾讯二，净流入换到同花顺。"""
    monkeypatch.setattr(heat, "_load_board_tencent", _boom("腾讯一断连"))
    monkeypatch.setattr(heat, "_load_board_tencent_pt", lambda engine=None: [_tencent_pt_row()])
    monkeypatch.setattr(heat, "_load_flow_tencent", _boom("腾讯一断连"))
    monkeypatch.setattr(heat, "_load_flow_ths", lambda loader: [_ths_flow_row()])

    ctx = _field_ctx()
    change, turnover = heat._run_blocking(heat._fetch_board_fields(ctx))
    flow = heat._run_blocking(heat._fetch_net_inflow(ctx))

    assert change.source == heat.SOURCE_TENCENT_PT
    assert turnover.source == heat.SOURCE_TENCENT_PT
    assert flow.source == heat.SOURCE_THS_FLOW
    assert change.degraded == (heat.SOURCE_TENCENT_RANK,)
    assert turnover.degraded == (heat.SOURCE_TENCENT_RANK,)
    assert flow.degraded == (heat.SOURCE_TENCENT_RANK,)

    board = heat._assemble_board_rows(
        {heat.FIELD_CHANGE_PCT: change, heat.FIELD_TURNOVER: turnover}, []
    )
    merged = heat.merge_cross_section(board, flow.rows)
    assert merged[0]["source"] == "sector_board_tencent_pt"
    assert merged[0]["turnover"] == pytest.approx(4.2)
    assert merged[0]["net_inflow"] == pytest.approx(1.327e9)
    assert merged[0]["net_inflow_source"] == heat.THS_FLOW_SOURCE


def test_all_field_sources_failing_leaves_fields_empty_and_lists_three_gaps(monkeypatch):
    """三级全失败：三个字段都取不到，缺因子清单按字段名列出三项。"""
    from fusion.sector import rotation

    for name in (
        "_load_board_tencent",
        "_load_board_tencent_pt",
        "_load_board_sina",
        "_load_flow_tencent",
        "_load_flow_ths",
    ):
        monkeypatch.setattr(heat, name, _boom())
    ctx = _field_ctx(composite_loader=_boom("成分股合成级未装配"))

    change, turnover = heat._run_blocking(heat._fetch_board_fields(ctx))
    flow = heat._run_blocking(heat._fetch_net_inflow(ctx))

    assert change.ok is False and change.rows == []
    assert turnover.ok is False and turnover.rows == []
    assert flow.ok is False and flow.rows == []
    assert change.degraded == (
        heat.SOURCE_TENCENT_RANK,
        heat.SOURCE_TENCENT_PT,
        heat.SOURCE_SINA_SECTOR,
    )
    assert turnover.degraded == (
        heat.SOURCE_TENCENT_RANK,
        heat.SOURCE_TENCENT_PT,
        heat.SOURCE_SINA_MEMBERS,
    )
    assert flow.degraded == (heat.SOURCE_TENCENT_RANK, heat.SOURCE_THS_FLOW)

    blank = {"sector_name": "全缺", "change_pct": None, "net_inflow": None, "turnover": None}
    assert rotation.missing_factor_report([blank])["missing"] == [
        "change_pct",
        "net_inflow",
        "turnover",
    ]


def test_fresh_local_snapshot_serves_without_touching_any_adapter(sector_engine):
    """本地当日已新鲜：请求路径直接回本地行，两个适配器一次都不调用。"""
    from fusion.adapters import FusionAdapter, FusionAdapterRegistry
    from fusion.sector.rotation import SectorService

    class _CountingAdapter(FusionAdapter):
        def __init__(self, name):
            super().__init__(max_retries=0)
            self.name = name
            self.module = "sector"
            self.calls = 0

        def enabled(self):
            return True

        def _fetch(self, *args, **kwargs):
            self.calls += 1
            return []

    day = heat.resolve_trade_date()
    rows = heat.compute_heat(heat.demo_rows()[:2])
    for item in rows:
        item["trade_date"] = day
    heat.replace_day(day, rows, engine=sector_engine)

    board = _CountingAdapter("sector_board")
    flow = _CountingAdapter("sector_flow")
    registry = FusionAdapterRegistry()
    registry.register(board)
    registry.register(flow)
    service = SectorService(registry=registry, engine=sector_engine)

    snapshot = service.fetch_cross_section()

    assert snapshot["freshness"] == "fresh"
    assert len(snapshot["rows"]) == 2
    assert board.calls == 0 and flow.calls == 0
