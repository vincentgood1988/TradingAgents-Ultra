"""D3-FIX18：OCR 判红的七条逐条落地，每条至少一条「退回修前代码必红」的用例。

约定：每条用例的名字以 ``test_item_<编号>_`` 开头，定性表（``docs/D3-FIX18-定性表.md``）
逐条引用这些名字，并贴上修前跑出的反证读数。
"""

from __future__ import annotations

import logging
from datetime import date
from typing import Any, Dict, List

import pytest

from macro_data import series_row


def _row(dataset: str, period: str, key: str = "", value: Any = 1.0) -> Dict[str, Any]:
    """宏观序列行：行形状与字段一律取自公共夹具 ``macro_data.series_row``。"""
    return series_row(key or f"{dataset}_series", dataset, value, period=period)


# ---------------------------------------------------------------------------
# 条目 1：数据集级停更要能区分「未知」与「新鲜」
# ---------------------------------------------------------------------------

def test_item_01_a_dataset_that_was_never_collected_is_unknown_not_fresh():
    """从没采到过的数据集（期是 ``None``）在响应里是 ``unknown``，不是「健康」。

    修前 ``datasets[]`` 只有 ``source_stale=false`` 一个布尔：未知与新鲜同形。
    """
    from fusion.macro import snapshot

    view = snapshot.stat_view(snapshot.compose(series=[_row("pmi", "202610")], source="nbs"))
    rows = {item["key"]: item for item in view["datasets"]}
    assert rows["gdp"]["period"] is None
    assert rows["gdp"]["source_stale"] is False  # 既有口径不变：未知不标停更
    assert rows["gdp"][snapshot.SOURCE_STATE_KEY] == snapshot.STALE_UNKNOWN


def test_item_01_fresh_unknown_and_stale_are_three_distinct_readings():
    """三态读数互不相同：新鲜 / 未知 / 停更各占一个值。"""
    from fusion.macro import snapshot

    today = date(2026, 11, 10)
    rows = [
        _row("pmi", "202610"),  # 落后 1 个月：新鲜
        _row("cpi_ppi", "202508"),  # 落后 15 个月：停更
    ]
    view = snapshot.stat_view(snapshot.compose(series=rows, source="nbs"))
    state = {item["key"]: item[snapshot.SOURCE_STATE_KEY] for item in view["datasets"]}
    assert state["pmi"] == snapshot.STALE_FRESH
    assert state["cpi_ppi"] == snapshot.STALE_EXPIRED
    assert state["gdp"] == snapshot.STALE_UNKNOWN
    # 三态与布尔列同源：停更的仍为 true，未知与新鲜的都为 false。
    stale = {item["key"]: item["source_stale"] for item in view["datasets"]}
    assert stale == {"pmi": False, "cpi_ppi": True, "social_financing_m2": False, "gdp": False, "trade": False}


def test_item_01_state_helper_separates_an_unparsable_period_from_a_fresh_one():
    """期串解析不出（``""``、``"n/a"``）是 ``unknown``，不是 ``fresh``。"""
    from fusion.macro import snapshot

    today = date(2026, 11, 10)
    assert snapshot.source_stale_state("", today) == snapshot.STALE_UNKNOWN
    assert snapshot.source_stale_state("n/a", today) == snapshot.STALE_UNKNOWN
    assert snapshot.source_stale_state("2026-10", today) == snapshot.STALE_FRESH
    assert snapshot.source_stale_state("2025-05", today) == snapshot.STALE_EXPIRED
    # 既有口径锁：未知仍不标停更。
    assert snapshot.source_stale("", today) is False


def test_item_01_demo_rows_are_not_reported_as_unknown():
    """演示样例的期是视觉稿钉死的样例：它既不新鲜也不未知，记 ``demo``。"""
    from fusion.macro import nbs_api, snapshot

    payload = snapshot.compose(series=nbs_api.demo_series(), source="nbs", demo=True)
    view = snapshot.stat_view(payload, demo=True)
    assert {item[snapshot.SOURCE_STATE_KEY] for item in view["datasets"]} == {snapshot.STALE_DEMO}


