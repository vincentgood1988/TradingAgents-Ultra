"""分钟级盯盘：交易时段判定、开关串联、行情取数与一轮 tick 的落库效果。"""

from __future__ import annotations

import json
from datetime import datetime, time, timezone

import pytest
from conftest import assert_field_spec_registered
from sqlalchemy import text

from fusion import db as fusion_db
from fusion.adapters.notify_router import NotificationRouter
from fusion.config import FusionConfig
from fusion.monitor import alert, tick, watch


class _Router:
    """固定返回成功的假通知路由：``calls`` 记次数，``sent`` 记每次的通道与收件人。"""

    def __init__(self):
        self.calls = 0
        self.sent = []

    @property
    def enabled_channels(self):
        return ["email"]

    def send(self, title, content, channels=None, recipient=None):
        self.calls += 1
        self.sent.append({"channels": list(channels or []), "recipient": recipient})
        return {"email": True}


class _Provider:
    """假行情源：返回固定 JSON 文本或抛异常。"""

    def __init__(self, payload=None, error=None):
        self.payload = payload
        self.error = error
        self.calls = 0

    def get_realtime_quotes(self, symbols):
        self.calls += 1
        if self.error:
            raise self.error
        return json.dumps(self.payload or {}, ensure_ascii=False)

    def fetch(self, symbols):
        return dict(self.payload or {})


class _Registry:
    def __init__(self, providers):
        self._providers = providers

    def get(self, name):
        return self._providers.get(name)


@pytest.fixture
def monitor_on(isolated_news_engine):
    """打开盯盘模块开关（实采开关仍保持默认关闭）。

    B19 配置分层：非凭据键只认数据库覆盖层，故开关写进本用例的临时库。
    """
    from fusion.config import registry, reload_config

    registry.save_overrides({"FUSION_ENABLE_MONITOR": "true"})
    reload_config()
    yield
    registry.clear_overrides()
    reload_config()


def _at(hour_utc, minute=0):
    return datetime(2026, 10, 22, hour_utc, minute, tzinfo=timezone.utc)


def test_parse_sessions_defaults_and_invalid_parts():
    assert tick.parse_sessions("0930-1130,1300-1500")[0][0].hour == 9
    windows = tick.parse_sessions("bad,1300-1500")
    assert len(windows) == 1
    assert tick.parse_sessions("")[0][0].hour == 9


def test_session_state_marks_trading_and_lunch_break():
    assert tick.in_session(_at(2)) is True
    assert tick.in_session(_at(2, 0)) is True
    assert tick.in_session(_at(4)) is False
    assert tick.in_session(_at(6, 30)) is True
    assert tick.in_session(_at(7, 30)) is False
    state = tick.session_state(_at(2))
    assert state["in_session"] is True
    # N7：默认时段起点改 09:15（覆盖集合竞价），窗口自述跟着变。
    assert state["windows"] == ["09:15-11:30", "13:00-15:00"]


def _cst(hour, minute=0, second=0):
    """北京时间 → UTC（``_at`` 只到分钟，边界秒级用例用这个）。"""
    return datetime(2026, 10, 22, hour - 8, minute, second, tzinfo=timezone.utc)


def test_default_session_starts_at_the_call_auction():
    # N7：0915 覆盖 09:15–09:25 集合竞价。
    assert tick.DEFAULT_SESSIONS == "0915-1130,1300-1500"
    assert tick.in_session(_cst(9, 14, 59)) is False
    assert tick.in_session(_cst(9, 15, 0)) is True
    assert tick.in_session(_cst(9, 20, 0)) is True
    assert tick.in_session(_cst(9, 30, 0)) is True


def test_default_config_covers_the_call_auction():
    # N7：默认配置（无覆盖层）下 09:16 在时段内、09:10 不在。
    from fusion.config import get_config, registry, reload_config

    registry.clear_overrides()
    reload_config()
    configured = get_config().get_str("FUSION_MONITOR_SESSION", tick.DEFAULT_SESSIONS)
    assert tick.session_state(_cst(9, 16, 0), configured)["in_session"] is True
    assert tick.session_state(_cst(9, 10, 0), configured)["in_session"] is False


