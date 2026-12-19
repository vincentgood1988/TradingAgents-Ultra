"""宏观快照：组帧、合并落库、过期标记、降级视图与 W3 上下文。"""

from __future__ import annotations

import json
import re
from datetime import date, datetime, timedelta, timezone
from inspect import signature
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import event, inspect, text

from fusion.macro import indicators, nbs_api, snapshot


def db_dump(value):
    return json.dumps(value, ensure_ascii=False)


#: 业务时区：与 ``fusion.macro.snapshot`` 同一份口径，测试不自造时区。
BUSINESS_TZ = ZoneInfo("Asia/Shanghai")


def _payload(**overrides):
    series = overrides.pop("series", nbs_api.demo_series())
    payload = snapshot.compose(values=nbs_api.indicator_overrides(series), series=series, demo=True)
    payload.update(overrides)
    return payload


def test_compose_shape_covers_three_dimensions():
    payload = _payload()
    assert payload["cycle"]["quadrant"] == "复苏"
    assert payload["kondratiev"]["phase"] == "萧条末期"
    assert payload["policy"]["monetary"] == "稳健略宽"
    assert len(payload["indicators"]) == 9
    assert len(payload["industry_map"]) == 6
    assert payload["data_date"] == "2026-02"
    # U2f：快照日按北京时间取，断言也必须按北京时间，否则在 UTC 宿主上会「改对了反而红」。
    assert payload["snapshot_date"] == datetime.now(BUSINESS_TZ).date().isoformat()


def test_record_and_load_roundtrip(macro_engine):
    payload = _payload()
    stored = snapshot.record(payload, engine=macro_engine)
    assert stored["snapshot_date"] == payload["snapshot_date"]
    row = snapshot.load_latest(engine=macro_engine)
    assert row["clock_quadrant"] == "复苏"
    assert row["kondratiev"]["phase"] == "萧条末期"
    assert [item["key"] for item in row["indicators"]] == list(indicators.INDICATOR_KEYS)
    assert len(row["industry_map"]) == 6
    assert row["raw"]["data_date"] == "2026-02"
    assert row["stale"] is False


def test_cycle_view_rebuilds_from_stored_quadrant(macro_engine):
    snapshot.record(_payload(), engine=macro_engine)
    row = snapshot.load_latest(engine=macro_engine)
    view = snapshot.cycle_view(row)
    assert view["status"] == "ok"
    assert view["cycle"]["quadrant"] == "复苏"
    assert view["cycle"]["phases"][0]["active"] is True
    assert view["data_date"] == "2026-02"


def test_save_merges_partial_writes(macro_engine):
    snapshot.record(_payload(), engine=macro_engine)
    # U2f：快照日按北京时间落库，这里造后续行也必须用同一份「今天」，否则 UTC 宿主上会串到前一天。
    day = snapshot._today()
    snapshot.save(
        {
            "snapshot_date": day,
            "raw": {"series": [{"series_code": "pmi", "period_code": "202603", "period": "2026-03", "value": 51.0}],
                    "errors": [], "datasets": [], "data_date": "2026-03"},
        },
        engine=macro_engine,
    )
    row = snapshot.load_latest(engine=macro_engine)
    assert row["clock_quadrant"] == "复苏"
    assert row["kondratiev"]["phase"] == "萧条末期"
    assert row["data_date"] == "2026-03"
    assert len(row["indicators"]) == 9


def test_read_paths_do_not_widen_but_the_write_path_does(macro_engine, monkeypatch):
    """放宽是写路径的事：``load`` / ``load_latest`` 不下发 DDL，``save`` 照旧放宽。"""
    from admin import large_text

    calls = []
    real_widen = large_text.widen

    def spy(target, table, columns, **kwargs):
        calls.append((table, tuple(columns)))
        return real_widen(target, table, columns, **kwargs)

    monkeypatch.setattr(large_text, "widen", spy)
    assert signature(snapshot.ensure_schema).parameters["apply_ddl"].default is True

    snapshot.record(_payload(), engine=macro_engine)
    assert calls == [(snapshot.TABLE, tuple(snapshot.LARGE_TEXT_COLUMNS))]
    after_write = len(calls)

    assert snapshot.load_latest(engine=macro_engine)["snapshot_date"] == snapshot._today()
    assert snapshot.load(snapshot._today(), engine=macro_engine)["snapshot_date"] == snapshot._today()
    assert len(calls) == after_write, "读路径跑到放宽那一段去了"

    # 没改过的调用点行为不变：不传 apply_ddl 就是允许下发
    snapshot.ensure_schema(engine=macro_engine)
    assert len(calls) == after_write + 1


