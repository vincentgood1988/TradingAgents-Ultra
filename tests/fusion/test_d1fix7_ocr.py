"""D1 第十七轮门禁 10 条 OCR 意见的定点用例：每条都钉「修前必红」的那一步。

八条各一段，段首写清退回修前代码会看到什么。两条已定性为误报的入口不在此文件，
改动它们等于把正确行为改坏。
"""

from __future__ import annotations

from typing import Any, Dict, List, Mapping, Sequence

import pytest

from macro_data import series_row


#: 社融表的列数：与 ``official_api.PBC_COLUMNS`` 对齐，用例里不写字面 12。
def _pbc_width() -> int:
    from fusion.macro.official_api import PBC_COLUMNS

    return len(PBC_COLUMNS)


def _pbc_row_values(width: int) -> List[Any]:
    return [0] * (width - 2)


# ---------------------------------------------------------------------------
# 条目 1：数据行从「整个表头块之后」开始，子列行整行丢弃
# ---------------------------------------------------------------------------

def test_item_01_sub_header_line_is_dropped_as_a_whole_row():
    """两行表头、子列行的月份格写着「2026年8月」：那一行不是一条月份记录。

    修前：表头块在子列行就断了（它的月份格能解析成期间码），子列行被当成数据，
    ``31300`` 于是写进 ``202608`` 这条假月份。
    """
    from fusion.macro.official_api import parse_social_financing

    width = _pbc_width()
    head = ["月份", "社会融资规模增量"] + [""] * (width - 2)
    sub = ["2026年8月", 31300, "人民币贷款", "外币贷款"] + [""] * (width - 4)
    data = ["2026.09", 31300] + _pbc_row_values(width)

    assert parse_social_financing([head, sub, data]) == [
        {"period_code": "202609", "value": 31300.0}
    ]


def test_item_01_data_start_and_header_block_share_one_boundary():
    """数据起点按表头块的长度算：两者各算一套时子列行会被当成数据。"""
    from fusion.macro.official_api import _header_block

    width = _pbc_width()
    head = ["月份"] + [""] * (width - 1)
    sub = ["2026年8月", 31300, "人民币贷款"] + [""] * (width - 3)
    data = ["2026.09", 31300] + _pbc_row_values(width)

    assert len(_header_block([head, sub, data], 0)) == 2


# ---------------------------------------------------------------------------
# 条目 2：金额列锚词是完整词，分组标签行不许把金额列带走
# ---------------------------------------------------------------------------

def test_item_02_group_label_line_does_not_capture_the_amount_column():
    """分组表头里「社会融资规模」是组标签：金额列按完整词「社会融资规模增量」核对。

    修前锚词是「社会融资规模」，前缀命中组标签列（第 3 列），于是判「整表列位错位」——
    这是假红：真金额列就在第 2 列，表也没错位。
    """
    from fusion.macro.official_api import parse_social_financing

    width = _pbc_width()
    head = ["月份", "序号", "社会融资规模"] + [""] * (width - 3)
    sub = ["", "社会融资规模增量"] + [""] * (width - 2)
    data = ["2026.09", 31300] + _pbc_row_values(width)

    assert parse_social_financing([head, sub, data]) == [
        {"period_code": "202609", "value": 31300.0}
    ]


def test_item_02_the_block_anchor_is_the_full_word():
    """锚词本身是完整词：前缀式锚词会把「存量」表的列名也算成同一列。"""
    from fusion.macro.official_api import PBC_AMOUNT_HEADER, _amount_column_index

    assert PBC_AMOUNT_HEADER == "社会融资规模增量"
    assert _amount_column_index(["月份", "社会融资规模", "其他"]) is None
    assert _amount_column_index(["月份", "社会融资规模增量（亿元）"]) == 1


# ---------------------------------------------------------------------------
# 条目 3：取到空列表是「覆盖到了」，不是「这条腿失败」
# ---------------------------------------------------------------------------

def test_item_03_empty_leg_is_not_a_missing_series():
    """一条腿返回空列表（窗口内没有交易日 / 尚未首次发布）：主源不算残缺。

    修前 ``covered`` 只在有行时追加，空表落进 ``missing_series`` → ``degraded=True``，
    下游还会为空序列白跑一轮降级。
    """
    from fusion.macro import official_api

    def _fetch_one(spec: Mapping[str, Any]) -> List[Dict[str, Any]]:
        key = str(spec.get("key") or "")
        return [] if key == "bond_yield_10y" else [series_row(key)]

    result = official_api.fetch_all(
        [official_api.SERIES_MAP["pmi"], official_api.SERIES_MAP["bond_yield_10y"]],
        live=True,
        fetch_one=_fetch_one,
    )

    assert result["missing_series"] == []
    assert result["degraded"] is False
    assert result["empty_series"] == ["bond_yield_10y"]
    assert result["errors"] == []