def test_item_01_the_unknown_state_survives_both_endpoint_views():
    """两个端点共用同一份清单：``/stat`` 与空库视图里也带三态。"""
    from fusion.macro import nbs_api, snapshot

    empty = snapshot.empty_stat("还没有快照")
    assert {item[snapshot.SOURCE_STATE_KEY] for item in empty["datasets"]} == {
        snapshot.STALE_UNKNOWN
    }
    row = {
        "data_date": "",
        "dataset_periods": {"pmi": "2026-10"},
        "series": [],
        "datasets": nbs_api.dataset_counts([]),
    }
    view = snapshot.stat_view(row)
    state = {item["key"]: item[snapshot.SOURCE_STATE_KEY] for item in view["datasets"]}
    assert state["pmi"] == snapshot.STALE_FRESH
    assert state["trade"] == snapshot.STALE_UNKNOWN


# ---------------------------------------------------------------------------
# 条目 2：空所属期的落库行为要显式定义（写 NULL、不伪造业务日）
# ---------------------------------------------------------------------------

def _data_date_column(engine: Any, day: str) -> Any:
    """直接读库里的 ``data_date`` 列：``None`` 与空串在库里是两件事。"""
    from sqlalchemy import text

    from fusion.macro import snapshot

    with engine.begin() as conn:
        return conn.execute(
            text(f"SELECT data_date FROM {snapshot.TABLE} WHERE snapshot_date = :day"),
            {"day": day},
        ).scalar()


def test_item_02_a_round_without_the_main_indicator_persists_a_null_data_date(macro_engine):
    """主指标没数：快照照写（其余数据集的序列是真的），所属期落 NULL 而不是「今天」。

    修前 ``_data_date_value`` 对空串走「保留原值」那一支，落库值与回执各说一套。
    """
    from fusion.macro import snapshot

    payload = snapshot.compose(series=[_row("trade", "202609")], source="nbs")
    assert payload["data_date"] == ""

    stored = snapshot.record(payload, engine=macro_engine)
    assert _data_date_column(macro_engine, payload["snapshot_date"]) is None
    assert stored["data_date"] == ""
    row = snapshot.load_latest(engine=macro_engine)
    assert row["data_date"] == ""
    assert snapshot.staleness(row)["state"] == snapshot.STALE_UNKNOWN


def test_item_02_an_explicit_empty_period_never_inherits_the_earlier_same_day_value(macro_engine):
    """同一天两轮写入：第二轮真的解析不出所属期，就不许继承第一轮那个期数。

    修前第二轮继承 ``2026-10``：行里的序列已经是第二轮那份，期数却是第一轮的。
    """
    from fusion.macro import snapshot

    first = snapshot.compose(series=[_row("pmi", "202610")], source="nbs")
    snapshot.record(first, engine=macro_engine)
    assert _data_date_column(macro_engine, first["snapshot_date"]) == "2026-10"

    second = snapshot.compose(series=[_row("trade", "202609")], source="nbs")
    second["snapshot_date"] = first["snapshot_date"]
    stored = snapshot.record(second, engine=macro_engine)
    assert stored["data_date"] == ""
    assert _data_date_column(macro_engine, second["snapshot_date"]) is None


def test_item_02_a_partial_write_that_says_nothing_about_the_period_keeps_it(macro_engine):
    """口径锁：局部合并（没给 ``data_date`` 这个键）仍保留库里原值，不许被这次改动带跑。"""
    from fusion.macro import snapshot

    day = snapshot._today()
    snapshot.save({"snapshot_date": day, "data_date": "2026-05"}, engine=macro_engine)
    snapshot.save({"snapshot_date": day, "source": "akshare"}, engine=macro_engine)
    assert _data_date_column(macro_engine, day) == "2026-05"


def test_item_02_no_stat_snapshot_row_when_the_business_day_has_no_source(macro_engine, caplog):
    """所属期未知、调用方也没钉业务日：统计快照不写，读取走现场渲染。

    修前这一行写的是北京时间当天，等于把「主指标没数」记成「今天有一份这样的数据」。
    """
    from fusion.macro import scheduler as macro_scheduler
    from fusion.macro import snapshot

    payload = snapshot.compose(series=[_row("trade", "202609")], source="nbs")
    stored = snapshot.record(payload, engine=macro_engine)

    with caplog.at_level(logging.WARNING, logger="fusion.macro.scheduler"):
        assert macro_scheduler._store_stat_snapshot(stored, engine=macro_engine) is None

    assert macro_scheduler.load_stat_snapshot(engine=macro_engine) is None
    assert any("没有所属期" in item.getMessage() for item in caplog.records)


