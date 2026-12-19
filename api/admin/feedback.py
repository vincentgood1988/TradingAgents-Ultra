"""运营端反馈留言：列表、详情与回复。

用户端提交与读取仍在 ``/v1/feedbacks``；这里只补运营端缺的那一半。
权限一律走 ``require_admin``：所有运营账号可见，不新增权限点。
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, Field, field_validator

from admin import store
from admin.accounts import AdminAccount
from api.admin import support
from api.admin.deps import require_admin

router = APIRouter(tags=["admin-feedback"])

TABLE = "feedbacks"
COLUMNS = "id, user_id, user_email, subject, content, admin_reply, replied_at, is_read, created_at, updated_at"

STATUS_ALL = ""
STATUS_UNREAD = "unread"
STATUS_REPLIED = "replied"
STATUS_VALUES = (STATUS_ALL, STATUS_UNREAD, STATUS_REPLIED)

REPLY_ACTION = "admin.feedback.reply"

FEEDBACK_NOT_FOUND = "留言不存在或已被删除"


class FeedbackReplyRequest(BaseModel):
    content: str = Field(..., min_length=1, max_length=5000)

    @field_validator("content")
    @classmethod
    def _not_blank(cls, value: str) -> str:
        text = value.strip()
        if not text:
            raise ValueError("回复内容不能为空")
        return text


def _iso(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def _item(row: Dict[str, Any]) -> Dict[str, Any]:
    """库行 → 接口项：时间统一 ISO 串，``is_read`` 统一布尔。"""
    return {
        "id": str(row.get("id") or ""),
        "user_id": str(row.get("user_id") or ""),
        "user_email": str(row.get("user_email") or ""),
        "subject": str(row.get("subject") or ""),
        "content": str(row.get("content") or ""),
        "admin_reply": row.get("admin_reply"),
        "replied_at": _iso(row.get("replied_at")),
        "is_read": bool(row.get("is_read")),
        "created_at": _iso(row.get("created_at")),
        "updated_at": _iso(row.get("updated_at")),
    }


def _where(status_value: Optional[str]) -> str:
    text = str(status_value or "").strip().lower()
    if text in (STATUS_ALL, "all"):
        return ""
    if text == STATUS_UNREAD:
        return " WHERE admin_reply IS NULL"
    if text == STATUS_REPLIED:
        return " WHERE admin_reply IS NOT NULL"
    raise HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail="状态筛选只能是：全部 / 未回复 / 已回复",
    )


def _unread_total() -> int:
    row = store.fetch_one(f"SELECT COUNT(*) AS n FROM {TABLE} WHERE admin_reply IS NULL")
    return int((row or {}).get("n") or 0)


def _total(where: str) -> int:
    row = store.fetch_one(f"SELECT COUNT(*) AS n FROM {TABLE}{where}")
    return int((row or {}).get("n") or 0)


def list_page(status_value: Optional[str], page: int, page_size: int) -> Dict[str, Any]:
    where = _where(status_value)
    total = _total(where)
    rows = store.fetch_all(
        f"SELECT {COLUMNS} FROM {TABLE}{where} ORDER BY created_at DESC, id DESC LIMIT :limit OFFSET :offset",
        {"limit": page_size, "offset": (page - 1) * page_size},
    )
    pages = (total + page_size - 1) // page_size if page_size else 0
    return {
        "items": [_item(row) for row in rows],
        "total": total,
        "page": page,
        "page_size": page_size,
        "pages": pages,
        "unread": _unread_total(),
    }


def get_one(feedback_id: str) -> Dict[str, Any]:
    row = store.fetch_one(f"SELECT {COLUMNS} FROM {TABLE} WHERE id = :id", {"id": feedback_id})
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=FEEDBACK_NOT_FOUND)
    return _item(row)


def reply(feedback_id: str, content: str) -> Dict[str, Any]:
    """写入回复并把 ``is_read`` 置 0：用户端据此出现「新回复」角标。"""
    current = get_one(feedback_id)
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    store.execute(
        f"UPDATE {TABLE} SET admin_reply = :reply, replied_at = :now, is_read = 0, updated_at = :now "
        "WHERE id = :id",
        {"reply": content, "now": now, "id": feedback_id},
    )
    updated = get_one(feedback_id)
    updated["previous_reply"] = current.get("admin_reply")
    return updated


@router.get("/feedbacks/unread-count")
def feedback_unread_count(current: AdminAccount = Depends(require_admin)) -> Dict[str, Any]:
    """顶栏铃铛角标：未回复（``admin_reply IS NULL``）的留言总数。"""
    return {"unread": _unread_total(), **support.viewer_payload(current)}


@router.get("/feedbacks")
def list_feedbacks(
    status_value: Optional[str] = Query(default=None, alias="status"),
    page: int = Query(default=1),
    page_size: int = Query(default=20),
    current: AdminAccount = Depends(require_admin),
) -> Dict[str, Any]:
    """全部留言的分页列表；``status`` 取 ``unread`` / ``replied`` / 空（全部）。"""
    current_page, size = support.page_args(page, page_size)
    body = list_page(status_value, current_page, size)
    body.update(support.viewer_payload(current))
    return body


@router.get("/feedbacks/{feedback_id}")
def feedback_detail(feedback_id: str, current: AdminAccount = Depends(require_admin)) -> Dict[str, Any]:
    return {"feedback": get_one(feedback_id), **support.viewer_payload(current)}


@router.post("/feedbacks/{feedback_id}/reply")
def reply_feedback(
    feedback_id: str,
    payload: FeedbackReplyRequest,
    request: Request,
    current: AdminAccount = Depends(require_admin),
) -> Dict[str, Any]:
    before = get_one(feedback_id)
    updated = reply(feedback_id, payload.content)
    support.audit(
        current,
        REPLY_ACTION,
        target=feedback_id,
        request=request,
        before={"admin_reply": before.get("admin_reply")},
        after={"admin_reply": updated.get("admin_reply")},
    )
    updated.pop("previous_reply", None)
    return {"ok": True, "message": "回复已发送", "feedback": updated, **support.viewer_payload(current)}


__all__ = ["router"]
