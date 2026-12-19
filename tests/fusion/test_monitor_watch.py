"""盯盘配置：默认值、入参校验、增删改查与兜底监控集合。"""

from __future__ import annotations

import re

import pytest
from sqlalchemy import text

from fusion.monitor import watch


def _payload(**overrides):
    data = {
        "symbol": "600519.SH",
        "entry_low": 1880.0,
        "entry_high": 1920.0,
        "take_profit": 2080.0,
        "stop_loss": 1860.0,
    }
    data.update(overrides)
    return data


def test_default_watch_keeps_auto_execute_off():
    assert watch.DEFAULT_WATCH["auto_execute"] is False
    assert watch.DEFAULT_WATCH["enabled"] is True
    assert watch.DEFAULT_WATCH["position_size_pct"] == 20.0
    assert len(watch.DEFAULT_WATCH["conditions"]["switches"]) == 8


def test_validate_normalizes_symbol_and_keeps_defaults():
    item = watch.validate(_payload())
    assert item["symbol"] == "600519"
    assert item["auto_execute"] is False
    assert item["conditions"]["combine"] == "OR"


@pytest.mark.parametrize(
    "bad, message",
    [
        ({"symbol": ""}, "标的代码无法识别"),
        ({"entry_low": -1.0}, "entry_low 必须为正数"),
        ({"entry_low": 1950.0, "entry_high": 1920.0}, "进场区间下沿不得高于上沿"),
        ({"stop_loss": 2080.0}, "止损价必须低于止盈价"),
        ({"position_size_pct": 0}, "单标的仓位上限须大于 0 且不超过 100"),
        ({"position_size_pct": 120}, "单标的仓位上限须大于 0 且不超过 100"),
        ({"position_size_pct": "abc"}, "单标的仓位上限须为数值"),
    ],
)
def test_validate_rejects_out_of_range(bad, message):
    with pytest.raises(ValueError) as excinfo:
        watch.validate(_payload(**bad))
    assert message in str(excinfo.value)


def test_save_read_update_and_delete(monitor_engine):
    created = watch.save_watch("u1", _payload(), engine=monitor_engine)
    assert created["id"]
    assert created["symbol"] == "600519"
    assert created["condition_text"].startswith("涨幅")

    again = watch.save_watch("u1", _payload(auto_execute=True, entry_low=1800.0), engine=monitor_engine)
    assert again["id"] == created["id"]
    assert again["auto_execute"] is True
    assert again["entry_low"] == 1800.0

    listed = watch.list_watches("u1", engine=monitor_engine)
    assert [item["symbol"] for item in listed] == ["600519"]
    assert watch.get_watch("u1", created["id"], engine=monitor_engine)["symbol"] == "600519"
    assert watch.get_watch("u2", created["id"], engine=monitor_engine) is None
    assert watch.delete_watch("u1", created["id"], engine=monitor_engine) is True
    assert watch.list_watches("u1", engine=monitor_engine) == []


def test_conditions_roundtrip_through_json(monitor_engine):
    settings = {
        "change_up": 5.0,
        "cross_up": 270.0,
        "custom_price_1": 265.0,
        "custom_price_2": 0,
        "combine": "AND",
        "cooldown_minutes": 45,
        "switches": {"turnover_rate": True},
    }
    watch.save_watch("u1", _payload(conditions=settings), engine=monitor_engine)
    stored = watch.list_watches("u1", engine=monitor_engine)[0]["conditions"]
    assert stored["change_up"] == 5.0
    assert stored["cross_up"] == 270.0
    assert stored["custom_price_1"] == 265.0
    assert stored["custom_price_2"] == 0.0
    assert stored["custom_price_3"] is None
    assert stored["combine"] == "AND"
    assert stored["cooldown_minutes"] == 45
    assert stored["switches"]["turnover_rate"] is True


def test_update_runtime_records_price_and_notified_at(monitor_engine):
    created = watch.save_watch("u1", _payload(), engine=monitor_engine)
    watch.update_runtime(created["id"], engine=monitor_engine, last_price=1901.5)
    assert watch.get_watch("u1", created["id"], engine=monitor_engine)["last_price"] == 1901.5
    watch.update_runtime(created["id"], engine=monitor_engine, notified_at="2026-10-22T02:00:00+00:00")
    stored = watch.get_watch("u1", created["id"], engine=monitor_engine)
    assert stored["last_notified_at"] == "2026-10-22T02:00:00+00:00"
    assert stored["last_price"] == 1901.5
    assert watch.update_runtime(created["id"], engine=monitor_engine) == 0


@pytest.fixture(autouse=True)
def clean_base_error():
    """底座读取留痕是模块级状态：每条用例前后各清一次，避免跨用例串味。"""
    watch.reset_base_error()
    yield
    watch.reset_base_error()


