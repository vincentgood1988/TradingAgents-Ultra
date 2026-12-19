import { useEffect, useMemo, useState } from 'react'
import type { ReactNode } from 'react'

import {
    adminApi,
    type AdminPlan,
    type AdminSubscription,
    type AdminSubscriptionList,
    type AdminSubscriptionQuery,
} from '@/services/adminApi'

import DatePicker from '@/components/ui/DatePicker'

import { Icon } from './AdminNavIcons'
import { RevokeSubscriptionDialog } from './adminBillingDialogs'
import type { FilterField } from './adminFilterBar'
import { ExportCsvButton, renderListPage, type ListView } from './adminListPage'
import { ActionButton, AdminModal, ErrorState, Kv, Notice, money, stamp } from './adminUi'
import type { TableColumn } from './adminTable'
import { useDetailRecord } from './useDetailRecord'
import { useListPage } from './useListPage'
import { csvPayload, todayIso } from './useCsvExport'
import { useWriteAction } from './useWriteAction'

const STATUS_OPTIONS = [
    { value: '', label: '全部状态' },
    { value: 'active', label: '生效中' },
    { value: 'expired', label: '已到期' },
    { value: 'revoked', label: '已撤销' },
]

const STATUS_BADGES: Record<string, string> = {
    active: 'badge badge-emerald',
    expired: 'badge badge-slate',
    revoked: 'badge badge-rose',
}

const SOURCE_OPTIONS = [
    { value: 'grant', label: '手动授予' },
    { value: 'manual', label: '人工核销' },
]

interface Draft {
    email: string
    planId: string
    startAt: string
    expiresAt: string
    source: string
    note: string
}

const EMPTY_DRAFT: Draft = { email: '', planId: '', startAt: '', expiresAt: '', source: 'grant', note: '' }
const EMPTY_FILTERS = { email: '', planId: '', status: '', expiresFrom: '', expiresTo: '' }
const EMPTY_STATE = { title: '没有匹配的订阅', message: '调整筛选条件后重新查询。' }
const SUBSCRIPTION_CSV_HEADER = ['用户', '套餐', '状态', '开始时间', '到期时间', '来源']

const PAGE = {
    active: 'subscriptions',
    title: '订阅列表',
    subtitle: '套餐归属 · 有效期 · 来源',
    crumb: '财务 / 订阅列表',
    headTitle: '订阅列表',
    headDesc: '全部订阅记录的用户归属、套餐、有效期与来源。试用与手动授予会标注来源以便对账。',
    cardIcon: 'receipt',
    cardTitle: '订阅记录',
}

const BASE_FILTERS: FilterField[] = [
    { kind: 'text', key: 'email', label: '用户（邮箱）', placeholder: 'user***@example.com' },
    { kind: 'select', key: 'planId', label: '套餐', width: 'fw-md', options: [] },
    { kind: 'select', key: 'status', label: '状态', options: STATUS_OPTIONS },
    { kind: 'dateRange', key: 'expiresFrom', toKey: 'expiresTo', label: '到期时间范围' },
]

export function subscriptionBadge(status: string) {
    return STATUS_BADGES[status] || 'badge badge-slate'
}

function subscriptionCsvRow(item: AdminSubscription) {
    return [
        item.email,
        `${item.plan_name || item.plan_id} ${money(item.plan_price_cents)} 元`,
        item.status_label,
        stamp(item.started_at),
        stamp(item.expires_at),
        item.source_label,
    ]
}

function HeadActions({ busy, onExport, onGrant }: { busy: boolean; onExport: () => void; onGrant: () => void }) {
    return (
        <>
            <ExportCsvButton busy={busy} onExport={onExport} />
            <button className="btn btn-primary" type="button" onClick={onGrant}>
                <Icon name="plus" />
                手动授予订阅
            </button>
        </>
    )
}

