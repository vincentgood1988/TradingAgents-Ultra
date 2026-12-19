"""运营端反馈留言：列表分页与状态筛选、详情、回复落库、未回复角标与鉴权。

用户端提交链路仍在 ``/v1/feedbacks``；本文件只验运营端补上的那一半。
"""

from __future__ import annotations

from types import SimpleNamespace
from uuid import uuid4

from sqlalchemy import text

from admin_account_fixture import insert_row
from api.services import auth_service
from admin_billing_fixture import (  # noqa: F401 - 夹具在同名模块里复用
    SUPER_EMAIL,
    auth_headers,
    billing_engine,
    client,
    grant_permissions,
    super_account,
)

DAY = "2026-11-{:02d} 10:00:00"


def seed(engine, *, day: int, admin_reply=None, replied_at=None, is_read=0, subject=None):
    row = {
        "id": str(uuid4()),
        "user_id": str(uuid4()),
        "user_email": "user@example.com",
        "subject": subject or f"留言 {day}",
        "content": f"内容 {day}",
        "admin_reply": admin_reply,
        "replied_at": replied_at,
        "is_read": is_read,
        "created_at": DAY.format(day),
        "updated_at": DAY.format(day),
    }
    insert_row(engine, "feedbacks", row)
    return row["id"]


def row_of(engine, feedback_id):
    with engine.begin() as conn:
        return conn.execute(
            text(
                "SELECT admin_reply, replied_at, is_read FROM feedbacks WHERE id = :id"
            ),
            {"id": feedback_id},
        ).mappings().first()


# ── 一、列表：分页与状态筛选 ─────────────────────────────────

def test_list_paginates_and_filters_by_status(client, auth_headers, billing_engine):
    newest = seed(billing_engine, day=25)
    seed(billing_engine, day=24, admin_reply="已回复", replied_at=DAY.format(24), is_read=1)
    seed(billing_engine, day=23)
    seed(billing_engine, day=22, admin_reply="已回复", replied_at=DAY.format(22), is_read=0)
    oldest = seed(billing_engine, day=21)

    first = client.get("/admin/api/feedbacks?page=1&page_size=2", headers=auth_headers)
    assert first.status_code == 200
    body = first.json()
    assert (body["total"], body["pages"], body["page"], body["page_size"]) == (5, 3, 1, 2)
    assert len(body["items"]) == 2
    assert body["items"][0]["id"] == newest
    assert body["unread"] == 3

    second = client.get("/admin/api/feedbacks?page=3&page_size=2", headers=auth_headers).json()
    assert len(second["items"]) == 1
    assert second["items"][0]["id"] == oldest

    unread = client.get("/admin/api/feedbacks?status=unread", headers=auth_headers).json()
    assert unread["total"] == 3
    assert all(item["admin_reply"] is None for item in unread["items"])

    replied = client.get("/admin/api/feedbacks?status=replied", headers=auth_headers).json()
    assert replied["total"] == 2
    assert all(item["admin_reply"] for item in replied["items"])


def test_list_rejects_an_unknown_status(client, auth_headers, billing_engine):
    response = client.get("/admin/api/feedbacks?status=bogus", headers=auth_headers)
    assert response.status_code == 400


# ── 二、详情：按 id 取单条 ───────────────────────────────────

def test_detail_returns_one_feedback_and_404_for_unknown(client, auth_headers, billing_engine):
    feedback_id = seed(billing_engine, day=12, subject="导出失败")

    response = client.get(f"/admin/api/feedbacks/{feedback_id}", headers=auth_headers)
    assert response.status_code == 200
    assert response.json()["feedback"]["subject"] == "导出失败"

    missing = client.get("/admin/api/feedbacks/not-there", headers=auth_headers)
    assert missing.status_code == 404


# ── 三、回复：落库、时间与未读标记 ───────────────────────────

def test_reply_writes_admin_reply_and_replied_at_and_clears_read_flag(client, auth_headers, billing_engine):
    feedback_id = seed(billing_engine, day=18, admin_reply="旧回复", replied_at=DAY.format(18), is_read=1)

    response = client.post(
        f"/admin/api/feedbacks/{feedback_id}/reply",
        json={"content": "  已收到，正在处理  "},
        headers=auth_headers,
    )
    assert response.status_code == 200
    item = response.json()["feedback"]
    assert item["admin_reply"] == "已收到，正在处理"
    assert item["replied_at"]
    assert item["is_read"] is False

    stored = row_of(billing_engine, feedback_id)
    assert stored["admin_reply"] == "已收到，正在处理"
    assert stored["replied_at"] is not None
    assert int(stored["is_read"]) == 0


def test_reply_rejects_an_empty_body(client, auth_headers, billing_engine):
    feedback_id = seed(billing_engine, day=17)
    response = client.post(
        f"/admin/api/feedbacks/{feedback_id}/reply",
        json={"content": "   "},
        headers=auth_headers,
    )
    assert response.status_code == 422
    assert row_of(billing_engine, feedback_id)["admin_reply"] is None


# ── 四、角标：未回复数 ───────────────────────────────────────

def test_unread_count_matches_unreplied_feedbacks(client, auth_headers, billing_engine):
    seed(billing_engine, day=11)
    seed(billing_engine, day=10)
    seed(billing_engine, day=9, admin_reply="已回复", replied_at=DAY.format(9), is_read=1)

    body = client.get("/admin/api/feedbacks/unread-count", headers=auth_headers).json()
    assert body["unread"] == 2


# ── 五、鉴权：非运营账号被拒，运营账号无权限点也能看 ──────────

def test_anonymous_and_user_audience_are_rejected(client, billing_engine):
    assert client.get("/admin/api/feedbacks").status_code == 401
    feedback_id = seed(billing_engine, day=8)
    assert client.post(
        f"/admin/api/feedbacks/{feedback_id}/reply", json={"content": "x"}
    ).status_code == 401

    user = SimpleNamespace(id="user-1", email="user@example.com", token_version=0)
    user_token = auth_service.create_access_token(user, token_version=0)
    response = client.get(
        "/admin/api/feedbacks", headers={"Authorization": f"Bearer {user_token}"}
    )
    assert response.status_code == 401


def test_operator_without_any_permission_point_can_read(client, auth_headers, billing_engine):
    """L3：所有运营账号可见，不新增权限点；空权限点的运营角色照样 200。"""
    seed(billing_engine, day=7)
    grant_permissions(billing_engine, "[]")

    assert client.get("/admin/api/feedbacks", headers=auth_headers).status_code == 200
    assert client.get("/admin/api/feedbacks/unread-count", headers=auth_headers).status_code == 200
