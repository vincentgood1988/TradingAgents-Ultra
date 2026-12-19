"""D3-FIX21：r34 判红的九条逐条落地。

约定与 D3-FIX18/19/20 同：用例的名字以 ``test_item_<编号>_`` 开头，定性表
（``docs/D3-FIX21-定性表.md``）逐条引用这些名字，并贴上退回修前代码跑出的读数。
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Any, Dict, List, Mapping

import pytest

from macro_data import series_row


def _row(dataset: str, period: str, key: str = "", value: Any = 1.0) -> Dict[str, Any]:
    """宏观序列行：行形状与字段一律取自公共夹具 ``macro_data.series_row``。"""
    return series_row(key or f"{dataset}_series", dataset, value, period=period)


def _snapshot_row(snapshot_date: str, data_date: str = "", **overrides: Any) -> Dict[str, Any]:
    """一份从库里读出来的快照行：形状与 ``snapshot._row_to_dict`` 的出参一致。"""
    row: Dict[str, Any] = {
        "snapshot_date": snapshot_date,
        "data_date": data_date,
        "cycle": {},
        "kondratiev": {},
        "policy": {},
        "indicators": [],
        "industry_map": [],
        "series": [],
        "datasets": [],
        "dataset_periods": {},
        "raw": {},
        "source": "nbs",
        "stale": False,
        "updated_at": f"{snapshot_date}T00:00:00",
    }
    row.update(overrides)
    return row


# ---------------------------------------------------------------------------
# 条目 1：康波判定按快照自己的日期锚定，不按今天
# ---------------------------------------------------------------------------

def test_item_01_a_replayed_old_snapshot_is_judged_in_its_own_year():
    """回放 2019 年的快照：康波要说「衰退末期」，不许报成今天那一轮（萧条末期）。

    修前 ``kondratieff.judge(_values_from_row(row))`` 不带 ``year``，默认吃 ``date.today()``：
    每一份没存康波结果的旧快照都被按当前年份定价，页面把旧快照读成「当前波窗口」。
    """
    from fusion.macro import snapshot

    view = snapshot.cycle_view(_snapshot_row("2019-06-05", "2019-05"))

    wave = view["kondratiev"]
    assert wave["year"] == 2019, f"判定年份要跟着快照走，实际：{wave['year']!r}"
    assert wave["phase"] == "衰退末期", f"2019 年落在衰退段，实际：{wave['phase']!r}"
    assert [item["stage"] for item in wave["stages"] if item["active"]] == ["衰退"]


def test_item_01_without_a_snapshot_day_the_data_period_anchors_it():
    """快照日读不出时退回数据所属期：两者都是这份快照自己的时间，不是今天。"""
    from fusion.macro import snapshot

    view = snapshot.cycle_view(_snapshot_row("", "2019-05"))

    assert view["kondratiev"]["year"] == 2019
    assert view["kondratiev"]["phase"] == "衰退末期"


def test_item_01_a_snapshot_without_any_date_is_left_undetermined():
    """口径变更（D3-FIX22 条目 6）：两处日期都读不出时**不判定阶段**，不拿今天冒充。

    本用例在 D3-FIX21 里钉的是「退回今天这一档」。写入日不再参与锚年之后，一份没有数据
    时间的快照没有任何依据判断它属于哪一轮；给一个今天的阶段，等于把「不知道」说成一个
    结论。定性表 D3-FIX22 §三 记了这处口径变更。
    """
    from fusion.macro import snapshot

    view = snapshot.cycle_view(_snapshot_row("", ""))

    wave = view["kondratiev"]
    assert wave["year"] is None, wave
    assert wave["phase"] == "" and wave["stage"] == "", wave
    assert [item["stage"] for item in wave["stages"] if item["active"]] == [], wave
    assert wave["reason"], wave


def test_item_01_a_stored_verdict_is_replayed_as_is():
    """口径锁：快照里存了康波结果时原样回放，不拿新的年份重判一遍。"""
    from fusion.macro import snapshot

    stored = {"year": 2019, "phase": "衰退末期", "stages": []}

    view = snapshot.cycle_view(_snapshot_row("2026-11-10", "2026-10", kondratiev=dict(stored)))

    assert view["kondratiev"] == stored


# ---------------------------------------------------------------------------
# 条目 2：非计算分支吐出的期值先归类型，再交给下游
# ---------------------------------------------------------------------------

def test_item_02_a_numeric_stored_period_never_leaks_through_as_a_number():
    """老 raw 里存着数字期数：出参仍要是期串，不许把 JSON 数字交出去。

    修前 ``stored.get(key) or None`` 原样返回：``202610`` 在响应里是数字，``2026.0``
    连期码模式都过不了，直连清单把 gdp 判成「未知」（明明它有期）。
    """
    from fusion.macro import snapshot

    periods = snapshot.dataset_periods(_snapshot_row("2026-11-10", "2026-10", dataset_periods={"pmi": 202610, "gdp": 2026.0}))

    assert periods["pmi"] == "202610", f"数字期数要归成期串，实际：{periods['pmi']!r}"
    assert periods["gdp"] == "2026", f"浮点期数要归成期串，实际：{periods['gdp']!r}"
    assert all(isinstance(value, (str, type(None))) for value in periods.values())


def test_item_02_the_dataset_rows_read_a_numeric_period_instead_of_calling_it_unknown():
    """同一条口径要落到直连清单那一行上：整数浮点期数不许被算成「未知」。"""
    from fusion.macro import snapshot

    view = snapshot.stat_view(
        _snapshot_row("2026-11-10", "2026-10", dataset_periods={"gdp": 2026.0, "pmi": 202610}),
        include_series=False,
    )

    rows = {item["key"]: item for item in view["datasets"]}
    assert rows["gdp"]["period"] == "2026", f"实际：{rows['gdp']['period']!r}"
    assert rows["gdp"]["source_stale_state"] == "fresh"
    assert rows["pmi"]["period"] == "202610"


@pytest.mark.parametrize(
    "raw",
    [202610, 202610.0, "2026-10", "202610", "2026Q3", "2026", " 2026-10 "],
    ids=["整数月码", "浮点月码", "月标签", "六位月码", "季度码", "年份码", "带空白"],
)
def test_item_02_every_value_it_keeps_is_a_period_the_cutoff_parser_accepts(raw):
    """不变式：``_period_text`` 交出去的值，``period_end`` 必须解析得出期末。

    它留着却解析不出的值，会在「数据截止」列里装成期数、状态却是「未知」——
    正是这条归一存在的原因。归不动的值一律回 ``None``。
    """
    from fusion.macro import snapshot

    text = snapshot._period_text(raw)

    assert text is not None
    assert snapshot.period_end(text) is not None, f"{raw!r} 归成 {text!r} 后解析不出期末"


def test_item_02_a_non_integral_float_is_not_dressed_up_as_a_period():
    """``2026.5`` 一类不是期数：不许落成 ``"2026.5"`` 摆进「数据截止」列。

    修前它原样成串，页面这一格显示 ``2026.5``——看着像个期数、却解析不出，
    比空着更假。按「读不出期」处理：值归 ``None``、状态记未知。
    """
    from fusion.macro import snapshot

    assert snapshot._period_text(2026.5) is None
    assert snapshot._period_text(2026.0) == "2026"

    periods = snapshot.dataset_periods(_snapshot_row("2026-11-10", "2026-10", dataset_periods={"pmi": 2026.5}))

    assert periods["pmi"] is None
    rows = {
        item["key"]: item
        for item in snapshot.dataset_rows(
            [{"key": "pmi", "name": "PMI", "path": "x", "status": "ok"}], periods
        )
    }
    assert rows["pmi"]["period"] is None
    assert rows["pmi"]["source_stale_state"] == "unknown"


def test_item_02_an_empty_stored_period_is_still_none():
    """口径锁：空串 / 空值是「没有期」，不是期码 ``""``。"""
    from fusion.macro import snapshot

    periods = snapshot.dataset_periods(_snapshot_row("2026-11-10", "2026-10", dataset_periods={"pmi": "  ", "gdp": None}))

    assert periods["pmi"] is None
    assert periods["gdp"] is None


# ---------------------------------------------------------------------------
# 条目 3：DATE 对象按对象类型归一，不靠 str()
# ---------------------------------------------------------------------------

def test_item_03_a_date_column_comes_back_as_a_period_not_the_first_of_the_month():
    """MySQL 把 DATE 列反射成 ``datetime.date``：``str()`` 得 ``2026-10-01``。

    修前 ``str(data.get(DATA_DATE_COLUMN) ...)`` 把「2026-10 这一期」写成「10 月 1 日」，
    ``period_end()`` 于是按本月 1 号算滞后：同一份数据多算 30 天。
    """
    from fusion.macro import snapshot

    row = snapshot._row_to_dict({"snapshot_date": "2026-11-10", "data_date": date(2026, 10, 1)})

    assert row["data_date"] == "2026-10", f"期间要归回月码，实际：{row['data_date']!r}"
    assert snapshot.data_age_days(row, today=date(2026, 11, 11)) == 11
    assert snapshot.period_end(row["data_date"]) == date(2026, 10, 31)


def test_item_03_a_datetime_column_is_normalized_the_same_way():
    """DATETIME 反射成 ``datetime``：归法与 DATE 同一份，不按分钟级原样落成串。"""
    from fusion.macro import snapshot

    row = snapshot._row_to_dict(
        {"snapshot_date": "2026-11-10", "data_date": datetime(2026, 10, 1, 8, 30)}
    )

    assert row["data_date"] == "2026-10"


def test_item_03_a_mid_month_date_keeps_its_own_day():
    """口径锁：不是 1 号的日期说的是「具体某一天」，不许被折成整月。"""
    from fusion.macro import snapshot

    row = snapshot._row_to_dict({"snapshot_date": "2026-11-10", "data_date": date(2026, 10, 15)})

    assert row["data_date"] == "2026-10-15"
    assert snapshot.period_end(row["data_date"]) == date(2026, 10, 15)



# ---------------------------------------------------------------------------
# 条目 4：季度码的数据截止日期算得出来（机制锁，修前修后都绿）
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    ("period", "end"),
    [
        ("2026Q3", date(2026, 9, 30)),
        ("2026B3", date(2026, 9, 30)),
        ("2026-10", date(2026, 10, 31)),
        ("202610", date(2026, 10, 31)),
        ("2026", date(2026, 12, 31)),
        ("2026-10-15", date(2026, 10, 15)),
    ],
)
def test_item_04_every_period_form_this_repo_produces_has_an_end_date(period, end):
    """仓里会产出的四种期码形态都要算得出期末：六位月码 / 月标签 / 季度码 / 年份码。

    这条钉的是「别在重构期码解析时把季度码漏掉」——``collect.period_order`` 与
    ``period_end`` 是两把尺子（前者按时点起点比大小，后者按期末算截止日），
    任一处少一个形态，季度数据集就会静默变成「未知」。
    """
    from fusion.macro import snapshot

    assert snapshot.period_end(period) == end


def test_item_04_a_quarter_label_from_period_label_still_has_an_end_date():
    """``collect.period_label()`` 对季度码原样吐 ``2026Q3``：这条形态必须算得出截止日。"""
    from fusion.macro import collect, snapshot

    label = collect.period_label("2026Q3")

    assert label == "2026Q3"
    assert snapshot.period_end(label) == date(2026, 9, 30)
    assert snapshot.source_stale_state(label, today=date(2026, 11, 11)) == "fresh"
    assert snapshot.source_stale_state(label, today=date(2027, 3, 1)) == "stale"


def test_item_04_a_quarterly_dataset_gets_both_a_period_and_a_state():
    """季度数据集整条链都要有值：期列 ``2026Q3``、状态按季度末判，不许落「未知」。"""
    from fusion.macro import snapshot

    periods = snapshot.dataset_periods(_snapshot_row("2026-11-10", "2026-10", series=[_row("gdp", "2026Q3")]))

    rows = {
        item["key"]: item
        for item in snapshot.dataset_rows(
            [{"key": "gdp", "name": "GDP", "path": "x", "status": "ok"}],
            periods,
            today=date(2026, 11, 11),
        )
    }

    assert rows["gdp"]["period"] == "2026Q3"
    assert rows["gdp"]["source_stale_state"] == "fresh"


# ---------------------------------------------------------------------------
# 条目 5：演示样例不判过期（口径锁，修前修后都绿）
# ---------------------------------------------------------------------------

def test_item_05_a_demo_snapshot_is_never_called_expired():
    """演示样例的期是视觉稿钉死的固定样例，按真实日历一比就「老」；它是样例，不是过期读数。

    ``staleness`` 的 demo 分支在 ``fresh`` 上不再往下走，``_stale_fields`` 于是给出
    ``stale=False`` 与空提示语。这条锁钉住「不许给 demo 补一个过期口径」。
    """
    from fusion.macro import snapshot

    fields = snapshot._stale_fields(_snapshot_row("2026-11-10", "2026-02", demo=True), demo=True)

    assert fields["stale"] is False
    assert fields["stale_state"] == "demo"
    assert fields["message"] == ""
    assert fields["data_lag_label"] == "", "样例数据不宣称滞后月数"


def test_item_05_the_demo_flag_on_the_row_alone_short_circuits_the_calendar():
    """没开演示模式、只是这一行带 ``demo`` 标记时，同样不按日历判过期。"""
    from fusion.macro import snapshot

    fields = snapshot._stale_fields(_snapshot_row("2026-11-10", "2020-01", demo=True))

    assert fields["stale"] is False
    assert fields["stale_state"] == "demo"
    assert fields["message"] == ""


def test_item_05_the_same_period_without_the_demo_flag_is_expired():
    """反证：同一份期数去掉 demo 标记就是过期——上面两条不是空断言。"""
    from fusion.macro import snapshot

    fields = snapshot._stale_fields(_snapshot_row("2026-11-10", "2026-02"))

    assert fields["stale"] is True
    assert fields["stale_state"] == "stale"
    assert "数据滞后 9 个月" in fields["message"]


def test_item_05_the_cycle_view_carries_the_same_verdict():
    """两个出参视图共用一处新鲜度字段：``cycle_view`` 的演示快照也不许自带过期文案。"""
    from fusion.macro import snapshot

    view = snapshot.cycle_view(_snapshot_row("2026-11-10", "2026-02", demo=True), demo=True)

    assert view["stale"] is False
    assert view["stale_state"] == "demo"
    assert view["message"] == ""


# ---------------------------------------------------------------------------
# 条目 6：``__all__`` 与真实子模块对齐，惰性入口不靠别人的导入顺序
# ---------------------------------------------------------------------------

def test_item_06_every_submodule_of_the_package_is_declared():
    """包里的每个真实子模块都要有交代：新加一个忘了登记就红。

    修前 ``collect`` 与 ``official_api`` 都缺——``official_api`` 是调度主源、
    还被 ``astock_api`` 复用，它有没有属性取决于「谁先导入过它」。

    D3-FIX23 条目 1 之后，交代分两种：惰性名单 ``__all__``，或唯一那个必须 eager 导入的
    ``scheduler``（登记要发生在导入链上）。判据从「两边相等」改成「差集只剩它一个」，
    「新加子模块忘登记」照样红。
    """
    from pathlib import Path

    import fusion.macro as macro

    package = Path(macro.__file__).parent
    modules = {path.stem for path in package.glob("*.py") if not path.stem.startswith("_")}

    assert "scheduler" not in macro.__all__ and macro.__dict__.get("scheduler") is not None
    assert modules - set(macro.__all__) == {"scheduler"}


def test_item_06_the_lazy_entry_does_not_depend_on_who_imported_it_first(monkeypatch):
    """把「恰好先有别的模块导入过它」这条副作用抹掉：惰性入口自己也得取得到。

    修前 ``collect`` / ``official_api`` 不在 ``__all__`` 里，属性只是别的子模块导入时
    顺带挂上的；导入链一变（或属性被清掉）就只剩 ``AttributeError``。
    """
    import fusion.macro as macro

    for name in ("collect", "official_api"):
        monkeypatch.delattr(macro, name, raising=False)
        loaded = getattr(macro, name)
        assert loaded.__name__ == f"fusion.macro.{name}"


def test_item_06_an_undeclared_name_still_raises():
    """口径锁：惰性入口只暴露登记过的名字，打错名字仍要报 ``AttributeError``。"""
    import fusion.macro as macro

    with pytest.raises(AttributeError):
        getattr(macro, "macro_deadbeef")


# ---------------------------------------------------------------------------
# 条目 8：``UNAVAILABLE`` 登记的原因要被回执读走，不留死数据
# ---------------------------------------------------------------------------

def _astock_gap_specs() -> List[Dict[str, Any]]:
    """把 ``UNAVAILABLE`` 的登记项转成调用方真正会传下去的序列规格（键名是 ``key``）。"""
    from fusion.macro import astock_api

    return [{"key": str(item["series"]), "name": str(item["name"])} for item in astock_api.UNAVAILABLE]


def test_item_08_every_registered_gap_keeps_its_own_reason():
    """六条登记成缺口的序列，回执里各带各的原因。

    修前跳过分支只看 key 在不在 ``SERIES_MAP``，``reason`` 一律写通用那句：
    ``UNAVAILABLE`` 里逐条写的原因一个字都到不了回执。
    """
    from fusion.macro import astock_api

    result = astock_api.fetch_all(series_list=_astock_gap_specs(), live=True, fetch_one=lambda spec: [])

    reasons = {item["series"]: item["reason"] for item in result["missing"]}
    assert reasons == {
        str(item["series"]): str(item["reason"]) for item in astock_api.UNAVAILABLE
    }
    assert len(set(reasons.values())) == len(reasons), "六条各自的原因不许被同一句话抹平"


def test_item_08_a_named_gap_reason_names_where_it_goes():
    """取其中一条钉住原文：登记的是「与一级同源，交三级 akshare」，不是「无同口径」。"""
    from fusion.macro import astock_api

    result = astock_api.fetch_all(
        series_list=_astock_gap_specs()[:1], live=True, fetch_one=lambda spec: []
    )

    assert result["missing"][0]["series"] == "pmi"
    assert "与一级同源" in result["missing"][0]["reason"]
    assert "akshare" in result["missing"][0]["reason"]


def test_item_08_an_unregistered_series_still_gets_a_generic_reason():
    """口径锁：连缺口都没登记的序列照旧给通用原因，不冒充「同源」。"""
    from fusion.macro import astock_api

    result = astock_api.fetch_all(
        series_list=[{"key": "not_registered", "name": "没登记"}], live=True, fetch_one=lambda spec: []
    )

    assert result["missing"][0]["reason"] == astock_api.NO_CALIBER_REASON


def test_item_08_a_series_this_leg_can_produce_is_not_reported_as_a_gap():
    """口径锁：真能产出的那条不许被登记成缺口（跳过分支按同一份判定走）。"""
    from fusion.macro import astock_api

    def _fetch(spec: Mapping[str, Any]) -> List[Dict[str, Any]]:
        return [_row("social_financing", "202609", key="social_financing")]

    result = astock_api.fetch_all(
        series_list=[dict(astock_api.SERIES_MAP["social_financing"])],
        live=True,
        fetch_one=_fetch,
    )

    assert result["missing"] == []
    assert [row["series_code"] for row in result["series"]] == ["social_financing"]


# ---------------------------------------------------------------------------
# 条目 9：社融行按调用方传进来的 spec 造，不是按主源那张表
# ---------------------------------------------------------------------------

_PBC_INDEX_HTML = """
<ul>
  <li><a href="/diaochatongjisi/116219/116319/2026/index.html">2026年统计数据</a></li>