function SubscriptionDetail({ detail }: { detail: AdminSubscription }) {
    const facts: Array<{ label: string; value: ReactNode }> = [
        { label: '订阅 ID', value: <span className="mono">{detail.id}</span> },
        { label: '用户', value: detail.email || detail.user_id },
        {
            label: '套餐',
            value: (
                <>
                    {detail.plan_name || detail.plan_id} <span className="num">{money(detail.plan_price_cents)}</span> 元
                </>
            ),
        },
        { label: '状态', value: <span className={subscriptionBadge(detail.status)}>{detail.status_label}</span> },
        { label: '开始时间', value: <span className="mono">{stamp(detail.started_at)}</span> },
        { label: '到期时间', value: <span className="mono">{stamp(detail.expires_at)}</span> },
        { label: '来源', value: detail.source_label },
        { label: '创建时间', value: <span className="mono">{stamp(detail.created_at)}</span> },
        { label: '撤销时间', value: <span className="mono">{stamp(detail.revoked_at)}</span> },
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

function Field({ label, hint, children }: { label: string; hint?: string; children: ReactNode }) {
    return (
        <div>
            <label className="field-label">{label}</label>
            {children}
            {hint ? (
                <p className="tiny muted mt-8" style={{ marginBottom: 0 }}>
                    {hint}
                </p>
            ) : null}
        </div>
    )
}

function TextInput({
    value,
    onChange,
    placeholder,
    type = 'text',
}: {
    value: string
    onChange: (value: string) => void
    placeholder?: string
    type?: 'text' | 'email'
}) {
    return (
        <span className="input-wrap w-full">
            <input className="input" type={type} placeholder={placeholder} value={value} onChange={(event) => onChange(event.target.value)} />
            <button className="input-clear" type="button" aria-label="清除" onClick={() => onChange('')}>
                <Icon name="close" />
            </button>
        </span>
    )
}

function GrantDialog({
    open,
    draft,
    onChange,
    plans,
    error,
    busy,
    onClose,
    onConfirm,
}: {
    open: boolean
    draft: Draft
    onChange: (draft: Draft) => void
    plans: AdminPlan[]
    error: string | null
    busy: boolean
    onClose: () => void
    onConfirm: () => void
}) {
    return (
        <AdminModal
            show={open}
            icon="receipt"
            title="手动授予订阅"
            note="仅具备资金与审批权限的运营可执行本操作。"
            onClose={onClose}
            footer={
                <>
                    <button className="btn btn-ghost" type="button" onClick={onClose}>
                        取消
                    </button>
                    <button className="btn btn-primary" type="button" disabled={busy} onClick={onConfirm}>
                        确认授予
                    </button>
                </>
            }
        >
            <div className="grid-2">
                <Field label="用户邮箱" hint="邮箱需与账号完全一致，不支持模糊授予。">
                    <TextInput type="email" value={draft.email} onChange={(value) => onChange({ ...draft, email: value })} />
                </Field>
                <Field label="套餐">
                    <select className="select" value={draft.planId} onChange={(event) => onChange({ ...draft, planId: event.target.value })}>
                        <option value="">请选择套餐</option>
                        {plans.map((plan) => (
                            <option key={plan.id} value={plan.id}>
                                {plan.name} {money(plan.price_cents)} 元
                            </option>
                        ))}
                    </select>
                </Field>
                <Field label="开始时间">
                    <DatePicker className="w-full" clearable value={draft.startAt} onChange={(value) => onChange({ ...draft, startAt: value })} />
                </Field>
                <Field label="到期时间">
                    <DatePicker className="w-full" clearable value={draft.expiresAt} onChange={(value) => onChange({ ...draft, expiresAt: value })} />
                </Field>
                <Field label="来源">
                    <select className="select" value={draft.source} onChange={(event) => onChange({ ...draft, source: event.target.value })}>
                        {SOURCE_OPTIONS.map((option) => (
                            <option key={option.value} value={option.value}>
                                {option.label}
                            </option>
                        ))}
                    </select>
                </Field>
                <Field label="备注">
                    <TextInput value={draft.note} placeholder="如：客服补偿 30 天" onChange={(value) => onChange({ ...draft, note: value })} />
                </Field>
            </div>
            <div className="admin-alert mt-16">
                <Icon name="alert" />
                <div>手动授予会立即覆盖用户当前有效订阅，并写入操作审计。</div>
            </div>
            {error ? <Notice tone="danger">{error}</Notice> : null}
        </AdminModal>
    )
}

export default function AdminSubscriptions() {
    const [plans, setPlans] = useState<AdminPlan[]>([])
    const [grantOpen, setGrantOpen] = useState(false)
    const [grant, setGrant] = useState<Draft>(EMPTY_DRAFT)
    const [grantError, setGrantError] = useState<string | null>(null)
    const [revoking, setRevoking] = useState<AdminSubscription | null>(null)
    const [revokeReason, setRevokeReason] = useState('')
    const [revokeError, setRevokeError] = useState<string | null>(null)
    const page = useListPage<typeof EMPTY_FILTERS, AdminSubscriptionList, AdminSubscriptionQuery>(
        (next) => adminApi.listSubscriptions(next),
        EMPTY_FILTERS,
        '订阅列表读取失败，请稍后重试',
        (draft) => ({
            email: draft.email,
            plan_id: draft.planId,
            status: draft.status,
            expires_from: draft.expiresFrom,
            expires_to: draft.expiresTo,
        })
    )
    const write = useWriteAction()
    const detail = useDetailRecord((id: string) => adminApi.subscriptionDetail(id), '订阅详情读取失败，请稍后重试')
    const { list, csv, load } = page

    useEffect(() => {
        adminApi
            .listPlans()
            .then((payload) => setPlans(payload.items))
            .catch(() => setPlans([]))
    }, [])

    const rows = useMemo(() => list?.items || [], [list])

    const planOptions = useMemo(
        () =>
            [{ value: '', label: '全部套餐' }].concat(
                plans.map((plan) => ({ value: plan.id, label: `${plan.name} ${money(plan.price_cents)} 元` }))
            ),
        [plans]
    )

    const fields = useMemo(
        () =>
            BASE_FILTERS.map((field) =>
                field.kind === 'select' && field.key === 'planId' ? { ...field, options: planOptions } : field
            ),
        [planOptions]
    )

    const columns: Array<TableColumn<AdminSubscription>> = [
        { title: '用户', render: (row) => row.email || row.user_id },
        {
            title: '套餐',
            render: (row) => (
                <>
                    {row.plan_name || row.plan_id} <span className="num">{money(row.plan_price_cents)}</span> 元
                </>
            ),
        },
        { title: '状态', render: (row) => <span className={subscriptionBadge(row.status)}>{row.status_label}</span> },
        { title: '开始时间', render: (row) => <span className="mono">{stamp(row.started_at)}</span> },
        { title: '到期时间', render: (row) => <span className="mono">{stamp(row.expires_at)}</span> },
        { title: '来源', render: (row) => row.source_label },
        {
            title: '操作',
            render: (row) => (
                <div className="table-actions">
                    <ActionButton icon="eye" tip="详情" onClick={() => void detail.open(row.id)} />
                    <ActionButton icon="close" tip="撤销" disabled={row.status === 'revoked'} onClick={() => openRevoke(row)} />
                </div>
            ),
        },
    ]

    const exportCsv = () =>
        csv.run(`subscriptions-${todayIso()}.csv`, SUBSCRIPTION_CSV_HEADER, () =>
            csvPayload(() => adminApi.listSubscriptions({ ...page.query, page: 1, page_size: 200 }), subscriptionCsvRow)
        )

    const openGrant = () => {
        setGrant({ ...EMPTY_DRAFT, planId: plans[0]?.id || '', startAt: todayIso() })
        setGrantError(null)
        setGrantOpen(true)
    }

    const submitGrant = () => {
        if (!grant.email.trim()) {
            setGrantError('请填写用户邮箱')
            return
        }
        if (!grant.planId) {
            setGrantError('请选择套餐')
            return
        }
        void write.run(
            'grant',
            () =>
                adminApi.grantSubscription({
                    email: grant.email.trim(),
                    plan_id: grant.planId,
                    start_at: grant.startAt || undefined,
                    expires_at: grant.expiresAt || undefined,
                    source: grant.source,
                    note: grant.note || undefined,
                }),
            {
                fallback: '授予没有成功，请稍后重试',
                onError: setGrantError,
                onSuccess: async () => {
                    setGrantOpen(false)
                    await load()
                },
            }
        )
    }

    function openRevoke(row: AdminSubscription) {
        setRevoking(row)
        setRevokeReason('')
        setRevokeError(null)
    }

    const afterRevoke = async () => {
        setRevoking(null)
        await load()
    }

    const submitRevoke = () => {
        if (!revoking) return
        void write.run('revoke', () => adminApi.revokeSubscription(revoking.id, revokeReason.trim()), {
            fallback: '撤销没有成功，请稍后重试',
            validate: revokeReason.trim() ? null : '请填写撤销原因',
            onError: setRevokeError,
            onSuccess: afterRevoke,
        })
    }

    const view: ListView<AdminSubscription> = {
        ...PAGE,
        fields,
        columns,
        rows,
        hint: list ? `共 ${list.total} 条有效订阅 · 当前筛选 ${rows.length} 条` : '正在读取…',
        empty: EMPTY_STATE,
    }
    const notice = write.message || csv.message
    const dialogs = (
        <>
            <GrantDialog
                open={grantOpen}
                draft={grant}
                onChange={setGrant}
                plans={plans}
                error={grantError}
                busy={write.busy === 'grant'}
                onClose={() => setGrantOpen(false)}
                onConfirm={() => submitGrant()}
            />
            <RevokeSubscriptionDialog
                target={revoking}
                reason={{ value: revokeReason, onChange: setRevokeReason, error: revokeError }}
                busy={write.busy === 'revoke'}
                onClose={() => setRevoking(null)}
                onConfirm={() => submitRevoke()}
            />
            <AdminModal
                show={detail.visible}
                icon="receipt"
                title={`订阅详情 · ${detail.record?.email || ''}`}
                note="订阅归属、有效期与来源；撤销后同时关闭该用户全部盯盘开关。"
                onClose={detail.close}
                footer={
                    <button className="btn btn-ghost" type="button" onClick={detail.close}>
                        关闭
                    </button>
                }
            >
                {detail.failure ? <ErrorState message={detail.failure} /> : null}
                {detail.record ? <SubscriptionDetail detail={detail.record} /> : null}
                {!detail.record && !detail.failure ? <p className="admin-section-missing">正在读取订阅详情…</p> : null}
            </AdminModal>
        </>
    )

    return renderListPage(
        { ...page, notice },
        view,
        <HeadActions busy={csv.busy} onExport={exportCsv} onGrant={openGrant} />,
        undefined,
        dialogs
    )
}
