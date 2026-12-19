import { useMemo, useState } from 'react'
import type { ReactNode } from 'react'

import {
    adminApi,
    type AdminWithdrawal,
    type AdminWithdrawalList,
    type AdminWithdrawalQuery,
} from '@/services/adminApi'

import type { FilterField } from './adminFilterBar'
import { ExportCsvButton, renderListPage, type ListView } from './adminListPage'
import { ActionButton, AdminModal, DetailModal, ErrorState, Kv, ReasonDialog, money, stamp } from './adminUi'
import type { TableColumn } from './adminTable'
import { useDetailRecord } from './useDetailRecord'
import { useListPage } from './useListPage'
import { useRejectDialog } from './useRejectDialog'
import { csvPayload, todayIso } from './useCsvExport'
import { useWriteAction } from './useWriteAction'

const STATUS_OPTIONS = [
    { value: '', label: '全部状态' },
    { value: 'pending', label: '待审批' },
    { value: 'reviewing', label: '审批中' },
    { value: 'large_review', label: '大额复审' },
    { value: 'approved', label: '已通过' },
    { value: 'paid', label: '已打款' },
    { value: 'rejected', label: '已驳回' },
]

const STATUS_BADGES: Record<string, string> = {
    pending: 'badge badge-amber',
    reviewing: 'badge badge-amber',
    large_review: 'badge badge-rose',
    approved: 'badge badge-emerald',
    paid: 'badge badge-emerald',
    rejected: 'badge badge-slate',
}

const REALNAME_BADGES: Record<string, string> = {
    已通过: 'badge badge-emerald',
    审核中: 'badge badge-amber',
    未通过: 'badge badge-rose',
    未提交: 'badge badge-slate',
}

const EMPTY_FILTERS = { keyword: '', status: '', amountMax: '', createdFrom: '', createdTo: '' }
const CSV_HEADER = ['单号', '用户', '金额（元）', '银行卡', '实名状态', '审批层级', '状态', '申请时间']
const EMPTY_STATE = { title: '没有匹配的提现单', message: '调整筛选条件后重新查询。' }

const PAGE = {
    active: 'withdrawals',
    title: '提现审批',
    subtitle: '一级审批 · 大额复审 · 打款',
    crumb: '财务 / 提现审批',
    headTitle: '提现审批',
    headDesc: '提现申请的一级审批、大额复审、凭证上传与打款标记。全流程留痕。',
    cardIcon: 'hand-coin',
    cardTitle: '提现申请',
}

const FILTERS: FilterField[] = [
    { kind: 'text', key: 'keyword', label: '提现单号', width: 'fw-lg', mono: true, placeholder: 'WDR-20261026-1038' },
    { kind: 'select', key: 'status', label: '状态', options: STATUS_OPTIONS },
    { kind: 'text', key: 'amountMax', label: '金额上限（元）', width: 'fw-md', placeholder: '5,000.00' },
    { kind: 'dateRange', key: 'createdFrom', toKey: 'createdTo', label: '申请时间范围' },
]

export function withdrawalBadge(status: string): string {
    return STATUS_BADGES[status] || 'badge badge-slate'
}

export function realnameBadge(status: string): string {
    return REALNAME_BADGES[status] || 'badge badge-slate'
}

export function summaryHint(list: AdminWithdrawalList | null): string {
    if (!list) return '正在读取…'
    return `待审批 ${list.summary.pending_count} 笔 · 大额复审 ${list.summary.large_review_count} 笔`
}

function csvRow(item: AdminWithdrawal) {
    return [
        item.id,
        item.email || item.user_id,
        money(item.amount_cents),
        item.card_display || '—',
        item.realname_status,
        item.approval_label,
        item.status_label,
        stamp(item.created_at),
    ]
}

/** 每种状态只暴露该状态允许的动作，避免页面给出必然被拒的按钮。 */
export function actionsFor(
    row: AdminWithdrawal,
    handlers: { approve: () => void; review: () => void; reject: () => void; voucher: () => void; paid: () => void; detail: () => void }
) {
    if (row.status === 'pending' || row.status === 'reviewing') {
        return (
            <>
                <ActionButton icon="check" tip="审批" onClick={handlers.approve} />
                <ActionButton icon="close" tip="驳回" onClick={handlers.reject} />
            </>
        )
    }
    if (row.status === 'large_review') {
        return (
            <>
                <ActionButton icon="shield" tip="复审" onClick={handlers.review} />
                <ActionButton icon="close" tip="驳回" onClick={handlers.reject} />
            </>
        )
    }
    if (row.status === 'approved') {
        return (
            <>
                <ActionButton icon="upload" tip="上传凭证" onClick={handlers.voucher} />
                <ActionButton icon="card" tip={row.voucher_path ? '打款' : '先上传凭证再打款'} disabled={!row.voucher_path} onClick={handlers.paid} />
            </>
        )
    }
    return (
        <>
            <ActionButton icon="eye" tip="查看凭证" onClick={handlers.detail} />
        </>
    )
}

