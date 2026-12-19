"""用户端订阅、邀请佣金、钱包与实名端点（前缀 ``/v1/billing``）。

权限一律是**当前登录用户**：所有取数只用 ``current_user.id`` 过滤，接口不接受任何
``user_id`` / ``email`` 入参，因此 A 用户拿不到 B 用户的任何读数。

四条口径：

1. **金额只传分**：响应里所有金额字段叫 ``*_cents``，界面自己 ÷100 显示两位小数；
   本层不做「元」字符串，避免前后端两套舍入。
2. **复用运营端读写层**：钱包、邀请、实名、订阅四块直接引用 ``admin`` 下的 store
   （``wallet_store`` / ``invite_store`` / ``realname_store`` / ``subscription_store`` /
   ``plan_store`` / ``order_store`` / ``withdraw_store``），本文件不复制第二份业务逻辑，
   只做「按当前用户取数 + 组装响应」。
3. **实名加密与去重**：姓名与身份证的加密、HMAC 索引与唯一约束全部由
   ``realname_store.create`` 负责（``auth_service.encrypt_secret`` + ``uk_realname_hmac``），
   本层不碰密钥。
4. **到期禁用的判定只有一处**：``subscription_gate``。本层只把它的结果放进响应。
"""

from __future__ import annotations

from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field

from admin import (
    billing_store,
    channel_store,
    commission_store,
    invite_store,
    order_store,
    plan_store,
    realname_store,
    subscription_store,
    wallet_store,
    withdraw_store,
)
from admin.billing_store import InvalidPayload, NotFound
from fusion import db as fusion_db
from fusion.config import registry

from . import pay_gateway, subscription_gate
from .deps import require_user

router = APIRouter(prefix="/v1/billing", tags=["user-billing"])

#: 用户端列表默认每页条数（与运营端一致）。
DEFAULT_PAGE_SIZE = 20
MAX_PAGE_SIZE = 200

NO_SUCH_PLAN = "套餐不存在或已下架"
CHANNEL_UNAVAILABLE = "该支付渠道当前不可用"
CARD_REQUIRED = "请先绑定一张收款银行卡，或在下单时填写卡号"
ORDER_CREATED = "下单成功，请按页面提示完成支付"
WITHDRAW_CREATED = "提现申请已提交，金额已冻结，等待审批"
REALNAME_SUBMITTED = "实名资料已提交，等待审核"
REALNAME_EXISTS = "当前账号已有实名记录，无需重复提交"

#: 钱包流水的业务类型 → 页面文案（与运营端同一份口径，集中在这里给用户端用）。
KIND_LABELS: Dict[str, str] = {
    wallet_store.KIND_COMMISSION: "推广佣金入账",
    wallet_store.KIND_FREEZE: "提现冻结",
    wallet_store.KIND_PAID: "提现已打款",
    wallet_store.KIND_REFUND: "提现驳回解冻",
    wallet_store.KIND_ADJUST: "余额调整",
}

#: 订单币种：所有渠道统一按人民币记账。
DEFAULT_CURRENCY = "CNY"

#: 站点根地址的配置键：只用于拼接外发链接，未配置时不猜域名。
SITE_URL_KEY = "FUSION_SITE_URL"


class OrderRequest(BaseModel):
    plan_id: str = Field(..., description="套餐 ID")
    channel: Optional[str] = Field(None, description="支付渠道代码，不传取当前可用的第一个")


class CardPayload(BaseModel):
    holder_name: str = Field(..., description="持卡人姓名")
    card_no: str = Field(..., description="银行卡号")
    bank_name: Optional[str] = Field(None, description="开户行")


class WithdrawRequest(BaseModel):
    amount_cents: int = Field(..., description="提现金额，单位分")
    card_id: Optional[str] = Field(None, description="已绑定的银行卡 ID")
    card: Optional[CardPayload] = Field(None, description="未绑定银行卡时随本次申请提交卡信息")


class RealnameRequest(BaseModel):
    real_name: str = Field(..., description="真实姓名")
    id_card_no: str = Field(..., description="身份证号")


def guarded(call: Callable[[], Any]) -> Any:
    """把读写层的「行不存在 / 入参不合法」收成 404 / 400，其它异常照旧抛。"""
    try:
        return call()
    except NotFound as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except InvalidPayload as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


def page_args(page: int, page_size: int) -> tuple:
    current = max(1, int(page or 1))
    return current, max(1, min(MAX_PAGE_SIZE, int(page_size or DEFAULT_PAGE_SIZE)))


