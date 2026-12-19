import { useMemo } from 'react'

import { adminApi, type AdminInvite, type AdminInviteList, type AdminInviteQuery } from '@/services/adminApi'

import type { FilterField } from './adminFilterBar'
import { ExportCsvButton, renderListPage, type ListView } from './adminListPage'
import { stamp } from './adminUi'
import type { TableColumn } from './adminTable'
import { useListPage } from './useListPage'
import { csvPayload, todayIso } from './useCsvExport'

const EMPTY_FILTERS = { inviter: '', invitee: '' }
const CSV_HEADER = ['推广人', '被推广人邮箱', '绑定时间', '首付时间', '是否有效']
const EMPTY_STATE = { title: '没有匹配的邀请关系', message: '调整筛选条件后重新查询。' }

const PAGE = {
    active: 'invites',
    title: '邀请关系',
    subtitle: '绑定 · 首付 · 有效状态',
    crumb: '用户 / 邀请关系',
    headTitle: '邀请关系',
    headDesc: '推广人与被推广人的绑定关系、首付时间与有效状态。有效推广才计入佣金档位人数。',
    cardIcon: 'link',
    cardTitle: '绑定关系',
}

const FILTERS: FilterField[] = [
    { kind: 'text', key: 'inviter', label: '推广人（邮箱）', placeholder: 'hu***@example.com' },
    { kind: 'text', key: 'invitee', label: '被推广人（邮箱）', placeholder: 'user@example.com' },
]

const STATE_BADGES: Record<string, string> = {
    effective: 'badge badge-emerald',
    trial: 'badge badge-amber',
    unpaid: 'badge badge-slate',
}

export function inviteBadge(state: string): string {
    return STATE_BADGES[state] || 'badge badge-slate'
}

export function summaryHint(list: AdminInviteList | null): string {
    if (!list) return '正在读取…'
    return `有效推广 ${list.summary.effective} 组 · 试用中 ${list.summary.trial} 组 · 未付费 ${list.summary.unpaid} 组`
}

/** 后端记录带 invitee_email，服务层类型暂未声明该字段；取不到邮箱只渲染「—」，不回退显示 ID。 */
type InviteeEmailRow = AdminInvite & { invitee_email?: string }

function inviteeEmail(row: AdminInvite): string {
    return (row as InviteeEmailRow).invitee_email || '—'
}

function csvRow(item: AdminInvite) {
    return [item.inviter_email || item.inviter_user_id, inviteeEmail(item), stamp(item.bound_at), stamp(item.first_paid_at), item.state_label]
}

export default function AdminInvites() {
    const page = useListPage<typeof EMPTY_FILTERS, AdminInviteList, AdminInviteQuery>(
        (next) => adminApi.listInvites(next),
        EMPTY_FILTERS,
        '邀请关系读取失败，请稍后重试',
        (draft) => ({
            inviter: draft.inviter,
            invitee_user_id: draft.invitee,
        })
    )
    const { list, csv } = page
    const rows = useMemo(() => list?.items || [], [list])

    const columns: Array<TableColumn<AdminInvite>> = [
        { title: '推广人', render: (row) => row.inviter_email || row.inviter_user_id },
        { title: '被推广人邮箱', render: (row) => inviteeEmail(row) },
        { title: '绑定时间', render: (row) => <span className="mono">{stamp(row.bound_at)}</span> },
        { title: '首付时间', render: (row) => <span className="mono">{stamp(row.first_paid_at)}</span> },
        { title: '是否有效', render: (row) => <span className={inviteBadge(row.state)}>{row.state_label}</span> },
    ]

    const exportCsv = () =>
        csv.run(`invites-${todayIso()}.csv`, CSV_HEADER, () =>
            csvPayload(() => adminApi.listInvites({ ...page.query, page: 1, page_size: 200 }), csvRow)
        )

    const view: ListView<AdminInvite> = { ...PAGE, fields: FILTERS, columns, rows, hint: summaryHint(list), empty: EMPTY_STATE }
    const notice = csv.message

    return renderListPage(
        { ...page, notice },
        view,
        <>
            <span className="badge badge-slate">{summaryHint(list)}</span>
            <ExportCsvButton busy={csv.busy} onExport={exportCsv} />
        </>,
       
    )
}
