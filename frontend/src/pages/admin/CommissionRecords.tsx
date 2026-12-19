import { useMemo, useState } from 'react'

import {
    adminApi,
    type AdminCommissionQuery,
    type AdminCommissionRecord,
    type AdminCommissionRecordList,
    type AdminCommissionSettle,
} from '@/services/adminApi'

import { Icon } from './AdminNavIcons'
import type { FilterField } from './adminFilterBar'
import { ExportCsvButton, renderListPage, type ListView } from './adminListPage'
import { AdminModal, DetailModal, Kv, money, stamp } from './adminUi'
import type { TableColumn } from './adminTable'
import { useDetailRecord } from './useDetailRecord'
import { useListPage } from './useListPage'
import { csvPayload, todayIso } from './useCsvExport'
import { useWriteAction } from './useWriteAction'

const STATUS_OPTIONS = [
    { value: '', label: '全部状态' },
    { value: 'pending', label: '待解冻' },
    { value: 'frozen', label: '冻结中' },
    { value: 'settled', label: '已结算' },
    { value: 'revoked', label: '已撤销' },
]

const STATUS_BADGES: Record<string, string> = {
    pending: 'badge badge-amber',
    frozen: 'badge badge-amber',
    settled: 'badge badge-emerald',
    revoked: 'badge badge-rose',
}

const EMPTY_FILTERS = { inviter: '', orderId: '', status: '', unlockFrom: '', unlockTo: '' }
const CSV_HEADER = ['推广人', '被推广人 ID', '关联订单号', '订单金额（元）', '佣金比例', '佣金金额（元）', '状态', '解冻时间']
const EMPTY_STATE = { title: '没有匹配的佣金流水', message: '调整筛选条件后重新查询。' }

const PAGE = {
    active: 'commission-records',
    title: '佣金流水',
    subtitle: '待解冻 · 已结算 · 撤销',
    crumb: '财务 / 佣金流水',
    headTitle: '佣金流水',
    headDesc: '推广佣金的产生、解冻与撤销明细。金额按订单实付金额与当时适用比例计算。',
    cardIcon: 'coins',
    cardTitle: '佣金明细',
}

const FILTERS: FilterField[] = [
    { kind: 'text', key: 'inviter', label: '推广人 ID / 邮箱', placeholder: 'U-20260519-0117 或 hu***@example.com' },
    { kind: 'select', key: 'status', label: '状态', options: STATUS_OPTIONS },
    { kind: 'dateRange', key: 'unlockFrom', toKey: 'unlockTo', label: '解冻时间范围' },
]

export function commissionBadge(status: string): string {
    return STATUS_BADGES[status] || 'badge badge-slate'
}

export function summaryHint(list: AdminCommissionRecordList | null): string {
    if (!list) return '正在读取…'
    return `共 ${list.total} 条 · 当前筛选 ${list.items.length} 条`
}

/** 结算结果上屏：笔数与合计金额都取接口返回的那一份，不再只说「已完成」。 */
export function settleSummary(result: AdminCommissionSettle): string {
    return `已结算 ${result.settled_count} 笔，合计 ${money(result.total_cents)} 元`
}

export const SETTLE_CONFIRM_TEXT =
    '将结算全站所有到期的待解冻佣金，并先为已支付订单补齐缺的佣金记录。该操作会写入钱包流水与审计日志。'

/** 立即结算的二次确认：先确认范围，再调接口。 */
export function SettleConfirmDialog({
    show,
    busy,
    onClose,
    onConfirm,
}: {
    show: boolean
    busy: boolean
    onClose: () => void
    onConfirm: () => void
}) {
    return (
        <AdminModal
            show={show}
            icon="coins"
            title="确认立即结算"
            note="结算范围：全站到期佣金"
            onClose={onClose}
            footer={
                <>
                    <button className="btn btn-ghost" type="button" onClick={onClose}>
                        取消
                    </button>
                    <button className="btn btn-primary" type="button" disabled={busy} onClick={onConfirm}>
                        确认结算
                    </button>
                </>
            }
        >
            <p className="admin-confirm-text">{SETTLE_CONFIRM_TEXT}</p>
        </AdminModal>
    )
}

function csvRow(item: AdminCommissionRecord) {
    return [
        item.inviter_email || item.inviter_user_id,
        item.invitee_user_id,
        item.order_id,
        money(item.order_amount_cents),
        `${item.ratio_percent}%`,
        money(item.amount_cents),
        item.status_label,
        stamp(item.unlock_at),
    ]
}