def test_item_02_a_pinned_business_day_still_writes_the_row(macro_engine):
    """口径锁：调用方钉住业务日时照旧写这一行，回放/补录的路径不受影响。"""
    from fusion.macro import scheduler as macro_scheduler
    from fusion.macro import snapshot

    payload = snapshot.compose(series=[_row("trade", "202609")], source="nbs")
    stored = snapshot.record(payload, engine=macro_engine)

    assert macro_scheduler._store_stat_snapshot(
        stored, engine=macro_engine, trade_date="2026-05-06"
    ) is not None
    assert macro_scheduler.load_stat_snapshot(engine=macro_engine)["trade_date"] == "2026-05-06"


# ---------------------------------------------------------------------------
# 条目 3：数据集缺规格时不许静默当作「不需要」
# ---------------------------------------------------------------------------

def test_item_03_a_dataset_without_a_statistics_spec_is_reported_not_dropped(monkeypatch, caplog):
    """``DATASET_ORDER`` 里有个数据集在统计局口径下没有规格：必须报出来，且不许记成 0。

    修前它拿 ``0``：``needed`` 里永远不含它，二级三级源明明有它的口径也永远不会被请求。
    """
    from fusion.macro import nbs_api
    from fusion.macro import scheduler as macro_scheduler

    kept = tuple(spec for spec in nbs_api.NBS_SERIES if spec["dataset"] != "gdp")
    monkeypatch.setattr(nbs_api, "NBS_SERIES", kept)

    with caplog.at_level(logging.WARNING, logger="fusion.macro.scheduler"):
        counts = macro_scheduler._dataset_min_rows()

    assert counts["pmi"] == 2 and counts["trade"] == 1  # 有规格的照旧按条数算
    assert counts["gdp"] == 1, "没有规格的数据集不许计成 0（0 等于宣布它不需要）"
    assert any("gdp" in item.getMessage() for item in caplog.records), "缺规格必须留下可读告警"


def test_item_03_such_a_dataset_reaches_the_next_leg_instead_of_being_skipped(monkeypatch, caplog):
    """机制侧：缺规格的数据集真的会被下一级请求，缺口进 ``attempts`` 而不是消失。"""
    from fusion.macro import nbs_api
    from fusion.macro import scheduler as macro_scheduler

    kept = tuple(spec for spec in nbs_api.NBS_SERIES if spec["dataset"] != "gdp")
    monkeypatch.setattr(nbs_api, "NBS_SERIES", kept)
    asked: List[str] = []

    def _astock() -> Dict[str, Any]:
        asked.append("astock")
        return {"source": "astock", "live": True, "series": [], "errors": [], "missing": []}

    def _nbs() -> Dict[str, Any]:
        return {
            "source": "nbs",
            "live": True,
            "series": [_row("pmi", "202610", key="pmi"), _row("pmi", "202610", key="non_pmi")],
            "errors": [],
            "missing": [],
        }

    with caplog.at_level(logging.WARNING, logger="fusion.macro.scheduler"):
        chain = macro_scheduler.collect_chain(
            nbs_fetcher=_nbs,
            astock_fetcher=_astock,
            ak_fetcher=lambda: {"source": "akshare", "live": True, "series": [], "errors": [], "missing": []},
            live_fallback=False,
        )

    assert asked == ["astock"], "缺规格的数据集必须让下一级被请求"
    assert any(item["dataset"] == "gdp" for item in chain["attempts"])


def test_item_03_the_real_dataset_order_still_has_no_unknown_dataset():
    """口径锁：五个数据集当前都有统计局规格，这条告警在正常配置下一条都不该出现。"""
    from fusion.macro import scheduler as macro_scheduler

    assert macro_scheduler._dataset_min_rows() == {
        "pmi": 2,
        "cpi_ppi": 4,
        "social_financing_m2": 3,
        "gdp": 3,
        "trade": 1,
    }


# ---------------------------------------------------------------------------
# 条目 4：数据集级「已声明」与「该数据集下缺哪几条序列」分开判
# ---------------------------------------------------------------------------

def _statistics_rows_without(*missing: str) -> List[Dict[str, Any]]:
    """统计局的全覆盖行：除 ``missing`` 里点名的序列，其余每条都有一条。"""
    from fusion.macro import nbs_api

    return [
        _row(spec["dataset"], "202610", key=spec["key"])
        for spec in nbs_api.NBS_SERIES
        if spec["key"] not in missing
    ]


