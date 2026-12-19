"""用户端四页接口与「订阅到期只读引导」验收。

覆盖卡面第二节与第三节的十条：路由不回归、``ensure_active`` 拦截 11 项、放行清单、
清单来自配置、到期立即生效、钱包隔离、提现冻结、实名 HMAC 去重、金额只传分，
以及引导页所需的 ``/v1/auth/me`` 订阅字段。
"""

from __future__ import annotations

import time
from datetime import datetime, timezone

import pytest
from sqlalchemy import text

from admin import readonly_capabilities, realname_store
from api.fusion import subscription_gate
from api.fusion.billing import router as billing_router
from api.services import auth_service
from fusion.config import registry, reload_config

from user_billing_fixture import (  # noqa: F401 - 夹具在同名模块里复用
    EMAIL_A,
    SUPER_EMAIL,
    EMAIL_B,
    USER_A,
    USER_B,
    as_user,
    billing_engine,
    build_client,
    days,
    insert_expired_subscription,
    insert_plan,
    insert_subscription,
    insert_wallet,
    live_app,
    live_client,
    user_client,
    wallet_engine,
    wallet_row,
)

FUSION_PREFIX = "/v1/fusion"

#: 卡面 11 项禁用清单与各能力的代表接口（真存在的前端页面路由所对应的后端前缀）。
DISABLED_SAMPLES = [
    ("portfolio", "get", "/v1/watchlist"),
    ("analysis", "post", "/v1/analyze"),
    ("picker", "get", f"{FUSION_PREFIX}/picker/strategies"),
    ("longhubang", "get", f"{FUSION_PREFIX}/longhubang/ranking"),
    ("sector", "get", f"{FUSION_PREFIX}/sector/rotation"),
    ("macro", "get", f"{FUSION_PREFIX}/macro/cycle"),
    ("news-flow", "get", f"{FUSION_PREFIX}/news/hot"),
    ("monitor", "get", f"{FUSION_PREFIX}/monitor/events"),
    ("trading", "get", f"{FUSION_PREFIX}/trading/account"),
    ("backtest", "get", "/v1/backtest"),
    ("review", "get", f"{FUSION_PREFIX}/review/summary"),
]

#: 放行清单：订阅到期后仍要能进的四个入口（卡面第二节）。
ALLOWED_PATHS = ["/v1/billing/wallet", "/v1/billing/subscription", "/v1/billing/invite", "/v1/billing/plans"]

#: 插入 4 页前后都在的既有用户端接口（一条路由族一行，用于「不回归」核对）。
EXISTING_USER_PATHS = [
    "/v1/analyze",
    "/v1/backtest",
    "/v1/chat/completions",
    "/v1/config",
    "/v1/dashboard/tracking-board",
    "/v1/feedbacks",
    "/v1/jobs/{job_id}",
    "/v1/market/kline",
    "/v1/portfolio/imports",
    "/v1/portfolio/overview",
    "/v1/reports",
    "/v1/scheduled",
    "/v1/sponsors",
    "/v1/tokens",
    "/v1/watchlist",
    "/v1/auth/me",
    "/v1/fusion/picker/strategies",
    "/v1/fusion/review/summary",
]


def call(client, method: str, path: str, **kwargs):
    return getattr(client, method)(path, **kwargs)


def set_capabilities(value: str) -> None:
    registry.save_overrides({readonly_capabilities.CONFIG_KEY: value})
    reload_config()


def clear_capabilities() -> None:
    registry.clear_overrides()
    reload_config()


def seed_expired(engine, user_id: str) -> str:
    plan_id = insert_plan(engine, price_cents=99900)
    insert_expired_subscription(engine, user_id, plan_id, seconds=-60)
    return plan_id


# ── 一、路由不回归：端点数与既有路径 ─────────────────────────────

def test_user_billing_router_exposes_exactly_ten_endpoints():
    routes = [
        (sorted(route.methods), route.path)
        for route in billing_router.routes
        if getattr(route, "methods", None)
    ]
    assert routes == [
        (["GET"], "/v1/billing/subscription"),
        (["GET"], "/v1/billing/plans"),
        (["POST"], "/v1/billing/subscription/order"),
        (["GET"], "/v1/billing/invite"),
        (["GET"], "/v1/billing/wallet"),
        (["GET"], "/v1/billing/wallet/ledger"),
        (["POST"], "/v1/billing/withdraw"),
        (["GET"], "/v1/billing/withdraw"),
        (["GET"], "/v1/billing/realname"),
        (["POST"], "/v1/billing/realname"),
    ]


