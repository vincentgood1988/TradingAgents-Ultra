import { useCallback, useEffect, useState } from 'react'

import { adminApi, type AdminOperatorList, type AdminOperatorRow } from '@/services/adminApi'

import { Icon } from './AdminNavIcons'
import {
    ActionButton,
    DetailModal,
    ErrorState,
    Kv,
    Notice,
    Pager,
    PermChips,
    RefreshButton,
    StatusBadge,
    readStateOf,
    readText,
    renderReadEmptyState,
    stamp,
    type EmptyTexts,
} from './adminUi'
import { FormDialog, type DialogMeta } from './adminFrames'
import AdminSysConfig, { OPERATORS_GROUP } from './SysConfig'

/** 新增运营账号弹窗的固定文案：弹窗本体只剩表单与动作。 */
export const CREATE_DIALOG: DialogMeta = {
    icon: 'shield',
    title: '新增运营账号',
    note: '仅超级管理员可新增运营账号与调整权限。',
}

const PAGE_SIZE = 20

const OPERATOR_LIST_TEXTS: EmptyTexts = {
    empty: { title: '还没有运营账号', message: '点右上角「新增运营」创建第一个运营账号。' },
    loading: { title: '正在读取账号列表', message: '接口返回后在这里列出运营账号、角色与登录状态。' },
    failedTitle: '账号列表读取失败',
}

const ROLE_OPTIONS = [
    { value: 'operator', label: '运营账号' },
    { value: 'super_admin', label: '超级管理员' },
]

const STATUS_OPTIONS = [
    { value: '', label: '全部状态' },
    { value: 'normal', label: '正常' },
    { value: 'disabled', label: '已禁用' },
]

const PERMISSION_POINTS = ['finance', 'approve', 'user_mgmt', 'sys_config', 'view_log', 'task_admin']

const PERMISSION_LABELS: Record<string, string> = {
    finance: '资金',
    approve: '审批',
    user_mgmt: '用户管理',
    sys_config: '系统配置',
    view_log: '观测',
    task_admin: '运维',
}

/**
 * 可嵌入的运营账号内容块：账号列表 + 新增/编辑弹窗，不含页头与整页外壳。
 * 「新增运营」在账号列表卡自身的右上角；页头（标题 / 说明 / 右上按钮）由嵌入方决定不渲染。
 */
