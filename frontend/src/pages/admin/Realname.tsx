import { useMemo } from 'react'
import type { ReactNode } from 'react'

import { adminApi, type AdminRealnameList, type AdminRealnameQuery, type AdminRealnameRow } from '@/services/adminApi'

import type { FilterField } from './adminFilterBar'
import { renderListPage, type ListView } from './adminListPage'
import { ActionButton, DetailModal, Kv, ReasonDialog, stamp } from './adminUi'
import type { TableColumn } from './adminTable'
import { useDetailRecord } from './useDetailRecord'
import { useListPage } from './useListPage'
import { useRejectDialog } from './useRejectDialog'
import { useWriteAction } from './useWriteAction'

const STATUS_OPTIONS = [
    { value: '', label: '全部状态' },
    { value: 'pending', label: '待审核' },
    { value: 'approved', label: '已通过' },
    { value: 'rejected', label: '已驳回' },
]

const STATUS_BADGES: Record<string, string> = {
    pending: 'badge badge-amber',
    approved: 'badge badge-emerald',
    rejected: 'badge badge-rose',
}

const EMPTY_FILTERS = { status: '', createdFrom: '', createdTo: '' }
const EMPTY_STATE = { title: '没有匹配的实名申请', message: '调整状态或提交时间后重新查询。' }

const PAGE = {
    active: 'realname',
    title: '实名审核',
    subtitle: '脱敏列表 · 通过/驳回 · 解密留痕',
    crumb: '审核 / 实名审核',
    headTitle: '实名审核',
    headDesc: '实名认证申请的通过、驳回与明文查看。列表只展示脱敏信息。',
    cardIcon: 'idcard',
    cardTitle: '实名申请',
}

const FILTERS: FilterField[] = [
    { kind: 'select', key: 'status', label: '状态', options: STATUS_OPTIONS },
    { kind: 'dateRange', key: 'createdFrom', toKey: 'createdTo', label: '提交时间范围' },
]

export function realnameBadge(status: string): string {
    return STATUS_BADGES[status] || 'badge badge-slate'
}

export function summaryHint(list: AdminRealnameList | null): string {
    if (!list) return '正在读取…'
    return `共 ${list.summary.total} 条 · 待审核 ${list.summary.pending} 条`
}

/** 只有待审核的申请给出通过/驳回；已审核的只剩查看明文。 */
export function actionsFor(
    row: AdminRealnameRow,
    handlers: { approve: () => void; reject: () => void; reveal: () => void }
) {
    if (row.status === 'pending') {
        return (
            <>
                <ActionButton icon="check" tip="审核通过" onClick={handlers.approve} />
                <ActionButton icon="close" tip="驳回" onClick={handlers.reject} />
                <ActionButton icon="eye" tip="查看明文" onClick={handlers.reveal} />
            </>
        )
    }
    return <ActionButton icon="eye" tip="查看明文" onClick={handlers.reveal} />
}

function DetailBody({ row }: { row: AdminRealnameRow & { real_name?: string; id_card_no?: string } }) {
    return (
        <>
            <Kv label="用户 ID">
                <span className="mono">{row.user_id}</span>
            </Kv>
            <Kv label="姓名">
                {row.real_name ? row.real_name : row.name_masked}
            </Kv>
            <Kv label="身份证号">
                <span className="mono">{row.id_card_no ? row.id_card_no : row.id_card_masked}</span>
            </Kv>
            <Kv label="提交时间">
                <span className="mono">{stamp(row.created_at)}</span>
            </Kv>
            <Kv label="状态">
                <span className={realnameBadge(row.status)}>{row.status_label}</span>
            </Kv>
            {row.reviewer_id ? <Kv label="审核人">{row.reviewer_id}</Kv> : null}
            {row.reviewed_at ? (
                <Kv label="审核时间">
                    <span className="mono">{stamp(row.reviewed_at)}</span>
                </Kv>
            ) : null}
            {row.reject_reason ? <Kv label="驳回原因">{row.reject_reason}</Kv> : null}
        </>
    )
}