</ul>
"""

_PBC_YEAR_HTML = """
<ul><li><a href="/diaochatongjisi/116219/116319/2026/topic.html">社会融资规模</a></li></ul>
"""

_PBC_TOPIC_HTML = """
<ul><li><a href="/pbc/2026/P020260101.xls">2026年社会融资规模增量统计表</a></li></ul>
"""

_PBC_FRAME = [
    ["月份", "afre_total", "rmb_loans", "fx_loans", "entrusted_loans", "trust_loans",
     "undiscounted_acceptance", "corporate_bonds", "government_bonds", "equity_financing",
     "abs_by_depository", "loans_written_off"],
    ["2026年9月", 31300, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0],
]


class _PbcHttp:
    """人民银行三级跳的替身：索引页 / 年度页 / 专题页 / 附件各返回一份固定正文。"""

    def get(self, url: str, **kwargs: Any) -> Any:
        from types import SimpleNamespace

        if url.endswith(".xls") or url.endswith(".xlsx"):
            return SimpleNamespace(status_code=200, content=b"", text="")
        if "2026/index.html" in url:
            return SimpleNamespace(status_code=200, content=_PBC_YEAR_HTML.encode(), text=_PBC_YEAR_HTML)
        if "index.html" in url:
            return SimpleNamespace(status_code=200, content=_PBC_INDEX_HTML.encode(), text=_PBC_INDEX_HTML)
        return SimpleNamespace(status_code=200, content=_PBC_TOPIC_HTML.encode(), text=_PBC_TOPIC_HTML)


def _read_pbc_frame(content: Any) -> Any:
    return _PBC_FRAME


def _custom_social_spec() -> Dict[str, Any]:
    """一条「长得像社融、口径字段与主源不同」的规格：适配层要靠它造行，不许偷偷用主源那份。"""
    return {
        "key": "social_financing",
        "name": "二级源的社融口径",
        "dataset": "astock_social_financing",
        "unit": "%",
        "transform": "none",
        "indicator": "social_financing",
    }


def test_item_09_the_row_caliber_comes_from_the_spec_the_caller_passes():
    """主源自己那条腿也要按传进来的 spec 造行：名字 / 数据集 / 单位 / 变换逐项跟着它走。"""
    from fusion.macro import official_api

    spec = _custom_social_spec()

    rows = official_api.fetch_pbc_social_financing(spec, http=_PbcHttp(), reader=_read_pbc_frame)

    row = rows[0]
    assert row["name"] == "二级源的社融口径"
    assert row["dataset"] == "astock_social_financing"
    assert row["unit"] == "%"
    assert row["transform"] == "none"
    assert row["value"] == 31300.0, "变换跟着 spec 走，不是主源钉死的亿元→万亿元"
    assert row["period_code"] == "202609"


def test_item_09_the_astock_leg_passes_its_own_spec_down():
    """a-stock-data 那一级登记的规格与主源今天恰好一致；改一处字段就必须跟着变。

    修前 ``fetch_series`` 调 ``fetch_pbc_social_financing`` 时不带 spec，行一律按
    ``OFFICIAL_SERIES`` 里那份造：适配项换了名字或数据集，落库的行还写着主源的口径。
    """
    from fusion.macro import astock_api

    own = dict(_custom_social_spec())

    rows = astock_api.fetch_series(own, http=_PbcHttp(), pbc_reader=_read_pbc_frame)

    assert rows[0]["name"] == "二级源的社融口径"
    assert rows[0]["dataset"] == "astock_social_financing"
    assert rows[0]["unit"] == "%"


def test_item_09_the_official_leg_keeps_its_own_spec_as_the_default():
    """口径锁：主源自己不传 spec 时仍用 ``SERIES_MAP`` 那份，读数与变换不变。"""
    from fusion.macro import official_api

    spec = official_api.SERIES_MAP["social_financing"]

    rows = official_api.fetch_pbc_social_financing(http=_PbcHttp(), reader=_read_pbc_frame)

    row = rows[0]
    assert (row["name"], row["dataset"], row["unit"], row["transform"]) == (
        spec["name"],
        spec["dataset"],
        spec["unit"],
        spec["transform"],
    )
    assert row["value"] == 3.13


def test_item_09_the_dispatch_hands_the_callers_spec_to_the_pbc_leg(monkeypatch):
    """``fetch_series`` 的分派也要把调用方的 spec 递下去，不能悄悄换成主源默认那份。"""
    from fusion.macro import official_api

    seen: Dict[str, Any] = {}

    def _stub(spec: Any = None, *, http: Any = None, year_page: Any = None, reader: Any = None) -> List[Dict[str, Any]]:
        seen["spec"] = spec
        return []

    monkeypatch.setattr(official_api, "fetch_pbc_social_financing", _stub)
    spec = dict(official_api.SERIES_MAP["social_financing"], name="调用方口径")

    official_api.fetch_series(spec, http=_PbcHttp())

    assert seen["spec"] is spec
