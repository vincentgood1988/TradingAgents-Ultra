"""V5 条12：运营四类告警的判定、冷却去重与 system_log 留痕。

真库用例用 ``mysql_engine`` / ``mysql_scratch``：没有 ``MYSQL_TEST_URL`` 时由夹具
整模块跳过，不假装通过。除真库用例外的判定用注入读数，不依赖机器当前内存/连接池。
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import text

from admin import ops_schema, ops_store, realname_store, wallet_store, withdraw_store
from api.fusion import operator_alerts
from api.services import auth_service

from admin_account_fixture import insert_user
from admin_wallet_fixture import billing_engine, insert_wallet, wallet_engine  # noqa: F401 - 夹具按需注入


@pytest.fixture(autouse=True)
def fresh_alert_state():
    """每条用例从「没有心跳、没有冷却记录」出发，避免进程级状态串味。"""
    operator_alerts.reset_state()
    yield
    operator_alerts.reset_state()


# ── 资源紧张：内存 > 85% ────────────────────────────────────

def test_memory_86_triggers_and_84_does_not():
    hot = operator_alerts.check_resource_pressure(usage_percent=86.0)
    warm = operator_alerts.check_resource_pressure(usage_percent=84.0)
    edge = operator_alerts.check_resource_pressure(usage_percent=85.0)
    assert hot["triggered"] is True
    assert warm["triggered"] is False
    assert edge["triggered"] is False  # 文档写的是「> 85%」，85 本身不触发
    assert hot["reading"]["threshold_percent"] == 85.0


def test_meminfo_reading_uses_mem_available(tmp_path):
    meminfo = tmp_path / "meminfo"
    meminfo.write_text(
        "MemTotal:       1000 kB\nMemFree:         500 kB\nMemAvailable:    140 kB\n",
        encoding="utf-8",
    )
    assert operator_alerts.read_memory_usage_percent(str(meminfo)) == 86.0
    meminfo.write_text("MemTotal: 1000 kB\n", encoding="utf-8")
    assert operator_alerts.read_memory_usage_percent(str(meminfo)) is None


# ── 连接池暴满：checked_out >= size ─────────────────────────

def test_pool_checked_out_equal_size_triggers():
    full = operator_alerts.check_pool_exhausted(pool={"size": 5, "checked_out": 5, "overflow": 0})
    below = operator_alerts.check_pool_exhausted(pool={"size": 5, "checked_out": 4, "overflow": 0})
    assert full["triggered"] is True
    assert below["triggered"] is False


def test_pool_unknown_or_zero_size_does_not_trigger():
    unknown = operator_alerts.check_pool_exhausted(pool={"size": None, "checked_out": 3, "overflow": 0})
    zero = operator_alerts.check_pool_exhausted(pool={"size": 0, "checked_out": 0, "overflow": 0})
    assert unknown["triggered"] is False
    assert zero["triggered"] is False  # size=0 是读数不可用，不是「上限为 0 已暴满」
    assert "无法判定" in unknown["reason"]
    assert "无法判定" in zero["reason"]


# ── 攻击告警：24 小时内登录失败 > 20 ────────────────────────

def test_login_21_triggers_and_20_does_not():
    over = operator_alerts.check_login_attack(failures=21)
    edge = operator_alerts.check_login_attack(failures=20)
    assert over["triggered"] is True
    assert edge["triggered"] is False
    assert over["reading"]["window_hours"] == ops_store.STATUS_WINDOW_HOURS


def test_login_count_reads_admin_login_log_at_21(mysql_engine):
    """真库读数：复用 _security_block 口径，插入 20 条不触发、第 21 条触发。"""
    stamp = datetime.now(timezone.utc).isoformat()

    def insert_failures(count: int) -> None:
        with mysql_engine.begin() as conn:
            for _ in range(count):
                conn.execute(
                    text(
                        "INSERT INTO admin_login_log (email, ip, ua, result, reason, created_at) "
                        "VALUES ('ops-alert@example.com', '127.0.0.1', 'pytest', 'fail', 'password', :created_at)"
                    ),
                    {"created_at": stamp},
                )

    insert_failures(20)
    twenty = operator_alerts.check_login_attack(engine=mysql_engine)
    assert twenty["reading"]["failures"] == 20
    assert twenty["triggered"] is False

    insert_failures(1)
    twenty_one = operator_alerts.check_login_attack(engine=mysql_engine)
    assert twenty_one["reading"]["failures"] == 21
    assert twenty_one["triggered"] is True


# ── 系统告警：主循环心跳超时 ────────────────────────────────

def test_heartbeat_stale_triggers_and_fresh_does_not():
    moment = datetime(2026, 1, 1, tzinfo=timezone.utc)
    unknown = operator_alerts.check_system_alive(now=moment)
    assert unknown["triggered"] is False  # 还没有心跳 = 无法判定，不当异常

    operator_alerts.record_heartbeat(moment)
    assert operator_alerts.check_system_alive(now=moment + timedelta(seconds=600))["triggered"] is False
    stale = operator_alerts.check_system_alive(now=moment + timedelta(seconds=601))
    assert stale["triggered"] is True
    assert stale["reading"]["seconds_since_heartbeat"] == 601.0


# ── run_checks：只发触发的、冷却 30 分钟、写 system_log ──────

def test_run_checks_sends_only_triggered_and_cools_down(monkeypatch, mysql_scratch):
    engine = mysql_scratch("opalert")
    monkeypatch.setattr(
        operator_alerts, "read_memory_usage_percent", lambda path=operator_alerts.MEMINFO_PATH: 86.0
    )
    monkeypatch.setattr(
        ops_store,
        "_database_block",
        lambda engine=None: {"pool": {"size": 5, "checked_out": 5, "overflow": 0}},
    )
    monkeypatch.setattr(
        ops_store,
        "_security_block",
        lambda engine=None: {"login_failures": 21, "locked": 0, "alerts": 0},
    )
    sent = []

    def sender(title: str, content: str):
        sent.append((title, content))
        return {"ok": True, "channel": "test"}

    moment = datetime.now(timezone.utc)
    operator_alerts.record_heartbeat(moment)
    first = operator_alerts.run_checks(engine=engine, sender=sender, now=moment)
    by_kind = {item["kind"]: item for item in first}
    triggered = {kind for kind, item in by_kind.items() if item["triggered"]}
    assert triggered == {
        operator_alerts.KIND_RESOURCE,
        operator_alerts.KIND_POOL,
        operator_alerts.KIND_ATTACK,
    }
    assert by_kind[operator_alerts.KIND_SYSTEM]["triggered"] is False
    assert len(sent) == 3
    assert all(item["attempted"] for item in first if item["triggered"])
    assert all(item["sent"] for item in first if item["triggered"])

    with engine.begin() as conn:
        rows = conn.execute(text("SELECT source, level FROM system_log ORDER BY source")).fetchall()
    assert len(rows) == 3
    assert {row[0] for row in rows} == {
        "operator_alert.resource_pressure",
        "operator_alert.pool_exhausted",
        "operator_alert.attack",
    }
    assert {row[1] for row in rows} == {"WARNING"}

    second = operator_alerts.run_checks(
        engine=engine, sender=sender, now=moment + timedelta(minutes=1)
    )
    assert all(item["attempted"] is False for item in second)
    assert all(item["sent"] is False for item in second)
    suppressed = {item["suppressed"] for item in second if item["triggered"]}
    assert suppressed == {"cooldown"}
    assert len(sent) == 3

    later = moment + timedelta(seconds=operator_alerts.DEFAULT_ALERT_COOLDOWN_SEC)
    operator_alerts.record_heartbeat(later)
    third = operator_alerts.run_checks(engine=engine, sender=sender, now=later)
    assert all(item["sent"] for item in third if item["triggered"])
    assert len(sent) == 6


def test_failed_delivery_keeps_cooldown_and_traces_attempt(monkeypatch, mysql_scratch):
    """失败也占 30 分钟尝试冷却（不每分钟重打通道），但 system_log 要留下失败痕迹。"""
    engine = mysql_scratch("opalertfail")
    ops_schema.ensure_tables(engine)
    monkeypatch.setattr(
        operator_alerts, "read_memory_usage_percent", lambda path=operator_alerts.MEMINFO_PATH: 86.0
    )
    monkeypatch.setattr(
        ops_store,
        "_database_block",
        lambda engine=None: {"pool": {"size": 5, "checked_out": 0, "overflow": 0}},
    )
    monkeypatch.setattr(
        ops_store,
        "_security_block",
        lambda engine=None: {"login_failures": 0, "locked": 0, "alerts": 0},
    )
    calls = []

    def failing(title: str, content: str):
        calls.append(title)
        return {"ok": False, "channel": None, "attempts": []}

    moment = datetime.now(timezone.utc)
    operator_alerts.record_heartbeat(moment)

    first = operator_alerts.run_checks(engine=engine, sender=failing, now=moment)
    resource = next(item for item in first if item["kind"] == operator_alerts.KIND_RESOURCE)
    assert resource["attempted"] is True
    assert resource["sent"] is False
    assert resource["suppressed"] is None
    assert len(calls) == 1

    with engine.begin() as conn:
        rows = conn.execute(text("SELECT source, detail FROM system_log")).fetchall()
    assert [row[0] for row in rows] == ["operator_alert.resource_pressure"]
    assert json.loads(rows[0][1])["delivered"] is False

    second = operator_alerts.run_checks(
        engine=engine, sender=failing, now=moment + timedelta(minutes=1)
    )
    retried = next(item for item in second if item["kind"] == operator_alerts.KIND_RESOURCE)
    assert retried["attempted"] is False
    assert retried["suppressed"] == "cooldown"
    assert len(calls) == 1

    later = moment + timedelta(seconds=operator_alerts.DEFAULT_ALERT_COOLDOWN_SEC)
    operator_alerts.record_heartbeat(later)
    third = operator_alerts.run_checks(engine=engine, sender=failing, now=later)
    again = next(item for item in third if item["kind"] == operator_alerts.KIND_RESOURCE)
    assert again["attempted"] is True
    assert again["sent"] is False
    assert len(calls) == 2


# ── 业务三类：实名审核 / 提现审批 / 大模型 token 失效 ──────

def _recording_sender(sent):
    def sender(title: str, content: str):
        sent.append(content)
        return {"ok": True, "channel": "test"}

    return sender


def test_realname_pending_snapshot_has_count_and_earliest(monkeypatch):
    """实名读数含待审核人数与最早申请时间；0 条不触发、不发送。"""
    monkeypatch.setattr(operator_alerts, "_trace", lambda item, engine=None: None)
    sent = []
    sender = _recording_sender(sent)

    item = operator_alerts.trigger_realname_pending(
        snapshot={"pending_count": 2, "earliest_created_at": "2026-11-25T08:00:00+00:00"},
        sender=sender,
        wait=True,
    )
    assert item["triggered"] is True
    assert item["sent"] is True
    assert len(sent) == 1
    assert "待审核实名申请 2 条" in sent[0]
    assert "2026-11-25T08:00:00+00:00" in sent[0]

    idle = operator_alerts.trigger_realname_pending(
        snapshot={"pending_count": 0, "earliest_created_at": None}, sender=sender, wait=True
    )
    assert idle["triggered"] is False
    assert idle["attempted"] is False
    assert len(sent) == 1


def test_realname_each_submission_alerts_once(monkeypatch):
    """一次提交一条告警：同一提交重复调用只报一次，下一笔提交照发。"""
    monkeypatch.setattr(operator_alerts, "_trace", lambda item, engine=None: None)
    sent = []
    sender = _recording_sender(sent)
    moment = datetime(2026, 11, 25, 10, 0, tzinfo=timezone.utc)
    snapshot = {"pending_count": 1, "earliest_created_at": "2026-11-25T09:00:00+00:00"}

    first = operator_alerts.trigger_realname_pending(
        submission_id="RN-1:t1", snapshot=snapshot, sender=sender, now=moment, wait=True
    )
    assert first["sent"] is True
    repeated = operator_alerts.trigger_realname_pending(
        submission_id="RN-1:t1",
        snapshot=snapshot,
        sender=sender,
        now=moment + timedelta(minutes=1),
        wait=True,
    )
    assert repeated["triggered"] is True
    assert repeated["suppressed"] == "cooldown"

    second = operator_alerts.trigger_realname_pending(
        submission_id="RN-2:t2",
        snapshot={"pending_count": 2, "earliest_created_at": "2026-11-25T09:00:00+00:00"},
        sender=sender,
        now=moment + timedelta(minutes=1),
        wait=True,
    )
    assert second["sent"] is True
    assert len(sent) == 2
    assert "待审核实名申请 2 条" in sent[1]


def test_realname_alerted_only_when_entering_pending(mysql_scratch, monkeypatch):
    """create 调一次、审核不调、驳回后重交再调一次；待审核读数只数 pending。"""
    engine = mysql_scratch("realnamealert")
    calls = []
    monkeypatch.setattr(
        operator_alerts, "trigger_realname_pending", lambda **kwargs: calls.append(kwargs)
    )

    created = realname_store.create("u-realname-1", "张三丰", "110101199001011234", engine=engine)
    assert len(calls) == 1
    assert calls[0]["engine"] is engine
    assert calls[0]["submission_id"].startswith(created["id"])
    snapshot = realname_store.pending_snapshot(engine=engine)
    assert snapshot["pending_count"] == 1
    assert snapshot["earliest_created_at"]

    realname_store.reject(created["id"], "ops@example.com", "照片不清", engine=engine)
    assert len(calls) == 1
    assert realname_store.pending_snapshot(engine=engine)["pending_count"] == 0

    realname_store.resubmit("u-realname-1", "张三丰", "110101199001011234", engine=engine)
    assert len(calls) == 2

    realname_store.approve(created["id"], "ops@example.com", engine=engine)
    assert len(calls) == 2


def test_withdraw_pending_reading_has_request_amount_applicant(monkeypatch):
    """提现告警内容带本次单号、金额（元）与申请人。"""
    monkeypatch.setattr(operator_alerts, "_trace", lambda item, engine=None: None)
    sent = []
    sender = _recording_sender(sent)

    item = operator_alerts.trigger_withdraw_pending(
        request_id="WDR-20261125-ABC123",
        user_id="u-withdraw",
        amount_cents=20000,
        applicant="wd@example.com",
        sender=sender,
        wait=True,
    )
    assert item["triggered"] is True
    assert item["sent"] is True
    assert "WDR-20261125-ABC123" in sent[0]
    assert "200.00" in sent[0]
    assert "wd@example.com" in sent[0]


def test_withdraw_same_request_cools_down_but_next_request_alerts(monkeypatch):
    """同一单 30 分钟内只报一次；另一张单号不同，不被上一张压制。"""
    monkeypatch.setattr(operator_alerts, "_trace", lambda item, engine=None: None)
    sent = []
    sender = _recording_sender(sent)
    moment = datetime(2026, 11, 25, 9, 0, tzinfo=timezone.utc)

    first = operator_alerts.trigger_withdraw_pending(
        request_id="WDR-A", user_id="u1", amount_cents=100, sender=sender, now=moment, wait=True
    )
    assert first["sent"] is True
    repeated = operator_alerts.trigger_withdraw_pending(
        request_id="WDR-A",
        user_id="u1",
        amount_cents=100,
        sender=sender,
        now=moment + timedelta(minutes=1),
        wait=True,
    )
    assert repeated["triggered"] is True
    assert repeated["suppressed"] == "cooldown"
    assert len(sent) == 1

    other = operator_alerts.trigger_withdraw_pending(
        request_id="WDR-B",
        user_id="u2",
        amount_cents=200,
        sender=sender,
        now=moment + timedelta(minutes=1),
        wait=True,
    )
    assert other["sent"] is True
    assert len(sent) == 2


def test_withdraw_alerted_only_at_submit(wallet_engine, monkeypatch):
    """提现受理调一次；一级审批不重调。"""
    calls = []
    monkeypatch.setattr(
        operator_alerts, "trigger_withdraw_pending", lambda **kwargs: calls.append(kwargs)
    )
    user_id = insert_user(wallet_engine, email="wd-alert@example.com")
    insert_wallet(wallet_engine, user_id, balance=500000)
    card = wallet_store.add_card(
        user_id=user_id,
        holder_name="张三丰",
        card_no="6228480402564890018",
        bank_name="招商银行",
        engine=wallet_engine,
    )

    item = withdraw_store.create_request(
        user_id=user_id, amount_cents=20000, card_id=card["id"], engine=wallet_engine
    )
    assert len(calls) == 1
    assert calls[0]["request_id"] == item["id"]
    assert calls[0]["amount_cents"] == 20000
    assert calls[0]["applicant"] == "wd-alert@example.com"

    withdraw_store.approve(item["id"], actor="ops@example.com", engine=wallet_engine)
    assert len(calls) == 1


def test_llm_key_invalid_dedupes_same_user_key_for_24h(monkeypatch):
    """同一用户同一 Key 24 小时内只告警一次；换 Key、换用户、满 24 小时都照发。"""
    monkeypatch.setattr(operator_alerts, "_trace", lambda item, engine=None: None)
    sent = []
    sender = _recording_sender(sent)
    moment = datetime(2026, 11, 25, 8, 0, tzinfo=timezone.utc)

    first = operator_alerts.trigger_llm_key_invalid(
        "u-llm-1", "sk-live-1", detail="Error code: 401 Invalid Authentication",
        sender=sender, now=moment, wait=True,
    )
    assert first["sent"] is True
    assert len(sent) == 1
    assert "sk-live-1" not in sent[0]  # 明文不进告警内容
    assert first["reading"]["key_fingerprint"] in sent[0]
    assert "Key 无效（401）" in sent[0]

    again = operator_alerts.trigger_llm_key_invalid(
        "u-llm-1", "sk-live-1", detail="Error code: 401 Invalid Authentication",
        sender=sender, now=moment + timedelta(hours=23), wait=True,
    )
    assert again["triggered"] is True
    assert again["suppressed"] == "cooldown"
    assert len(sent) == 1

    other_key = operator_alerts.trigger_llm_key_invalid(
        "u-llm-1", "sk-live-2", detail="Error code: 402 Insufficient Balance",
        sender=sender, now=moment + timedelta(hours=23), wait=True,
    )
    assert other_key["sent"] is True
    assert "余额不足（402）" in sent[1]
    other_user = operator_alerts.trigger_llm_key_invalid(
        "u-llm-2", "sk-live-1", detail="Error code: 401 Invalid Authentication",
        sender=sender, now=moment + timedelta(hours=23), wait=True,
    )
    assert other_user["sent"] is True
    assert len(sent) == 3

    after_window = operator_alerts.trigger_llm_key_invalid(
        "u-llm-1", "sk-live-1", detail="Error code: 401 Invalid Authentication",
        sender=sender, now=moment + timedelta(seconds=operator_alerts.DEFAULT_LLM_KEY_DEDUPE_SEC),
        wait=True,
    )
    assert after_window["sent"] is True
    assert len(sent) == 4


def test_llm_key_failure_note_only_fires_for_401_402(monkeypatch):
    """只有 401/402 这类 Key 失效才转告警；网络错误、缺用户或 Key 都不调。"""
    calls = []
    monkeypatch.setattr(
        operator_alerts, "trigger_llm_key_invalid", lambda *args, **kwargs: calls.append((args, kwargs))
    )

    auth_service.note_llm_key_failure("u-llm", "sk-1", "Error code: 401 - Invalid Authentication")
    assert len(calls) == 1
    auth_service.note_llm_key_failure("u-llm", "sk-1", "Error code: 402 - Insufficient Balance")
    assert len(calls) == 2
    auth_service.note_llm_key_failure("u-llm", "sk-1", "Request timed out")
    auth_service.note_llm_key_failure("", "sk-1", "Error code: 401")
    auth_service.note_llm_key_failure("u-llm", "", "Error code: 401")
    assert len(calls) == 2
