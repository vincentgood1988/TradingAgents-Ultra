import type { ReactNode } from 'react'

import type { AdminOrder, AdminSubscription } from '@/services/adminApi'

import { Kv, ReasonDialog, money } from './adminUi'

/** 订阅撤销与订单退款两个确认弹窗：结构同源，字段各按业务给。 */

export interface ReasonState {
    value: string
    onChange: (value: string) => void
    error: string | null
}

export function RevokeSubscriptionDialog({
    target,
    reason,
    busy,
    onClose,
    onConfirm,
}: {
    target: AdminSubscription | null
    reason: ReasonState
    busy: boolean
    onClose: () => void
    onConfirm: () => void
}) {
    return (
        <ReasonDialog
            show={target !== null}
            title="撤销订阅"
            note="撤销动作不可回滚，如需恢复只能重新授予。"
            reasonLabel="撤销原因（必填）"
            reason={reason.value}
            onReason={reason.onChange}
            error={reason.error}
            busy={busy}
            confirmLabel="确认撤销"
            onClose={onClose}
            onConfirm={onConfirm}
        >
            <p className="small" style={{ marginTop: 0 }}>
                确认撤销 <strong>{target?.email || target?.user_id}</strong> 的「{target?.plan_name || target?.plan_id}{' '}
                <span className="num">{money(target?.plan_price_cents)}</span> 元」订阅吗？撤销后账号立即进入只读状态，剩余天数不退费。
            </p>
        </ReasonDialog>
    )
}

function OrderFacts({ order, channel }: { order: AdminOrder | null; channel: string }) {
    const facts: Array<{ label: string; value: ReactNode }> = [
        { label: '订单号', value: <span className="mono">{order?.trade_id}</span> },
        { label: '用户', value: order?.email || order?.user_id },
        { label: '支付渠道', value: channel },
    ]
    return (
        <>
            {facts.map((fact) => (
                <Kv key={fact.label} label={fact.label}>
                    {fact.value}
                </Kv>
            ))}
        </>
    )
}

export function RefundOrderDialog({
    target,
    channel,
    reason,
    busy,
    onClose,
    onConfirm,
}: {
    target: AdminOrder | null
    channel: string
    reason: ReasonState
    busy: boolean
    onClose: () => void
    onConfirm: () => void
}) {
    return (
        <ReasonDialog
            show={target !== null}
            title="退款确认"
            note="退款将原路退回，到账时间以渠道为准。"
            reasonLabel="退款原因（必填）"
            reason={reason.value}
            onReason={reason.onChange}
            error={reason.error}
            busy={busy}
            confirmLabel="确认退款"
            onClose={onClose}
            onConfirm={onConfirm}
            warn="退款成功后订阅立即撤销并进入只读状态，剩余天数不退不补。该操作会写入操作审计，且不可回滚。"
        >
            <OrderFacts order={target} channel={channel} />
            {['订单金额', '可退金额'].map((label) => (
                <Kv key={label} label={label}>
                    <span className="num">{money(target?.amount_cents)}</span> 元
                </Kv>
            ))}
        </ReasonDialog>
    )
}