def test_save_requires_snapshot_date(macro_engine):
    with pytest.raises(ValueError):
        snapshot.save({"kondratiev": {}}, engine=macro_engine)


def test_is_stale_judges_by_data_date_not_snapshot_date():
    today = date(2026, 10, 22)
    # 所属期与今天同期 → 新鲜
    assert snapshot.is_stale({"snapshot_date": today.isoformat(), "data_date": "2026-10"}, today=today) is False
    # 显式标记优先于任何日期
    assert snapshot.is_stale(
        {"snapshot_date": today.isoformat(), "data_date": "2026-10", "stale": True}, today=today
    ) is True
    # 写库日是今天，但数据所属期是半年前 → 必须判过期
    assert snapshot.is_stale({"snapshot_date": today.isoformat(), "data_date": "2026-04"}, today=today) is True
    # 所属期读不出来 → 未知态，不得当作新鲜
    verdict = snapshot.staleness({"snapshot_date": today.isoformat()}, today=today)
    assert verdict["state"] == snapshot.STALE_UNKNOWN
    assert verdict["fresh"] is False
    assert snapshot.is_stale({"snapshot_date": today.isoformat()}, today=today) is True
    # 判据只看所属期：写库日旧但所属期同期 → 新鲜；快照年龄另由 age_days 负责
    old = (today - timedelta(days=45)).isoformat()
    assert snapshot.is_stale({"snapshot_date": old, "data_date": "2026-10"}, today=today) is False
    assert snapshot.age_days({"snapshot_date": old}, today=today) == 45
    assert snapshot.age_days({"snapshot_date": "bad-date"}, today=today) is None


def test_staleness_threshold_follows_data_date_age():
    today = date(2026, 10, 22)
    # 期末 2026-09-30 距今 22 天，阈值 30 天 → 新鲜
    assert snapshot.staleness({"data_date": "2026-09"}, today=today)["state"] == snapshot.STALE_FRESH
    # 期末 2026-08-31 距今 52 天 → 过期
    expired = snapshot.staleness({"data_date": "2026-08"}, today=today)
    assert expired["state"] == snapshot.STALE_EXPIRED and expired["fresh"] is False
    # 滞后月数按所属期期末折算
    assert snapshot.data_lag_months({"data_date": "2026-04"}, today=today) == 6
    assert snapshot.data_lag_months({"data_date": "2026-04-10"}, today=today) == 6
    assert snapshot.data_lag_months({"data_date": "2026-10"}, today=today) == 0
    assert snapshot.data_lag_months({"data_date": ""}, today=today) is None
    assert snapshot.data_lag_months({"data_date": "not-a-date"}, today=today) is None


def test_stale_message_never_claims_fresh_for_unknown_data_date():
    text = snapshot.message_for(stale=True, snapshot_date="2026-10-28", state=snapshot.STALE_UNKNOWN)
    assert "未知" in text and "stale=true" in text
    lagged = snapshot.message_for(stale=True, snapshot_date="2026-10-28", lag_months=6)
    assert "滞后 6 个月" in lagged
    assert snapshot.message_for(stale=False) == ""


def test_record_writes_data_date_column(macro_engine):
    payload = _payload()
    snapshot.record(payload, engine=macro_engine)
    row = snapshot.load_latest(engine=macro_engine)
    assert row["data_date"] == "2026-02"
    with macro_engine.begin() as conn:
        stored = conn.execute(
            text("SELECT data_date FROM fusion_macro_snapshot WHERE snapshot_date = :day"),
            {"day": payload["snapshot_date"]},
        ).scalar_one()
    assert stored == "2026-02"