def user_id_of(current_user: Any) -> str:
    return str(getattr(current_user, "id", "") or "")


def invite_site_url(engine: Any = None) -> str:
    """站点根地址：取注册表里的 ``FUSION_SITE_URL``；空串表示未配置，不猜域名。"""
    values = registry.resolve(engine if engine is not None else fusion_db.get_engine())
    return str(values.get(SITE_URL_KEY) or "").strip()


def plan_brief(plan: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
    if not plan:
        return {
            "id": None,
            "name": None,
            "price_cents": 0,
            "period_unit": None,
            "period_count": None,
            "period_days": 0,
        }
    return {
        "id": plan.get("id"),
        "name": plan.get("name"),
        "price_cents": int(plan.get("price_cents") or 0),
        "period_unit": plan.get("period_unit"),
        "period_count": int(plan.get("period_count") or 0),
        "period_days": int(plan.get("period_days") or 0),
    }


def subscription_payload(user_id: str) -> Dict[str, Any]:
    """我的订阅：状态、到期时间、当前档位与能力开关（判定全部取自 subscription_gate）。"""
    summary = subscription_gate.subscription_summary(user_id)
    plan = None
    plan_id = str(summary.get("plan_id") or "")
    if plan_id:
        plan = subscription_store.plan_map([plan_id]).get(plan_id)
    summary["plan"] = plan_brief(plan)
    summary["plan_name"] = summary["plan"]["name"]
    locked = subscription_gate.subscription_locked(user_id)
    summary["locked"] = locked
    summary["capabilities"] = subscription_gate.capability_payload(locked)
    return summary


def enabled_plans() -> Dict[str, Any]:
    items = [item for item in plan_store.list_plans()["items"] if item.get("enabled")]
    return {"items": items, "total": len(items)}


def first_available_channel() -> Optional[str]:
    """可下单渠道：启用且凭据齐备的第一个；没有则退回人工核销（它不需要凭据）。"""
    for item in channel_store.list_channels()["items"]:
        if item.get("enabled") and item.get("configured"):
            return str(item.get("code"))
    manual = channel_store.describe(channel_store.CODE_MANUAL)
    return channel_store.CODE_MANUAL if manual.get("enabled") else None


def resolve_channel(code: Optional[str]) -> Dict[str, Any]:
    chosen = str(code or "").strip() or first_available_channel()
    if not chosen:
        raise InvalidPayload(CHANNEL_UNAVAILABLE)
    channel = guarded(lambda: channel_store.get_channel(chosen))
    if not channel.get("enabled") or not channel.get("configured"):
        raise InvalidPayload(CHANNEL_UNAVAILABLE)
    return channel


def payment_hint(channel: Dict[str, Any]) -> str:
    """支付指引：能给跳转链接的渠道走链接，其余渠道给「去哪儿付、怎么确认」的说明。"""
    if channel.get("code") == channel_store.CODE_MANUAL:
        return "请联系运营人工核销，到账后订阅自动开通"
    return "请在订单有效期内按渠道指引完成支付，到账后订阅自动开通"


def pay_url_for(code: str, plan: Mapping[str, Any], row: Mapping[str, Any]) -> Optional[str]:
    """拼装渠道支付链接；凭据不全或该渠道需联网下单时返回 ``None``，绝不阻断下单。"""
    order = {
        "trade_id": row.get("trade_id"),
        "amount_cents": row.get("amount_cents"),
        "plan_name": plan.get("name"),
        "expires_at": row.get("expires_at"),
    }
    try:
        credentials = channel_store.plain_credentials(code)
    except (NotFound, InvalidPayload):
        return None
    return pay_gateway.build_pay_url(code, order, credentials)


def create_order(user_id: str, payload: OrderRequest) -> Dict[str, Any]:
    plan = guarded(lambda: plan_store.get_plan(payload.plan_id))
    if not plan.get("enabled"):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=NO_SUCH_PLAN)
    channel = resolve_channel(payload.channel)
    code = str(channel["code"])
    trade_id = order_store.new_trade_id(code)
    order_id = f"ORD-{uuid4().hex[:12].upper()}"
    created_at = fusion_db.now_iso()
    row = {
        "id": order_id,
        "trade_id": trade_id,
        "user_id": user_id,
        "plan_id": str(plan["id"]),
        "channel_code": code,
        "channel_txn_id": None,
        "amount_cents": int(plan.get("price_cents") or 0),
        "currency": DEFAULT_CURRENCY,
        "status": order_store.STATUS_PENDING,
        "expires_at": order_store.expires_at_for(created_at),
        "paid_at": None,
        "refunded_at": None,
        "raw_payload": None,
        "created_at": created_at,
    }
    billing_store.insert(billing_store.TABLE_ORDERS, row)
    return {
        "ok": True,
        "message": ORDER_CREATED,
        "order": {
            "id": order_id,
            "trade_id": trade_id,
            "plan_id": str(plan["id"]),
            "plan_name": plan.get("name"),
            "amount_cents": row["amount_cents"],
            "currency": row["currency"],
            "status": row["status"],
            "status_label": order_store.STATUS_LABELS.get(row["status"], row["status"]),
            "expires_at": row["expires_at"],
            "created_at": row["created_at"],
        },
        "payment": {
            "trade_id": trade_id,
            "channel_code": code,
            "channel_name": channel.get("name"),
            "amount_cents": row["amount_cents"],
            "currency": row["currency"],
            "expires_at": row["expires_at"],
            "pay_url": pay_url_for(code, plan, row),
            "manual": code == channel_store.CODE_MANUAL,
            "hint": payment_hint(channel),
        },
    }