def test_default_config_keeps_the_lunch_break_and_the_close():
    # 默认配置下：11:45 午休不在时段内；14:59 在时段内；15:01 收盘后不在。
    from fusion.config import get_config, registry, reload_config

    registry.clear_overrides()
    reload_config()
    configured = get_config().get_str("FUSION_MONITOR_SESSION", tick.DEFAULT_SESSIONS)
    assert tick.session_state(_cst(11, 45, 0), configured)["in_session"] is False
    assert tick.session_state(_cst(14, 59, 0), configured)["in_session"] is True
    assert tick.session_state(_cst(15, 0, 0), configured)["in_session"] is True
    assert tick.session_state(_cst(15, 1, 0), configured)["in_session"] is False


def test_session_value_lives_in_one_place():
    """N7：时段只有一份——模块默认值与配置出厂值同源，派发表不写字面量。"""
    from fusion.config import DEFAULT_ENV, registry, reload_config
    from scheduler import fusion_dispatch

    registry.clear_overrides()
    reload_config()
    assert tick.DEFAULT_SESSIONS == DEFAULT_ENV["FUSION_MONITOR_SESSION"]
    assert tick.configured_sessions() == "0915-1130,1300-1500"
    assert tick.configured_windows() == (((9, 15), (11, 30)), ((13, 0), (15, 0)))
    interval, raw_windows = fusion_dispatch.DISPATCH_TABLE["fusion_monitor_tick"]
    assert interval is None
    assert raw_windows is fusion_dispatch.WINDOW_FROM_CONFIG


def test_session_bounds_are_closed_intervals():
    # 闭区间口径不动：15:00:00 仍算在时段内，15:00:01 才算收盘后。
    assert tick.in_session(_cst(11, 30, 0)) is True
    assert tick.in_session(_cst(11, 30, 1)) is False
    assert tick.in_session(_cst(14, 59, 59)) is True
    assert tick.in_session(_cst(15, 0, 0)) is True
    assert tick.in_session(_cst(15, 0, 1)) is False
    assert tick.session_state(_cst(15, 0, 0))["in_session"] is True
    assert tick.session_state(_cst(15, 0, 1))["in_session"] is False


def test_session_windows_report_the_new_caliber():
    assert tick.session_state(_cst(9, 20, 0))["windows"] == ["09:15-11:30", "13:00-15:00"]
    assert tick.session_state(_cst(12, 0, 0))["in_session"] is False


def test_session_state_judgement_agrees_with_reported_windows():
    """回归：``session_state`` 曾把已解析的 windows 回传给 ``in_session``，
    而 ``parse_sessions`` 对 list 又做一遍字符串解析（list 里没有 "-"），
    逐段跳过后回落 ``DEFAULT_SESSIONS`` —— 判定走默认、显示走配置，两边不一致。
    """
    cfg = "0930-1130,1300-1500"
    state = tick.session_state(_cst(10, 0, 0), cfg)
    assert state["windows"] == ["09:30-11:30", "13:00-15:00"]
    assert state["in_session"] is True

    # 与上屏 windows 自洽：每一段里的时刻，拿去问 in_session 都必须是 True。
    for window in state["windows"]:
        for raw in window.split("-"):
            hour, minute = (int(piece) for piece in raw.split(":"))
            assert tick.session_state(_cst(hour, minute), cfg)["in_session"] is True

    # 段外时刻必须是 False。09:15/09:20/09:29 是关键判别点：
    # 它们落在 DEFAULT_SESSIONS（0915-1130）里、不落在配置的 0930-1130 里——
    # 判定若回落到默认值，这里就会报 True（即本缺陷的实测症状）。
    for hour, minute in [(9, 15), (9, 20), (9, 29), (12, 0), (8, 0), (16, 0)]:
        assert tick.session_state(_cst(hour, minute), cfg)["in_session"] is False


