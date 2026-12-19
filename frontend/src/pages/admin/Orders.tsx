import { useEffect, useMemo, useState } from 'react'
import type { ReactNode } from 'react'

import { adminApi, type AdminChannel, type AdminOrder, type AdminOrderList, type AdminOrderQuery } from '@/services/adminApi'

import { RefundOrderDialog } from './adminBillingDialogs'
import type { FilterField } from './adminFilterBar'
import { ExportCsvButton, renderListPage, type ListView } from './adminListPage'
import { ActionButton, AdminModal, ErrorState, Kv, ReasonDialog, money, stamp } from './adminUi'
import type { TableColumn } from './adminTable'
import { useDetailRecord } from './useDetailRecord'
import { useListPage } from './useListPage'
import { csvPayload, todayIso } from './useCsvExport'
import { useWriteAction } from './useWriteAction'

const STATUS_OPTIONS = [
    { value: '', label: '全部状态' },
    { value: 'pending', label: '待支付' },
    { value: 'paid', label: '已支付' },
    { value: 'refunded', label: '已退款' },
    { value: 'expired', label: '已过期' },
    { value: 'failed', label: '已失败' },
]

const STATUS_BADGES: Record<string, string> = {
    paid: 'badge badge-emerald',
    pending: 'badge badge-amber',
    refunded: 'badge badge-slate',
    expired: 'badge badge-slate',
    failed: 'badge badge-rose',
}

const EMPTY_FILTERS = { tradeId: '', email: '', channel: '', status: '', createdFrom: '', createdTo: '' }
const ORDER_CSV_HEADER = ['订单号', '用户', '渠道', '金额（元）', '状态', '创建时间']
const EMPTY_STATE = { title: '没有匹配的订单', message: '调整筛选条件后重新查询。' }

const PAGE = {
    active: 'orders',
    title: '支付订单',
    subtitle: '渠道 · 金额 · 状态 · 退款',
    crumb: '财务 / 支付订单',
    headTitle: '支付订单',
    headDesc: '全渠道支付订单的检索、明细与退款。金额以整数分入账，页面按元展示。',
    cardIcon: 'card',
    cardTitle: '订单列表',
}

/** 订单筛选下拉的白名单：渠道配置清单里可能还有未对用户开放的项，筛选只暴露这三项。 */
const ORDER_CHANNEL_OPTIONS = [
    { value: 'wechatpay', label: '微信支付' },
    { value: 'alipay', label: '支付宝' },
    { value: 'manual', label: '人工核销' },
]

const BASE_FILTERS: FilterField[] = [
    { kind: 'text', key: 'tradeId', label: '订单号', width: 'fw-md', mono: true, placeholder: 'PAY-ALIPAY-20261026...' },
    { kind: 'text', key: 'email', label: '用户（邮箱）', placeholder: 'user***@example.com' },
    { kind: 'select', key: 'channel', label: '渠道', options: [] },
    { kind: 'select', key: 'status', label: '状态', options: STATUS_OPTIONS },
    { kind: 'dateRange', key: 'createdFrom', toKey: 'createdTo', label: '创建时间范围' },
]

/** 卡片右上角对账口径：今日已支付笔数与金额合计。 */
export function summaryHint(list: AdminOrderList | null): string {
    if (!list) return '正在读取…'
    return `今日 ${list.today_count} 笔 · 金额合计 ${money(list.today_cents)} 元`
}

export function orderBadge(status: string) {
    return STATUS_BADGES[status] || 'badge badge-slate'
}

function orderCsvRow(item: AdminOrder, channelLabels: Record<string, string>) {
    return [
        item.trade_id,
        item.email,
        channelLabels[item.channel_code] || item.channel_code,
        money(item.amount_cents),
        item.status_label,
        stamp(item.created_at),
    ]
}

function HeadActions({ busy, onExport }: { busy: boolean; onExport: () => void }) {
    return (
        <>
            <span className="badge badge-slate">金额单位：元</span>
            <ExportCsvButton busy={busy} onExport={onExport} />
        </>
    )
}

function FooterNote() {
    return (
        <div className="admin-alert mt-16">
           
        </div>
    )
}