export function OperatorsPanel() {
    const [status, setStatus] = useState('')
    const [page, setPage] = useState(1)
    const [list, setList] = useState<AdminOperatorList | null>(null)
    const [error, setError] = useState<string | null>(null)
    const [refreshing, setRefreshing] = useState(false)
    const [busy, setBusy] = useState<string | null>(null)
    const [message, setMessage] = useState<{ tone: 'info' | 'danger'; text: string } | null>(null)
    const [tempPassword, setTempPassword] = useState<string | null>(null)
    const [createOpen, setCreateOpen] = useState(false)
    const [form, setForm] = useState<{ email: string; role: string; permissions: string[] }>({
        email: '',
        role: 'operator',
        permissions: [],
    })
    const [detail, setDetail] = useState<AdminOperatorRow | null>(null)

    const load = useCallback(async () => {
        setRefreshing(true)
        setError(null)
        try {
            setList(await adminApi.listOperators({ status, page, page_size: PAGE_SIZE }))
        } catch (err) {
            setError(err instanceof Error ? err.message : '账号列表读取失败，请稍后重试')
        } finally {
            setRefreshing(false)
        }
    }, [status, page])

    useEffect(() => {
        void load()
    }, [load])

    const run = async (label: string, action: () => Promise<{ message: string }>) => {
        setBusy(label)
        setMessage(null)
        try {
            const result = await action()
            setMessage({ tone: 'info', text: result.message })
            await load()
        } catch (err) {
            setMessage({ tone: 'danger', text: err instanceof Error ? err.message : '操作没有成功，请稍后重试' })
        } finally {
            setBusy(null)
        }
    }

    const toggleFormPermission = (key: string) => {
        const next = form.permissions.includes(key)
            ? form.permissions.filter((item) => item !== key)
            : [...form.permissions, key]
        setForm({ ...form, permissions: next })
    }

    const submitCreate = async () => {
        setBusy('create')
        setMessage(null)
        setTempPassword(null)
        try {
            const result = await adminApi.createOperator(form)
            setTempPassword(result.temp_password)
            setMessage({ tone: 'info', text: result.message })
            setCreateOpen(false)
            setForm({ email: '', role: 'operator', permissions: [] })
            await load()
        } catch (err) {
            setMessage({ tone: 'danger', text: err instanceof Error ? err.message : '创建失败，请核对后重试' })
        } finally {
            setBusy(null)
        }
    }

    const resetPassword = async (row: AdminOperatorRow) => {
        setBusy(`password-${row.id}`)
        setMessage(null)
        setTempPassword(null)
        try {
            const result = await adminApi.resetOperatorPassword(row.id)
            setTempPassword(result.temp_password)
            setMessage({ tone: 'info', text: result.message })
            await load()
        } catch (err) {
            setMessage({ tone: 'danger', text: err instanceof Error ? err.message : '重置失败，请稍后重试' })
        } finally {
            setBusy(null)
        }
    }

    const rows = list?.items || []
    // 与用户页同一口径：首屏未读回算「读取中」，读失败算「失败」。
    const listState = readStateOf(list, error)

    return (
        <>
            <div className="card">
                <div className="card-head">
                    <h2 className="card-title">
                        <span className="icon-chip chip-amber">
                            <Icon name="shield" />
                        </span>
                        账号列表
                    </h2>
                    <div className="row" style={{ gap: 8, alignItems: 'center' }}>
                        <span className="card-hint">
                            {readText(
                                list,
                                error,
                                list ? `共 ${list.total} 个账号 · 超级管理员 ${list.super_admin_count} 个` : ''
                            )}
                        </span>
                        <button className="btn btn-primary" type="button" onClick={() => setCreateOpen(true)}>
                            <Icon name="plus" />
                            新增运营
                        </button>
                    </div>
                </div>
                <div className="filter-bar">
                    <span className="filter-bar-label">状态</span>
                    <select
                        className="select fw-xs"
                        value={status}
                        onChange={(event) => {
                            setStatus(event.target.value)
                            setPage(1)
                        }}
                    >
                        {STATUS_OPTIONS.map((option) => (
                            <option key={option.value} value={option.value}>
                                {option.label}
                            </option>
                        ))}
                    </select>
                    <span className="filter-bar-actions">
                        <RefreshButton busy={refreshing} onRefresh={() => void load()} />
                    </span>
                </div>
                {error ? (
                    <ErrorState message={error} onRetry={() => void load()} />
                ) : (
                    <div className="table-scroll">
                        <table className="table">
                            <thead>
                                <tr>
                                    <th>账号</th>
                                    <th>角色</th>
                                    <th>权限点</th>
                                    <th>状态</th>
                                    <th>最后登录</th>
                                    <th>操作</th>
                                </tr>
                            </thead>
                            <tbody>
                                {rows.map((row) => (
                                    <tr key={row.id}>
                                        <td>{row.email}</td>
                                        <td>{row.role_label}</td>
                                        <td>
                                            <PermChips items={row.permission_items} />
                                        </td>
                                        <td>
                                            <StatusBadge status={row.status} label={row.status_label} />
                                        </td>
                                        <td>
                                            <span className="mono">{stamp(row.last_login_at)}</span>
                                        </td>
                                        <td>
                                            <div className="table-actions">
                                                <ActionButton
                                                    icon="eye"
                                                    tip="详情"
                                                    onClick={() => {
                                                        setDetail(row)
                                                        void adminApi
                                                            .operatorDetail(row.id)
                                                            .then((payload) => setDetail(payload))
                                                            .catch(() => setDetail(row))
                                                    }}
                                                />
                                                <ActionButton
                                                    icon="key"
                                                    tip="重置密码"
                                                    disabled={busy === `password-${row.id}`}
                                                    onClick={() => void resetPassword(row)}
                                                />
                                                <ActionButton
                                                    icon="shield"
                                                    tip="重置 TOTP"
                                                    disabled={busy === row.id}
                                                    onClick={() => void run(row.id, () => adminApi.resetOperatorTotp(row.id))}
                                                />
                                                <ActionButton
                                                    icon="lock"
                                                    tip="禁用"
                                                    disabled={row.status !== 'normal' || busy === row.id}
                                                    onClick={() => void run(row.id, () => adminApi.disableOperator(row.id))}
                                                />
                                            </div>
                                        </td>
                                    </tr>
                                ))}
                                {!rows.length && listState !== 'failed' ? (
                                    <tr>
                                        <td colSpan={6}>
                                            {renderReadEmptyState({ data: list?.items, error, texts: OPERATOR_LIST_TEXTS })}
                                        </td>
                                    </tr>
                                ) : null}
                            </tbody>
                        </table>
                    </div>
                )}
                <Pager
                    total={list?.total || 0}
                    page={list?.page || 1}
                    pageSize={list?.page_size || PAGE_SIZE}
                    pages={list?.pages || 0}
                    onChange={setPage}
                />
            </div>

            {tempPassword ? (
                <div className="admin-temp-password">
                    <Icon name="key" />
                    <div>
                        一次性初始口令（只显示这一次，请交给本人并提醒首次登录改密）：
                        <br />
                        <code>{tempPassword}</code>
                    </div>
                </div>
            ) : null}

            {message ? <Notice tone={message.tone}>{message.text}</Notice> : null}

            <FormDialog
                meta={CREATE_DIALOG}
                show={createOpen}
                busy={busy === 'create'}
                submitLabel={busy === 'create' ? '创建中…' : '创建账号'}
                onClose={() => setCreateOpen(false)}
                onSubmit={() => void submitCreate()}
            >
                <div className="grid-2">
                    <div>
                        <label className="field-label" htmlFor="operator-email">
                            账号邮箱
                        </label>
                        <span className="input-wrap w-full">
                            <input
                                id="operator-email"
                                className="input"
                                type="email"
                                placeholder="name@example.com"
                                value={form.email}
                                onChange={(event) => setForm({ ...form, email: event.target.value })}
                            />
                            <button className="input-clear" type="button" aria-label="清除" onClick={() => setForm({ ...form, email: '' })}>
                                <Icon name="close" />
                            </button>
                        </span>
                    </div>
                    <div>
                        <label className="field-label" htmlFor="operator-role">
                            角色
                        </label>
                        <select
                            id="operator-role"
                            className="select"
                            value={form.role}
                            onChange={(event) => setForm({ ...form, role: event.target.value })}
                        >
                            {ROLE_OPTIONS.map((option) => (
                                <option key={option.value} value={option.value}>
                                    {option.label}
                                </option>
                            ))}
                        </select>
                    </div>
                </div>
                <div className="mt-16">
                    <label className="field-label">权限点</label>
                    <div className="row" style={{ gap: 6, flexWrap: 'wrap', marginTop: 8 }}>
                        {PERMISSION_POINTS.map((key) => (
                            <button
                                key={key}
                                className={form.permissions.includes(key) ? 'admin-perm' : 'admin-perm off'}
                                type="button"
                                aria-pressed={form.permissions.includes(key)}
                                onClick={() => toggleFormPermission(key)}
                            >
                                <span className="mono">{key}</span>
                                {PERMISSION_LABELS[key]}
                            </button>
                        ))}
                    </div>
                    <p className="tiny muted mt-8">资金相关权限（finance + approve）需同时勾选才能进入财务页。</p>
                </div>
                <div className="admin-alert mt-16">
                    <Icon name="shield" />
                    <div>创建后系统生成一次性初始密码，运营首次登录必须改密并绑定动态验证器。</div>
                </div>
            </FormDialog>

            <DetailModal
                show={detail !== null}
                icon="shield"
                title={`运营账号 · ${detail?.email || ''}`}
                note="角色、权限点与登录状态一屏核对；重置入口在列表行内。"
                onClose={() => setDetail(null)}
            >
                {detail ? (
                    <div>
                        <Kv label="邮箱">{detail.email}</Kv>
                        <Kv label="角色">{detail.role_label}</Kv>
                        <Kv label="权限点">
                            <PermChips items={detail.permission_items} />
                        </Kv>
                        <Kv label="状态">
                            <StatusBadge status={detail.status} label={detail.status_label} />
                        </Kv>
                        <Kv label="最后登录">
                            <span className="mono">{stamp(detail.last_login_at)}</span>
                        </Kv>
                        <Kv label="首次改密">{detail.must_change_password ? '待完成' : '已完成'}</Kv>
                        <Kv label="动态验证器">{detail.totp_enabled ? '已绑定' : '未绑定'}</Kv>
                        <Kv label="会话版本">
                            <span className="mono">{detail.token_version}</span>
                        </Kv>
                    </div>
                ) : null}
            </DetailModal>
        </>
    )
}

/**
 * 整页入口的薄壳：/admin/operators 仍可访问，但按条14 的深链口径落到系统配置页并选中「运营账号」。
 * URL 保持 /admin/operators（可分享、可刷新）；系统配置页的导航再点其它分组只换内容区。
 */
export default function AdminOperators() {
    return <AdminSysConfig initialSection={OPERATORS_GROUP.key} />
}
