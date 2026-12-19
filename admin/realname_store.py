"""实名认证：加密入库、HMAC 去重、脱敏展示与审核。

姓名与身份证号用 ``auth_service.encrypt_secret`` 加密入库；身份证号另存一份
HMAC 索引（密钥从 ``TA_APP_SECRET_KEY`` 派生，标准库 ``hmac`` + ``hashlib``），
用于「同一个身份证不能绑两个账号」的去重判定，且不可逆。明文只留尾号 4 位供列表展示。
对外只给脱敏结果，解密只发生在详情端点里，并由端点写审计。
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import re
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Mapping, Optional

from sqlalchemy.exc import IntegrityError

from admin import realname_schema
from admin.billing_store import InvalidPayload, NotFound

logger = logging.getLogger(__name__)

TABLE = "realname_verification"
ID_PREFIX = "RN"

STATUS_PENDING = "pending"
STATUS_APPROVED = "approved"
STATUS_REJECTED = "rejected"
STATUSES = (STATUS_PENDING, STATUS_APPROVED, STATUS_REJECTED)
STATUS_LABELS = {
    STATUS_PENDING: "待审核",
    STATUS_APPROVED: "已通过",
    STATUS_REJECTED: "已驳回",
}

#: HMAC 派生用的命名空间：同一把应用密钥为不同用途派生不同索引键。
HMAC_NAMESPACE = "realname-id-card"

INDEX_USER = "uk_realname_user"
INDEX_HMAC = "uk_realname_hmac"

NAME_MIN = 2
NAME_MAX = 32
ID_CARD_LENGTHS = (15, 18)

MASK = "****"


class DuplicateUser(InvalidPayload):
    """该用户已有实名记录。"""


class DuplicateIdCard(InvalidPayload):
    """该身份证号已绑定其他账号。"""


class AlreadyReviewed(InvalidPayload):
    """已审核过的申请不能再审。"""


def stamp() -> str:
    return datetime.now(timezone.utc).isoformat()


def normalize_name(value: Any) -> str:
    text = re.sub(r"\s+", "", str(value or ""))
    if not NAME_MIN <= len(text) <= NAME_MAX:
        raise InvalidPayload(f"姓名长度需在 {NAME_MIN}~{NAME_MAX} 个字符之间")
    return text


def normalize_id_card(value: Any) -> str:
    text = re.sub(r"\s+", "", str(value or "")).upper()
    if len(text) not in ID_CARD_LENGTHS or not re.fullmatch(r"[0-9]+X?", text):
        raise InvalidPayload("身份证号需为 15 位或 18 位数字（18 位末位可为 X）")
    return text


def hmac_key() -> bytes:
    """从应用签名密钥派生 HMAC 键：不引入新密钥来源，也不把密钥写进代码。"""
    from api.services import auth_service

    material = f"{HMAC_NAMESPACE}|{auth_service.app_secret_key()}".encode("utf-8")
    return hashlib.sha256(material).digest()


def id_card_hmac(id_card_no: str) -> str:
    return hmac.new(hmac_key(), normalize_id_card(id_card_no).encode("utf-8"), hashlib.sha256).hexdigest()


def mask_name(name: Any) -> str:
    """保留首字，其余替换为 ``*``：「张三丰」→「张**」。"""
    text = re.sub(r"\s+", "", str(name or ""))
    if not text:
        return ""
    return text[0] + "*" * max(1, len(text) - 1)


def mask_id_card(tail: Any) -> str:
    """列表口径：只给尾号，前段一律掩码。"""
    text = re.sub(r"\D", "", str(tail or ""))
    return f"**** **** **** {text}" if text else ""


def id_card_tail(id_card_no: str) -> str:
    return normalize_id_card(id_card_no)[-4:]


def new_id(moment: Optional[datetime] = None) -> str:
    day = (moment or datetime.now(timezone.utc)).strftime("%Y%m%d")
    return f"{ID_PREFIX}-{day}-{uuid.uuid4().hex[:6].upper()}"


def status_label(status: Any) -> str:
    return STATUS_LABELS.get(str(status or ""), str(status or ""))


def public_row(row: Mapping[str, Any]) -> Dict[str, Any]:
    """把库里的一行收成对外结构：不含任何密文、HMAC 与完整明文。"""
    tail = str(row.get("id_card_tail") or "")
    return {
        "id": str(row.get("id") or ""),
        "user_id": str(row.get("user_id") or ""),
        "name_masked": mask_name(row.get("real_name_plain") or ""),
        "id_card_tail": tail,
        "id_card_masked": mask_id_card(tail),
        "status": str(row.get("status") or ""),
        "status_label": status_label(row.get("status")),
        "reject_reason": row.get("reject_reason"),
        "reviewer_id": row.get("reviewer_id"),
        "reviewed_at": row.get("reviewed_at"),
        "created_at": row.get("created_at"),
    }


def _decrypt(value: Any) -> str:
    from api.services import auth_service

    return auth_service.decrypt_secret(str(value or "")) or ""


def with_plain(row: Mapping[str, Any]) -> Dict[str, Any]:
    """读库行：补一份进程内明文姓名，供脱敏与详情使用（不落库、不进列表响应）。"""
    plain = dict(row)
    plain["real_name_plain"] = _decrypt(row.get("real_name_enc"))
    return plain


def _fetch(sql: str, params: Optional[Mapping[str, Any]], engine: Any) -> List[Dict[str, Any]]:
    realname_schema.ensure_tables(engine)
    from admin import store

    return store.fetch_all(sql, params, engine=engine)


def _execute(sql: str, params: Optional[Mapping[str, Any]], engine: Any) -> int:
    realname_schema.ensure_tables(engine)
    from admin import store

    return store.execute(sql, params, engine=engine)


def _insert(sql: str, params: Mapping[str, Any], engine: Any) -> None:
    from admin import store

    try:
        _execute(sql, dict(params), engine)
    except IntegrityError as exc:
        raise _conflict(exc) from exc


def _update(sql: str, params: Mapping[str, Any], engine: Any) -> int:
    try:
        return _execute(sql, dict(params), engine)
    except IntegrityError as exc:
        raise _conflict(exc) from exc


def _conflict(exc: Exception) -> InvalidPayload:
    """把唯一索引冲突翻成带说明的入参错误，并指明是哪条约束挡下的。"""
    detail = str(getattr(exc, "orig", exc))
    # 驱动报错里可能只有列名、也可能只有索引名，两者都认，别因为写法不同漏判。
    if INDEX_HMAC in detail or "id_card_no_hmac" in detail:
        return DuplicateIdCard("该身份证号已绑定其他账号，同一证件不能实名两个账号")
    if INDEX_USER in detail or "user_id" in detail:
        return DuplicateUser("该账号已有实名申请，请直接在列表中审核")
    return InvalidPayload("实名记录写入失败，请核对后重试")


def _notify_pending(row: Mapping[str, Any], engine: Any = None) -> None:
    """新申请进入待审核后触发一次运营告警；告警失败不回滚已成功的提交。

    告警去重按「申请行 id + created_at」：一次提交一条告警，审核动作不调用本函数。
    """
    try:
        from api.fusion import operator_alerts

        operator_alerts.trigger_realname_pending(
            submission_id=f"{row.get('id') or ''}:{row.get('created_at') or ''}",
            engine=engine,
        )
    except Exception:  # noqa: BLE001 - 提交成功优先，告警失败只留日志
        logger.warning("实名待审核运营告警触发失败", exc_info=True)


def create(user_id: str, real_name: Any, id_card_no: Any, engine: Any = None) -> Dict[str, Any]:
    """提交一条实名申请：加密入库，HMAC 去重由唯一索引兜底。"""
    from api.services import auth_service

    name = normalize_name(real_name)
    card = normalize_id_card(id_card_no)
    row = {
        "id": new_id(),
        "user_id": str(user_id or "").strip(),
        "real_name_enc": auth_service.encrypt_secret(name),
        "id_card_no_enc": auth_service.encrypt_secret(card),
        "id_card_no_hmac": id_card_hmac(card),
        "id_card_tail": card[-4:],
        "status": STATUS_PENDING,
        "reject_reason": None,
        "reviewer_id": None,
        "reviewed_at": None,
        "created_at": stamp(),
    }
    if not row["user_id"]:
        raise InvalidPayload("用户 ID 不能为空")
    _insert(
        f"INSERT INTO {TABLE} (id, user_id, real_name_enc, id_card_no_enc, id_card_no_hmac, "
        "id_card_tail, status, reject_reason, reviewer_id, reviewed_at, created_at) "
        "VALUES (:id, :user_id, :real_name_enc, :id_card_no_enc, :id_card_no_hmac, :id_card_tail, "
        ":status, :reject_reason, :reviewer_id, :reviewed_at, :created_at)",
        row,
        engine,
    )
    _notify_pending(row, engine)
    return public_row(with_plain(row))


def resubmit(user_id: str, real_name: Any, id_card_no: Any, engine: Any = None) -> Dict[str, Any]:
    """被驳回的申请改错重交：覆盖同一行并回到待审核，驳回痕迹不留到新一轮。"""
    from api.services import auth_service

    row = get_by_user(user_id, engine)
    if row is None:
        raise NotFound("实名申请不存在或已被清理")
    if str(row.get("status")) != STATUS_REJECTED:
        raise DuplicateUser("当前账号已有实名记录，无需重复提交")
    name = normalize_name(real_name)
    card = normalize_id_card(id_card_no)
    changed = _update(
        f"UPDATE {TABLE} SET real_name_enc = :real_name_enc, id_card_no_enc = :id_card_no_enc, "
        "id_card_no_hmac = :id_card_no_hmac, id_card_tail = :id_card_tail, status = :pending, "
        "reject_reason = NULL, reviewer_id = NULL, reviewed_at = NULL, created_at = :created_at "
        "WHERE user_id = :user_id AND status = :rejected",
        {
            "real_name_enc": auth_service.encrypt_secret(name),
            "id_card_no_enc": auth_service.encrypt_secret(card),
            "id_card_no_hmac": id_card_hmac(card),
            "id_card_tail": card[-4:],
            "pending": STATUS_PENDING,
            "rejected": STATUS_REJECTED,
            "created_at": stamp(),
            "user_id": str(user_id or "").strip(),
        },
        engine,
    )
    if not changed:
        raise DuplicateUser("当前账号已有实名记录，无需重复提交")
    updated = get_by_user(user_id, engine)
    if updated is None:
        raise NotFound("实名申请不存在或已被清理")
    _notify_pending(updated, engine)
    return public_row(with_plain(updated))


def get(row_id: str, engine: Any = None) -> Dict[str, Any]:
    rows = _fetch(f"SELECT * FROM {TABLE} WHERE id = :id", {"id": str(row_id)}, engine)
    if not rows:
        raise NotFound("实名申请不存在或已被清理")
    return rows[0]


def get_by_user(user_id: str, engine: Any = None) -> Optional[Dict[str, Any]]:
    rows = _fetch(f"SELECT * FROM {TABLE} WHERE user_id = :user_id", {"user_id": str(user_id)}, engine)
    return rows[0] if rows else None


def reveal(row_id: str, engine: Any = None) -> Dict[str, Any]:
    """详情口径：返回解密后的姓名与身份证号（调用方必须写审计）。"""
    from api.services import auth_service

    row = get(row_id, engine)
    name = _decrypt(row.get("real_name_enc"))
    card = auth_service.decrypt_secret(str(row.get("id_card_no_enc") or "")) or ""
    item = public_row({**row, "real_name_plain": name})
    item.update({"real_name": name, "id_card_no": card})
    return item


def _filters(status: Optional[str], keyword: Optional[str], created_from: Optional[str], created_to: Optional[str]):
    where: List[str] = []
    params: Dict[str, Any] = {}
    if status:
        where.append("status = :status")
        params["status"] = str(status).strip()
    if keyword:
        where.append("(user_id LIKE :keyword OR id LIKE :keyword)")
        params["keyword"] = f"%{str(keyword).strip()}%"
    if created_from:
        where.append("created_at >= :created_from")
        params["created_from"] = str(created_from).strip()
    if created_to:
        where.append("created_at <= :created_to")
        params["created_to"] = str(created_to).strip()
    clause = (" WHERE " + " AND ".join(where)) if where else ""
    return clause, params


def summary(engine: Any = None) -> Dict[str, int]:
    rows = _fetch(f"SELECT status, COUNT(*) AS hits FROM {TABLE} GROUP BY status", None, engine)
    counts = {str(row["status"]): int(row["hits"]) for row in rows}
    body = {status: counts.get(status, 0) for status in STATUSES}
    body["total"] = sum(body.values())
    return body


def pending_snapshot(engine: Any = None) -> Dict[str, Any]:
    """待审核申请的读数：人数 + 最早申请时间；运营告警取数用。"""
    rows = _fetch(
        f"SELECT COUNT(*) AS hits, MIN(created_at) AS earliest FROM {TABLE} WHERE status = :status",
        {"status": STATUS_PENDING},
        engine,
    )
    row = rows[0] if rows else {}
    return {
        "pending_count": int(row.get("hits") or 0),
        "earliest_created_at": row.get("earliest"),
    }


def list_rows(
    *,
    status: Optional[str] = None,
    keyword: Optional[str] = None,
    created_from: Optional[str] = None,
    created_to: Optional[str] = None,
    page: int = 1,
    page_size: int = 20,
    engine: Any = None,
) -> Dict[str, Any]:
    """列表口径：只回脱敏行；姓名在进程内即时脱敏，完整明文不出库、不进响应。"""
    clause, params = _filters(status, keyword, created_from, created_to)
    current = max(1, int(page or 1))
    size = max(1, int(page_size or 20))
    total_rows = _fetch(f"SELECT COUNT(*) AS hits FROM {TABLE}{clause}", params, engine)
    total = int(total_rows[0]["hits"]) if total_rows else 0
    rows = _fetch(
        f"SELECT * FROM {TABLE}{clause} ORDER BY created_at DESC, id DESC "
        "LIMIT :limit OFFSET :offset",
        {**params, "limit": size, "offset": (current - 1) * size},
        engine,
    )
    return {
        "items": [public_row(with_plain(row)) for row in rows],
        "total": total,
        "page": current,
        "page_size": size,
        "pages": (total + size - 1) // size if total else 0,
        "summary": summary(engine),
    }


def _reviewed(row: Mapping[str, Any], reviewer: str, status: str, reason: Optional[str], engine: Any) -> Dict[str, Any]:
    if str(row.get("status")) != STATUS_PENDING:
        raise AlreadyReviewed(f"该申请已是「{status_label(row.get('status'))}」，不能重复审核")
    actor = str(reviewer or "").strip()
    _execute(
        f"UPDATE {TABLE} SET status = :status, reject_reason = :reason, reviewer_id = :reviewer, "
        "reviewed_at = :reviewed_at WHERE id = :id AND status = :pending",
        {
            "status": status,
            "reason": reason,
            "reviewer": actor or None,
            "reviewed_at": stamp(),
            "id": str(row.get("id")),
            "pending": STATUS_PENDING,
        },
        engine,
    )
    return public_row(with_plain(get(str(row.get("id")), engine)))


def approve(row_id: str, reviewer: str, engine: Any = None) -> Dict[str, Any]:
    row = get(row_id, engine)
    return _reviewed(row, reviewer, STATUS_APPROVED, None, engine)


def reject(row_id: str, reviewer: str, reason: Any, engine: Any = None) -> Dict[str, Any]:
    text = str(reason or "").strip()
    if not text:
        raise InvalidPayload("驳回必须填写原因")
    if len(text) > 200:
        raise InvalidPayload("驳回原因最多 200 个字符")
    row = get(row_id, engine)
    return _reviewed(row, reviewer, STATUS_REJECTED, text, engine)


__all__ = [
    "AlreadyReviewed",
    "DuplicateIdCard",
    "DuplicateUser",
    "HMAC_NAMESPACE",
    "INDEX_HMAC",
    "INDEX_USER",
    "STATUSES",
    "STATUS_APPROVED",
    "STATUS_LABELS",
    "STATUS_PENDING",
    "STATUS_REJECTED",
    "TABLE",
    "approve",
    "create",
    "get",
    "get_by_user",
    "id_card_hmac",
    "id_card_tail",
    "list_rows",
    "mask_id_card",
    "mask_name",
    "new_id",
    "normalize_id_card",
    "normalize_name",
    "pending_snapshot",
    "public_row",
    "reject",
    "resubmit",
    "reveal",
    "status_label",
    "stamp",
    "summary",
    "with_plain",
]