def test_session_state_uses_the_configured_sessions_not_the_default():
    """配置生效：10:15-10:45 且在 10:30 必然在时段内；09:40 已不在配置时段内。"""
    state = tick.session_state(_cst(10, 30, 0), "1015-1045")
    assert state["windows"] == ["10:15-10:45"]
    assert state["in_session"] is True

    # 09:40 落在 DEFAULT_SESSIONS 里、不落在 10:15-10:45 里：判定必须跟配置走。
    assert tick.session_state(_cst(9, 40, 0), "1015-1045")["in_session"] is False


def test_parse_sessions_keeps_accepting_text():
    """向后兼容：字符串入参的解析结果与改动前完全一致。"""
    windows = tick.parse_sessions("0915-1130,1300-1500")
    assert windows == [(time(9, 15), time(11, 30)), (time(13, 0), time(15, 0))]
    assert len(windows) == 2


def test_parse_sessions_returns_parsed_pairs_as_is():
    """已是 (time, time) 二元组列表 → 原样返回，不再走字符串解析。"""
    pairs = [(time(12, 0), time(12, 30))]
    assert tick.parse_sessions(pairs) == pairs
    assert tick.parse_sessions(tuple(pairs)) == pairs


def test_parse_sessions_empty_list_falls_back_to_default():
    """空 list 不是解析结果：仍回落 DEFAULT_SESSIONS，不返回空时段。"""
    default_windows = [(time(9, 15), time(11, 30)), (time(13, 0), time(15, 0))]
    assert tick.parse_sessions([]) == default_windows
    assert tick.parse_sessions(()) == default_windows
    assert tick.parse_sessions(None) == default_windows


def test_run_tick_is_disabled_without_module_switch():
    # B22：未配置即开启；「模块关闭」由运营层显式写 false 造成。
    from fusion.config import registry, reload_config

    registry.save_overrides({"FUSION_ENABLE_MONITOR": "false"})
    reload_config()
    try:
        result = tick.run_tick(user_id="u1")
    finally:
        registry.clear_overrides()
        reload_config()
    assert result["status"] == "disabled"
    # B3c 口径反转（Boss 2026-10-24 定：用户可见文案不得含后端环境变量名）。
    # 本用例由『断言变量名存在』反转为『断言原因语义存在 + 变量名不存在』，强度不低于原断言。
    assert "盯盘模块未启用" in result["message"]
    assert "FUSION_" not in result["message"]


def test_run_tick_is_closed_outside_session(monitor_on):
    result = tick.run_tick(user_id="u1", now=_at(4))
    assert result["status"] == "closed"
    assert result["events"] == []


def test_run_tick_requires_live_switch_before_fetching(monitor_on, monitor_engine):
    # FUSION_MONITOR_LIVE 入库默认 true，这里显式关掉，继续钉死「开关关闭时不取行情、状态为 disabled」。
    from fusion.config import registry, reload_config

    registry.save_overrides({"FUSION_ENABLE_MONITOR": "true", "FUSION_MONITOR_LIVE": "false"})
    reload_config()
    watch.save_watch("u1", {"symbol": "600519", "entry_low": 1880, "entry_high": 1920}, engine=monitor_engine)
    result = tick.run_tick(user_id="u1", now=_at(2), engine=monitor_engine)
    assert result["status"] == "disabled"
    # B3c 口径反转（Boss 2026-10-24 定：用户可见文案不得含后端环境变量名）。
    # 本用例由『断言变量名存在』反转为『断言原因语义存在 + 变量名不存在』，强度不低于原断言。
    assert "实采开关未开启" in result["message"]
    assert "FUSION_" not in result["message"]


def _create_base_tables(engine, symbols=()):
    """建两张可读的底座表，供「读取正常」对照组使用；``symbols`` 决定自选股里有几只。"""
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE watchlist_items (user_id TEXT, symbol TEXT)"))
        conn.execute(
            text(
                "CREATE TABLE imported_portfolio_positions (user_id TEXT, symbol TEXT, "
                "security_name TEXT, current_position REAL, available_position REAL, "
                "average_cost REAL, market_value REAL)"
            )
        )
        for symbol in symbols:
            conn.execute(
                text("INSERT INTO watchlist_items (user_id, symbol) VALUES ('u1', :symbol)"),
                {"symbol": symbol},
            )