function ChainCard({ row }: { row: AdminWithdrawal }) {
    return (
        <>
            <div className="admin-chain">
                {row.approval_chain.map((step, index) => (
                    <div className="admin-chain-step" key={`${step.step}-${index}`}>
                        {index + 1}. {step.step} · <span className="admin-chain-actor">{step.actor || '—'}</span> ·{' '}
                        <span className="mono">{stamp(step.at)}</span> · {step.result}
                    </div>
                ))}
            </div>
        </>
    )
}

function DetailBody({ row }: { row: AdminWithdrawal }) {
    return (
        <>
            <Kv label="提现单号">
                <span className="mono">{row.id}</span>
            </Kv>
            <Kv label="用户">{row.email || row.user_id}</Kv>
            <Kv label="金额">
                <span className="num strong">{money(row.amount_cents)}</span> 元
            </Kv>
            <Kv label="银行卡">
                <span className="mono">{row.card_display || '—'}</span>
                {row.bank_name ? ` · ${row.bank_name}` : ''}
            </Kv>
            <Kv label="实名状态">
                <span className={realnameBadge(row.realname_status)}>{row.realname_status}</span>
            </Kv>
            <Kv label="审批层级">{row.approval_label}</Kv>
            <Kv label="状态">
                <span className={withdrawalBadge(row.status)}>{row.status_label}</span>
            </Kv>
            <Kv label="打款凭证">{row.voucher_path ? <span className="mono">{row.voucher_path}</span> : '—'}</Kv>
            {row.reject_reason ? <Kv label="驳回原因">{row.reject_reason}</Kv> : null}
            <ChainCard row={row} />
        </>
    )
}