def test_item_03_failing_leg_still_counts_as_a_gap():
    """口径锁：抛异常的那条腿仍进 ``missing_series``，与空表分开。"""
    from fusion.macro import official_api

    def _fetch_one(spec: Mapping[str, Any]) -> List[Dict[str, Any]]:
        key = str(spec.get("key") or "")
        if key == "bond_yield_10y":
            raise RuntimeError("对端 500")
        return [] if key == "pmi" else [series_row(key)]

    result = official_api.fetch_all(
        [official_api.SERIES_MAP["pmi"], official_api.SERIES_MAP["bond_yield_10y"]],
        live=True,
        fetch_one=_fetch_one,
    )

    assert result["missing_series"] == ["bond_yield_10y"]
    assert result["degraded"] is True
    assert result["empty_series"] == ["pmi"]
    assert [item["series"] for item in result["errors"]] == ["bond_yield_10y"]


# ---------------------------------------------------------------------------
# 条目 4：run_daily 的 trade_date 必须真的用上，不许当死参数
# ---------------------------------------------------------------------------

def _macro_stat_row(engine: Any) -> Any:
    from fusion.macro import scheduler as macro_scheduler

    return macro_scheduler.load_stat_snapshot(engine=engine)


def test_item_04_run_daily_threads_the_business_date_to_the_stat_snapshot(monkeypatch, mysql_scratch):
    """任务体把钉住的业务日交给落库那一环：修前它是死参数，快照按「今天」写。"""
    from fusion.macro import scheduler as macro_scheduler

    seen: Dict[str, Any] = {}
    real_store = macro_scheduler._store_stat_snapshot

    def _store(stored, engine=None, trade_date=None):
        seen["trade_date"] = trade_date
        return real_store(stored, engine=engine, trade_date=trade_date)

    monkeypatch.setattr(macro_scheduler, "_store_stat_snapshot", _store)
    engine = mysql_scratch("item04")

    result = macro_scheduler.run_daily(
        trade_date="2026-05-06",
        live=True,
        official_fetcher=lambda: {
            "source": "macro_official",
            "series": [series_row("pmi")],
            "errors": [],
            "missing_series": [],
            "degraded": False,
        },
        engine=engine,
    )

    assert result["status"] == "success"
    assert seen["trade_date"] == "2026-05-06"


def test_item_04_business_date_lands_on_the_stat_snapshot_row(mysql_scratch):
    """钉住的业务日真的落到读数上：快照没有所属期时按它写。"""
    from fusion.macro import scheduler as macro_scheduler

    engine = mysql_scratch("item04-row")
    stored = {"series": [series_row("pmi")], "data_date": ""}

    assert macro_scheduler._store_stat_snapshot(
        stored, engine=engine, trade_date="2026-05-06"
    ) is not None
    row = _macro_stat_row(engine)
    assert row is not None
    assert row["trade_date"] == "2026-05-06"


def test_item_04_period_still_wins_over_the_pinned_business_date(mysql_scratch):
    """口径锁：所属期在的快照仍以所属期为准，回放旧响应不会被业务日顶掉。"""
    from fusion.macro import scheduler as macro_scheduler

    engine = mysql_scratch("item04-period")
    stored = {"series": [series_row("pmi")], "data_date": "2026-08"}

    assert macro_scheduler._store_stat_snapshot(
        stored, engine=engine, trade_date="2026-05-06"
    ) is not None
    row = _macro_stat_row(engine)
    assert row is not None
    assert row["trade_date"] == "2026-08"


# ---------------------------------------------------------------------------
# 条目 5：主源失败时的逐序列原因不许被降级链顶掉
# ---------------------------------------------------------------------------

