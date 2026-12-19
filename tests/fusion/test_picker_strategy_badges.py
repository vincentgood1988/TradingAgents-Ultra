"""策略模式徽标验收：用策略自身 filters 拼出与 NLP 同格式的徽标。"""

from __future__ import annotations

import logging
import os

import pytest
from sqlalchemy import make_url, text

from fusion import db as fusion_db
from fusion.picker import industry_map_store as store, llm_parse, nlp, sources
from fusion.picker.base import (
    BADGE_FILTER_KEYS,
    LOCAL_FILTER_KEYS,
    StrategySpec,
    load_strategy_specs,
    strategy_badges,
)
from fusion.picker.service import StockPickerService
from fusion.picker.sources import IndustryMatch

EXPECTED_BADGES = {
    "low_price_bull": [
        "估值面：股价 < 10 元",
        "成长面：净利增速 > 100%",
        "排除：ST / 退市风险",
    ],
    "small_cap": [
        "成长面：营收增速 > 10%",
        "成长面：净利增速 > 100%",
        "规模：市值 < 50 亿",
        "排除：ST / 退市风险",
        "排除：北交所",
    ],
    "value_low_pe": [
        "估值面：市盈率 < 20",
        "估值面：市净率 < 1.5",
        "估值面：股息率 > 1%",
        "估值面：资产负债率 < 30%",
        "排除：ST / 退市风险",
    ],
    "profit_growth": [
        "估值面：市盈率 < 60",
        "成长面：净利增速 > 10%",
        "排除：ST / 退市风险",
    ],
    "main_force": [
        "估值面：市盈率 < 30",
        "资金面：主力净流入 > 0.5 亿",
        "资金面：涨幅 < 10%",
        "排除：ST / 退市风险",
    ],
}


class StubSource:
    name = "wencai"
    available = True

    def __init__(self, symbol: str = "600519", label: str = "贵州茅台") -> None:
        self._symbol = symbol
        self._label = label

    async def fetch(self, question, limit):
        return [{"股票代码": self._symbol, "股票简称": self._label, "最新价": 8.5}][:limit]


def _spec(filters, top_n=10):
    return StrategySpec(
        strategy_id="probe",
        name="探针",
        query="市盈率低于 20",
        top_n=top_n,
        filters=filters,
    )


@pytest.mark.parametrize("strategy_id", sorted(EXPECTED_BADGES))
def test_configured_strategy_badges_match_expected(strategy_id):
    specs = load_strategy_specs()
    assert strategy_badges(specs[strategy_id]) == EXPECTED_BADGES[strategy_id]


def test_unknown_filter_key_is_skipped_and_warned(caplog):
    spec = _spec({"max_pe": 20, "min_roe": 15})
    with caplog.at_level(logging.WARNING, logger="fusion.picker.base"):
        badges = strategy_badges(spec)
    assert badges == ["估值面：市盈率 < 20"]
    assert not any("roe" in item.lower() for item in badges)
    warnings = [record for record in caplog.records if record.levelno == logging.WARNING]
    assert len(warnings) == 1
    message = warnings[0].getMessage()
    assert "probe" in message and "min_roe" in message


def test_empty_filters_yield_no_badges():
    assert strategy_badges(_spec({})) == []
    assert strategy_badges(_spec(None)) == []


def test_top_n_is_not_a_badge():
    assert strategy_badges(_spec({"max_pe": 20}, top_n=100)) == ["估值面：市盈率 < 20"]


def test_industry_filter_has_a_badge():
    assert strategy_badges(_spec({"industry": "半导体"})) == ["行业：半导体"]
    assert strategy_badges(_spec({"industry": ["半导体", "消费"]})) == ["行业：半导体、消费"]


def test_industry_accepts_set_and_mapping_shapes():
    """客户端 params 是松类型：集合与映射也不能把 Python repr 漏进徽标。"""
    assert strategy_badges(_spec({"industry": {"半导体"}})) == ["行业：半导体"]
    assert strategy_badges(_spec({"industry": {"name": "半导体"}})) == ["行业：半导体"]


def _normalized_keys(keys):
    """行业键 ``industry`` / ``industries`` 是同一语义的两种写法，比对前先对齐。"""
    return {"industries" if key in ("industry", "industries") else key for key in keys}


def test_badge_keys_cover_every_local_filter_key():
    """本地判定键新增时必须同步补徽标：两边差集为空。"""
    assert _normalized_keys(BADGE_FILTER_KEYS) == _normalized_keys(LOCAL_FILTER_KEYS)


