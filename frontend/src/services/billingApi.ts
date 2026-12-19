/**
 * 用户端订阅/邀请/钱包/实名接口（`/v1/billing/*`）。
 *
 * 复用 `fusionApi` 的 `callFusionApi`：同一套基址、同一套令牌头、同一套错误上屏口径，
 * 不引第二个 HTTP 客户端。金额字段一律叫 `*_cents`，页面用 `utils/money` 转元显示。
 */
import { callFusionApi } from '@/services/fusionApi'
import type { SubscriptionState } from '@/services/subscription'

export interface PlanItem {
    id: string
    name: string
    period_unit: string
    period_count: number
    period_days: number
    price_cents: number
    enabled: boolean
    description: string | null
}

export interface PlanList {
    items: PlanItem[]
    total: number
}

export interface PaymentInfo {
    trade_id: string
    channel_code: string
    channel_name: string
    amount_cents: number
    currency: string
    pay_url: string | null
    manual: boolean
    hint: string
}

export interface OrderBody {
    ok: boolean
    message: string
    order: {
        id: string
        trade_id: string
        plan_id: string
        plan_name: string | null
        amount_cents: number
        currency: string
        status: string
        status_label: string
        created_at: string
    }
    payment: PaymentInfo
}

export interface InviteRow {
    id: string
    invitee_user_id: string
    invitee_email: string
    bound_at: string
    first_paid_at: string | null
    is_effective: number
    state: string
    state_label: string
}

/** 一档佣金规则：运营端规则页下发的档位表，只有展示字段，不含运营内部字段 */
export interface CommissionTier {
    tier: number
    min_invitee: number
    max_invitee: number | null
    ratio_percent: string
}

export interface CommissionSummary {
    tier: number
    ratio_bp: number
    ratio_percent: string
    /** 档位表与运营端 `commission.rules` 同源，按档位序号从上到下 */
    tiers: CommissionTier[]
    effective_invitee: number
    locked_tier: number
    settled_cents: number
    frozen_cents: number
    pending_cents: number
    revoked_cents: number
    total_cents: number
    records: number
}

export interface InviteBody {
    items: InviteRow[]
    total: number
    page: number
    page_size: number
    pages: number
    summary: { effective: number; trial: number; unpaid: number; total: number }
    commission: CommissionSummary
    /** 我的邀请码；后端幂等生成。用户行缺失的异常情况下后端返回 null，页面按「暂不可用」展示 */
    invite_code: string | null
    /** 后端按 site_url 配置拼好的注册链接；未配置时为 null，前端用当前站点兜底 */
    invite_url: string | null
}

export interface WalletCard {
    id: string
    card_tail: string
    card_display: string
    holder_masked: string
    bank_name: string | null
    created_at: string
}

export interface WalletBody {
    balance_cents: number
    frozen_cents: number
    total_cents: number
    updated_at: string | null
    limits: { min_cents: number; max_cents: number; large_threshold_cents: number }
    cards: WalletCard[]
    realname: { status: string; status_label: string }
}

export interface LedgerRow {
    id: string
    kind: string
    kind_label: string
    amount_cents: number
    balance_after_cents: number
    ref_id: string | null
    remark: string | null
    created_at: string
}

export interface LedgerBody {
    items: LedgerRow[]
    total: number
    page: number
    page_size: number
    pages: number
}

export interface WithdrawRow {
    id: string
    amount_cents: number
    status: string
    status_label: string
    card_display: string | null
    created_at: string
    reviewed_at: string | null
    paid_at: string | null
    reject_reason: string | null
}

export interface WithdrawBody {
    items: WithdrawRow[]
    total: number
    page: number
    page_size: number
    pages: number
}

export interface RealnameBody {
    status: string
    status_label: string
    name_masked: string
    id_card_masked: string
    reject_reason: string | null
    submitted_at: string | null
    reviewed_at: string | null
}

export interface CardInput {
    holder_name: string
    card_no: string
    bank_name?: string
}

export interface WithdrawInput {
    amount_cents: number
    card_id?: string
    card?: CardInput
}

export const billingApi = {
    subscription: () => callFusionApi<SubscriptionState>('/v1/billing/subscription'),
    plans: () => callFusionApi<PlanList>('/v1/billing/plans'),
    order: (planId: string) =>
        callFusionApi<OrderBody>('/v1/billing/subscription/order', {
            method: 'POST',
            body: JSON.stringify({ plan_id: planId }),
        }),
    invite: (page = 1, pageSize = 20) =>
        callFusionApi<InviteBody>(`/v1/billing/invite?page=${page}&page_size=${pageSize}`),
    wallet: () => callFusionApi<WalletBody>('/v1/billing/wallet'),
    ledger: (page = 1, pageSize = 20) =>
        callFusionApi<LedgerBody>(`/v1/billing/wallet/ledger?page=${page}&page_size=${pageSize}`),
    withdraw: (input: WithdrawInput) =>
        callFusionApi<{ ok: boolean; message: string; withdraw: WithdrawRow }>('/v1/billing/withdraw', {
            method: 'POST',
            body: JSON.stringify(input),
        }),
    withdrawals: (page = 1, pageSize = 20) =>
        callFusionApi<WithdrawBody>(`/v1/billing/withdraw?page=${page}&page_size=${pageSize}`),
    realname: () => callFusionApi<RealnameBody>('/v1/billing/realname'),
    submitRealname: (realName: string, idCardNo: string) =>
        callFusionApi<{ ok: boolean; message: string }>('/v1/billing/realname', {
            method: 'POST',
            body: JSON.stringify({ real_name: realName, id_card_no: idCardNo }),
        }),
}
