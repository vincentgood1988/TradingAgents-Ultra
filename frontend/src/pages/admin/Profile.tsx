import { FormEvent, useState } from 'react'
import { useNavigate } from 'react-router-dom'

import { AdminApiError, adminApi, adminPageUrl, writeAdminToken } from '@/services/adminApi'

import AdminConsole from './AdminConsole'
import AdminQr from './AdminQr'
import { Icon } from './AdminNavIcons'
import { AdminModal, ErrorState, EmptyState, Kv, Notice, PageHead, PermChips, pendingText, stamp } from './adminUi'
import { useAdminData } from './useAdminData'
import { OTP_LENGTH, useTotpEnroll } from './useTotpEnroll'

/** 动态验证器一行：状态徽标 + 启用/关闭入口，两个动作由父组件给（都要走二次确认）。 */
export function TotpStatusRow({
    enabled,
    onEnable,
    onDisable,
}: {
    enabled: boolean
    onEnable: () => void
    onDisable: () => void
}) {
    return (
        <Kv label="动态验证器">
            <span className="row" style={{ gap: 8 }}>
                <span className={enabled ? 'badge badge-emerald' : 'badge badge-slate'}>{enabled ? '已绑定' : '未绑定'}</span>
                <button
                    className="btn btn-ghost btn-sm"
                    type="button"
                    onClick={() => (enabled ? onDisable() : onEnable())}
                >
                    {enabled ? '关闭' : '启用'}
                </button>
            </span>
        </Kv>
    )
}

/** 昵称位置只放邮箱首字：静态稿的头像也是一个字。 */
export function initialOf(email: string): string {
    return (email || '运').slice(0, 1).toUpperCase()
}

/** 登录记录只做展示整形：时间压到分钟，结果给对应色彩。 */
export function loginRows(
    items: { id: number; created_at: string; ip: string; device: string; result: string; result_label: string }[]
) {
    return items.map((item) => ({
        ...item,
        created_at: stamp(item.created_at),
        result_class: item.result === 'success' ? 'badge badge-emerald' : 'badge badge-rose',
    }))
}

