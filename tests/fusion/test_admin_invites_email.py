"""运营端邀请关系页：被推广人改为按邮箱显示与搜索。

内部 ID 不对外暴露：列表每条记录带 ``invitee_email``，搜索走 ``filters.by_user``
（邮箱命中账号表就按 ID 过滤，否则退回 ID 模糊匹配）。邮箱查不到时字段是空串，
「—」由前端纯渲染兜底，后端不拿 user_id 顶上。
"""

from __future__ import annotations

from admin import billing_store, invite_store, wallet_store

from admin_account_fixture import insert_user
from admin_wallet_fixture import (
    auth_headers,
    billing_engine,
    client,
    insert_invite,
    super_account,
    wallet_engine,
)


def test_list_rows_carry_invitee_email(wallet_engine, client, auth_headers):
    promoter = insert_user(wallet_engine, email="promoter-mail@example.com")
    invitee = insert_user(wallet_engine, email="invitee-mail@example.com")
    insert_invite(wallet_engine, promoter, invitee)

    body = client.get("/admin/api/invites", headers=auth_headers).json()

    assert body["total"] == 1
    item = body["items"][0]
    assert item["invitee_email"] == "invitee-mail@example.com"
    assert item["inviter_email"] == "promoter-mail@example.com"
    # 其余字段原样保留：本卡只新增 invitee_email，不改任何既有读数。
    assert item["invitee_user_id"] == invitee
    assert item["state_label"] == "未付费"
    assert item["is_effective"] == 0


def test_search_by_invitee_email_hits_only_that_row(wallet_engine, client, auth_headers):
    promoter = insert_user(wallet_engine, email="promoter-search@example.com")
    first = insert_user(wallet_engine, email="first-hit@example.com")
    second = insert_user(wallet_engine, email="second-miss@example.com")
    insert_invite(wallet_engine, promoter, first)
    insert_invite(wallet_engine, promoter, second)

    body = client.get(
        "/admin/api/invites",
        params={"invitee_user_id": "first-hit@example.com"},
        headers=auth_headers,
    ).json()

    assert body["total"] == 1
    assert [item["invitee_email"] for item in body["items"]] == ["first-hit@example.com"]


def test_search_by_invitee_email_is_case_insensitive(wallet_engine, client, auth_headers):
    promoter = insert_user(wallet_engine, email="promoter-case@example.com")
    invitee = insert_user(wallet_engine, email="Mixed-Case@Example.com")
    insert_invite(wallet_engine, promoter, invitee)

    body = client.get(
        "/admin/api/invites",
        params={"invitee_user_id": "mixed-case@example.com"},
        headers=auth_headers,
    ).json()

    assert body["total"] == 1
    assert body["items"][0]["invitee_user_id"] == invitee


def test_decorate_queries_both_columns_in_one_batch(wallet_engine, monkeypatch):
    promoter = insert_user(wallet_engine, email="promoter-batch@example.com")
    first = insert_user(wallet_engine, email="batch-first@example.com")
    second = insert_user(wallet_engine, email="batch-second@example.com")
    insert_invite(wallet_engine, promoter, first)
    insert_invite(wallet_engine, promoter, second)

    real = billing_store.user_emails
    calls = []

    def spy(user_ids, engine=None):
        calls.append([str(item) for item in user_ids])
        return real(user_ids, engine=engine)

    monkeypatch.setattr(billing_store, "user_emails", spy)

    rows = wallet_store.fetch_all(f"SELECT * FROM {invite_store.TABLE}", {}, engine=wallet_engine)
    items = invite_store._decorate(rows, engine=wallet_engine)

    assert len(calls) == 1
    assert len(calls[0]) == 2 * len(rows)
    assert {item["invitee_email"] for item in items} == {"batch-first@example.com", "batch-second@example.com"}


def test_missing_invitee_row_keeps_email_empty(wallet_engine, client, auth_headers):
    promoter = insert_user(wallet_engine, email="promoter-ghost@example.com")
    insert_invite(wallet_engine, promoter, "U-GHOST-0001")

    body = client.get("/admin/api/invites", headers=auth_headers).json()

    item = body["items"][0]
    assert item["invitee_email"] == ""
    assert item["invitee_user_id"] == "U-GHOST-0001"