def test_old_v1_root_paths_return_404():
    """F6：计费端点搬到 /v1/billing 后，旧根命名空间路径必须彻底消失。"""
    client = build_client(USER_A)
    for path in ("/v1/wallet", "/v1/wallet/ledger", "/v1/subscription", "/v1/plans", "/v1/invite", "/v1/realname", "/v1/withdraw"):
        assert client.get(path).status_code == 404, path


def test_new_paths_are_registered_on_the_real_app(live_app):
    schema = live_app.openapi()["paths"]
    for path in (
        "/v1/billing/subscription",
        "/v1/billing/plans",
        "/v1/billing/subscription/order",
        "/v1/billing/invite",
        "/v1/billing/wallet",
        "/v1/billing/wallet/ledger",
        "/v1/billing/withdraw",
        "/v1/billing/realname",
    ):
        assert path in schema, path


def test_existing_user_endpoints_are_still_registered(live_app):
    """只做插入：18 条既有页面对应的接口一条都没少。"""
    schema = live_app.openapi()["paths"]
    missing = [path for path in EXISTING_USER_PATHS if path not in schema]
    assert missing == []


def test_capability_catalog_covers_every_page_of_the_app():
    """能力清单与页面一一对应：11 项禁用能力都能映射到页面与接口前缀。"""
    assert subscription_gate.DEFAULT_DISABLED == (
        "portfolio",
        "analysis",
        "picker",
        "longhubang",
        "sector",
        "macro",
        "news-flow",
        "monitor",
        "trading",
        "backtest",
        "review",
    )
    for key, _method, path in DISABLED_SAMPLES:
        assert readonly_capabilities.capability_for_path(path) == key
    assert readonly_capabilities.capability_for_path(f"{FUSION_PREFIX}/health") is None
    # 最长前缀优先：看板接口不会被「控制台」抢走
    assert readonly_capabilities.capability_for_path("/v1/dashboard/tracking-board") == "tracking-board"


# ── 二、ensure_active 拦截 11 项 ────────────────────────────────

@pytest.mark.parametrize("key,method,path", DISABLED_SAMPLES)
def test_expired_user_is_blocked_on_every_disabled_capability(
    wallet_engine, live_app, live_client, key, method, path
):
    seed_expired(wallet_engine, USER_A)
    headers = as_user(live_app, USER_A, EMAIL_A)
    response = call(live_client, method, path, headers=headers)
    assert response.status_code == 403, (key, response.status_code, response.text[:120])
    assert response.json() == {"detail": "subscription_expired"}


def test_active_subscription_is_not_blocked(wallet_engine, live_app, live_client):
    plan_id = insert_plan(wallet_engine, price_cents=99900)
    insert_subscription(wallet_engine, user_id=USER_A, plan_id=plan_id, expires_at=days(10))
    headers = as_user(live_app, USER_A, EMAIL_A)
    response = live_client.get(f"{FUSION_PREFIX}/picker/strategies", headers=headers)
    assert response.status_code == 200
    assert response.json()["total"] == 5


def test_user_without_any_subscription_row_is_not_gated(wallet_engine, live_app, live_client):
    """从未订阅过的账号不判定为到期：否则新注册用户整站 403。"""
    headers = as_user(live_app, USER_B, EMAIL_B)
    response = live_client.get(f"{FUSION_PREFIX}/picker/strategies", headers=headers)
    assert response.status_code == 200


# ── 三、放行清单 ───────────────────────────────────────────────

def test_expired_user_can_still_open_the_four_renewal_pages(wallet_engine, live_app, live_client):
    seed_expired(wallet_engine, USER_A)
    headers = as_user(live_app, USER_A, EMAIL_A)
    codes = {path: live_client.get(path, headers=headers).status_code for path in ALLOWED_PATHS}
    assert codes == {path: 200 for path in ALLOWED_PATHS}
    # 首页（SPA 兜底）也不能被闸门拦成 403
    assert live_client.get("/", headers=headers).status_code != 403