def _users_table(engine, rows):
    """在事件库同一台引擎上建一张最小的 ``users`` 表：邮件收件人取自 ``email`` 这一列。"""
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE users (id VARCHAR(36) PRIMARY KEY, email VARCHAR(255))"))
        for user_id, email in rows:
            conn.execute(
                text("INSERT INTO users (id, email) VALUES (:id, :email)"),
                {"id": user_id, "email": email},
            )


def test_run_tick_records_events_with_injected_quotes(monitor_on, monitor_engine):
    # B11b 起底座读不出会降级为 degraded：本用例要钉的是「事件落库」，底座建成可读的。
    _create_base_tables(monitor_engine)
    # 私发告警只发给触发者本人：邮件收件人取自 ``users.email``，运营端那个全局收件箱不再兜底。
    _users_table(monitor_engine, [("u1", "trader@example.com")])
    payload = {
        "symbol": "600519",
        "entry_low": 1880,
        "entry_high": 1920,
        "take_profit": 2080,
        "stop_loss": 1860,
    }
    created = watch.save_watch("u1", dict(payload), engine=monitor_engine)
    router = _Router()
    quotes = {"600519": {"price": 1932.0, "change_pct": 3.6, "volume_ratio": 2.1, "high": 1946.0, "low": 1898.0}}
    result = tick.run_tick(
        user_id="u1", quotes=quotes, engine=monitor_engine, router=router, now=_at(2)
    )
    assert result["status"] == "ok"
    assert result["scanned"] == 1
    assert result["triggered"] == 1
    # 发信仍是一次，但收件人是这个用户自己的邮箱：不落运营端的全局收件人。
    assert router.calls == 1
    assert [call["recipient"] for call in router.sent] == ["trader@example.com"]
    assert {item["trigger_type"] for item in result["events"]} == {"change_pct", "volume_ratio"}
    stored = watch.get_watch("u1", created["id"], engine=monitor_engine)
    assert stored["last_price"] == 1932.0
    assert stored["last_notified_at"]
    assert len(alert.list_events("u1", engine=monitor_engine)) == 2

    # 反向断言：同一个用户没有自己的邮箱时一轮 0 次发信，事件照旧落库。
    # 换一条新配置再跑：上一轮的 ``last_notified_at`` 会让这一轮进冷却，那样「0 次」是冷却给的，
    # 不是「没邮箱就不发」这条修复给的——判别力就丢了。
    with monitor_engine.begin() as conn:
        conn.execute(text("UPDATE users SET email = '' WHERE id = 'u1'"))
    watch.delete_watch("u1", created["id"], engine=monitor_engine)
    watch.save_watch("u1", dict(payload), engine=monitor_engine)
    silent = _Router()
    muted = tick.run_tick(
        user_id="u1", quotes=quotes, engine=monitor_engine, router=silent, now=_at(2, 5)
    )
    assert muted["status"] == "ok"
    assert muted["scanned"] == 1
    assert muted["triggered"] == 1
    assert silent.calls == 0
    assert silent.sent == []
    assert muted["channels"] == {}
    rows = alert.list_events("u1", engine=monitor_engine)
    assert len(rows) == 4
    assert all(row["notified"] is False and row["channels"] == [] for row in rows[:2])