def test_item_04_dataset_level_declared_and_series_level_caliber_are_two_readings():
    """同一个数据集：它在统计局「有口径」，可其中一条统计局压根没有。

    只判数据集级的那一份，就会把它算成「统计局已声明供全」——缺口原因也就写不出来。
    """
    from fusion.macro import nbs_api
    from fusion.macro import scheduler as macro_scheduler

    declared = macro_scheduler._declared_datasets(nbs_api)
    caliber = macro_scheduler._declared_dataset_series(nbs_api)

    assert "social_financing_m2" in declared, "数据集级：统计局有这个数据集的数"
    assert caliber["social_financing_m2"] == ("m2_yoy", "sales_area_yoy"), "序列级：社融被登记成缺口"
    assert "social_financing" in {item["series"] for item in nbs_api.UNAVAILABLE}


def test_item_04_a_dataset_only_partly_in_a_legs_caliber_names_the_missing_series():
    """统计局只供这个数据集的一部分：缺口原因要写清缺哪几条，不许只说「供了 2 条」。"""
    from fusion.macro import scheduler as macro_scheduler

    chain = macro_scheduler.collect_chain(
        nbs_fetcher=lambda: {
            "source": "nbs",
            "live": True,
            "series": _statistics_rows_without("social_financing"),
            "errors": [],
            "missing": [],
        },
        astock_fetcher=lambda: {"source": "astock", "live": True, "series": [], "errors": [], "missing": []},
        ak_fetcher=lambda: {"source": "akshare", "live": True, "series": [], "errors": [], "missing": []},
        live_fallback=False,
    )

    nbs_social = [
        item
        for item in chain["attempts"]
        if item["provider"] == "nbs" and item["dataset"] == "social_financing_m2"
    ]
    assert nbs_social and nbs_social[0]["series"] == 2
    reason = nbs_social[0]["reason"]
    assert "social_financing" in reason, f"缺口要按序列点名，实际：{reason!r}"
    assert "2/3" in reason, f"条数口径要写出来，实际：{reason!r}"
    # 二级这一级只承接口径不同的那一条：它自己的缺口也按序列点出来，不许写成「返回空表」。
    astock_social = [
        item
        for item in chain["attempts"]
        if item["provider"] == "astock" and item["dataset"] == "social_financing_m2"
    ]
    assert astock_social and "m2_yoy" in astock_social[0]["reason"]


def test_item_04_an_empty_table_from_a_partly_capable_leg_keeps_both_facts():
    """这一级返回空表**且**它本来就缺这个数据集的一条口径：两件事一起写，不互相顶替。"""
    from fusion.macro import scheduler as macro_scheduler

    chain = macro_scheduler.collect_chain(
        nbs_fetcher=lambda: {
            "source": "nbs",
            "live": True,
            "series": [],
            "errors": [{"series": "pmi", "error": "RuntimeError"}],
            "missing": [],
        },
        astock_fetcher=lambda: {"source": "astock", "live": True, "series": [], "errors": [], "missing": []},
        ak_fetcher=lambda: {"source": "akshare", "live": True, "series": [], "errors": [], "missing": []},
        live_fallback=False,
    )

    reason = [
        item["reason"]
        for item in chain["attempts"]
        if item["provider"] == "nbs" and item["dataset"] == "social_financing_m2"
    ][0]
    assert "返回空表" in reason and "social_financing" in reason


def test_item_04_a_leg_without_the_whole_dataset_still_says_so_plainly():
    """口径锁：整级没有该数据集的口径时仍是那句「这一级没有该数据集的口径」，不叠序列清单。"""
    from fusion.macro import astock_api
    from fusion.macro import scheduler as macro_scheduler

    assert macro_scheduler._declared_datasets(astock_api) == ("social_financing_m2",)
    assert (
        macro_scheduler._dataset_reason(
            "pmi", [], declared=macro_scheduler._declared_datasets(astock_api)
        )
        == macro_scheduler.FALLBACK_NO_DATASET_REASON
    )


# ---------------------------------------------------------------------------
# 条目 5：fetch_one 与 fetch_series 两条分支的注入面一致
# ---------------------------------------------------------------------------