# ── 四、禁用清单来自配置 ───────────────────────────────────────

def test_disabled_list_follows_the_config(wallet_engine, live_app, live_client):
    seed_expired(wallet_engine, USER_A)
    headers = as_user(live_app, USER_A, EMAIL_A)

    # 未配置：按默认清单，选股中心被拦
    assert live_client.get(f"{FUSION_PREFIX}/picker/strategies", headers=headers).status_code == 403
    try:
        # 把选股中心从清单里去掉，再加进分析报告
        set_capabilities("portfolio,analysis,reports")
        assert live_client.get(f"{FUSION_PREFIX}/picker/strategies", headers=headers).status_code == 200
        blocked = live_client.get("/v1/reports", headers=headers)
        assert blocked.status_code == 403
        assert blocked.json() == {"detail": "subscription_expired"}
        # 清单里没有的能力一律放行：分析报告之外，选股中心仍在
        assert "picker" not in subscription_gate.disabled_keys()
        assert "reports" in subscription_gate.disabled_keys()
    finally:
        clear_capabilities()


def test_clearing_the_config_disables_nothing(wallet_engine, live_app, live_client):
    """运营端显式清空表示「一项都不禁用」，与「没配置过用默认值」必须区分。"""
    seed_expired(wallet_engine, USER_A)
    headers = as_user(live_app, USER_A, EMAIL_A)
    try:
        set_capabilities("")
        assert subscription_gate.disabled_keys() == ()
        assert live_client.get(f"{FUSION_PREFIX}/picker/strategies", headers=headers).status_code == 200
    finally:
        clear_capabilities()
    assert subscription_gate.disabled_keys() == subscription_gate.DEFAULT_DISABLED


def test_config_accepts_json_array_and_drops_unknown_names():
    assert readonly_capabilities.parse('["sector", "macro"]') == ("sector", "macro")
    assert readonly_capabilities.parse("macro, sector") == ("sector", "macro")
    assert readonly_capabilities.parse("macro,not-a-capability") == ("macro",)
    assert readonly_capabilities.parse("") == ()


# ── 五、到期立即生效（无宽限期）────────────────────────────────

def test_expiry_takes_effect_immediately_without_grace(wallet_engine, live_app, live_client):
    plan_id = insert_plan(wallet_engine, price_cents=99900)
    expires_at = datetime.now(timezone.utc).timestamp() + 1
    insert_subscription(
        wallet_engine,
        user_id=USER_A,
        plan_id=plan_id,
        expires_at=datetime.fromtimestamp(expires_at, timezone.utc).isoformat(),
    )
    headers = as_user(live_app, USER_A, EMAIL_A)
    before = live_client.get(f"{FUSION_PREFIX}/picker/strategies", headers=headers)
    assert before.status_code == 200, before.text[:120]

    time.sleep(2)
    after = live_client.get(f"{FUSION_PREFIX}/picker/strategies", headers=headers)
    assert after.status_code == 403
    assert after.json() == {"detail": "subscription_expired"}


def test_free_trial_expiry_follows_the_same_rule(wallet_engine, live_app, live_client):
    """试用到期与付费到期同一套规则：判定只看 expires_at，不看 source。"""
    seed_expired(wallet_engine, USER_B)
    with wallet_engine.begin() as conn:
        conn.execute(
            text("UPDATE user_subscription SET source = 'grant' WHERE user_id = :user_id"),
            {"user_id": USER_B},
        )
    headers = as_user(live_app, USER_B, EMAIL_B)
    assert live_client.get(f"{FUSION_PREFIX}/picker/strategies", headers=headers).status_code == 403


# ── 六、钱包隔离 ───────────────────────────────────────────────