def test_run_tick_with_no_configured_channel_makes_no_external_request(
    monitor_on, monitor_engine, monkeypatch
):
    """用户一个通道都没配：一轮 tick 零外部请求，命中只落站内事件（裁定第 6 行）。

    出网层被换成「一碰就炸」：真发出任何 SMTP 连接或 HTTP POST，这条用例立刻红。
    """

    def _blocked(*args, **kwargs):
        raise AssertionError("没有任何通道配置时不允许发出外部请求")

    monkeypatch.setattr("requests.post", _blocked)
    monkeypatch.setattr("smtplib.SMTP", _blocked)
    monkeypatch.setattr("smtplib.SMTP_SSL", _blocked)
    monkeypatch.delenv("FUSION_NOTIFY_CHANNELS", raising=False)
    _create_base_tables(monitor_engine)
    watch.save_watch(
        "u1",
        {"symbol": "600519", "entry_low": 1880, "entry_high": 1920, "take_profit": 2080, "stop_loss": 1860},
        engine=monitor_engine,
    )
    router = NotificationRouter(
        FusionConfig({"FUSION_NOTIFY_CHANNELS": "", "FUSION_NOTIFY_EMAIL_TO": ""})
    )
    assert router.enabled_channels == []
    quotes = {"600519": {"price": 1932.0, "change_pct": 3.6, "volume_ratio": 2.1, "high": 1946.0, "low": 1898.0}}
    result = tick.run_tick(
        user_id="u1", quotes=quotes, engine=monitor_engine, router=router, now=_at(2)
    )
    assert result["triggered"] == 1
    assert result["channels"] == {}
    rows = alert.list_events("u1", engine=monitor_engine)
    assert rows
    assert all(row["notified"] is False and row["channels"] == [] for row in rows)


def test_run_tick_attributes_fallback_watch_events_to_their_own_user(monitor_on, monitor_engine):
    """兜底标的（自选股拼出来的 watch **不带 user_id**）必须算在它自己名下。

    拍平成一张表的旧写法对它只能拿 ``users[0]`` 兜底：两个用户各有一只兜底标的时，
    第二个用户的事件会记到第一个用户名下，通知也就发错人。分组之后按 uid 落事件，
    这条用例能直接分辨两种写法。``scanned`` 仍是两条（分组只改形状，不改总量）。
    """
    with monitor_engine.begin() as conn:
        conn.execute(text("CREATE TABLE watchlist_items (user_id TEXT, symbol TEXT)"))
        conn.execute(
            text(
                "CREATE TABLE imported_portfolio_positions (user_id TEXT, symbol TEXT, "
                "security_name TEXT, current_position REAL, available_position REAL, "
                "average_cost REAL, market_value REAL)"
            )
        )
        conn.execute(text("INSERT INTO watchlist_items (user_id, symbol) VALUES ('user-a', '600519')"))
        conn.execute(text("INSERT INTO watchlist_items (user_id, symbol) VALUES ('user-b', '000001')"))
    quotes = {
        "600519": {"price": 1932.0, "change_pct": 3.6, "volume_ratio": 2.1, "high": 1946.0, "low": 1898.0},
        "000001": {"price": 11.2, "change_pct": 4.1, "volume_ratio": 2.4, "high": 11.3, "low": 10.6},
    }
    result = tick.run_tick(quotes=quotes, engine=monitor_engine, router=_Router(), now=_at(2))
    assert result["scanned"] == 2
    assert result["triggered"] == 2
    owners = {
        row["user_id"]
        for row in fusion_db.fetch_all(
            "SELECT DISTINCT user_id FROM fusion_monitor_event", engine=monitor_engine
        )
    }
    assert owners == {"user-a", "user-b"}


def test_run_tick_skips_symbols_without_quote(monitor_on, monitor_engine):
    watch.save_watch("u1", {"symbol": "600519"}, engine=monitor_engine)
    result = tick.run_tick(
        user_id="u1",
        quotes={},
        engine=monitor_engine,
        live=True,
        source=_Provider({}),
        now=_at(2),
    )
    assert result["skipped"] == 1
    assert result["triggered"] == 0


def test_provider_source_falls_back_to_next_vendor():
    failing = _Provider(error=RuntimeError("tdx down"))
    working = _Provider({"600519.SH": {"price": 1932.0, "change_pct": 1.68}})
    source = tick.ProviderQuoteSource(registry=_Registry({"tdx": failing, "cn_akshare": working}))
    quotes = source.fetch(["600519.SH"])
    assert quotes["600519"]["price"] == 1932.0
    assert quotes["600519"]["source"] == "cn_akshare"
    assert failing.calls == 1 and working.calls == 1