def invite_summary(user_id: str) -> Dict[str, int]:
    """我的邀请汇总：只统计「我推广的人」，不把全站数字带出来。"""
    rows = wallet_store.fetch_all(
        f"SELECT * FROM {invite_store.TABLE} WHERE inviter_user_id = :user_id", {"user_id": user_id}
    )
    trials = invite_store.trial_map([row.get("invitee_user_id") for row in rows])
    counts = {invite_store.STATE_EFFECTIVE: 0, invite_store.STATE_TRIAL: 0, invite_store.STATE_UNPAID: 0}
    for row in rows:
        state = invite_store.state_of(row, trials.get(str(row.get("invitee_user_id")), False))
        counts[state] = counts.get(state, 0) + 1
    return {
        "effective": counts[invite_store.STATE_EFFECTIVE],
        "trial": counts[invite_store.STATE_TRIAL],
        "unpaid": counts[invite_store.STATE_UNPAID],
        "total": len(rows),
    }


#: 档位表下发给用户端的字段：运营内部字段（``updated_by`` / ``settings`` / 提现限额）一个都不带。
TIER_FIELDS: Tuple[str, ...] = ("tier", "min_invitee", "max_invitee", "ratio_percent")


def commission_tiers() -> List[Dict[str, Any]]:
    """档位表：与运营端规则页同源（``commission_store.describe_rules``），只留展示必需字段。"""
    return [
        {name: tier.get(name) for name in TIER_FIELDS}
        for tier in commission_store.describe_rules()["tiers"]
    ]


def commission_summary(user_id: str) -> Dict[str, Any]:
    """我的佣金汇总：档位取自 ``commission_store``，合计走一条只读聚合（精确到分）。"""
    profile = commission_store.profile(user_id)
    tier = commission_store.tier_for(profile["effective_invitee"])
    rows = wallet_store.fetch_all(
        f"SELECT status, COUNT(*) AS hits, COALESCE(SUM(amount_cents), 0) AS amount "
        f"FROM {commission_store.TABLE} WHERE inviter_user_id = :user_id GROUP BY status",
        {"user_id": user_id},
    )
    totals = {str(row.get("status")): (int(row.get("hits") or 0), int(row.get("amount") or 0)) for row in rows}
    settled = totals.get(commission_store.STATUS_SETTLED, (0, 0))
    frozen = totals.get(commission_store.STATUS_FROZEN, (0, 0))
    pending = totals.get(commission_store.STATUS_PENDING, (0, 0))
    revoked = totals.get(commission_store.STATUS_REVOKED, (0, 0))
    return {
        "tier": int(tier.get("tier") or 0),
        "ratio_bp": int(tier.get("ratio_bp") or 0),
        "ratio_percent": commission_store.ratio_percent(tier.get("ratio_bp")),
        "tiers": commission_tiers(),
        "effective_invitee": int(profile["effective_invitee"]),
        "locked_tier": int(profile["locked_tier"]),
        "settled_cents": settled[1],
        "frozen_cents": frozen[1],
        "pending_cents": pending[1],
        "revoked_cents": revoked[1],
        "total_cents": settled[1] + frozen[1] + pending[1],
        "records": sum(item[0] for item in totals.values()),
    }