def test_wallet_isolation_between_users(wallet_engine):
    insert_wallet(wallet_engine, USER_A, balance=123456, frozen=0)
    insert_wallet(wallet_engine, USER_B, balance=700, frozen=300)
    card_a = _add_card(wallet_engine, USER_A, "6222020000001111")
    _add_card(wallet_engine, USER_B, "6222020000002222")

    body_a = build_client(USER_A).get("/v1/billing/wallet").json()
    body_b = build_client(USER_B).get("/v1/billing/wallet").json()
    assert (body_a["balance_cents"], body_a["frozen_cents"], body_a["total_cents"]) == (123456, 0, 123456)
    assert (body_b["balance_cents"], body_b["frozen_cents"], body_b["total_cents"]) == (700, 300, 1000)
    assert [card["id"] for card in body_a["cards"]] == [card_a]
    assert len(body_b["cards"]) == 1
    assert body_a["cards"][0]["card_tail"] == "1111"
    assert body_b["cards"][0]["card_tail"] == "2222"


def test_ledger_and_withdrawals_are_scoped_to_the_current_user(wallet_engine):
    insert_wallet(wallet_engine, USER_A, balance=50000, frozen=0)
    _add_card(wallet_engine, USER_A, "6222020000001111")
    created = build_client(USER_A).post("/v1/billing/withdraw", json={"amount_cents": 10000, "card_id": None,
                                                             "card": {"holder_name": "张三", "card_no": "6222020000009999"}})
    assert created.status_code == 200, created.text[:200]
    request_id = created.json()["withdraw"]["id"]

    mine = build_client(USER_A).get("/v1/billing/wallet/ledger").json()
    assert mine["total"] == 1  # 只有一条提现冻结流水（绑卡不落流水）
    assert {row["kind"] for row in mine["items"]} == {"withdraw_freeze"}

    other = build_client(USER_B).get("/v1/billing/wallet/ledger").json()
    assert other["total"] == 0 and other["items"] == []
    assert request_id not in build_client(USER_B).get("/v1/billing/withdraw").text
    assert build_client(USER_B).get("/v1/billing/withdraw").json()["total"] == 0
    assert build_client(USER_A).get("/v1/billing/withdraw").json()["total"] == 1


def _add_card(engine, user_id: str, card_no: str) -> str:
    from admin import wallet_store

    card = wallet_store.add_card(
        user_id=user_id, holder_name="张三", card_no=card_no, engine=engine
    )
    return str(card["id"])


# ── 七、提现冻结 ───────────────────────────────────────────────

def test_withdraw_freezes_the_amount_and_keeps_the_total(wallet_engine):
    insert_wallet(wallet_engine, USER_A, balance=50000, frozen=0)
    before = wallet_row(wallet_engine, USER_A)

    response = build_client(USER_A).post(
        "/v1/billing/withdraw",
        json={"amount_cents": 20000, "card": {"holder_name": "张三", "card_no": "6222020000003333",
                                              "bank_name": "招商银行"}},
    )
    assert response.status_code == 200, response.text[:200]
    body = response.json()["withdraw"]
    assert body["amount_cents"] == 20000
    assert body["status"] == "pending"
    assert body["card_display"] == "**** 3333"

    after = wallet_row(wallet_engine, USER_A)
    assert after == {"balance_cents": 30000, "frozen_cents": 20000}
    assert after["balance_cents"] + after["frozen_cents"] == before["balance_cents"] + before["frozen_cents"]
    assert build_client(USER_A).get("/v1/billing/wallet").json()["total_cents"] == 50000


def test_withdraw_rejects_amounts_outside_the_limits(wallet_engine):
    insert_wallet(wallet_engine, USER_A, balance=5_000_000, frozen=0)
    client = build_client(USER_A)
    too_small = client.post("/v1/billing/withdraw", json={"amount_cents": 1, "card": {"holder_name": "张三",
                                                                            "card_no": "6222020000004444"}})
    assert too_small.status_code == 400
    assert "不能低于" in too_small.json()["detail"]
    no_card = client.post("/v1/billing/withdraw", json={"amount_cents": 20000})
    assert no_card.status_code == 400
    assert wallet_row(wallet_engine, USER_A) == {"balance_cents": 5_000_000, "frozen_cents": 0}


# ── 八、实名：加密入库 + HMAC 去重 ─────────────────────────────