#: 每个 filter 键对应的徽标前缀：用来证明「这一条键真的生成了自己的那一段」，
#: 而不是靠总数相等蒙过去。
BADGE_KEY_MARKERS = {
    "max_price": "估值面：股价 <",
    "min_price": "估值面：股价 >",
    "max_pe": "估值面：市盈率 <",
    "max_pb": "估值面：市净率 <",
    "股息率": "估值面：股息率 >",
    "资产负债率": "估值面：资产负债率 <",
    "营收同比增长": "成长面：营收增速 >",
    "净利润同比增长": "成长面：净利增速 >",
    "min_amount": "资金面：成交额 >",
    "主力净流入": "资金面：主力净流入 >",
    "区间涨幅": "资金面：涨幅 <",
    "max_market_cap": "规模：市值 <",
    "min_market_cap": "规模：市值 >",
    "exclude_st": "排除：ST / 退市风险",
    "exclude_star": "排除：科创板",
    "exclude_bse": "排除：北交所",
}


def test_every_configured_filter_key_renders_a_badge():
    """五套策略 yaml 里写的每个 filter 键都必须出现在徽标里。"""
    for strategy_id, spec in load_strategy_specs().items():
        badges = strategy_badges(spec)
        assert len(badges) == len(spec.filters), (strategy_id, badges)
        for key in spec.filters:
            assert key in _normalized_keys(BADGE_FILTER_KEYS), (strategy_id, key)
            marker = BADGE_KEY_MARKERS.get(key)
            if marker is not None:
                assert any(badge.startswith(marker) for badge in badges), (
                    strategy_id,
                    key,
                    badges,
                )


def test_growth_and_fund_badges_use_the_configured_unit():
    badges = strategy_badges(
        _spec(
            {
                "营收同比增长": 10,
                "净利润同比增长": 25.5,
                "主力净流入": 5e7,
                "区间涨幅": 12,
            }
        )
    )
    assert badges == [
        "成长面：营收增速 > 10%",
        "成长面：净利增速 > 25.5%",
        "资金面：主力净流入 > 0.5 亿",
        "资金面：涨幅 < 12%",
    ]


def test_dividend_and_debt_ratio_badges():
    badges = strategy_badges(_spec({"股息率": 1, "资产负债率": 30}))
    assert badges == ["估值面：股息率 > 1%", "估值面：资产负债率 < 30%"]


def test_fuzzy_industry_badge_reports_input_board_and_candidates():
    """模糊匹配不得静默：输入词、实际板块与候选数一起写进徽标。"""
    spec = _spec({"industries": ("食品",)})
    match = IndustryMatch("食品", "食品饮料", 7, fuzzy=True)

    assert strategy_badges(spec, industry_matches=[match]) == [
        "行业：食品 → 食品饮料（模糊匹配，候选 7 个）"
    ]


def test_alias_industry_badge_reports_the_actual_board():
    spec = _spec({"industries": ("医药",)})
    match = IndustryMatch("医药", "医药生物", 1)

    assert strategy_badges(spec, industry_matches=[match]) == ["行业：医药 → 医药生物"]


def test_market_cap_variants():
    assert strategy_badges(_spec({"min_market_cap": 5e9})) == ["规模：市值 > 50 亿"]
    assert strategy_badges(_spec({"max_market_cap": 5e9})) == ["规模：市值 < 50 亿"]
    assert strategy_badges(_spec({"min_market_cap": 5e9, "max_market_cap": 3e10})) == [
        "规模：市值 50~300 亿"
    ]


def _client(service):
    from conftest import authed_fusion_client
    from api.fusion import stock_picker as picker_module

    return authed_fusion_client(overrides={picker_module.get_picker_service: lambda: service})


def test_run_endpoint_returns_strategy_badges():
    service = StockPickerService(source=StubSource(), fallback=None)
    client = _client(service)
    response = client.post("/v1/fusion/picker/run", json={"strategy_id": "low_price_bull"})
    assert response.status_code == 200
    body = response.json()
    assert body["parsed"]["source"] == "strategy_spec"
    assert body["parsed"]["badges"] == EXPECTED_BADGES["low_price_bull"]


def _seed_database(engine) -> str:
    """真实映射表所在的库：``MYSQL_TEST_URL`` 带库名就用它，不带就在这台 MySQL 上找。

    门禁里的 ``MYSQL_TEST_URL`` 可能不带库名（``...:3307/?charset=utf8mb4``）：这时从
    目录表里找同时有那两张映射表的库。找不到或不唯一都直接失败，不拿空表或假数据顶替。
    """
    url_text = os.environ.get("MYSQL_TEST_URL", "")
    assert url_text, "行业徽标用例需要真库：MYSQL_TEST_URL 未配置"
    url = make_url(url_text)
    if url.database:
        return str(url.database)
    with engine.begin() as conn:
        rows = conn.execute(
            text(
                "SELECT table_schema, COUNT(*) FROM information_schema.tables "
                "WHERE table_name IN (:board, :member) GROUP BY table_schema"
            ),
            {"board": store.BOARD_TABLE, "member": store.MEMBER_TABLE},
        ).fetchall()
    candidates = sorted(str(row[0]) for row in rows if int(row[1]) == 2)
    assert len(candidates) == 1, (
        "MYSQL_TEST_URL 不带库名，这台 MySQL 上也没有唯一一份真实映射表："
        f"{candidates}"
    )
    return candidates[0]