@router.get("/subscription")
def my_subscription(current_user: Any = Depends(require_user)) -> Dict[str, Any]:
    """我的订阅状态：总档位、到期时间、是否过期与能力开关。"""
    return subscription_payload(user_id_of(current_user))


@router.get("/plans")
def list_enabled_plans(current_user: Any = Depends(require_user)) -> Dict[str, Any]:
    """可购套餐：只返回 ``enabled=1`` 的档位。"""
    return enabled_plans()


@router.post("/subscription/order")
def place_order(payload: OrderRequest, current_user: Any = Depends(require_user)) -> Dict[str, Any]:
    """下单：落一条 ``payment_order`` 并返回支付信息。"""
    return create_order(user_id_of(current_user), payload)


@router.get("/invite")
def my_invites(
    page: int = Query(1, ge=1),
    page_size: int = Query(DEFAULT_PAGE_SIZE),
    current_user: Any = Depends(require_user),
) -> Dict[str, Any]:
    """我的邀请关系与佣金汇总。"""
    user_id = user_id_of(current_user)
    current, size = page_args(page, page_size)
    result = guarded(lambda: invite_store.list_invites({"inviter": user_id}, current, size))
    code = guarded(lambda: invite_store.ensure_code(user_id))
    site = invite_site_url()
    return {
        "items": result["items"],
        "total": result["total"],
        "page": result["page"],
        "page_size": result["page_size"],
        "pages": result["pages"],
        "summary": invite_summary(user_id),
        "commission": commission_summary(user_id),
        "invite_code": code,
        "invite_url": f"{str(site).rstrip('/')}/login?invite={code}" if site and code else None,
    }


#: 银行卡出现在接口响应里的字段：只有尾号与脱敏户名，密文列一列都不在里面。
CARD_FIELDS: Tuple[str, ...] = ("id", "card_tail", "card_display", "holder_masked", "bank_name", "created_at")


def card_view(card_id: str) -> Optional[Dict[str, Any]]:
    try:
        found = wallet_store.card(card_id)
    except NotFound:
        return None
    return {name: found.get(name) for name in CARD_FIELDS}


def my_cards(user_id: str) -> List[Dict[str, Any]]:
    rows = wallet_store.fetch_all(
        f"SELECT id FROM {wallet_store.TABLE_CARDS} WHERE user_id = :user_id ORDER BY created_at DESC",
        {"user_id": user_id},
    )
    items = [card_view(str(row["id"])) for row in rows]
    return [item for item in items if item is not None]


@router.get("/wallet")
def my_wallet(current_user: Any = Depends(require_user)) -> Dict[str, Any]:
    """我的钱包：余额、冻结、提现限额与已绑定银行卡。"""
    user_id = user_id_of(current_user)
    account = guarded(lambda: wallet_store.account(user_id))
    realname = realname_store.get_by_user(user_id)
    status_value = str((realname or {}).get("status") or "")
    return {
        "balance_cents": account["balance_cents"],
        "frozen_cents": account["frozen_cents"],
        "total_cents": account["total_cents"],
        "updated_at": account.get("updated_at"),
        "limits": wallet_store.amount_limits(),
        "cards": my_cards(user_id),
        "realname": {
            "status": status_value or "none",
            "status_label": wallet_store.REALNAME_LABELS.get(status_value, wallet_store.REALNAME_MISSING),
        },
    }


@router.get("/wallet/ledger")
def my_ledger(
    page: int = Query(1, ge=1),
    page_size: int = Query(DEFAULT_PAGE_SIZE),
    current_user: Any = Depends(require_user),
) -> Dict[str, Any]:
    """我的钱包流水（分页）。"""
    user_id = user_id_of(current_user)
    current, size = page_args(page, page_size)
    result = guarded(
        lambda: wallet_store.paged(
            table=wallet_store.TABLE_LEDGER,
            condition="user_id = :user_id",
            params={"user_id": user_id},
            order_by="created_at DESC, id DESC",
            page=current,
            page_size=size,
        )
    )
    result["items"] = [
        {**row, "kind_label": KIND_LABELS.get(str(row.get("kind")), str(row.get("kind") or ""))}
        for row in result["items"]
    ]
    return result


