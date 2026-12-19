"""D2 需求 3：龙虎榜金额归一收成一处（NaN/±Inf → 有限数），失败回执带原文。

四条边界都钉住：各出口量同一把尺、四个取数模块不再各写一份 ``isfinite``、写库前最后
一道不再把 NaN 送进 SQL、抓取失败的回执里看得到具体错误而不是四字类型名。
"""

from __future__ import annotations

import inspect
from pathlib import Path

import pytest

from api.fusion import longhubang as lhb_api
from conftest import authed_fusion_client
from fusion import db as fusion_db
from fusion.longhubang import exchange as lhb_exchange
from fusion.longhubang import fetch as lhb_fetch
from fusion.longhubang import score as lhb_score

DAY = "2025-06-10"

#: 读不成有限数的那些格子：``NaN`` / ``±inf`` 是 ``float(...)`` 读得出来的，缺值是读不出来的。
NON_FINITE = (float("nan"), float("inf"), float("-inf"), "nan", "inf", "-inf", "", None, "--", ",")


def _seat_row(**overrides):
    row = {
        "trade_date": DAY,
        "symbol": "600519",
        "name": "贵州茅台",
        "seat": "中信证券股份有限公司上海溧阳路证券营业部",
        "buy_amt": 1000.0,
        "sell_amt": 0.0,
        "net_amt": 1000.0,
        "reason": "日涨幅偏离值达7%的前5只证券",
    }
    row.update(overrides)
    return row


def _source_of(module) -> str:
    return Path(inspect.getsourcefile(module)).read_text(encoding="utf-8")


# ---------------------------------------------------------------- 需求 3：归一


def test_every_amount_reader_gives_the_same_reading_on_non_finite_cells():
    """各出口在坏值上必须量同一把尺：``None`` 出口给 ``None``，``0.0`` 出口给 ``0.0``。"""
    for bad in NON_FINITE:
        assert fusion_db.finite_number(bad) is None, bad
        assert lhb_fetch._optional(bad) is None, bad
        assert lhb_fetch._amount(bad) == 0.0, bad
        assert lhb_exchange._known_amount(bad) is None, bad
        assert lhb_exchange._amount(bad) == 0.0, bad
        assert lhb_exchange._number(bad) is None, bad
        assert lhb_score._amount({"k": bad}, "k") == 0.0, bad
        assert lhb_score._amount_or_none({"k": bad}, "k") is None, bad


def test_thousands_separators_and_real_numbers_keep_reading_as_numbers():
    """归一不是「一律记 0」：千分位、负数、真实读数照旧读得出来。"""
    for text, expected in (
        ("1,234.5", 1234.5),
        ("38,846,886", 38846886.0),
        (-1234.5, -1234.5),
        (0, 0.0),
        ("0", 0.0),
    ):
        assert fusion_db.finite_number(text) == expected, text
        assert lhb_fetch._optional(text) == expected, text


def test_no_amount_module_keeps_its_own_isfinite_copy():
    """四个取数模块里不许再有自己的 ``isfinite``：解析只在 ``fusion.db.finite_number``。"""
    assert "isfinite" in _source_of(fusion_db)
    for module in (lhb_fetch, lhb_exchange, lhb_score):
        assert "isfinite" not in _source_of(module), module.__name__


def test_a_nan_seat_row_is_written_with_zero_amounts(isolated_longhubang_engine):
    """含 NaN 的席位行写入成功且金额列落 0：这是 MySQL 拒单那条事故的复现口径。"""
    assert lhb_fetch.load_seats(DAY, engine=isolated_longhubang_engine) == []
    written = lhb_fetch.replace_day(
        DAY,
        [_seat_row(buy_amt=float("nan"), sell_amt=float("nan"), net_amt=float("inf"))],
        engine=isolated_longhubang_engine,
    )
    assert written == 1
    rows = lhb_fetch.load_seats(DAY, engine=isolated_longhubang_engine)
    assert len(rows) == 1
    assert rows[0]["buy_amt"] == 0.0
    assert rows[0]["sell_amt"] == 0.0
    assert rows[0]["net_amt"] == 0.0


def test_a_partially_broken_seat_row_keeps_the_readable_side(isolated_longhubang_engine):
    """只买不卖的席位行：卖出一格是 NaN 时按 0 记，买入那格原样保留。"""
    lhb_fetch.replace_day(
        DAY, [_seat_row(buy_amt=2_500_000.0, sell_amt=float("nan"))], engine=isolated_longhubang_engine
    )
    row = lhb_fetch.load_seats(DAY, engine=isolated_longhubang_engine)[0]
    assert row["buy_amt"] == 2_500_000.0
    assert row["sell_amt"] == 0.0