export default function AdminWithdrawals() {
    const page = useListPage<typeof EMPTY_FILTERS, AdminWithdrawalList, AdminWithdrawalQuery>(
        (next) => adminApi.listWithdrawals(next),
        EMPTY_FILTERS,
        '提现单读取失败，请稍后重试',
        (draft) => ({
            keyword: draft.keyword,
            status: draft.status,
            amount_max: draft.amountMax.replace(/,/g, ''),
            created_from: draft.createdFrom,
            created_to: draft.createdTo,
        })
    )
    const write = useWriteAction()
    const detail = useDetailRecord((id: string) => adminApi.withdrawalDetail(id), '提现单详情读取失败，请稍后重试')
    const [voucherTarget, setVoucherTarget] = useState<AdminWithdrawal | null>(null)
    const [voucherPath, setVoucherPath] = useState('')
    const [voucherError, setVoucherError] = useState<string | null>(null)
    const { list, csv, load } = page
    const reject = useRejectDialog<AdminWithdrawal>((id, reason) => adminApi.rejectWithdrawal(id, reason), {
        fallback: '驳回没有成功，请稍后重试',
        emptyReason: '请填写驳回原因',
        done: () => load(),
        succeeded: (text) => write.setMessage({ tone: 'info', text }),
    })

    const rows = useMemo(() => list?.items || [], [list])

    const columns: Array<TableColumn<AdminWithdrawal>> = [
        { title: '单号', render: (row) => <span className="mono">{row.id}</span> },
        { title: '用户', render: (row) => row.email || row.user_id },
        { title: '金额（元）', render: (row) => <span className="num strong">{money(row.amount_cents)}</span> },
        { title: '银行卡', render: (row) => <span className="mono">{row.card_display || '—'}</span> },
        { title: '实名状态', render: (row) => <span className={realnameBadge(row.realname_status)}>{row.realname_status}</span> },
        { title: '审批层级', render: (row) => <span className="tag">{row.approval_label}</span> },
        { title: '状态', render: (row) => <span className={withdrawalBadge(row.status)}>{row.status_label}</span> },
        { title: '申请时间', render: (row) => <span className="mono">{stamp(row.created_at)}</span> },
        {
            title: '操作',
            render: (row) => (
                <div className="table-actions">
                    {actionsFor(row, {
                        approve: () => act('approve', row, () => adminApi.approveWithdrawal(row.id)),
                        review: () => act('review', row, () => adminApi.largeReviewWithdrawal(row.id)),
                        reject: () => reject.open(row),
                        voucher: () => openVoucher(row),
                        paid: () => act('paid', row, () => adminApi.markWithdrawalPaid(row.id)),
                        detail: () => void detail.open(row.id),
                    })}
                </div>
            ),
        },
    ]

    const act = (label: string, _row: AdminWithdrawal, action: () => Promise<{ message: string }>) =>
        void write.run(label, action, { fallback: '操作没有成功，请稍后重试', onSuccess: () => load() })

    const openVoucher = (row: AdminWithdrawal) => {
        setVoucherTarget(row)
        setVoucherPath(row.voucher_path || '')
        setVoucherError(null)
    }

    const submitVoucher = () => {
        if (!voucherTarget) return
        const path = voucherPath.trim()
        void write.run('voucher', () => adminApi.uploadWithdrawalVoucher(voucherTarget.id, path), {
            fallback: '凭证登记没有成功，请稍后重试',
            validate: path ? null : '请填写打款凭证地址',
            onError: setVoucherError,
            onSuccess: async () => {
                setVoucherTarget(null)
                await load()
            },
        })
    }

    const exportCsv = () =>
        csv.run(`withdrawals-${todayIso()}.csv`, CSV_HEADER, () =>
            csvPayload(() => adminApi.listWithdrawals({ ...page.query, page: 1, page_size: 200 }), csvRow)
        )

    const view: ListView<AdminWithdrawal> = {
        ...PAGE,
        fields: FILTERS,
        columns,
        rows,
        hint: summaryHint(list),
        empty: EMPTY_STATE,
    }
    const notice = write.message || csv.message
    const headActions: ReactNode = (
        <>
            <span className="badge badge-amber">待审批 {list?.summary.pending_count ?? 0} 笔</span>
            <ExportCsvButton busy={csv.busy} onExport={exportCsv} />
        </>
    )
    const dialogs = (
        <>
            <ReasonDialog
                show={reject.target !== null}
                title={`驳回提现 · ${reject.target?.id || ''}`}
                note="驳回理由会记入审批链，冻结金额同时解冻回可用余额。"
                icon="close"
                reasonLabel="驳回原因（必填）"
                reason={reject.reason}
                onReason={reject.setReason}
                error={reject.error}
                busy={reject.busy}
                confirmLabel="确认驳回"
                onClose={reject.close}
                onConfirm={() => void reject.confirm()}
                warn="驳回后该笔金额回到用户可用余额，钱包总额不变。"
            />
            <AdminModal
                show={voucherTarget !== null}
                icon="upload"
                title={`上传打款凭证 · ${voucherTarget?.id || ''}`}
                note="填写凭证地址后即可标记打款。"
                onClose={() => setVoucherTarget(null)}
                footer={
                    <>
                        <button className="btn btn-ghost" type="button" onClick={() => setVoucherTarget(null)}>
                            取消
                        </button>
                        <button className="btn btn-primary" type="button" disabled={write.busy === 'voucher'} onClick={submitVoucher}>
                            保存凭证
                        </button>
                    </>
                }
            >
                <label className="field-label">凭证地址</label>
                <span className="input-wrap w-full">
                    <input
                        className="input"
                        type="text"
                        placeholder="https://example.com/vouchers/wdr.png"
                        value={voucherPath}
                        onChange={(event) => setVoucherPath(event.target.value)}
                    />
                </span>
                {voucherError ? <ErrorState message={voucherError} /> : null}
            </AdminModal>
            <DetailModal
                show={detail.visible}
                icon="hand-coin"
                title={`提现详情 · ${detail.record?.id || ''}`}
                note="只展示银行卡尾号与审批链，完整卡号与户名不出后端。"
                failure={detail.failure}
                onClose={detail.close}
            >
                {detail.record ? <DetailBody row={detail.record} /> : null}
                {!detail.record && !detail.failure ? <p className="admin-section-missing">正在读取提现详情…</p> : null}
            </DetailModal>
        </>
    )

    return renderListPage(
        { ...page, notice },
        view,
        headActions,
        dialogs
    )
}