export default function AdminRealname() {
    const page = useListPage<typeof EMPTY_FILTERS, AdminRealnameList, AdminRealnameQuery>(
        (next) => adminApi.listRealname(next),
        EMPTY_FILTERS,
        '实名申请读取失败，请稍后重试',
        (draft) => ({
            status: draft.status,
            created_from: draft.createdFrom,
            created_to: draft.createdTo,
        })
    )
    const write = useWriteAction()
    const detail = useDetailRecord((id: string) => adminApi.realnameDetail(id), '实名详情读取失败，请稍后重试')
    const { list, load } = page
    const reject = useRejectDialog<AdminRealnameRow>((id, reason) => adminApi.rejectRealname(id, reason), {
        fallback: '驳回没有成功，请稍后重试',
        emptyReason: '请填写驳回原因',
        done: () => load(),
        succeeded: (text) => write.setMessage({ tone: 'info', text }),
    })

    const rows = useMemo(() => list?.items || [], [list])

    const columns: Array<TableColumn<AdminRealnameRow>> = [
        { title: '用户 ID', render: (row) => <span className="mono">{row.user_id}</span> },
        { title: '姓名', render: (row) => row.name_masked },
        { title: '身份证号', render: (row) => <span className="mono">{row.id_card_masked}</span> },
        { title: '提交时间', render: (row) => <span className="mono">{stamp(row.created_at)}</span> },
        { title: '状态', render: (row) => <span className={realnameBadge(row.status)}>{row.status_label}</span> },
        {
            title: '操作',
            render: (row) => (
                <div className="table-actions">
                    {actionsFor(row, {
                        approve: () => act('approve', () => adminApi.approveRealname(row.id)),
                        reject: () => reject.open(row),
                        reveal: () => void detail.open(row.id),
                    })}
                </div>
            ),
        },
    ]

    const act = (label: string, action: () => Promise<{ message: string }>) =>
        void write.run(label, action, { fallback: '操作没有成功，请稍后重试', onSuccess: () => load() })

    const view: ListView<AdminRealnameRow> = {
        ...PAGE,
        fields: FILTERS,
        columns,
        rows,
        hint: summaryHint(list),
        empty: EMPTY_STATE,
    }
    const headActions: ReactNode = <span className="badge badge-amber">待审核 {list?.summary.pending ?? 0} 条</span>
    const dialogs = (
        <>
            <ReasonDialog
                show={reject.target !== null}
                title={`驳回实名申请 · ${reject.target?.user_id || ''}`}
                note="驳回原因会展示给用户，请避免包含内部编号。"
                icon="close"
                reasonLabel="驳回原因（必填）"
                reason={reject.reason}
                onReason={reject.setReason}
                error={reject.error}
                busy={reject.busy}
                confirmLabel="确认驳回"
                onClose={reject.close}
                onConfirm={() => void reject.confirm()}
                warn="驳回后该用户可以重新提交，同一证件在这之前仍占用去重索引。"
            >
                <Kv label="用户 ID">
                    <span className="mono">{reject.target?.user_id || '—'}</span>
                </Kv>
                <Kv label="姓名">{reject.target?.name_masked || '—'}</Kv>
                <Kv label="身份证号">
                    <span className="mono">{reject.target?.id_card_masked || '—'}</span>
                </Kv>
                <Kv label="提交时间">
                    <span className="mono">{stamp(reject.target?.created_at)}</span>
                </Kv>
            </ReasonDialog>
            <DetailModal
                show={detail.visible}
                icon="eye"
                title={`实名详情 · ${detail.record?.user_id || ''}`}
                note="姓名与身份证号为加密存储，本次解密已写入操作审计（含操作人与时间）。"
                failure={detail.failure}
                onClose={detail.close}
            >
                {detail.record ? <DetailBody row={detail.record} /> : null}
                {!detail.record && !detail.failure ? <p className="admin-section-missing">正在解密实名详情…</p> : null}
            </DetailModal>
        </>
    )

    return renderListPage(
        { ...page, notice: write.message },
        view,
        headActions,
        
        dialogs
    )
}
