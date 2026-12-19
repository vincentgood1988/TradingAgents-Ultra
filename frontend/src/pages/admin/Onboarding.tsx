import { FormEvent, useEffect, useMemo, useRef, useState } from 'react'
import { useNavigate } from 'react-router-dom'

import {
    AdminApiError,
    adminApi,
    adminPageUrl,
    adminPath,
    passwordStrength,
    strengthLabel,
    type AdminMe,
} from '@/services/adminApi'
import { AdminBrand, AdminPage } from './AdminShell'
import AdminQr from './AdminQr'
import { IconAlert, IconBolt, IconCheck, IconKey, IconRefresh, IconShield } from './AdminIcons'
import { useTotpEnroll } from './useTotpEnroll'

/** 运营端根路径：前缀优先取会话里的 admin_path，没有就按 adminPath() 推，页面里不写死前缀。 */
const adminRootUrl = (sessionPath?: string) => `/${sessionPath || adminPath()}`

/** 步骤条列数跟着实际步数走：首登只剩两档，样式表里的三列是三步时留下的。 */
const STEP_COLUMNS = { gridTemplateColumns: 'repeat(2, minmax(0, 1fr))' }

/**
 * ``me()`` 在账号字段之外还下发全局二次验证开关 ``totp_required``。
 * 该字段可缺省：取不到就按「仍要求绑定」处理，安全步骤不因缺字段默认放开。
 */
type AdminMePolicy = AdminMe & { totp_required?: boolean }