def test_item_05_an_injected_fetch_one_still_honours_the_offline_switch():
    """注入 ``fetch_one`` + ``offline=True``：没注入取数对象的那三条腿一条都不许取。

    修前 ``fetch_one`` 那一支完全绕过离线校验：四条腿全经注入的取数对象跑了一遍，
    ``offline`` 只剩个参数名。
    """
    from fusion.macro import official_api

    called: List[str] = []

    def _fetch_one(spec: Mapping[str, Any]) -> List[Dict[str, Any]]:
        called.append(str(spec.get("key") or ""))
        return []

    result = official_api.fetch_all(
        live=True,
        offline=True,
        channel=object(),  # 只给东财那条腿注入
        fetch_one=_fetch_one,
    )

    assert called == ["lpr_1y"], f"只有东财那条腿该被取，实际：{called}"
    assert result["missing_series"] == [
        "pmi",
        "non_pmi",
        "cpi_yoy",
        "ppi_yoy",
        "social_financing",
        "bond_yield_10y",
    ]
    offline = [item for item in result["errors"] if item.get("offline")]
    assert len(offline) == 6, "每条没注入对象的序列都要当场按离线报出，不是静默跳过"
    assert all("没有注入取数对象" in str(item.get("message") or "") for item in offline)


def test_item_05_the_same_switch_does_not_block_an_injected_fetch_one_when_offline_is_off():
    """口径锁：不开 ``offline`` 时注入式取数照旧逐条跑，这条改动不放宽也不收紧它。"""
    from fusion.macro import official_api

    called: List[str] = []

    def _fetch_one(spec: Mapping[str, Any]) -> List[Dict[str, Any]]:
        called.append(str(spec.get("key") or ""))
        return []

    result = official_api.fetch_all(live=True, fetch_one=_fetch_one)

    assert called == [str(spec.get("key") or "") for spec in official_api.OFFICIAL_SERIES]
    assert result["errors"] == []
    assert result["empty_series"] == called


def test_item_05_both_branches_share_one_dispatch_and_one_offline_judgement():
    """结构锁：真取数与注入取数走同一份分派函数，离线判据只有一处。"""
    import inspect

    from fusion.macro import official_api

    source = inspect.getsource(official_api.fetch_all)
    assert "_checked_source" in source and "_dispatch_series" in source
    # 离线判据在 _checked_source 里：fetch_series 不再各抄一份。
    series_source = inspect.getsource(official_api.fetch_series)
    assert "_injected_client" not in series_source
    assert "_injected_client" in inspect.getsource(official_api._checked_source)


# ---------------------------------------------------------------------------
# 条目 6：包的文档口径与急切导入一致
# ---------------------------------------------------------------------------

def test_item_06_the_package_docstring_tells_the_truth_about_the_eager_scheduler_import():
    """文档说「导入本包不加载数据库与网络依赖」，而末尾又急切导入 ``scheduler``，两句互斥。

    修前那句笼统的话还在：读的人会以为整包都是惰性的（实测导入本包会连带拉起
    ``fusion.adapters`` → ``requests``）。登记必须留在导入链上，故改的是那句文档。
    """
    import sys

    import fusion.macro as macro

    doc = macro.__doc__ or ""
    assert "导入本包时不加载数据库与网络依赖" not in doc, "这一句与末尾的急切导入矛盾"
    assert "scheduler" in doc and "急切导入" in doc, "文档要写明 scheduler 会被导入"
    # 行为侧：scheduler 是本包的真实属性（不是 __getattr__ 现算的），导入本包即已登记任务类型。
    assert macro.__dict__.get("scheduler") is sys.modules["fusion.macro.scheduler"]


def test_item_06_the_other_submodules_stay_lazy():
    """口径锁：除 ``scheduler`` 之外仍是惰性导入，导入本包不许把它们的依赖一起拉起来。"""
    import subprocess
    import sys

    code = (
        "import sys; import fusion.macro; "
        "print('fusion.macro.scheduler' in sys.modules, "
        "'fusion.macro.nbs_api' in sys.modules, 'fusion.macro.snapshot' in sys.modules)"
    )
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "True False False"