function RecordDetail({ record }: { record: AdminCommissionRecord }) {
    const facts = [
        { label: '佣金编号', value: <span className="mono">{record.id}</span> },
        { label: '推广人', value: record.inviter_email || record.inviter_user_id },
        { label: '被推广人', value: <span className="mono">{record.invitee_user_id}</span> },
        { label: '关联订单号', value: <span className="mono">{record.order_id}</span> },
        { label: '订单金额', value: <><span className="num">{money(record.order_amount_cents)}</span> 元</> },
        { label: '佣金比例', value: <span className="num">{record.ratio_percent}%</span> },
        { label: '佣金金额', value: <><span className="num strong">{money(record.amount_cents)}</span> 元</> },
        { label: '状态', value: <span className={commissionBadge(record.status)}>{record.status_label}</span> },
        { label: '解冻时间', value: <span className="mono">{stamp(record.unlock_at)}</span> },
        { label: '结算时间', value: <span className="mono">{stamp(record.settled_at)}</span> },
        { label: '创建时间', value: <span className="mono">{stamp(record.created_at)}</span> },
    ]
    return (
        <>
            {facts.map((fact) => (
                <Kv key={fact.label} label={fact.label}>
                    {fact.value}
                </Kv>
            ))}
            {record.profile ? (
                <Kv label="推广人档位">
                    第 {record.profile.locked_tier} 档 · 有效推广 {record.profile.effective_invitee} 人
                </Kv>
            ) : null}
        </>
    )
}

export default function AdminCommissionRecords() {
    const page = useListPage<typeof EMPTY_FILTERS, AdminCommissionRecordList, AdminCommissionQuery>(
        (next) => adminApi.listCommissionRecords(next),
        EMPTY_FILTERS,
        '佣金流水读取失败，请稍后重试',
        (draft) => ({
            inviter: draft.inviter,
            order_id: draft.orderId,
            status: draft.status,
            unlock_from: draft.unlockFrom,
            unlock_to: draft.unlockTo,
        })
    )
    const write = useWriteAction()
    const [confirmOpen, setConfirmOpen] = useState(false)
    const detail = useDetailRecord((id: string) => adminApi.commissionRecord(id), '佣金明细读取失败，请稍后重试')
    const { list, csv, load } = page

    const rows = useMemo(() => list?.items || [], [list])

    const columns: Array<TableColumn<AdminCommissionRecord>> = [
        { title: '推广人', render: (row) => row.inviter_email || row.inviter_user_id },
        { title: '被推广人 ID', render: (row) => <span className="mono">{row.invitee_user_id}</span> },
        { title: '关联订单号', render: (row) => <span className="mono">{row.order_id}</span> },
        { title: '订单金额（元）', render: (row) => <span className="num">{money(row.order_amount_cents)}</span> },
        { title: '佣金比例', render: (row) => <span className="num">{row.ratio_percent}%</span> },
        { title: '佣金金额（元）', render: (row) => <span className="num strong">{money(row.amount_cents)}</span> },
        { title: '状态', render: (row) => <span className={commissionBadge(row.status)}>{row.status_label}</span> },
        { title: '解冻时间', render: (row) => <span className="mono">{stamp(row.unlock_at)}</span> },
        {
            title: '操作',
            render: (row) => (
                <div className="table-actions">
                    <button
                        aria-label="明细"
                        className="icon-btn icon-btn-sm tip"
                        type="button"
                        data-tip="明细"
                        onClick={() => void detail.open(row.id)}
                    >
                        <Icon name="eye" />
                    </button>
                </div>
            ),
        },
    ]

    const exportCsv = () =>
        csv.run(`commission-records-${todayIso()}.csv`, CSV_HEADER, () =>
            csvPayload(
                () => adminApi.listCommissionRecords({ ...page.query, page: 1, page_size: 200 }),
                csvRow
            )
        )

    const settle = () => {
        setConfirmOpen(false)
        void write.run(
            'settle',
            async () => {
                const payload = await adminApi.settleCommission()
                // 结果体里已有笔数与金额就用它上屏；字段缺失时退回接口自带 message，不把成功报成失败。
                return { ...payload, message: payload.result ? settleSummary(payload.result) : payload.message }
            },
            {
                fallback: '批量结算没有成功，请稍后重试',
                onSuccess: () => void load(),
            },
        )
    }

    const view: ListView<AdminCommissionRecord> = { ...PAGE, fields: FILTERS, columns, rows, hint: summaryHint(list), empty: EMPTY_STATE }
    const notice = write.message || csv.message

    return renderListPage(
        { ...page, notice },
        view,
        <>
            <span className="badge badge-slate">金额单位：元</span>
            <button
                className="btn btn-primary btn-sm"
                type="button"
                disabled={write.busy === 'settle'}
                onClick={() => setConfirmOpen(true)}
            >
                <Icon name="check" />
                立即结算
            </button>
            <ExportCsvButton busy={csv.busy} onExport={exportCsv} />
        </>,
        <>
            <SettleConfirmDialog
                show={confirmOpen}
                busy={write.busy === 'settle'}
                onClose={() => setConfirmOpen(false)}
                onConfirm={settle}
            />
        </>,
        <DetailModal
            show={detail.visible}
            icon="coins"
            title={`佣金明细 · ${detail.record?.id || ''}`}
            note="金额以整数分入账，页面按元展示。"
            failure={detail.failure}
            onClose={detail.close}
        >
            {detail.record ? <RecordDetail record={detail.record} /> : null}
            {!detail.record && !detail.failure ? <p className="admin-section-missing">正在读取佣金明细…</p> : null}
        </DetailModal>
    )
}