def test_realname_duplicate_id_card_is_rejected(wallet_engine):
    id_card = "110101199003078888"
    first = build_client(USER_A).post("/v1/billing/realname", json={"real_name": "张三丰", "id_card_no": id_card})
    assert first.status_code == 200, first.text[:200]
    assert first.json()["realname"]["status"] == "pending"
    assert first.json()["realname"]["name_masked"] == "张**"
    assert first.json()["realname"]["id_card_masked"] == "**** **** **** 8888"

    second = build_client(USER_B).post("/v1/billing/realname", json={"real_name": "李四", "id_card_no": id_card})
    assert second.status_code == 400
    assert "已绑定其他账号" in second.json()["detail"]


def test_realname_is_encrypted_with_hmac_and_never_echoed(wallet_engine):
    id_card = "110101199003079999"
    response = build_client(USER_A).post("/v1/billing/realname", json={"real_name": "王五", "id_card_no": id_card})
    assert response.status_code == 200
    assert id_card not in response.text
    assert "王五" not in response.text

    with wallet_engine.begin() as conn:
        row = conn.execute(text("SELECT * FROM realname_verification WHERE user_id = :user_id"),
                           {"user_id": USER_A}).fetchone()._mapping
    assert row["real_name_enc"] != "王五"
    assert row["id_card_no_enc"] != id_card
    assert row["id_card_no_hmac"] and row["id_card_no_hmac"] != id_card
    assert row["id_card_tail"] == "9999"

    status_body = build_client(USER_A).get("/v1/billing/realname").json()
    assert status_body["status"] == "pending"
    assert status_body["status_label"] == "待审核"
    assert build_client(USER_B).get("/v1/billing/realname").json()["status"] == "none"


# ── 九、金额只传分 + 订阅读数 + 下单 ───────────────────────────

def test_plans_return_cents_only(wallet_engine):
    insert_plan(wallet_engine, price_cents=99900, name="月付套餐", sort_order=1)
    insert_plan(wallet_engine, price_cents=998000, name="年付套餐", sort_order=2)
    insert_plan(wallet_engine, price_cents=19900, name="已下架套餐", enabled=0)

    body = build_client(USER_A).get("/v1/billing/plans").json()
    assert body["total"] == 2
    assert [item["price_cents"] for item in body["items"]] == [99900, 998000]
    assert all("price_yuan" not in item for item in body["items"])
    assert body["items"][0]["period_days"] == 30


def test_subscription_payload_reports_status_and_capabilities(wallet_engine):
    plan_id = insert_plan(wallet_engine, price_cents=99900, name="月付套餐")
    insert_subscription(wallet_engine, user_id=USER_A, plan_id=plan_id, expires_at=days(3))
    body = build_client(USER_A).get("/v1/billing/subscription").json()
    assert body["status"] == "active"
    assert body["expired"] is False
    assert body["locked"] is False
    assert body["plan"]["price_cents"] == 99900
    assert body["plan_name"] == "月付套餐"
    assert body["capabilities"]["locked"] is False
    assert set(body["capabilities"]["disabled"]) == set(subscription_gate.DEFAULT_DISABLED)
    assert set(body["capabilities"]["always_available"]) == {"invite", "wallet", "realname", "subscription"}

    insert_expired_subscription(wallet_engine, USER_B, plan_id)
    expired = build_client(USER_B).get("/v1/billing/subscription").json()
    assert expired["status"] == "expired"
    assert expired["expired"] is True
    assert expired["locked"] is True
    assert expired["capabilities"]["locked"] is True


def test_order_creates_a_pending_payment_order(wallet_engine):
    plan_id = insert_plan(wallet_engine, price_cents=99900, name="月付套餐")
    response = build_client(USER_A).post("/v1/billing/subscription/order", json={"plan_id": plan_id})
    assert response.status_code == 200, response.text[:200]
    body = response.json()
    assert body["order"]["amount_cents"] == 99900
    assert body["order"]["status"] == "pending"
    assert body["payment"]["trade_id"] == body["order"]["trade_id"]
    assert body["payment"]["amount_cents"] == 99900
    assert body["payment"]["pay_url"] is None

    with wallet_engine.begin() as conn:
        row = conn.execute(text("SELECT * FROM payment_order WHERE id = :id"), {"id": body["order"]["id"]}).fetchone()._mapping
    assert row["user_id"] == USER_A
    assert row["status"] == "pending"
    assert row["amount_cents"] == 99900