# ---------------------------------------------------------------------------
# 老库补列：读路径一条 ALTER 都不许发，写照旧把列补上
# ---------------------------------------------------------------------------

#: 建列之前的老库形态：没有 ``data_date`` 列，所属期只躺在旧行的 ``raw_json`` 里。
LEGACY_MACRO_DDL = (
    "CREATE TABLE fusion_macro_snapshot (id BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,"
    " snapshot_date VARCHAR(191) NOT NULL, kondratiev TEXT, clock_quadrant TEXT, policy TEXT,"
    " indicators_json TEXT, industry_map_json TEXT, raw_json TEXT, source TEXT,"
    " stale INTEGER NOT NULL DEFAULT 0, updated_at TEXT, UNIQUE KEY uk_legacy_snapshot_date (snapshot_date))"
)

#: 旧行的正文：所属期只写在 JSON 里，``data_date`` 列还不存在。
LEGACY_RAW_JSON = db_dump({"series": [], "data_date": "2026-04"})


def _legacy_macro_table(mysql_scratch, name="legacy-macro"):
    """造一张老库形态的表：缺 ``data_date`` 列，带一条旧行与建表时就有的索引。"""
    engine = mysql_scratch(name)
    with engine.begin() as conn:
        conn.execute(text(LEGACY_MACRO_DDL))
        conn.execute(text(str(snapshot.DDL[1]).strip()))
        conn.execute(
            text(f"INSERT INTO {snapshot.TABLE} (snapshot_date, raw_json) VALUES ('2026-04-01', :raw)"),
            {"raw": LEGACY_RAW_JSON},
        )
    return engine


def _sql_statements(engine):
    """收下目标引擎上真正下发的每一条 SQL，供「读路径不许发 DDL」断言用。"""
    seen = []

    def _record(conn, cursor, statement, parameters, context, executemany):
        seen.append(statement)

    event.listen(engine, "before_cursor_execute", _record)
    return seen


def _ddl_statements(seen):
    """从下发的 SQL 里挑出 DDL：``ALTER`` 与 ``CREATE`` 开头的那些。"""
    return [item for item in seen if item.lstrip().upper().startswith(("ALTER", "CREATE"))]


#: 列级 DDL 的动作词：``ADD COLUMN``、``MODIFY [COLUMN]`` / ``CHANGE [COLUMN]``、``ALTER COLUMN``。
#: ``ADD INDEX`` / ``DROP INDEX`` 不在此列：它们改的是索引，不是列。
COLUMN_DDL = re.compile(
    r"\bADD\s+COLUMN\b|\b(?:MODIFY|CHANGE)\s+(?:COLUMN\s+)?|\bALTER\s+COLUMN\b",
    re.IGNORECASE,
)


def _column_ddl_statements(seen):
    """从下发的 SQL 里挑出会改动列结构的那些：补列、改列宽 / 列定义。

    索引重建不在这一族：``ALTER TABLE … DROP INDEX …, ADD INDEX …`` 把索引按本次定义重排
    一遍，幂等，一个列都不碰（C-2i 起读路径每轮都会下发它，见 ``fusion/db.py`` 的
    ``rebuild_index_sql``）。判据因此落在动作词上，不落在「以 ``ALTER`` 开头」上。
    """
    return [item for item in seen if COLUMN_DDL.search(" ".join(str(item).split()))]


def _columns(engine):
    """目标库上宏观快照表此刻真实存在的列名。"""
    with engine.begin() as conn:
        return [item["name"] for item in inspect(conn).get_columns(snapshot.TABLE)]