def test_base_tables_missing_degrades_to_empty(monitor_engine):
    assert watch.base_watch_symbols("nobody", engine=monitor_engine) == []
    assert watch.base_positions("nobody", engine=monitor_engine) == []
    # B11b：降级保留（仍回空列表），但不再静默——失败原因必须留痕。
    assert "自选股底座读取失败" in watch.base_error()
    assert "持仓底座读取失败" in watch.base_error()
    # 底座表不存在在不同驱动上落在不同的异常类：宽松库是 ``OperationalError``，
    # MySQL 是 ``ProgrammingError``（1146 Table doesn't exist）。这里判的是「留痕带上了
    # 真实的 DBAPI 异常类名」，不钉某一家的名字——换成空串或笼统的 ``Error`` 仍会红。
    assert re.search(r"(Operational|Programming)Error", watch.base_error()), watch.base_error()


def _create_base_tables(engine):
    """建两张可读的底座表并塞一行自选股。"""
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE watchlist_items (user_id TEXT, symbol TEXT)"))
        conn.execute(
            text(
                "CREATE TABLE imported_portfolio_positions (user_id TEXT, symbol TEXT, "
                "security_name TEXT, current_position REAL, available_position REAL, "
                "average_cost REAL, market_value REAL)"
            )
        )
        conn.execute(text("INSERT INTO watchlist_items (user_id, symbol) VALUES ('u1', '600519')"))


def test_base_read_success_keeps_error_empty(monitor_engine):
    """对照组：底座读得出来时留痕必须是空串，不能把正常运行标成失败。"""
    _create_base_tables(monitor_engine)
    assert watch.base_watch_symbols("u1", engine=monitor_engine) == ["600519"]
    assert watch.base_positions("u1", engine=monitor_engine) == []
    assert watch.base_error() == ""


def test_reset_base_error_clears_previous_failure(monitor_engine):
    """每轮开始清一次：上一轮的失败不得带到下一轮。"""
    watch.base_watch_symbols("u1", engine=monitor_engine)  # 底座表缺失 → 留痕
    assert watch.base_error() != ""
    watch.reset_base_error()
    assert watch.base_error() == ""


def test_effective_watches_merges_base_symbols(monitor_engine, monkeypatch):
    watch.save_watch("u1", _payload(), engine=monitor_engine)
    monkeypatch.setattr(watch, "base_watch_symbols", lambda user_id, engine=None: ["000001"])
    monkeypatch.setattr(
        watch,
        "base_positions",
        lambda user_id, engine=None: [{"symbol": "300750.SZ", "security_name": "宁德时代"}],
    )
    effective = watch.effective_watches("u1", engine=monitor_engine)
    assert [item["symbol"] for item in effective] == ["600519", "000001", "300750"]
    fallback = [item for item in effective if not item["persisted"]]
    assert len(fallback) == 2
    assert all(item["auto_execute"] is False for item in fallback)


def test_condition_catalog_is_the_fifteen_rows():
    catalog = watch.condition_catalog()
    assert len(catalog) == 15
    assert [item["label"] for item in catalog][:2] == ["涨跌幅阈值", "价格上穿"]
    assert [item["label"] for item in catalog[8:11]] == ["自定义价格1", "自定义价格2", "自定义价格3"]
    assert catalog[-1]["default"] == 20


@pytest.mark.parametrize(
    "module_on, target_on, allowed",
    [(False, False, False), (False, True, False), (True, False, False), (True, True, True)],
)
def test_auto_execute_needs_both_switches(module_on, target_on, allowed):
    decision = watch.auto_execute_switch({"auto_execute": target_on}, module_on)
    assert decision["allowed"] is allowed
    assert decision["module_on"] is module_on
    if not allowed:
        assert decision["reason"]


def _watch_row_count(engine) -> int:
    rows = watch._db_module().fetch_all(f"SELECT id FROM {watch.TABLE}", engine=engine)
    return len(rows)


def test_stopping_a_symbol_without_a_row_is_refused_and_writes_nothing(monitor_engine):
    """派生行在库里没有行：停止监控不得凭空造一条 enabled=0 的幻影配置。"""
    with pytest.raises(ValueError) as excinfo:
        watch.save_watch("u1", {"symbol": "000001", "enabled": False}, engine=monitor_engine)
    assert "还没有盯盘配置" in str(excinfo.value)
    assert _watch_row_count(monitor_engine) == 0
    assert watch.list_watches("u1", engine=monitor_engine) == []


def test_stopping_an_existing_row_updates_it_in_place(monitor_engine):
    """已有的行仍然能停：同一条记录、enabled 转 0，不新增行。"""
    created = watch.save_watch("u1", _payload(), engine=monitor_engine)
    stopped = watch.save_watch("u1", _payload(enabled=False), engine=monitor_engine)
    assert stopped["id"] == created["id"]
    assert stopped["enabled"] is False
    assert _watch_row_count(monitor_engine) == 1
    assert watch.effective_watches("u1", engine=monitor_engine) == []


def test_position_size_absent_keeps_the_default_but_a_bad_value_is_rejected():
    """没给仓位上限才用默认 20；给了却不是数就报错，绝不悄悄写回默认值。"""
    assert watch.validate({"symbol": "600519"})["position_size_pct"] == 20.0
    assert watch.validate({"symbol": "600519", "position_size_pct": None})["position_size_pct"] == 20.0

    for bad in ("abc", "", [], {}):
        with pytest.raises(ValueError) as excinfo:
            watch.validate({"symbol": "600519", "position_size_pct": bad})
        assert "须为数值" in str(excinfo.value)