/** 首登两步：改密 → 绑验证器；两步都完成就直接进运营端，页面上没有第三步。 */
export default function AdminOnboarding() {
    const navigate = useNavigate()
    const [me, setMe] = useState<AdminMePolicy | null>(null)
    const [loadError, setLoadError] = useState<string | null>(null)
    const [newPassword, setNewPassword] = useState('')
    const [confirmPassword, setConfirmPassword] = useState('')
    const [passwordError, setPasswordError] = useState<string | null>(null)
    const [passwordSaved, setPasswordSaved] = useState(false)
    const [busy, setBusy] = useState<'password' | 'reload' | null>(null)
    const inputs = useRef<Array<HTMLInputElement | null>>([])

    // 两步的完成态只认账号状态：改密后 must_change_password 转 false，绑好后 totp_enabled 转 true。
    // 全局不要求二次验证时，绑定这一步直接算完成；开关取不到（老后端）仍按「要求」判定。
    const passwordDone = me !== null && !me.must_change_password
    const totpDone = me !== null && (me.totp_required === false || me.totp_enabled)
    const finished = passwordDone && totpDone
    // 步进只有两档；都完成时没有「第几步」可言，交给下面的跳转占位。
    const step: 1 | 2 | null = finished ? null : passwordDone ? 2 : 1
    const strength = useMemo(() => passwordStrength(newPassword), [newPassword])

    const load = async () => {
        setBusy('reload')
        setLoadError(null)
        try {
            setMe(await adminApi.me())
        } catch (err) {
            if (err instanceof AdminApiError && err.status === 401) {
                navigate(adminPageUrl('login'), { replace: true })
                return
            }
            setLoadError(err instanceof Error ? err.message : '账号状态读取失败，请稍后重试')
        } finally {
            setBusy(null)
        }
    }

    // 启用成功后只刷新账号状态：绑定动作本身由这个 hook 收口，两页共用一套。
    // load 只管读 me，绝不回头调 enroll；签发种子一律走下面那条以 step 为 key 的 effect。
    const enroll = useTotpEnroll({ fallback: '绑定没有完成，请核对动态码后重试', onDone: load, inputs })
    const { issue, digits, error: totpError, onDigit } = enroll

    useEffect(() => {
        void load()
        // 只在进入页面时读一次账号状态
        // eslint-disable-next-line react-hooks/exhaustive-deps
    }, [])

    // 跨进第 2 步时申请一次种子。绑定成功只会让 step 离开 2（都完成即为 null），
    // deps 不会再回到 2，因此刚启用的种子不会被下一次刷新再签一遍；已绑好的账号 step 一开始就不是 2。
    useEffect(() => {
        if (step === 2) void enroll.start()
        // 只认步进变化：enroll 每次渲染都是新闭包，不能进 deps
        // eslint-disable-next-line react-hooks/exhaustive-deps
    }, [step])

    // 两步都完成就自动进运营端，用户零点击；replace 让返回键退不回这张已作废的引导页。
    useEffect(() => {
        if (!finished) return
        navigate(adminRootUrl(me?.admin_path), { replace: true })
        // 只在「刚变成都完成」这一刻跳一次；navigate 每次渲染都是新闭包，不能进 deps
        // eslint-disable-next-line react-hooks/exhaustive-deps
    }, [finished])

    const submitPassword = async (event: FormEvent<HTMLFormElement>) => {
        event.preventDefault()
        if (busy) return
        if (newPassword !== confirmPassword) {
            setPasswordError('两次输入的新密码不一致')
            return
        }
        setBusy('password')
        setPasswordError(null)
        try {
            await adminApi.changePassword('', newPassword)
            setPasswordSaved(true)
            setNewPassword('')
            setConfirmPassword('')
            await load()
        } catch (err) {
            setPasswordError(err instanceof Error ? err.message : '密码没有保存成功，请稍后重试')
        } finally {
            setBusy(null)
        }
    }

    if (loadError) {
        return (
            <AdminPage wide>
                <AdminBrand icon={<IconShield />} title="首次登录引导" />
                <div className="card">
                    <div className="empty">
                        <IconAlert />
                        <div className="empty-title">账号状态读取失败</div>
                        <div>{loadError}</div>
                        <button className="btn btn-secondary mt-12" type="button" onClick={() => void load()}>
                            重新加载
                        </button>
                    </div>
                </div>
            </AdminPage>
        )
    }

    // 跳转还没落地时给一块占位，别让页面在卸载前闪成空白。
    if (finished) {
        return (
            <AdminPage wide>
                <AdminBrand icon={<IconShield />} title="首次登录引导" />
                <div className="card">
                    <div className="empty">
                        <IconCheck />
                        <div className="empty-title">跳转中…</div>
                        <div>账号初始化已完成，正在打开运营端。</div>
                    </div>
                </div>
            </AdminPage>
        )
    }

    return (
        <AdminPage wide>
            <AdminBrand icon={<IconShield />} title="首次登录引导" />
            <div className="card">
                <div className="card-head">
                    <h2 className="card-title">
                        <span className="icon-chip chip-amber">
                            <IconBolt />
                        </span>
                        两步完成账号初始化
                    </h2>
                    <span className="card-hint">当前第 {step ?? 1} 步</span>
                </div>
                <div className="admin-steps" style={STEP_COLUMNS}>
                    <div className={passwordDone ? 'admin-step done' : 'admin-step active'}>
                        <span className="admin-step-no">{passwordDone ? <IconCheck /> : 1}</span>修改密码
                    </div>
                    <div className={totpDone ? 'admin-step done' : passwordDone ? 'admin-step active' : 'admin-step'}>
                        <span className="admin-step-no">{totpDone ? <IconCheck /> : 2}</span>绑定验证器
                    </div>
                </div>
            </div>

            {passwordDone ? null : (
                <div className="card mt-16">
                    <div className="card-head">
                        <h2 className="card-title">
                            <span className="icon-chip chip-emerald">
                                <IconKey />
                            </span>
                            ① 修改初始密码
                        </h2>
                        <span className="badge badge-amber">待完成</span>
                    </div>
                    <form onSubmit={submitPassword} autoComplete="off">
                        <div className="grid-2">
                            <div>
                                <label className="field-label" htmlFor="admin-new-password">
                                    新密码
                                </label>
                                <input
                                    id="admin-new-password"
                                    className="input"
                                    type="password"
                                    value={newPassword}
                                    autoComplete="new-password"
                                    onChange={(event) => setNewPassword(event.target.value)}
                                />
                            </div>
                            <div>
                                <label className="field-label" htmlFor="admin-confirm-password">
                                    确认新密码
                                </label>
                                <input
                                    id="admin-confirm-password"
                                    className="input"
                                    type="password"
                                    value={confirmPassword}
                                    autoComplete="new-password"
                                    onChange={(event) => setConfirmPassword(event.target.value)}
                                />
                            </div>
                        </div>
                        <p className="tiny muted mt-12">
                            强度：{strengthLabel(strength)} · 需 ≥ 12 位，包含大小写字母、数字与符号，且不得与初始密码相同。
                        </p>
                        <div className="bar mt-8">
                            <i style={{ width: `${Math.max(strength, 4)}%` }} />
                        </div>
                        {passwordError ? (
                            <div className="admin-alert danger mt-12" role="alert">
                                <IconAlert />
                                <div>{passwordError}</div>
                            </div>
                        ) : null}
                        {passwordSaved && !passwordError ? (
                            <div className="admin-alert mt-12">
                                <IconCheck />
                                <div>新密码已生效，请继续绑定动态验证器。</div>
                            </div>
                        ) : null}
                        <div className="row mt-16">
                            <button className="btn btn-primary" type="submit" disabled={busy === 'password'}>
                                {busy === 'password' ? '保存中…' : '保存并继续'}
                            </button>
                        </div>
                    </form>
                </div>
            )}

            {/* 种子只在 step === 2 时签发，卡片跟着同一条判据走：第一步不画空壳二维码，也不留占位密钥。 */}
            {step === 2 ? (
                <div className="card mt-16">
                    <div className="card-head">
                        <h2 className="card-title">
                            <span className="icon-chip chip-amber">
                                <IconShield />
                            </span>
                            ② 绑定动态验证器
                        </h2>
                        <span className="card-hint">TOTP · 30 秒刷新</span>
                    </div>
                    <div className="row items-start" style={{ gap: 16 }}>
                        <AdminQr uri={issue?.otpauth_uri || ''} />
                        <div className="flex-1">
                            <p className="small muted mt-0">
                                用验证器 App 扫描左侧二维码，或手动输入密钥{' '}
                                <span className="mono">{issue?.display_secret || '———— ———— ————'}</span>。
                            </p>
                            <label className="field-label">输入 6 位动态码</label>
                            <div className="admin-otp">
                                {digits.map((digit, index) => (
                                    <input
                                        key={index}
                                        ref={(node) => {
                                            inputs.current[index] = node
                                        }}
                                        className="input"
                                        type="text"
                                        inputMode="numeric"
                                        maxLength={1}
                                        value={digit}
                                        placeholder="·"
                                        onChange={(event) => onDigit(index, event.target.value)}
                                    />
                                ))}
                            </div>
                            {totpError ? (
                                <div className="admin-alert mt-8" role="alert">
                                    <IconAlert />
                                    <div>{totpError}</div>
                                </div>
                            ) : null}
                        </div>
                    </div>
                    <div className="row mt-16">
                        <button className="btn btn-secondary btn-sm" type="button" onClick={() => void enroll.start()}>
                            <IconRefresh />
                            刷新二维码
                        </button>
                        <button className="btn btn-primary" type="button" disabled={enroll.busy} onClick={() => void enroll.submit()}>
                            {enroll.busy ? '绑定中…' : '绑定并继续'}
                        </button>
                    </div>
                </div>
            ) : null}
        </AdminPage>
    )
}