# ---------------------------------------------------------------------------
# 条目 7：期码按期单元格的写法解析（D3-FIX22 条目 1 删掉了「声明格式」这个死参数）
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "raw,code",
    [
        ("9/2026", "202609"),  # 金十的年月写法：旧实现抹成 92026 整行丢弃
        ("2026/9", "202609"),
        ("2026-09", "202609"),
        ("202601", "202601"),
        (202604, "202604"),  # 整数月
        ("2026/9/1", "202609"),  # 旧实现抹成 202691（期码错位）
        ("2026-09-30", "202609"),
        ("2015-01-15 10:00:00", "201501"),
        ("no-date", ""),
        # 13 月不存在，不造期间：各种写法都不许落出一个码
        # （复验门禁曾报「13/2026 会回落成 202613」，实测不成立，这几组就是反证）。
        ("2026-13", ""),
        ("13/2026", ""),
        ("2026/13", ""),
        ("0/2026", ""),
        ("", ""),
    ],
)
def test_item_07_period_codes_follow_the_shape_of_the_cell(raw, code):
    from fusion.macro import akshare_api

    assert akshare_api.period_code_of(raw) == code


def test_item_07_a_month_year_column_no_longer_swallows_its_rows():
    """真实形状：年月列写成 ``9/2026`` 时，行要进来且期码正确（旧实现整行丢）。"""
    from fusion.macro import akshare_api

    rows = akshare_api.parse_frame(
        [
            {"月份": "9/2026", "社会融资规模增量": 30000},
            {"月份": "8/2026", "社会融资规模增量": 25000},
        ],
        akshare_api.SERIES_MAP["social_financing"],
    )

    assert [row["period_code"] for row in rows] == ["202608", "202609"]
    assert [row["period"] for row in rows] == ["2026年8月", "2026年9月"]
    assert [row["value"] for row in rows] == [2.5, 3.0]


def test_item_07_a_date_column_no_longer_shifts_the_period_code():
    """日期列写成 ``2026/9/1`` 时，期码是 202609，不是旧实现的 202691。"""
    from fusion.macro import akshare_api

    rows = akshare_api.parse_frame(
        [{"日期": "2026/9/1", "今值": 49.8}], akshare_api.SERIES_MAP["pmi"]
    )
    assert rows[0]["period_code"] == "202609"
    assert rows[0]["period"] == "2026年9月"


def test_item_07_an_unparsable_period_is_dropped_with_a_trace(caplog):
    """解析不出的行明确丢弃并留痕：丢行不许静默。"""
    from fusion.macro import akshare_api

    with caplog.at_level(logging.WARNING, logger="fusion.macro.akshare_api"):
        rows = akshare_api.parse_frame(
            [
                {"日期": "n/a", "今值": 49.8},
                {"日期": "2026-09-30", "今值": 50.1},
            ],
            akshare_api.SERIES_MAP["pmi"],
        )

    assert [row["period_code"] for row in rows] == ["202609"]
    messages = [item.getMessage() for item in caplog.records]
    assert any("n/a" in item for item in messages), f"丢行要留痕，实际日志：{messages}"


def test_item_07_a_frame_of_unparsable_periods_logs_one_line_not_one_per_row(caplog):
    """整帧期间列都是陌生写法时，日志按帧汇总成一条，不逐行刷。

    逐行打 WARNING 会把一次取数变成几百条告警，日志被灌满、真正的线索更难找。
    """
    from fusion.macro import akshare_api

    frame = [{"日期": f"第{index}期", "今值": 50.0 + index} for index in range(30)]

    with caplog.at_level(logging.WARNING, logger="fusion.macro.akshare_api"):
        rows = akshare_api.parse_frame(frame, akshare_api.SERIES_MAP["pmi"])

    assert rows == []
    messages = [item.getMessage() for item in caplog.records if item.levelno == logging.WARNING]
    assert len(messages) == 1, f"一帧只该有一条汇总日志，实际 {len(messages)} 条：{messages[:3]}"
    assert "30" in messages[0] and "第0期" in messages[0]


def test_item_07_a_month_year_column_is_parsed_without_any_declaration():
    """不含声明漂移的同一件事：年月列 ``9/2026`` 照旧解析成 ``202609``、整行不丢。

    D3-FIX22 条目 1 删掉了 ``period_format``：原先那条「声明错成 date 也不丢行」的用例
    失去了前提，它守的口径（写法认、不认声明）由这条接住。
    """
    from fusion.macro import akshare_api

    rows = akshare_api.parse_frame(
        [{"月份": "9/2026", "社会融资规模增量": 30000}],
        akshare_api.SERIES_MAP["social_financing"],
    )
    assert [row["period_code"] for row in rows] == ["202609"]