def test_legacy_read_issues_no_ddl_and_leaves_the_table_alone(mysql_scratch):
    """老库缺 ``data_date``：两个读入口不发列级 DDL，列仍然不存在且不抛异常。"""
    legacy = _legacy_macro_table(mysql_scratch)
    seen = _sql_statements(legacy)

    row = snapshot.load("2026-04-01", engine=legacy)
    latest = snapshot.load_latest(engine=legacy)

    assert row["snapshot_date"] == "2026-04-01"
    assert row["data_date"] == "2026-04", "所属期仍从旧行的 raw_json 里读回"
    assert latest["data_date"] == "2026-04"
    # C-1 之后建表语句不再「先查后建」：``CREATE TABLE IF NOT EXISTS`` 每轮读都会原样下发一遍，
    # 在库上就是空转。这里防的是列级 DDL：补列、改列宽都会真的改动列结构，读路径发一条就该红。
    # 索引重建不属于这一类：``ALTER TABLE … DROP INDEX …, ADD INDEX …`` 是幂等重建，只重排索引、
    # 不改变列结构，C-2i 起读路径每轮都会下发它（见 ``fusion/db.py`` 的 ``rebuild_index_sql``），
    # 拿「以 ALTER 开头」判会把这条正常语句一起判红。
    assert _column_ddl_statements(seen) == [], seen
    assert "data_date" not in _columns(legacy), "读路径不许补列"


def test_legacy_save_still_adds_the_column(mysql_scratch):
    """老库写路径照旧补列：``save`` 下发一次 ADD COLUMN，之后读得到这份所属期。"""
    legacy = _legacy_macro_table(mysql_scratch)
    assert "data_date" not in _columns(legacy)
    seen = _sql_statements(legacy)

    snapshot.save({"snapshot_date": "2026-04-01", "data_date": "2026-05"}, engine=legacy)

    alters = [item for item in seen if "ADD COLUMN" in item.upper()]
    assert len(alters) == 1, seen
    assert "data_date" in alters[0]
    assert "data_date" in _columns(legacy)
    assert snapshot.load("2026-04-01", engine=legacy)["data_date"] == "2026-05"


def test_ready_table_reads_and_writes_issue_no_alter(macro_engine):
    """列已在的库：读与写两条路都不发 ALTER（回归，不许把补列变成每次都跑）。"""
    assert "data_date" in _columns(macro_engine)
    seen = _sql_statements(macro_engine)

    snapshot.save({"snapshot_date": "2026-04-01", "data_date": "2026-04"}, engine=macro_engine)
    assert snapshot.load("2026-04-01", engine=macro_engine)["data_date"] == "2026-04"
    assert snapshot.load_latest(engine=macro_engine)["data_date"] == "2026-04"

    assert [item for item in seen if "ALTER" in item.upper()] == [], seen


def test_the_switch_is_named_for_ddl_not_only_widening():
    """开关名要说清它管的是「允不允许下发 DDL」，不许继续叫只涵盖放宽的那个名字。"""
    parameters = signature(snapshot.ensure_schema).parameters
    assert parameters["apply_ddl"].default is True
    assert "widen" not in parameters


def test_read_entry_points_turn_the_switch_off(macro_engine, monkeypatch):
    """两个读入口显式传不允许，写入口沿用默认的允许。"""
    flags = []
    real_ensure = snapshot.ensure_schema

    def spy(engine=None, apply_ddl=True):
        flags.append(apply_ddl)
        return real_ensure(engine=engine, apply_ddl=apply_ddl)

    monkeypatch.setattr(snapshot, "ensure_schema", spy)
    snapshot.load("2026-04-01", engine=macro_engine)
    snapshot.load_latest(engine=macro_engine)
    assert flags == [False, False]

    snapshot.save({"snapshot_date": "2026-04-01"}, engine=macro_engine)
    assert flags[-1] is True


def test_the_switch_guards_both_the_add_column_and_the_widen(macro_engine, monkeypatch):
    """同一个开关管补列与放宽：读路径两段都不走，缺省两段都走。"""
    from admin import large_text

    steps = []
    real_column = snapshot._ensure_data_date_column
    real_widen = large_text.widen

    def spy_column(target):
        steps.append("add_column")
        return real_column(target)

    def spy_widen(target, table, columns, **kwargs):
        steps.append("widen")
        return real_widen(target, table, columns, **kwargs)

    monkeypatch.setattr(snapshot, "_ensure_data_date_column", spy_column)
    monkeypatch.setattr(large_text, "widen", spy_widen)

    snapshot.load_latest(engine=macro_engine)
    snapshot.load("2026-04-01", engine=macro_engine)
    assert steps == [], "读路径两段 DDL 都不许走"

    snapshot.ensure_schema(engine=macro_engine)
    assert steps == ["add_column", "widen"]