def _seed_real_industry_map(engine) -> None:
    """把真实映射表整表复制进本用例的临时库。

    每条用例的融合层引擎都是现建的空临时库，行业白名单要么读真实映射表，要么只能打桩。
    这里复制真实行、不写死任何板块与代码，``load_industry_map`` 走的仍是生产同一条读路径。
    """
    seed_db = _seed_database(engine).replace("`", "``")
    store.ensure_schema(engine)
    with engine.begin() as conn:
        present = set(
            conn.execute(
                text(
                    "SELECT table_name FROM information_schema.tables "
                    "WHERE table_schema = :db AND table_name IN (:board, :member)"
                ),
                {"db": seed_db, "board": store.BOARD_TABLE, "member": store.MEMBER_TABLE},
            ).scalars()
        )
        missing = {store.BOARD_TABLE, store.MEMBER_TABLE} - present
        assert not missing, f"{seed_db} 缺真实映射表 {sorted(missing)}，不拿空表或假数据顶替"
        for table in (store.BOARD_TABLE, store.MEMBER_TABLE):
            conn.execute(text(f"INSERT INTO {table} SELECT * FROM `{seed_db}`.{table}"))


@pytest.fixture
def real_industry_map(shared_fusion_engine):
    """把真实行业映射表灌进本用例的共享库，并确认融合层读的就是它。"""
    _seed_real_industry_map(shared_fusion_engine)
    assert fusion_db.get_engine() is shared_fusion_engine, (
        "融合层当前生效引擎不是本用例的共享引擎：注入槽被别处抢走时这里直接红，"
        "而不是静默读到空表"
    )
    return shared_fusion_engine


def test_run_endpoint_reports_industry_param_in_badges(real_industry_map):
    """页面把行业作为 params 传进来时，策略模式的徽标要反映本次条件，而不是只读配置。

    行业条件会走本地成分股白名单；映射表读的是临时库里灌好的真实种子数据，不打桩。
    取一只真实成分股当桩数据：白名单是硬约束，不在表里的代码会被剔掉、再落到兜底取数。
    """
    member = sorted(store.load_industry_map(real_industry_map)["半导体"])[0]
    service = StockPickerService(source=StubSource(member, "半导体样本"), fallback=None)
    client = _client(service)
    response = client.post(
        "/v1/fusion/picker/run",
        json={"strategy_id": "main_force", "params": {"industry": "半导体"}},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["parsed"]["badges"] == [
        "估值面：市盈率 < 30",
        "资金面：主力净流入 > 0.5 亿",
        "资金面：涨幅 < 10%",
        "排除：ST / 退市风险",
        "行业：半导体",
    ]
    assert body["query"].endswith("，行业为半导体")


def test_run_endpoint_reports_food_alias_and_actual_board(real_industry_map):
    """行业「食品」实跑：命中「食品饮料」，徽标同时写出输入词与实际板块。"""
    mapping = store.load_industry_map(real_industry_map)
    assert "食品饮料" in mapping, "真实映射表缺「食品饮料」板块，这条验收无法成立"
    member = sorted(mapping["食品饮料"])[0]
    service = StockPickerService(source=StubSource(member, "食品样本"), fallback=None)
    client = _client(service)
    response = client.post(
        "/v1/fusion/picker/run",
        json={"strategy_id": "main_force", "params": {"industry": "食品"}},
    )
    assert response.status_code == 200
    body = response.json()
    assert "行业：食品 → 食品饮料" in body["parsed"]["badges"]
    assert body["query"].endswith("，行业为食品")


def test_natural_language_run_keeps_badges_from_nlp_without_source(monkeypatch):
    # 徽标结构仍由 ParsedQuery 提供；模型解析本身在 test_picker_llm_parse.py 验证。
    monkeypatch.setattr(llm_parse, "parse", nlp.parse)
    service = StockPickerService(source=StubSource(), fallback=None)
    client = _client(service)
    response = client.post(
        "/v1/fusion/picker/run", json={"text": "主力资金净流入大于 5000 万，市盈率低于 30"}
    )
    assert response.status_code == 200
    parsed = response.json()["parsed"]
    assert "source" not in parsed
    assert parsed["badges"] == ["资金面：主力净流入 > 5000 万", "估值面：市盈率 < 30"]