export default function AdminProfile() {
    const navigate = useNavigate()
    const page = useAdminData(async () => {
        const [profile, logins] = await Promise.all([adminApi.profile(), adminApi.profileLogins()])
        return { profile, logins }
    }, '个人中心读取失败，请稍后重试')
    const { load } = page

    const [current, setCurrent] = useState('')
    const [next, setNext] = useState('')
    const [confirm, setConfirm] = useState('')
    const [error, setError] = useState<string | null>(null)
    const [saved, setSaved] = useState<string | null>(null)
    const [busy, setBusy] = useState(false)

    const [totpDialog, setTotpDialog] = useState<'enable' | 'disable' | null>(null)
    const [totpPassword, setTotpPassword] = useState('')
    const [totpCode, setTotpCode] = useState('')
    const [totpError, setTotpError] = useState<string | null>(null)
    const [totpBusy, setTotpBusy] = useState(false)
    const [totpNotice, setTotpNotice] = useState<string | null>(null)

    const account = page.data?.profile.account
    const rows = loginRows(page.data?.logins.items || [])

    /** 令牌失效回登录页；其余错误留在弹窗里，由这一处统一往上抛。 */
    const totpFailure = (err: unknown) => {
        if (err instanceof AdminApiError && err.status === 401) {
            writeAdminToken(null)
            navigate(adminPageUrl('login'), { replace: true })
            return true
        }
        return false
    }

    // 申请种子、扫码、输码启用与首登引导共用同一套动作；这里只补「成功后刷新账号状态」。
    const enroll = useTotpEnroll({ fallback: '启用没有完成，请核对动态码后重试', onFailure: totpFailure, onDone: load })

    const openEnableTotp = async () => {
        setTotpDialog('enable')
        setTotpNotice(null)
        setTotpError(null)
        await enroll.start()
    }

    const openDisableTotp = () => {
        setTotpDialog('disable')
        setTotpPassword('')
        setTotpCode('')
        setTotpNotice(null)
        setTotpError(null)
    }

    const closeTotpDialog = () => {
        setTotpDialog(null)
        setTotpError(null)
    }

    const submitEnableTotp = async () => {
        if (!(await enroll.submit())) return
        setTotpDialog(null)
        setTotpNotice('动态验证器已启用，下次登录需要输入 6 位动态码')
    }

    const submitDisableTotp = async () => {
        if (totpBusy) return
        const password = totpPassword.trim()
        const code = totpCode.trim()
        if (!password && !code) {
            setTotpError('关闭动态验证器需要二次校验：请输入当前密码或 6 位动态码')
            return
        }
        setTotpBusy(true)
        setTotpError(null)
        try {
            await adminApi.disableTotp({ password: password || undefined, code: code || undefined })
            setTotpDialog(null)
            setTotpNotice('动态验证器已关闭，登录恢复为验证码 + 密码')
            await load()
        } catch (err) {
            if (!totpFailure(err)) setTotpError(err instanceof Error ? err.message : '关闭没有完成，请核对凭据后重试')
        } finally {
            setTotpBusy(false)
        }
    }

    const submit = async (event: FormEvent<HTMLFormElement>) => {
        event.preventDefault()
        if (busy) return
        setSaved(null)
        if (next !== confirm) {
            setError('两次输入的新密码不一致')
            return
        }
        setBusy(true)
        setError(null)
        try {
            const result = await adminApi.changeProfilePassword(current, next, confirm)
            setSaved(result.message || '密码已更新')
            setCurrent('')
            setNext('')
            setConfirm('')
            await load()
        } catch (err) {
            if (err instanceof AdminApiError && err.status === 401) {
                writeAdminToken(null)
                navigate(adminPageUrl('login'), { replace: true })
                return
            }
            setError(err instanceof Error ? err.message : '密码没有保存成功，请稍后重试')
        } finally {
            setBusy(false)
        }
    }

    const logout = async () => {
        try {
            await adminApi.logout()
        } finally {
            writeAdminToken(null)
            navigate(adminPageUrl('login'), { replace: true })
        }
    }

    return (
        <AdminConsole active="profile" title="个人中心" subtitle="账号 · 权限点 · 密码 · TOTP" crumb="个人 / 个人中心">
            <PageHead title="个人中心" desc="本人账号信息、权限点、密码与动态验证器管理，以及最近的登录记录。" />
            {page.error ? (
                <div className="card mt-16">
                    <ErrorState message={page.error} onRetry={() => void load()} />
                </div>
            ) : null}
            <div className="admin-profile-grid mt-16">
                <div className="card">
                    <div className="card-head">
                        <h2 className="card-title">
                            <span className="icon-chip chip-amber">
                                <Icon name="user" />
                            </span>
                            我的账号
                        </h2>
                        <span className="badge badge-amber">{account ? account.role_label : pendingText(page.error)}</span>
                    </div>
                    <div className="row" style={{ gap: 12 }}>
                        <span className="admin-profile-avatar">{initialOf(account?.email || '')}</span>
                        <div>
                            <div className="strong">{account ? account.email : pendingText(page.error)}</div>
                            <div className="tiny muted">
                                账号 ID · <span className="mono">{account ? account.id || '—' : '—'}</span>
                            </div>
                        </div>
                    </div>
                    <div className="divider" />
                    <div className="field-label">权限点</div>
                    <div className="row" style={{ gap: 6 }}>
                        {account ? (
                            <PermChips items={account.permission_items} />
                        ) : (
                            <span className="tiny muted">{pendingText(page.error)}</span>
                        )}
                    </div>
                    <div className="divider" />
                    <Kv label="最后登录">
                        <span className="mono">{account ? stamp(account.last_login_at) : '—'}</span>
                    </Kv>
                    <Kv label="登录 IP">
                        <span className="mono">{account ? account.last_login_ip || '—' : '—'}</span>
                    </Kv>
                    {account ? (
                        <TotpStatusRow
                            enabled={account.totp_enabled}
                            onEnable={() => void openEnableTotp()}
                            onDisable={openDisableTotp}
                        />
                    ) : (
                        <Kv label="动态验证器">
                            <span className="badge badge-slate">—</span>
                        </Kv>
                    )}
                    {totpNotice ? <Notice tone="info">{totpNotice}</Notice> : null}
                    <button className="btn btn-secondary w-full mt-16" type="button" onClick={() => void logout()}>
                        <Icon name="logout" />
                        登出
                    </button>
                </div>
                <div className="stack">
                    <div className="card">
                        <div className="card-head">
                            <h2 className="card-title">
                                <span className="icon-chip chip-amber">
                                    <Icon name="key" />
                                </span>
                                修改密码
                            </h2>
                            <span className="card-hint">90 天未改会提醒</span>
                        </div>
                        <form onSubmit={(event) => void submit(event)}>
                            <div className="grid-2">
                                <div>
                                    <label className="field-label" htmlFor="profile-current">
                                        当前密码
                                    </label>
                                    <input
                                        className="input"
                                        id="profile-current"
                                        type="password"
                                        autoComplete="current-password"
                                        value={current}
                                        onChange={(event) => setCurrent(event.target.value)}
                                    />
                                </div>
                                <div>
                                    <label className="field-label" htmlFor="profile-next">
                                        新密码
                                    </label>
                                    <input
                                        className="input"
                                        id="profile-next"
                                        type="password"
                                        placeholder="至少 12 位"
                                        autoComplete="new-password"
                                        value={next}
                                        onChange={(event) => setNext(event.target.value)}
                                    />
                                    <p className="tiny muted mt-8" style={{ marginBottom: 0 }}>
                                        需包含大小写字母、数字与符号。
                                    </p>
                                </div>
                                <div>
                                    <label className="field-label" htmlFor="profile-confirm">
                                        确认新密码
                                    </label>
                                    <input
                                        className="input"
                                        id="profile-confirm"
                                        type="password"
                                        placeholder="再次输入新密码"
                                        autoComplete="new-password"
                                        value={confirm}
                                        onChange={(event) => setConfirm(event.target.value)}
                                    />
                                </div>
                            </div>
                            <div className="row mt-16">
                                <button className="btn btn-primary btn-sm" type="submit" disabled={busy}>
                                    <Icon name="check" />
                                    更新密码
                                </button>
                                <span className="tiny muted">修改后会强制其他设备重新登录。</span>
                            </div>
                        </form>
                        {error ? <Notice tone="danger">{error}</Notice> : null}
                        {saved ? <Notice tone="info">{saved}</Notice> : null}
                    </div>
                    <div className="card">
                        <div className="card-head">
                            <h2 className="card-title">
                                <span className="icon-chip chip-amber">
                                    <Icon name="clock" />
                                </span>
                                登录记录
                            </h2>
                            <span className="card-hint">最近 5 条</span>
                        </div>
                        <div className="table-scroll">
                            <table className="table">
                                <thead>
                                    <tr>
                                        <th>时间</th>
                                        <th>IP</th>
                                        <th>设备</th>
                                        <th>结果</th>
                                    </tr>
                                </thead>
                                <tbody>
                                    {rows.map((item) => (
                                        <tr key={item.id}>
                                            <td>
                                                <span className="mono">{item.created_at}</span>
                                            </td>
                                            <td>
                                                <span className="mono">{item.ip}</span>
                                            </td>
                                            <td>{item.device}</td>
                                            <td>
                                                <span className={item.result_class}>{item.result_label}</span>
                                            </td>
                                        </tr>
                                    ))}
                                    {!rows.length ? (
                                        <tr>
                                            <td colSpan={4}>
                                                <EmptyState title="还没有登录记录" message="本人登录成功后，这里会列出时间、地址、设备与结果。" />
                                            </td>
                                        </tr>
                                    ) : null}
                                </tbody>
                            </table>
                        </div>
                    </div>
                </div>
            </div>
            <AdminModal
                show={totpDialog === 'enable'}
                icon="shield"
                title="启用动态验证器"
                note="用验证器 App 扫码后输入 6 位动态码；启用后每次登录都要填。"
                onClose={closeTotpDialog}
                footer={
                    <>
                        <button className="btn btn-ghost" type="button" onClick={closeTotpDialog}>
                            取消
                        </button>
                        <button className="btn btn-secondary" type="button" disabled={enroll.busy} onClick={() => void enroll.start()}>
                            <Icon name="refresh" />
                            刷新二维码
                        </button>
                        <button className="btn btn-primary" type="button" disabled={enroll.busy} onClick={() => void submitEnableTotp()}>
                            {enroll.busy ? '启用中…' : '确认启用'}
                        </button>
                    </>
                }
            >
                <div className="row items-start" style={{ gap: 16 }}>
                    <AdminQr uri={enroll.issue?.otpauth_uri || ''} />
                    <div className="flex-1">
                        <p className="small muted mt-0">
                            手动输入密钥 <span className="mono">{enroll.issue?.display_secret || '———— ———— ————'}</span>。
                        </p>
                        <label className="field-label">输入 6 位动态码</label>
                        <div className="admin-otp">
                            {enroll.digits.map((digit, index) => (
                                <input
                                    key={index}
                                    className="input"
                                    type="text"
                                    inputMode="numeric"
                                    maxLength={1}
                                    value={digit}
                                    aria-label={`动态码第 ${index + 1} 位`}
                                    onChange={(event) => enroll.onDigit(index, event.target.value)}
                                />
                            ))}
                        </div>
                        {enroll.error ? <Notice tone="danger">{enroll.error}</Notice> : null}
                    </div>
                </div>
            </AdminModal>
            <AdminModal
                show={totpDialog === 'disable'}
                icon="alert"
                title="关闭动态验证器"
                note="关闭后只剩验证码 + 密码登录。这一步不可撤销地降低账号强度，请确认是你本人在操作。"
                onClose={closeTotpDialog}
                footer={
                    <>
                        <button className="btn btn-ghost" type="button" onClick={closeTotpDialog}>
                            取消
                        </button>
                        <button className="btn btn-primary" type="button" disabled={totpBusy} onClick={() => void submitDisableTotp()}>
                            {totpBusy ? '关闭中…' : '确认关闭'}
                        </button>
                    </>
                }
            >
                <div className="modal-warn">
                    <Icon name="alert" />
                    <div>二次校验：当前密码或 6 位动态码，填一项即可；两项都填时必须都对。关闭会清掉已绑定的种子。</div>
                </div>
                <div className="grid-2 mt-16">
                    <div>
                        <label className="field-label" htmlFor="totp-disable-password">
                            当前密码
                        </label>
                        <input
                            className="input"
                            id="totp-disable-password"
                            type="password"
                            autoComplete="current-password"
                            value={totpPassword}
                            onChange={(event) => setTotpPassword(event.target.value)}
                        />
                    </div>
                    <div>
                        <label className="field-label" htmlFor="totp-disable-code">
                            动态码（六位）
                        </label>
                        <input
                            className="input"
                            id="totp-disable-code"
                            type="text"
                            inputMode="numeric"
                            maxLength={OTP_LENGTH}
                            value={totpCode}
                            onChange={(event) => setTotpCode(event.target.value.replace(/\D/g, ''))}
                        />
                    </div>
                </div>
                {totpError ? <Notice tone="danger">{totpError}</Notice> : null}
            </AdminModal>
        </AdminConsole>
    )
}