def resolve_card(user_id: str, payload: WithdrawRequest) -> str:
    """取本次提现用的银行卡：已绑定的直接用，未绑定的当场绑一张（加密由 store 负责）。"""
    if payload.card_id:
        return str(payload.card_id)
    if payload.card is not None:
        card = guarded(
            lambda: wallet_store.add_card(
                user_id=user_id,
                holder_name=payload.card.holder_name,
                card_no=payload.card.card_no,
                bank_name=payload.card.bank_name,
            )
        )
        return str(card["id"])
    raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=CARD_REQUIRED)


@router.post("/withdraw")
def submit_withdraw(payload: WithdrawRequest, current_user: Any = Depends(require_user)) -> Dict[str, Any]:
    """提交提现申请：金额从可用余额挪到冻结，受理后落一条待审批单。"""
    user_id = user_id_of(current_user)
    limits = wallet_store.amount_limits()
    amount = int(payload.amount_cents or 0)
    if amount < limits["min_cents"]:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"单笔提现不能低于 {limits['min_cents']} 分",
        )
    if amount > limits["max_cents"]:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"单笔提现不能超过 {limits['max_cents']} 分",
        )
    card_id = resolve_card(user_id, payload)
    item = guarded(
        lambda: withdraw_store.create_request(user_id=user_id, amount_cents=amount, card_id=card_id)
    )
    return {"ok": True, "message": WITHDRAW_CREATED, "withdraw": item}


@router.get("/withdraw")
def my_withdrawals(
    page: int = Query(1, ge=1),
    page_size: int = Query(DEFAULT_PAGE_SIZE),
    current_user: Any = Depends(require_user),
) -> Dict[str, Any]:
    """我的提现记录（分页）：只按当前用户过滤。"""
    current, size = page_args(page, page_size)
    result = guarded(
        lambda: withdraw_store.list_requests({"user_id": user_id_of(current_user)}, current, size)
    )
    result.pop("summary", None)
    return result


def realname_payload(user_id: str) -> Dict[str, Any]:
    row = realname_store.get_by_user(user_id)
    if row is None:
        return {
            "status": "none",
            "status_label": wallet_store.REALNAME_MISSING,
            "name_masked": "",
            "id_card_masked": "",
            "reject_reason": None,
            "submitted_at": None,
            "reviewed_at": None,
        }
    public = realname_store.public_row(realname_store.with_plain(row))
    return {
        "status": public["status"],
        "status_label": public["status_label"],
        "name_masked": public["name_masked"],
        "id_card_masked": public["id_card_masked"],
        "reject_reason": public.get("reject_reason"),
        "submitted_at": public.get("created_at"),
        "reviewed_at": public.get("reviewed_at"),
    }


@router.get("/realname")
def my_realname(current_user: Any = Depends(require_user)) -> Dict[str, Any]:
    """我的实名状态：只有脱敏结果，明文与 HMAC 都不出库。"""
    return realname_payload(user_id_of(current_user))


@router.post("/realname")
def submit_realname(payload: RealnameRequest, current_user: Any = Depends(require_user)) -> Dict[str, Any]:
    """提交实名：加密入库 + HMAC 去重（同一身份证不能实名两个账号）。

    被驳回的申请允许改错重交，覆盖同一行并回到待审核；待审核与已通过仍拒绝重复提交。
    """
    user_id = user_id_of(current_user)
    existing = realname_store.get_by_user(user_id)
    if existing is not None and str(existing.get("status")) != realname_store.STATUS_REJECTED:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=REALNAME_EXISTS)
    submit = realname_store.resubmit if existing is not None else realname_store.create
    saved = guarded(lambda: submit(user_id, payload.real_name, payload.id_card_no))
    return {"ok": True, "message": REALNAME_SUBMITTED, "realname": saved}


__all__ = [
    "CARD_REQUIRED",
    "CHANNEL_UNAVAILABLE",
    "DEFAULT_PAGE_SIZE",
    "KIND_LABELS",
    "MAX_PAGE_SIZE",
    "NO_SUCH_PLAN",
    "ORDER_CREATED",
    "OrderRequest",
    "REALNAME_EXISTS",
    "REALNAME_SUBMITTED",
    "RealnameRequest",
    "WITHDRAW_CREATED",
    "WithdrawRequest",
    "card_view",
    "commission_summary",
    "commission_tiers",
    "create_order",
    "enabled_plans",
    "first_available_channel",
    "guarded",
    "invite_summary",
    "my_cards",
    "page_args",
    "payment_hint",
    "plan_brief",
    "realname_payload",
    "resolve_card",
    "resolve_channel",
    "router",
    "subscription_payload",
    "user_id_of",
]