def _primary_failed_with_errors(errors: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    """主源这一级的失败回执：带逐序列的 ``errors`` 明细，一行数都没供。"""
    return {
        "ok": False,
        "skipped": False,
        "source": "macro_official",
        "reason": "上游错误",
        "series": [],
        "errors": [dict(item) for item in errors],
        "attempts": [],
    }


def test_item_05_empty_receipt_keeps_the_primary_legs_errors(monkeypatch, mysql_scratch):
    """主源报了两条逐序列失败、降级链也空：回执的 errors 不许是 0。

    修前整轮回执只装降级链那份明细，运维看到「0 errors」，主源报的 N 条全丢。
    """
    from fusion.macro import scheduler as macro_scheduler

    primary_errors = [
        {"series": "social_financing", "error": "Timeout"},
        {"series": "bond_yield_10y", "error": "ParseError"},
    ]
    monkeypatch.setattr(
        macro_scheduler, "collect_official", lambda *a, **k: _primary_failed_with_errors(primary_errors)
    )
    monkeypatch.setattr(
        macro_scheduler,
        "collect_chain",
        lambda **kwargs: {
            "attempts": [],
            "message": "",
            "series": [],
            "errors": [],
            "errors_by_provider": {},
            "source": "",
        },
    )

    result = macro_scheduler.run_daily(live=True, engine=mysql_scratch("scratch"))

    assert result["status"] == "empty"
    assert result["errors"] == 2
    detail = result["errors_by_provider"]["macro_official"]
    assert [item["series"] for item in detail] == ["social_financing", "bond_yield_10y"]
    assert all(item["provider"] == "macro_official" for item in detail)


def test_item_05_primary_and_fallback_errors_stay_separated_by_provider(monkeypatch, mysql_scratch):
    """口径锁：两级各报各的明细，按 provider 分开，不混成一条总数。"""
    from fusion.macro import scheduler as macro_scheduler

    monkeypatch.setattr(
        macro_scheduler,
        "collect_official",
        lambda *a, **k: _primary_failed_with_errors([{"series": "pmi", "error": "Timeout"}]),
    )
    monkeypatch.setattr(
        macro_scheduler,
        "collect_chain",
        lambda **kwargs: {
            "attempts": [],
            "message": "",
            "series": [],
            "errors": [{"provider": "akshare", "series": "cpi_yoy", "error": "RateLimited"}],
            "errors_by_provider": {
                "akshare": [{"provider": "akshare", "series": "cpi_yoy", "error": "RateLimited"}]
            },
            "source": "",
        },
    )

    result = macro_scheduler.run_daily(live=True, engine=mysql_scratch("scratch"))

    assert result["status"] == "empty"
    assert result["errors"] == 2
    assert sorted(result["errors_by_provider"]) == ["akshare", "macro_official"]
    assert [item["series"] for item in result["errors_by_provider"]["macro_official"]] == ["pmi"]
    assert [item["series"] for item in result["errors_by_provider"]["akshare"]] == ["cpi_yoy"]


# ---------------------------------------------------------------------------
# 条目 6：跑不到的两种来源分开写进日志（被上限挡住 vs 本轮未点名）
# ---------------------------------------------------------------------------

def _grown_platforms(enabled: int, disabled: int = 0) -> List[Dict[str, Any]]:
    from fusion.news import platforms

    grown: List[Dict[str, Any]] = []
    for index in range(enabled + disabled):
        grown.append(
            dict(
                platforms.PLATFORMS[0],
                key=f"probe_{index}",
                name=f"探针平台{index}",
                enabled=index < enabled,
            )
        )
    return grown


def test_item_06_blocked_and_unnamed_are_two_different_reasons(monkeypatch, caplog):
    """上限 3 家、启用 5 家、只点名 2 家：被上限挡住的家数必须是 0，不是 3。

    修前两种来源合成一个数，warning 一律写成「单轮上限 N 家」，把没点名的也算到
    上限头上。
    """
    import logging

    from fusion.config import FusionConfig
    from fusion.news import collector, platforms

    monkeypatch.setattr(platforms, "PLATFORMS", _grown_platforms(5))
    monkeypatch.setattr(collector, "MAX_PLATFORMS_PER_RUN", 3)
    enabled = platforms.enabled_keys()

    caplog.set_level(logging.WARNING, logger=collector.logger.name)
    targets = collector.NewsCollector(FusionConfig({}))._targets(enabled[:2])

    assert targets == enabled[:2]
    text = caplog.text
    assert "被上限挡住 0 家：无" in text, text
    assert f"本轮未点名 {len(enabled) - 2} 家：{','.join(enabled[2:])}" in text, text


def test_item_06_both_reasons_are_readable_in_one_round(monkeypatch, caplog):
    """上限 2 家、启用 5 家、点名 4 家：被挡住 2 家、未点名 1 家，各报各的。"""
    import logging

    from fusion.config import FusionConfig
    from fusion.news import collector, platforms

    monkeypatch.setattr(platforms, "PLATFORMS", _grown_platforms(5))
    monkeypatch.setattr(collector, "MAX_PLATFORMS_PER_RUN", 2)
    enabled = platforms.enabled_keys()

    caplog.set_level(logging.WARNING, logger=collector.logger.name)
    targets = collector.NewsCollector(FusionConfig({}))._targets(enabled[:4])

    assert targets == enabled[:2]
    text = caplog.text
    assert f"被上限挡住 2 家：{','.join(enabled[2:4])}" in text, text
    assert f"本轮未点名 1 家：{enabled[4]}" in text, text


# ---------------------------------------------------------------------------
# 条目 7：skipped 按启用表算，与「本轮未点名」分开
# ---------------------------------------------------------------------------

def test_item_07_skipped_counts_against_the_enabled_table_not_the_definition_table(
    monkeypatch, caplog
):
    """启用 5 家、全量跑一轮：跳过必须是 0 家。

    修前按定义表算（定义表 7 条 − 实跑 5 家 = 2 家），没启用的平台被算成「跳过」，
    同一份日志在「全量」与「点名子集」两种调用下不可比。
    """
    import logging

    from fusion.config import FusionConfig
    from fusion.news import collector, platforms

    monkeypatch.setattr(platforms, "PLATFORMS", _grown_platforms(5, disabled=2))
    monkeypatch.setattr(collector, "MAX_PLATFORMS_PER_RUN", None)
    enabled = platforms.enabled_keys()

    caplog.set_level(logging.INFO, logger=collector.logger.name)
    counts = collector.NewsCollector(FusionConfig({}))._log_round(
        enabled, [{"key": key, "status": "ok"} for key in enabled]
    )

    assert len(platforms.PLATFORMS) == 7 and len(enabled) == 5
    assert counts["skipped"] == 0
    assert counts["unnamed"] == 0
    assert "跳过 0 家" in caplog.text


def test_item_07_skipped_has_one_meaning_in_both_calls(monkeypatch):
    """全量调用与点子集调用：两次的 skipped 都等于「启用家数 − 实跑家数」。"""
    from fusion.config import FusionConfig
    from fusion.news import collector, platforms

    monkeypatch.setattr(platforms, "PLATFORMS", _grown_platforms(5, disabled=2))
    monkeypatch.setattr(collector, "MAX_PLATFORMS_PER_RUN", None)
    enabled = platforms.enabled_keys()
    worker = collector.NewsCollector(FusionConfig({}))

    full = worker._log_round(enabled, [{"key": key, "status": "ok"} for key in enabled])
    subset_targets = worker._targets(enabled[:2])
    subset = worker._log_round(
        subset_targets, [{"key": key, "status": "ok"} for key in subset_targets], keys=enabled[:2]
    )

    assert full["skipped"] == len(enabled) - len(enabled) == 0
    assert subset["skipped"] == len(enabled) - 2
    assert subset["unnamed"] == len(enabled) - 2
    assert full["unnamed"] == 0


# ---------------------------------------------------------------------------
# 条目 8：名字目标在建连之前不许把 DNS 查询真发出去
# ---------------------------------------------------------------------------

def test_item_08_resolution_is_part_of_the_same_interception():
    """解析器本身要挂在拦截器上：修前 ``socket.getaddrinfo`` 仍是标准库那一份。"""
    import socket

    assert socket.getaddrinfo.__module__ == "conftest", "解析这一步没被接管"


def test_item_08_plain_resolution_of_an_external_name_is_blocked(blocked_network_calls):
    """直接调 ``socket.getaddrinfo`` 也走同一套拦截：非回环名字当场拒绝，账要留下。"""
    import socket

    from conftest import NetworkBlockedError

    with pytest.raises(NetworkBlockedError) as caught:
        socket.getaddrinfo("example.com", 80)

    assert "测试禁真实出网" in str(caught.value)
    assert "getaddrinfo" in str(caught.value)
    assert blocked_network_calls == ["getaddrinfo example.com"]


def test_item_08_create_connection_refuses_at_the_resolution_step(blocked_network_calls):
    """名字目标在建连之前就被拒：拦下它的那一步是解析，不是接续。

    修前解析先真发出去，拦下它的是 ``create_connection`` 那一支（或者干脆解析成功、
    拿不到拦截异常），账上写的是 ``create_connection``。
    """
    import socket

    from conftest import NetworkBlockedError

    with pytest.raises(NetworkBlockedError) as caught:
        socket.create_connection(("example.com", 443), timeout=1)

    assert "getaddrinfo" in str(caught.value), str(caught.value)
    assert blocked_network_calls == ["getaddrinfo example.com"]


def test_item_08_loopback_names_are_still_resolved(blocked_network_calls):
    """口径锁：回环名字照旧能解析，拦截不许把测试库那条路一起掐掉。"""
    import socket

    infos = socket.getaddrinfo("localhost", 0, 0, socket.SOCK_STREAM)

    assert infos, "回环名字必须还能解析"
    assert blocked_network_calls == []