def test_degraded_reply_carries_the_original_error_text():
    """降级回执带原文：类名之外还要看得到那句具体错误，不是四个字了事。"""

    class _Broken:
        def fetch(self, *args, **kwargs):
            raise RuntimeError("(1054, \"Unknown column 'sell_amt' in 'field list'\")")

    client = authed_fusion_client({lhb_api.get_longhubang_service: lambda: _Broken()})
    body = client.post("/v1/fusion/longhubang/fetch", json={}).json()
    assert body["status"] == "degraded"
    assert body["count"] == 0
    assert body["message"].startswith("抓取异常：RuntimeError：")
    assert "Unknown column 'sell_amt'" in body["message"]


def test_degraded_reply_keeps_the_bare_class_name_when_there_is_no_text():
    """异常自己没有正文时不留一个悬空的冒号：仍只写类名。"""

    class _Silent:
        def fetch(self, *args, **kwargs):
            raise TimeoutError()

    client = authed_fusion_client({lhb_api.get_longhubang_service: lambda: _Silent()})
    body = client.post("/v1/fusion/longhubang/fetch", json={}).json()
    assert body["message"] == "抓取异常：TimeoutError"


# ---------------------------------------------------------------- 真 MySQL 那两条


def test_real_mysql_refuses_a_nan_parameter(mysql_engine):
    """驱动层的事实：``NaN`` 绑进参数，MySQL 直接拒——这正是不许它穿过取数层的原因。

    这条钉的是外部契约（pymysql + MySQL 8.4 都不接受 ``nan`` 参数），不是本仓的写法：
    将来驱动若改成静默接受，这里会变红，届时「归一」这一步的必要性要重新判。
    """
    from sqlalchemy import text

    with pytest.raises(Exception) as caught:
        with mysql_engine.begin() as conn:
            conn.execute(
                text("SELECT :amount AS amount"), {"amount": float("nan")}
            )
    assert "nan" in str(caught.value).lower()


def test_real_mysql_writes_a_nan_seat_row_with_zero_amounts(mysql_engine):
    """真 MySQL 上重放事故场景：含 NaN 的席位行写入成功，金额列落 0，行数 +1。"""
    assert lhb_fetch.load_seats(DAY, engine=mysql_engine) == []
    written = lhb_fetch.replace_day(
        DAY,
        [_seat_row(buy_amt=2_500_000.0, sell_amt=float("nan"), net_amt=float("inf"))],
        engine=mysql_engine,
    )
    assert written == 1
    rows = lhb_fetch.load_seats(DAY, engine=mysql_engine)
    assert len(rows) == 1
    assert rows[0]["buy_amt"] == 2_500_000.0
    assert rows[0]["sell_amt"] == 0.0
    assert rows[0]["net_amt"] == 0.0


def test_chain_failure_message_carries_the_first_source_error_text():
    """全链失败时，页面上屏的那一句要带出第一条源错误的原文与源名（不只是「全部失败」）。"""
    from fusion.adapters import FusionAdapter, FusionAdapterRegistry
    from fusion.config import FusionConfig
    from fusion.longhubang.fetch import LonghubangService

    class _Boom(FusionAdapter):
        module = "longhubang"

        def __init__(self, name, text):
            super().__init__(FusionConfig({"FUSION_ENABLE_LONGHUBANG": "true"}), backoff_base=0.0)
            self.name = name
            self.text = text

        def _fetch(self, *args, **kwargs):
            raise RuntimeError(self.text)

    registry = FusionAdapterRegistry()
    registry.register(_Boom("lhb_exchange", 'column "sell_amt" does not exist'))
    registry.register(_Boom("lhb_akshare", "boom"))
    service = LonghubangService(
        registry=registry, chain="lhb_exchange,lhb_akshare", engine=None
    )

    result = service.fetch("2025-06-12")
    assert result["status"] == "degraded"
    assert result["message"] == (
        "数据源链 lhb_exchange,lhb_akshare 全部失败：lhb_exchange："
        'column "sell_amt" does not exist'
    )
    # 结构化字段仍是逐条全文，一个字的原文都不丢
    assert [item["message"] for item in result["attempts"]] == [
        'column "sell_amt" does not exist',
        "boom",
    ]


def test_failure_text_drops_only_the_sqlalchemy_trailer():
    """``failure_text`` 只削 SQLAlchemy 追加的文档链接注脚，真错误那行原样保留。"""
    text = (
        '(pymysql.err.OperationalError) (1049, "Unknown database \'x\'")\n'
        "(Background on this error at: https://sqlalche.me/e/21/e3q8)"
    )
    assert lhb_fetch.failure_text(text) == (
        '(pymysql.err.OperationalError) (1049, "Unknown database \'x\'")'
    )
    assert lhb_fetch.failure_text("") == ""
    assert lhb_fetch.failure_text(None) == ""
    assert lhb_fetch.failure_text("  第一行\n\n第二行  ") == "第一行"
