import { useCallback, useEffect, useMemo, useState } from 'react'

import { adminApi, type AdminUserDetail, type AdminUserList, type AdminUserQuery, type AdminUserRow } from '@/services/adminApi'

import AdminConsole from './AdminConsole'
import { Icon } from './AdminNavIcons'
import {
    ActionButton,
    AdminModal,
    CardTitle,
    ErrorState,
    Kv,
    Missing,
    Notice,
    PageHead,
    Pager,
    SectionCard,
    StatusBadge,
    money,
    readStateOf,
    readText,
    renderReadEmptyState,
    stamp,
    type EmptyTexts,
} from './adminUi'

const PAGE_SIZE = 20

const USER_LIST_TEXTS: EmptyTexts = {
    empty: { title: '没有匹配的账号', message: '调整筛选条件后重新查询。' },
    loading: { title: '正在读取用户列表', message: '接口返回后在这里列出账号、角色与订阅状态。' },
    failedTitle: '用户列表读取失败',
}

const STATUS_OPTIONS = [
    { value: '', label: '全部状态' },
    { value: 'normal', label: '正常' },
    { value: 'disabled', label: '已禁用' },
    { value: 'deleted', label: '已删除' },
]

const SUBSCRIPTION_LABELS: Record<string, string> = {
    active: '生效中',
    trial: '试用中',
    expired: '已到期',
    revoked: '已撤销',
}

const SUBSCRIPTION_BADGES: Record<string, string> = {
    active: 'badge badge-emerald',
    trial: 'badge badge-amber',
    expired: 'badge badge-slate',
    revoked: 'badge badge-rose',
}

const WITHDRAW_LABELS: Record<string, string> = {
    pending: '待审核',
    reviewing: '审核中',
    large_review: '大额复核',
    approved: '已通过',
    paid: '已打款',
    rejected: '已驳回',
}

function subscriptionCell(row: AdminUserRow, available: boolean) {
    const code = row.subscription_status || ''
    if (!available || !code) return <span className="muted">—</span>
    return <span className={SUBSCRIPTION_BADGES[code] || 'badge badge-slate'}>{SUBSCRIPTION_LABELS[code] || code}</span>
}