def test_order_rejects_a_disabled_plan(wallet_engine):
    plan_id = insert_plan(wallet_engine, price_cents=99900, enabled=0)
    response = build_client(USER_A).post("/v1/billing/subscription/order", json={"plan_id": plan_id})
    assert response.status_code == 400
    assert "已下架" in response.json()["detail"]


# ── 十、/v1/auth/me 带订阅状态 ────────────────────────────────

def test_auth_me_carries_the_subscription_payload(wallet_engine):
    from types import SimpleNamespace

    from api.main import _user_response

    plan_id = insert_plan(wallet_engine, price_cents=99900)
    insert_expired_subscription(wallet_engine, USER_A, plan_id)
    body = _user_response(SimpleNamespace(id=USER_A, email=EMAIL_A))
    assert body.subscription["locked"] is True
    assert body.subscription["status"] == "expired"
    assert set(body.subscription["capabilities"]["disabled"]) == set(subscription_gate.DEFAULT_DISABLED)
    # 既有字段一个都没变
    assert body.id == USER_A and body.email == EMAIL_A
    assert body.email_report_enabled is True


def test_auth_me_survives_a_subscription_read_failure(wallet_engine, monkeypatch):
    """订阅读不出来时登录照旧，且不据此判定到期。"""
    from types import SimpleNamespace

    from api.main import _user_response

    def boom(*args, **kwargs):
        raise RuntimeError("billing read failed")

    monkeypatch.setattr(subscription_gate, "subscription_rows", boom)
    body = _user_response(SimpleNamespace(id=USER_A, email=EMAIL_A, email_report_enabled=True))
    assert body.subscription is None
    assert body.email == EMAIL_A

# ── 十一、ALWAYS_AVAILABLE 保护 ────────────────────────────────

#: 四个「续费与收款」入口：运营端即使把它们写进禁用清单，也必须放行。
ALWAYS_AVAILABLE_PATHS = ["/v1/billing/wallet", "/v1/billing/invite", "/v1/billing/realname", "/v1/billing/subscription"]

#: 同一份配置下仍在清单里、且不在 ALWAYS_AVAILABLE 的路径：必须继续 403。
STILL_GATED_PATHS = [("get", f"{FUSION_PREFIX}/picker/strategies"), ("post", "/v1/analyze")]


def test_always_available_survives_disabled_list(wallet_engine, live_app, live_client):
    """四项入口进了禁用清单也不许拦：否则到期用户付不了钱、续不了费、解不开锁。"""
    seed_expired(wallet_engine, USER_A)
    headers = as_user(live_app, USER_A, EMAIL_A)
    try:
        set_capabilities(",".join(subscription_gate.ALWAYS_AVAILABLE))
        assert set(subscription_gate.disabled_keys()) == set(subscription_gate.ALWAYS_AVAILABLE)
        for path in ALWAYS_AVAILABLE_PATHS:
            response = live_client.get(path, headers=headers)
            assert response.status_code == 200, (path, response.status_code, response.text[:120])
        assert [subscription_gate.blocked_reason(USER_A, path) for path in ALWAYS_AVAILABLE_PATHS] == [None] * 4
    finally:
        clear_capabilities()


def test_disabled_capability_still_blocks(wallet_engine, live_app, live_client):
    """改过头会把整道闸门废掉：清单内、又不在 ALWAYS_AVAILABLE 的能力仍要 403。"""
    seed_expired(wallet_engine, USER_A)
    headers = as_user(live_app, USER_A, EMAIL_A)
    try:
        set_capabilities(",".join(subscription_gate.ALWAYS_AVAILABLE) + ",picker,analysis")
        assert set(subscription_gate.ALWAYS_AVAILABLE).issubset(set(subscription_gate.disabled_keys()))
        for method, path in STILL_GATED_PATHS:
            response = call(live_client, method, path, headers=headers)
            assert response.status_code == 403, (path, response.status_code, response.text[:120])
            assert response.json() == {"detail": "subscription_expired"}
    finally:
        clear_capabilities()

# ── 十、实名被驳回后可以改错重交，其它状态仍拒 ──────────────────

FIRST_CARD = "110101199003078888"
SECOND_CARD = "110101199003079999"