function OrderDetail({ detail, channel }: { detail: AdminOrder; channel: string }) {
    const facts: Array<{ label: string; value: ReactNode }> = [
        { label: '订单号', value: <span className="mono">{detail.trade_id}</span> },
        { label: '用户', value: detail.email || detail.user_id },
        { label: '套餐', value: detail.plan_name || detail.plan_id || '—' },
        { label: '渠道', value: channel },
        { label: '渠道流水号', value: <span className="mono">{detail.channel_txn_id || '—'}</span> },
        {
            label: '金额',
            value: (
                <>
                    <span className="num">{money(detail.amount_cents)}</span> 元 · {detail.currency}
                </>
            ),
        },
        { label: '状态', value: <span className={orderBadge(detail.status)}>{detail.status_label}</span> },
        { label: '创建时间', value: <span className="mono">{stamp(detail.created_at)}</span> },
        { label: '支付时间', value: <span className="mono">{stamp(detail.paid_at)}</span> },
        { label: '退款时间', value: <span className="mono">{stamp(detail.refunded_at)}</span> },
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

/** 行内操作：详情、退款、人工核销。核销只对 pending 单开放。 */
export function OrderActions({
    row,
    onDetail,
    onRefund,
    onRedeem,
}: {
    row: AdminOrder
    onDetail: () => void
    onRefund: () => void
    onRedeem: () => void
}) {
    return (
        <div className="table-actions">
            <ActionButton icon="eye" tip="详情" onClick={onDetail} />
            <ActionButton icon="refresh" tip="退款" disabled={row.status !== 'paid'} onClick={onRefund} />
            <ActionButton icon="check" tip="人工核销" disabled={row.status !== 'pending'} onClick={onRedeem} />
        </div>
    )
}

/** 核销确认：备注必填，后端按 pending 单校验，非 pending 一律 409。 */
export function RedeemOrderDialog({
    target,
    note,
    busy,
    onClose,
    onConfirm,
}: {
    target: AdminOrder | null
    note: { value: string; onChange: (value: string) => void; error: string | null }
    busy: boolean
    onClose: () => void
    onConfirm: () => void
}) {
    return (
        <ReasonDialog
            show={target !== null}
            title="人工核销"
            note="核对渠道到账后再确认；核销会开通订阅，重复操作不会重复开通。"
            reasonLabel="核销备注（必填）"
            reason={note.value}
            onReason={note.onChange}
            error={note.error}
            busy={busy}
            confirmLabel="确认核销"
            onClose={onClose}
            onConfirm={onConfirm}
            warn="核销后订单状态变为已支付并立即开通订阅，该操作会写入操作审计。"
        >
            <Kv label="订单号">
                <span className="mono">{target?.trade_id || '—'}</span>
            </Kv>
            <Kv label="用户">{target?.email || target?.user_id || '—'}</Kv>
            <Kv label="金额">
                <span className="num">{money(target?.amount_cents)}</span> 元
            </Kv>
        </ReasonDialog>
    )
}

export default function AdminOrders() {
    const [channels, setChannels] = useState<AdminChannel[]>([])
    const [refunding, setRefunding] = useState<AdminOrder | null>(null)
    const [refundReason, setRefundReason] = useState('')
    const [refundError, setRefundError] = useState<string | null>(null)
    const [redeeming, setRedeeming] = useState<AdminOrder | null>(null)
    const [redeemNote, setRedeemNote] = useState('')
    const [redeemError, setRedeemError] = useState<string | null>(null)
    const page = useListPage<typeof EMPTY_FILTERS, AdminOrderList, AdminOrderQuery>(
        (next) => adminApi.listOrders(next),
        EMPTY_FILTERS,
        '订单列表读取失败，请稍后重试',
        (draft) => ({
            trade_id: draft.tradeId,
            email: draft.email,
            channel: draft.channel,
            status: draft.status,
            created_from: draft.createdFrom,
            created_to: draft.createdTo,
        })
    )
    const write = useWriteAction()
    const detail = useDetailRecord((id: string) => adminApi.orderDetail(id), '订单详情读取失败，请稍后重试')
    const { list, csv, load } = page

    useEffect(() => {
        adminApi
            .listChannels()
            .then((payload) => setChannels(payload.items))
            .catch(() => setChannels([]))
    }, [])

    const channelLabels = useMemo(() => {
        const map: Record<string, string> = {}
        channels.forEach((item) => {
            map[item.code] = item.name
        })
        return map
    }, [channels])

    const channelOptions = useMemo(() => [{ value: '', label: '全部渠道' }].concat(ORDER_CHANNEL_OPTIONS), [])

    const rows = useMemo(() => list?.items || [], [list])

    const fields = useMemo(
        () =>
            BASE_FILTERS.map((field) =>
                field.kind === 'select' && field.key === 'channel' ? { ...field, options: channelOptions } : field
            ),
        [channelOptions]
    )

    const columns: Array<TableColumn<AdminOrder>> = [
        { title: '订单号', render: (row) => <span className="mono">{row.trade_id}</span> },
        { title: '用户', render: (row) => row.email || row.user_id },
        { title: '渠道', render: (row) => channelLabels[row.channel_code] || row.channel_code },
        { title: '金额（元）', render: (row) => <span className="num">{money(row.amount_cents)}</span> },
        { title: '状态', render: (row) => <span className={orderBadge(row.status)}>{row.status_label}</span> },
        { title: '创建时间', render: (row) => <span className="mono">{stamp(row.created_at)}</span> },
        {
            title: '操作',
            render: (row) => (
                <OrderActions
                    row={row}
                    onDetail={() => void detail.open(row.id)}
                    onRefund={() => openRefund(row)}
                    onRedeem={() => openRedeem(row)}
                />
            ),
        },
    ]

    const exportCsv = () =>
        csv.run(`orders-${todayIso()}.csv`, ORDER_CSV_HEADER, () =>
            csvPayload(
                () => adminApi.listOrders({ ...page.query, page: 1, page_size: 200 }),
                (item) => orderCsvRow(item, channelLabels)
            )
        )

    function openRefund(row: AdminOrder) {
        setRefunding(row)
        setRefundReason('')
        setRefundError(null)
    }

    const afterRefund = async () => {
        setRefunding(null)
        await load()
    }

    const submitRefund = () => {
        if (!refunding) return
        void write.run('refund', () => adminApi.refundOrder(refunding.id, refundReason.trim()), {
            fallback: '退款没有成功，请稍后重试',
            validate: refundReason.trim() ? null : '请填写退款原因',
            onError: setRefundError,
            onSuccess: afterRefund,
        })
    }

    function openRedeem(row: AdminOrder) {
        setRedeeming(row)
        setRedeemNote('')
        setRedeemError(null)
    }

    const afterRedeem = async () => {
        setRedeeming(null)
        await load()
    }

    const submitRedeem = () => {
        if (!redeeming) return
        void write.run('redeem', () => adminApi.redeemOrder(redeeming.id, { note: redeemNote.trim() }), {
            fallback: '人工核销没有成功，请稍后重试',
            validate: redeemNote.trim() ? null : '请填写核销备注',
            onError: setRedeemError,
            onSuccess: afterRedeem,
        })
    }

    const view: ListView<AdminOrder> = { ...PAGE, fields, columns, rows, hint: summaryHint(list), empty: EMPTY_STATE }
    const notice = write.message || csv.message
    const refundChannel = refunding ? channelLabels[refunding.channel_code] || refunding.channel_code : '—'
    const dialogs = (
        <>
            <RefundOrderDialog
                target={refunding}
                channel={refundChannel}
                reason={{ value: refundReason, onChange: setRefundReason, error: refundError }}
                busy={write.busy === 'refund'}
                onClose={() => setRefunding(null)}
                onConfirm={() => submitRefund()}
            />
            <RedeemOrderDialog
                target={redeeming}
                note={{ value: redeemNote, onChange: setRedeemNote, error: redeemError }}
                busy={write.busy === 'redeem'}
                onClose={() => setRedeeming(null)}
                onConfirm={() => submitRedeem()}
            />
            <AdminModal
                show={detail.visible}
                icon="card"
                title={`订单详情 · ${detail.record?.trade_id || ''}`}
                note="订单明细与渠道流水；金额以整数分入账，页面按元展示。"
                onClose={detail.close}
                footer={
                    <button className="btn btn-ghost" type="button" onClick={detail.close}>
                        关闭
                    </button>
                }
            >
                {detail.failure ? <ErrorState message={detail.failure} /> : null}
                {detail.record ? (
                    <OrderDetail detail={detail.record} channel={channelLabels[detail.record.channel_code] || detail.record.channel_code} />
                ) : null}
                {!detail.record && !detail.failure ? <p className="admin-section-missing">正在读取订单详情…</p> : null}
            </AdminModal>
        </>
    )

    return renderListPage({ ...page, notice }, view, <HeadActions busy={csv.busy} onExport={exportCsv} />, <FooterNote />, dialogs)
}