def test_provider_source_all_fail_returns_empty():
    source = tick.ProviderQuoteSource(
        registry=_Registry({"tdx": _Provider(error=RuntimeError("x")), "cn_akshare": _Provider(error=RuntimeError("y"))})
    )
    assert source.fetch(["600519"]) == {}


def test_tick_task_type_is_registered():
    import scheduler

    assert scheduler.get_task_handler(tick.TASK_TYPE) is tick.run_tick
    assert tick.TASK_TYPE == "fusion_monitor_tick"


def test_run_tick_empty_when_no_users(monitor_on, monitor_engine):
    result = tick.run_tick(engine=monitor_engine, now=_at(2))
    assert result["status"] == "empty"
    assert result["users"] == 0


def test_run_tick_degrades_loudly_when_base_read_fails(monitor_on, monitor_engine):
    """B11b 主用例：底座读不出来时不许再报 ok——状态降级、原因进 base_error、文案说明白。

    降级照旧（显式配置的那只仍照扫），但不许把「一只都没扫到」伪装成「用户没配标的」。
    """
    watch.save_watch("u1", {"symbol": "600519"}, engine=monitor_engine)
    result = tick.run_tick(
        user_id="u1",
        quotes={"600519": {"price": 1900.0}},
        engine=monitor_engine,
        router=_Router(),
        now=_at(2),
    )
    assert result["status"] == "degraded"
    assert result["base_error"] != ""
    assert "读取失败" in result["base_error"]
    assert "读取失败" in result["message"]
    # 降级继续：显式配置的那只照样扫，任务不判整体失败（派发器只把 error 当失败）。
    assert result["scanned"] == 1
    assert result["status"] != "error"


def test_run_tick_without_any_watch_still_tells_base_failure(monitor_on, monitor_engine):
    """底座读不出来 + 一条配置都没有：与「用户真的没配」必须是两句话，不能同形。"""
    result = tick.run_tick(
        user_id="u1", quotes={}, engine=monitor_engine, router=_Router(), now=_at(2)
    )
    assert result["status"] == "degraded"
    assert result["scanned"] == 0
    assert "读取失败" in result["message"]
    assert "读取失败" in result["base_error"]


def test_run_tick_reports_no_base_error_when_base_reads_cleanly(monitor_on, monitor_engine):
    """对照组：底座读得出来时 base_error 为空串，文案里不许出现「读取失败」。"""
    _create_base_tables(monitor_engine, symbols=["000001"])
    result = tick.run_tick(
        user_id="u1",
        quotes={"000001": {"price": 10.5}},
        engine=monitor_engine,
        router=_Router(),
        now=_at(2),
    )
    assert result["status"] == "ok"
    assert result["base_error"] == ""
    assert "读取失败" not in result["message"]
    assert result["scanned"] == 1


def test_field_spec_is_registered_for_the_unified_executor():
    """字段登记是执行器取数的前提：名字、模块、三个源与「无本地层」都要对得上。"""
    assert_field_spec_registered(
        tick, "monitor_quote", "monitor", tick.QUOTE_SOURCES, "monitor_tencent"
    )


class _FailingPrimary:
    """主源替身：一轮就抛异常，证明急停开关下不会轮到降级段。"""

    module = "monitor"
    name = "monitor_tencent"

    def fetch(self, symbols):
        raise RuntimeError("主源挂了")


class _CountingFallback:
    def __init__(self):
        self.calls = 0

    def fetch(self, symbols):
        self.calls += 1
        return {"600519": {"price": 1688.0, "source": "tdx"}}


def test_auto_failover_switch_off_stops_at_the_first_level():
    """急停开关：关掉后主源失败不再跑降级段，与 run_chain 同口径只跑第一级。"""
    from fusion.adapters import SourceChain, module_state, reset_state
    from fusion.config import registry, reload_config

    reset_state()
    fallback = _CountingFallback()
    source = tick.ChainedQuoteSource(
        chain=SourceChain(module="monitor", primary="monitor_tencent", fallbacks=("tdx",)),
        registry={"monitor_tencent": _FailingPrimary()},
        fallback=fallback,
    )
    registry.save_overrides({"FUSION_AUTO_FAILOVER": "false"})
    reload_config()
    try:
        payload = source.fetch(["600519"])
    finally:
        registry.clear_overrides()
        reload_config()

    assert payload == {}
    assert fallback.calls == 0, "急停开关关掉后不许再尝试降级段"
    assert source.last_missing == ["600519"]
    assert module_state("monitor")["primary_ok"] is False