def realname_rows(engine, user_id: str = USER_A) -> list:
    with engine.begin() as conn:
        return [
            dict(row._mapping)
            for row in conn.execute(
                text("SELECT * FROM realname_verification WHERE user_id = :user_id"),
                {"user_id": user_id},
            ).fetchall()
        ]


def submit_realname(user_id: str, name: str, id_card: str):
    return build_client(user_id).post("/v1/billing/realname", json={"real_name": name, "id_card_no": id_card})


def reject_current(user_id: str = USER_A, reason: str = "证件照片不清晰") -> str:
    row = realname_store.get_by_user(user_id)
    realname_store.reject(row["id"], SUPER_EMAIL, reason)
    return str(row["id"])


def test_rejected_realname_can_be_submitted_again(wallet_engine):
    first = submit_realname(USER_A, "张三丰", FIRST_CARD)
    assert first.status_code == 200, first.text[:200]
    row_id = reject_current()
    assert build_client(USER_A).get("/v1/billing/realname").json()["status"] == "rejected"

    again = submit_realname(USER_A, "张三", SECOND_CARD)
    assert again.status_code == 200, again.text[:200]
    body = again.json()["realname"]
    assert body["status"] == "pending"
    assert body["name_masked"] == "张*"
    assert body["id_card_masked"] == "**** **** **** 9999"
    assert body["reject_reason"] is None
    assert body["reviewed_at"] is None

    rows = realname_rows(wallet_engine)
    assert len(rows) == 1
    assert rows[0]["id"] == row_id
    assert rows[0]["status"] == "pending"
    assert rows[0]["reject_reason"] is None
    assert rows[0]["reviewer_id"] is None
    assert rows[0]["reviewed_at"] is None
    assert auth_service.decrypt_secret(rows[0]["real_name_enc"]) == "张三"
    assert auth_service.decrypt_secret(rows[0]["id_card_no_enc"]) == SECOND_CARD
    assert rows[0]["id_card_tail"] == "9999"

    status_body = build_client(USER_A).get("/v1/billing/realname").json()
    assert status_body["status"] == "pending"
    assert status_body["reject_reason"] is None
    assert status_body["name_masked"] == "张*"


def test_pending_realname_still_cannot_be_submitted_again(wallet_engine):
    assert submit_realname(USER_A, "张三丰", FIRST_CARD).status_code == 200
    before = realname_rows(wallet_engine)

    again = submit_realname(USER_A, "张三", SECOND_CARD)
    assert again.status_code == 400
    assert "已有实名记录" in again.json()["detail"]
    assert realname_rows(wallet_engine) == before


def test_approved_realname_still_cannot_be_submitted_again(wallet_engine):
    assert submit_realname(USER_A, "张三丰", FIRST_CARD).status_code == 200
    row = realname_store.get_by_user(USER_A)
    realname_store.approve(row["id"], SUPER_EMAIL)
    before = realname_rows(wallet_engine)

    again = submit_realname(USER_A, "张三", SECOND_CARD)
    assert again.status_code == 400
    assert "已有实名记录" in again.json()["detail"]
    assert realname_rows(wallet_engine) == before
    assert build_client(USER_A).get("/v1/billing/realname").json()["status"] == "approved"


def test_resubmission_still_refuses_a_card_bound_to_another_account(wallet_engine):
    assert submit_realname(USER_B, "李四", SECOND_CARD).status_code == 200
    assert submit_realname(USER_A, "张三丰", FIRST_CARD).status_code == 200
    row_id = reject_current()
    before = realname_rows(wallet_engine)

    again = submit_realname(USER_A, "张三", SECOND_CARD)
    assert again.status_code == 400
    assert "已绑定其他账号" in again.json()["detail"]
    assert realname_rows(wallet_engine) == before
    assert before[0]["id"] == row_id
    assert before[0]["status"] == "rejected"


def test_resubmission_accepts_the_same_card_after_rejection(wallet_engine):
    assert submit_realname(USER_A, "张三丰", FIRST_CARD).status_code == 200
    reject_current()
    again = submit_realname(USER_A, "张三丰", FIRST_CARD)
    assert again.status_code == 200, again.text[:200]
    assert again.json()["realname"]["status"] == "pending"
    assert len(realname_rows(wallet_engine)) == 1