def test_existing_table_gains_data_date_column_idempotently(mysql_scratch):
    legacy = _legacy_macro_table(mysql_scratch)
    snapshot.ensure_schema(engine=legacy)
    snapshot.ensure_schema(engine=legacy)
    assert "data_date" in _columns(legacy)
    row = snapshot.load_latest(engine=legacy)
    # 旧行该列为 NULL，所属期仍可从旧 JSON 里读回，且不得被当成新鲜
    assert row["data_date"] == "2026-04"
    assert snapshot.is_stale(row, today=date(2026, 10, 22)) is True


def test_cycle_view_carries_data_date_and_lag(macro_engine):
    snapshot.record(_payload(), engine=macro_engine)
    row = snapshot.load_latest(engine=macro_engine)
    view = snapshot.cycle_view(row)
    assert view["data_date"] == "2026-02"
    assert view["data_lag_months"] is not None and view["data_lag_months"] > 0
    assert "滞后" in view["data_lag_label"]
    assert view["stale"] is True
    assert view["stale_state"] == snapshot.STALE_EXPIRED


def test_empty_views_never_carry_numbers():
    cycle = snapshot.empty_cycle("本地尚无宏观快照")
    assert cycle["status"] == "empty"
    assert cycle["indicators"] == [] and cycle["industry_map"] == []
    assert cycle["cycle"] == {} and cycle["kondratiev"] == {}
    stat = snapshot.empty_stat("本地尚无宏观快照", stale=True)
    assert stat["status"] == "empty" and stat["series"] == []
    assert stat["stale"] is True
    assert [item["count"] for item in stat["datasets"]] == [0, 0, 0, 0, 0]


def test_stale_message_names_fallback_date():
    assert snapshot.message_for(stale=False) == ""
    assert "2026-09-30" in snapshot.message_for(stale=True, snapshot_date="2026-09-30")
    assert "stale=true" in snapshot.message_for(stale=True, snapshot_date="2026-09-30")


def test_context_text_has_all_three_dimensions():
    payload = _payload()
    text = snapshot.context_text(payload)
    assert "【宏观周期定位】" in text
    assert "康波长波：萧条末期" in text
    assert "投资时钟：复苏" in text
    assert "政策取向：货币 稳健略宽 / 财政 积极加力" in text
    assert "宏观读数：PMI 50.80" in text
    assert "stale=true" not in text


def test_context_text_flags_stale_snapshot():
    payload = _payload()
    payload["stale"] = True
    assert "stale=true" in snapshot.context_text(payload)
    assert snapshot.context_text({}) == ""


class _FixedDateTime(datetime):
    """把 ``datetime.now`` 钉在 UTC 2026-10-30T23:30:00Z（= 北京 2026-10-31 07:30）。

    继承真 ``datetime``，``strptime`` 等其余入口保持原样，避免顺手改坏别处。
    """

    @classmethod
    def now(cls, tz=None):
        moment = datetime(2026, 10, 30, 23, 30, tzinfo=timezone.utc)
        return moment.astimezone(tz) if tz is not None else moment


def test_today_uses_beijing_time_not_host_utc(monkeypatch):
    """U2f：宿主时区是 UTC，北京时间 08:00 之前 ``date.today()`` 会拿到前一天。"""
    monkeypatch.setattr(snapshot, "datetime", _FixedDateTime)
    assert snapshot._today() == "2026-10-31"
    # 新鲜度计算共用同一份「今天」，不能一个用北京日、一个用宿主日。
    assert snapshot.age_days({"snapshot_date": "2026-10-30"}) == 1
    assert snapshot.data_age_days({"data_date": "2026-10-30"}) == 1
    assert snapshot.data_lag_months({"data_date": "2026-10-30"}) == 0


def test_today_reuses_the_project_timezone_constant():
    """不许另造时区常量：用的就是 ``fusion.macro.scheduler`` 里那份。"""
    from fusion.macro import scheduler as macro_scheduler

    assert snapshot.BUSINESS_TZ is macro_scheduler.BUSINESS_TZ