export default function AdminUsers() {
    const [draft, setDraft] = useState({ keyword: '', status: '' })
    const [query, setQuery] = useState<AdminUserQuery>({ page: 1, page_size: PAGE_SIZE })
    const [list, setList] = useState<AdminUserList | null>(null)
    const [error, setError] = useState<string | null>(null)
    const [loading, setLoading] = useState(false)
    const [busy, setBusy] = useState<string | null>(null)
    const [message, setMessage] = useState<{ tone: 'info' | 'danger'; text: string } | null>(null)
    const [detail, setDetail] = useState<AdminUserDetail | null>(null)
    const [detailError, setDetailError] = useState<string | null>(null)
    const [detailId, setDetailId] = useState<string | null>(null)
    const [commissionRatio, setCommissionRatio] = useState('')

    const load = useCallback(async () => {
        setLoading(true)
        setError(null)
        try {
            setList(await adminApi.listUsers(query))
        } catch (err) {
            setError(err instanceof Error ? err.message : '用户列表读取失败，请稍后重试')
        } finally {
            setLoading(false)
        }
    }, [query])

    useEffect(() => {
        void load()
    }, [load])

    const openDetail = async (userId: string) => {
        setDetailId(userId)
        setDetailError(null)
        setMessage(null)
        try {
            const payload = await adminApi.userDetail(userId)
            setDetail(payload)
            setCommissionRatio(payload.commission_ratio_override == null ? '' : String(payload.commission_ratio_override))
        } catch (err) {
            setDetail(null)
            setDetailError(err instanceof Error ? err.message : '用户详情读取失败，请稍后重试')
        }
    }

    const closeDetail = () => {
        setDetailId(null)
        setDetail(null)
        setDetailError(null)
        setCommissionRatio('')
    }

    const run = async (label: string, action: () => Promise<{ message: string }>) => {
        setBusy(label)
        setMessage(null)
        try {
            const result = await action()
            setMessage({ tone: 'info', text: result.message })
            await load()
            return true
        } catch (err) {
            setMessage({ tone: 'danger', text: err instanceof Error ? err.message : '操作没有成功，请稍后重试' })
            return false
        } finally {
            setBusy(null)
        }
    }

    const saveCommission = async () => {
        if (!detail) return
        const text = commissionRatio.trim()
        let ratio: number | null = null
        if (text) {
            const parsed = Number(text)
            if (!Number.isFinite(parsed) || parsed < 0) {
                setMessage({ tone: 'danger', text: '佣金比例必须是 0 到 50 之间的数字。' })
                return
            }
            ratio = parsed > 50 ? 50 : parsed
        }
        setBusy('commission-ratio')
        setMessage(null)
        try {
            const result = await adminApi.setUserCommissionRatio(detail.account.id, ratio)
            setDetail({ ...detail, commission_ratio_override: result.commission_ratio_override })
            setCommissionRatio(
                result.commission_ratio_override == null ? '' : String(result.commission_ratio_override),
            )
            setMessage({
                tone: 'info',
                text:
                    result.commission_ratio_override == null
                        ? '佣金比例已恢复为分档规则。'
                        : `佣金比例已设为 ${result.commission_ratio_override}%。`,
            })
        } catch (err) {
            setMessage({
                tone: 'danger',
                text: err instanceof Error ? err.message : '佣金比例保存失败，请稍后重试。',
            })
        } finally {
            setBusy(null)
        }
    }

    const exportCsv = async () => {
        setBusy('export')
        setMessage(null)
        try {
            const blob = await adminApi.exportUsers(query)
            const url = URL.createObjectURL(blob)
            const anchor = document.createElement('a')
            anchor.href = url
            anchor.download = `users-${new Date().toISOString().slice(0, 10)}.csv`
            document.body.appendChild(anchor)
            anchor.click()
            anchor.remove()
            URL.revokeObjectURL(url)
            setMessage({ tone: 'info', text: '导出已开始，文件只含账号面字段。' })
        } catch (err) {
            setMessage({ tone: 'danger', text: err instanceof Error ? err.message : '导出失败，请稍后重试' })
        } finally {
            setBusy(null)
        }
    }

    const applyFilters = () => {
        setQuery({ keyword: draft.keyword, status: draft.status, page: 1, page_size: PAGE_SIZE })
    }

    const resetFilters = () => {
        setDraft({ keyword: '', status: '' })
        setQuery({ page: 1, page_size: PAGE_SIZE })
    }

    const subscriptionAvailable = list?.subscription.available ?? false
    const rows = useMemo(() => list?.items || [], [list])
    // 首屏没读到（含重试中）算「读取中」，读失败算「失败」：两句话不共用。
    const listState = loading && !list ? 'loading' : readStateOf(list, error)

    const renderSections = () => {
        if (!detail) return null
        const { account, subscription, wallet, commission, withdrawals, realname, invites } = detail
        return (
            <div className="grid-2">
                <SectionCard icon="user" title="账号信息">
                    <Kv label="用户 ID">
                        <span className="mono">{account.id}</span>
                    </Kv>
                    <Kv label="邮箱">{account.email}</Kv>
                    <Kv label="手机号">{account.phone || '—'}</Kv>
                    <Kv label="昵称">{account.nickname || '—'}</Kv>
                    <Kv label="注册时间">
                        <span className="mono">{stamp(account.registered_at || account.created_at)}</span>
                    </Kv>
                    <Kv label="最后登录 IP">
                        <span className="mono">{account.last_login_ip || '—'}</span>
                    </Kv>
                </SectionCard>

                <SectionCard icon="receipt" title="订阅状态">
                    {subscription.available ? (
                        <>
                            <Kv label="当前套餐">{String(subscription.plan_id || '—')}</Kv>
                            <Kv label="状态">
                                <span className={SUBSCRIPTION_BADGES[String(subscription.status)] || 'badge badge-slate'}>
                                    {String(subscription.status_label || subscription.status || '—')}
                                </span>
                            </Kv>
                            <Kv label="开始时间">
                                <span className="mono">{stamp(subscription.start_at)}</span>
                            </Kv>
                            <Kv label="到期时间">
                                <span className="mono">{stamp(subscription.end_at)}</span>
                            </Kv>
                            <Kv label="来源">{String(subscription.source || '—')}</Kv>
                        </>
                    ) : (
                        <Missing reason={subscription.reason} />
                    )}
                </SectionCard>

                <SectionCard icon="coins" title="平台钱包余额">
                    {wallet.available ? (
                        <>
                            <Kv label="可用余额">
                                <span className="num admin-money">{money(wallet.balance_cents)}</span> 元
                            </Kv>
                            <Kv label="冻结中">
                                <span className="num admin-money">{money(wallet.frozen_cents)}</span> 元
                            </Kv>
                            <Kv label="累计充值">
                                {wallet.ledger_available ? (
                                    <>
                                        <span className="num admin-money">{money(wallet.total_recharge_cents)}</span> 元
                                    </>
                                ) : (
                                    <span className="muted">未接入</span>
                                )}
                            </Kv>
                            <Kv label="累计消费">
                                {wallet.ledger_available ? (
                                    <>
                                        <span className="num admin-money">{money(wallet.total_spend_cents)}</span> 元
                                    </>
                                ) : (
                                    <span className="muted">未接入</span>
                                )}
                            </Kv>
                        </>
                    ) : (
                        <Missing reason={wallet.reason} />
                    )}
                </SectionCard>

                <SectionCard icon="percent" title="佣金累计">
                    {commission.available ? (
                        <>
                            <Kv label="有效推广人数">
                                <span className="num">{invites.invitee_count}</span> 人
                            </Kv>
                            <Kv label="已结算">
                                <span className="num admin-money">{money(commission.settled_cents)}</span> 元
                            </Kv>
                            <Kv label="待解冻">
                                <span className="num admin-money">{money(commission.frozen_cents)}</span> 元
                            </Kv>
                        </>
                    ) : (
                        <Missing reason={commission.reason} />
                    )}
                </SectionCard>

                <SectionCard icon="hand-coin" title="提现记录">
                    {withdrawals.available ? (
                        withdrawals.items.length ? (
                            withdrawals.items.map((item, index) => (
                                <Kv key={String(item.id || index)} label={<span className="mono">{String(item.id || '—')}</span>}>
                                    <span className="num admin-money">{money(item.amount_cents)}</span> 元 ·{' '}
                                    <span className="badge badge-slate">
                                        {WITHDRAW_LABELS[String(item.status)] || String(item.status || '—')}
                                    </span>
                                </Kv>
                            ))
                        ) : (
                            <p className="admin-section-missing">暂无提现记录。</p>
                        )
                    ) : (
                        <Missing reason={withdrawals.reason} />
                    )}
                </SectionCard>

                <SectionCard icon="idcard" title="实名状态">
                    {realname.available ? (
                        <>
                            <Kv label="姓名">{String(realname.name_masked || '—')}</Kv>
                            <Kv label="身份证号">
                                <span className="mono">{String(realname.id_card_masked || '—')}</span>
                            </Kv>
                            <Kv label="状态">
                                <span className="badge badge-slate">{String(realname.status_label || realname.status || '—')}</span>
                            </Kv>
                            <Kv label="审核时间">
                                <span className="mono">{stamp(realname.reviewed_at)}</span>
                            </Kv>
                        </>
                    ) : (
                        <Missing reason={realname.reason} />
                    )}
                </SectionCard>

                <SectionCard icon="link" title="邀请关系">
                    <Kv label="本人邀请码">
                        <span className="mono">{invites.invite_code || '未生成'}</span>
                    </Kv>
                    <Kv label="上级推广人">{invites.inviter?.email || '—'}</Kv>
                    <Kv label="已绑定被邀请人">
                        <span className="num">{invites.invitee_count}</span> 人
                    </Kv>
                    <Kv label="注册渠道">{account.register_channel || '—'}</Kv>
                </SectionCard>

                <SectionCard icon="percent" title="佣金比例">
                    <label className="field-label" htmlFor="commission-ratio">
                        比例（%）
                    </label>
                    <span className="input-wrap w-full">
                        <input
                            id="commission-ratio"
                            className="input num"
                            type="number"
                            min={0}
                            max={50}
                            step="0.01"
                            placeholder="留空则按分档规则"
                            value={commissionRatio}
                            onChange={(event) => setCommissionRatio(event.target.value)}
                        />
                    </span>
                    <p className="tiny muted mt-8" style={{ marginBottom: 0 }}>
                        留空即按分档规则；最多 50%，超过按 50 计。
                    </p>
                </SectionCard>
            </div>
        )
    }

    return (
        <AdminConsole active="users" title="用户管理" subtitle="账号检索 · 状态处置 · 订阅与钱包详情" crumb="用户 / 用户管理">
            <PageHead
                title="用户管理"
                desc={
                    <>
                        用户账号、角色、状态与订阅状态的检索与处置。<strong>本页只承载账号、角色与订阅数据</strong>。
                    </>
                }
                actions={
                    <button className="btn btn-secondary btn-sm" type="button" onClick={() => void exportCsv()} disabled={busy === 'export'}>
                        <Icon name="download" />
                        导出 CSV
                    </button>
                }
            />

            <div className="card mt-16">
                <div className="filter-bar">
                    <span className="filter-bar-label">邮箱 / 手机号</span>
                    <span className="input-wrap fw-lg">
                        <input
                            className="input"
                            type="text"
                            placeholder="如 chen@example.com 或 13800005678"
                            value={draft.keyword}
                            onChange={(event) => setDraft({ ...draft, keyword: event.target.value })}
                        />
                        <button className="input-clear" type="button" aria-label="清除" onClick={() => setDraft({ ...draft, keyword: '' })}>
                            <Icon name="close" />
                        </button>
                    </span>
                    <span className="filter-bar-label">状态</span>
                    <select className="select fw-xs" value={draft.status} onChange={(event) => setDraft({ ...draft, status: event.target.value })}>
                        {STATUS_OPTIONS.map((option) => (
                            <option key={option.value} value={option.value}>
                                {option.label}
                            </option>
                        ))}
                    </select>
                    <span className="filter-bar-actions">
                        <button className="btn btn-primary btn-sm" type="button" onClick={applyFilters}>
                            <Icon name="search" />
                            查询
                        </button>
                        <button className="btn btn-ghost btn-sm" type="button" onClick={resetFilters}>
                            <Icon name="refresh" />
                            重置
                        </button>
                    </span>
                </div>
            </div>

            <div className="card mt-16">
                <CardTitle
                    icon="users"
                    hint={readText(
                        list,
                        error,
                        list
                            ? `共 ${list.total} 名用户 · 当前筛选 ${rows.length} 条${subscriptionAvailable ? '' : ' · 订阅数据未接入'}`
                            : ''
                    )}
                >
                    用户列表
                </CardTitle>
                {error ? (
                    <ErrorState message={error} onRetry={() => void load()} />
                ) : (
                    <div className="table-scroll">
                        <table className="table">
                            <thead>
                                <tr>
                                    <th>邮箱</th>
                                    <th>手机号</th>
                                    <th>昵称</th>
                                    <th>角色</th>
                                    <th>状态</th>
                                    <th>注册时间</th>
                                    <th>订阅状态</th>
                                    <th>操作</th>
                                </tr>
                            </thead>
                            <tbody>
                                {rows.map((row) => (
                                    <tr key={row.id}>
                                        <td>{row.email}</td>
                                        <td>
                                            <span className="mono">{row.phone || '—'}</span>
                                        </td>
                                        <td>{row.nickname || '—'}</td>
                                        <td>{row.role_label}</td>
                                        <td>
                                            <StatusBadge status={row.status} label={row.status_label} />
                                        </td>
                                        <td>
                                            <span className="mono">{stamp(row.registered_at)}</span>
                                        </td>
                                        <td title={list?.subscription.reason || undefined}>{subscriptionCell(row, subscriptionAvailable)}</td>
                                        <td>
                                            <div className="table-actions">
                                                <ActionButton icon="eye" tip="详情" onClick={() => void openDetail(row.id)} />
                                                {row.status === 'normal' ? (
                                                    <ActionButton
                                                        icon="lock"
                                                        tip="禁用"
                                                        disabled={busy === row.id}
                                                        onClick={() => void run(row.id, () => adminApi.disableUser(row.id))}
                                                    />
                                                ) : (
                                                    <ActionButton
                                                        icon="unlock"
                                                        tip="启用"
                                                        disabled={busy === row.id}
                                                        onClick={() => void run(row.id, () => adminApi.enableUser(row.id))}
                                                    />
                                                )}
                                                <ActionButton
                                                    icon="trash"
                                                    tip="删除"
                                                    disabled={busy === row.id || row.status === 'deleted'}
                                                    onClick={() => void run(row.id, () => adminApi.deleteUser(row.id))}
                                                />
                                                <ActionButton
                                                    icon="enter"
                                                    tip="强制下线"
                                                    disabled={busy === row.id}
                                                    onClick={() => void run(row.id, () => adminApi.forceLogout(row.id))}
                                                />
                                            </div>
                                        </td>
                                    </tr>
                                ))}
                                {!rows.length && listState !== 'failed' ? (
                                    <tr>
                                        <td colSpan={8}>
                                            {renderReadEmptyState({ data: list?.items, error, texts: USER_LIST_TEXTS })}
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
                    onChange={(page) => setQuery({ ...query, page })}
                />
            </div>

            {message && detailId === null ? <Notice tone={message.tone}>{message.text}</Notice> : null}


            <AdminModal
                show={detailId !== null}
                icon="user"
                title={`用户详情 · ${detail?.account.email || ''}`}
                note="账号信息、订阅、钱包余额、佣金累计、提现记录、实名状态、邀请关系、佣金比例共 8 个区块。"
                onClose={closeDetail}
                footer={
                    <>
                        <button className="btn btn-ghost" type="button" onClick={closeDetail}>
                            关闭
                        </button>
                        <button
                            className="btn btn-secondary"
                            type="button"
                            disabled={!detail || busy === 'commission-ratio'}
                            onClick={() => void saveCommission()}
                        >
                            确定
                        </button>
                    </>
                }
            >
                {detailError ? <ErrorState message={detailError} onRetry={detailId ? () => void openDetail(detailId) : undefined} /> : null}
                {message ? <Notice tone={message.tone}>{message.text}</Notice> : null}
                {detail ? renderSections() : null}
                {detailId !== null && !detail && !detailError ? (
                    <p className="admin-section-missing">正在读取账号详情…</p>
                ) : null}
            </AdminModal>
        </AdminConsole>
    )
}