class _RaisingPrimary:
    """主源替身：取数就抛异常。"""

    module = "monitor"
    name = "monitor_tencent"

    def fetch(self, symbols):
        raise RuntimeError("主源挂了")


class _RaisingFallback:
    """降级段替身：取数也抛异常。"""

    def fetch(self, symbols):
        raise RuntimeError("降级段也挂了")


def test_primary_and_fallback_both_raise_keeps_the_failure_fact():
    """两级都抛异常时，运行态必须停在本次失败，不能沿用上一轮的成功值。

    降级段现在作为 ``monitor_quote.sources`` 里的一级由执行器调度：源内异常按本级失败
    记进 attempts，不再向调用方抛（「降级不抛给前端」与其它字段同口径）。要钉的是
    「这一轮确实失败了、运行态没被上一轮顶住」——不是异常往外冒。
    """
    from fusion.adapters import SourceChain, module_state, reset_state

    reset_state()
    source = tick.ChainedQuoteSource(
        chain=SourceChain(module="monitor", primary="monitor_tencent", fallbacks=("tdx",)),
        registry={"monitor_tencent": _RaisingPrimary()},
        fallback=_RaisingFallback(),
    )
    assert source.fetch(["600519"]) == {}

    state = module_state("monitor")
    assert state["primary_ok"] is False
    assert state["fallback_in_use"] is False
    assert state["last_source"] == ""
    assert source.last_missing == ["600519"]


def test_quote_field_declares_symbol_key_and_real_columns():
    """行键是六位代码，列集取自行情字典顶层键；盯盘不建本地表。"""
    from fusion.adapters.field_spec import get_field

    spec = get_field(tick.FIELD_QUOTE)
    assert spec.key == ("symbol",)
    assert spec.columns == tick.QUOTE_COLUMNS
    assert spec.extend_keys == ("symbol",)
    assert spec.local_tier is None
    assert spec.write_local is None


class _PrimaryQuoteAdapter:
    """主源替身：交回一份行情映射（与腾讯适配器同接口）。"""

    module = "monitor"
    name = "monitor_tencent"

    def __init__(self, payload):
        self.payload = dict(payload)

    def fetch(self, symbols):
        return dict(self.payload)


class _FallbackQuoteSource:
    def __init__(self, payload):
        self.payload = dict(payload)
        self.asked = []

    def fetch(self, symbols):
        self.asked.append([str(item) for item in symbols])
        return dict(self.payload)


def test_primary_missing_symbol_is_filled_by_fallback_by_code():
    """主源缺票 → 降级源按六位代码补出新行；主源已给的读数一条不动。"""
    from fusion.adapters import SourceChain, reset_state
    from fusion.monitor import quotes as quotes_mod

    reset_state()
    primary = _PrimaryQuoteAdapter(
        {
            "600519": {"price": 1688.0, "source": "monitor_tencent"},
            quotes_mod.MISSING_KEY: ["000001"],
        }
    )
    fallback = _FallbackQuoteSource({"000001": {"price": 9.9, "source": "tdx"}})
    source = tick.ChainedQuoteSource(
        chain=SourceChain(module="monitor", primary="monitor_tencent", fallbacks=("tdx",)),
        registry={"monitor_tencent": primary},
        fallback=fallback,
    )

    quotes = source.fetch(["600519", "000001"])

    assert quotes["600519"]["price"] == 1688.0
    assert quotes["000001"]["price"] == 9.9
    assert fallback.asked == [["000001"]], "只把主源缺的那只交给降级源"
    assert source.last_missing == []
    assert source.last_degraded is True
    assert source.last_source == "monitor_tencent,tdx"
