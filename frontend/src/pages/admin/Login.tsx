import { ClipboardEvent, FormEvent, KeyboardEvent, useRef, useState } from 'react'
import { useNavigate } from 'react-router-dom'

import { adminApi, adminPageUrl, AdminApiError, type AdminLoginPayload } from '@/services/adminApi'
import { AdminBrand, AdminPage } from './AdminShell'
import { IconAlert, IconChart, IconClear, IconEnter, IconLock, IconRefresh } from './AdminIcons'

const OTP_LENGTH = 6

/** 登录两段式的两个步骤：先账号卡，后端明确回「需要动态码」后再切独立的动态码卡。 */
type LoginStep = 'account' | 'totp'

/**
 * 登录上行体：动态码只在该账号确实要校验时才带。
 * 空串不写进 body，后端据此区分「这次没填」和「填了个空的」。
 */
export function buildLoginPayload(email: string, password: string, captcha: string, totp: string): AdminLoginPayload {
    const payload: AdminLoginPayload = { email, password, captcha }
    const code = (totp || '').trim()
    if (code) payload.totp = code
    return payload
}

/** 后端在该账号需要动态码的 401 上带 totp 标记，前端据此从账号卡切到动态码卡。 */
export function totpRequired(err: unknown): boolean {
    return err instanceof AdminApiError && err.code === 'required'
}

/** 400 里只有验证码类错误需要退回第一步重填；其它 400 留在动态码卡上显示原因。 */
function captchaRejected(err: unknown): err is AdminApiError {
    return err instanceof AdminApiError && err.status === 400 && err.message.includes('验证码')
}

/**
 * 图形验证码：只画在第一步账号卡上，图与「换一张」都只走这一处。
 * 写成普通渲染函数而不是组件：验证码只有这一处，没必要多一层组件边界；
 * 页面元素树也只有一层，控件与回调在同一处读得到。
 */
function captchaField(props: { value: string; url: string; onChange: (value: string) => void; onRefresh: () => void }) {
    return (
        <div>
            <label className="field-label" htmlFor="admin-captcha">
                图形验证码
            </label>
            <div className="admin-captcha-row">
                <span className="input-wrap" style={{ flex: '1 1 auto', minWidth: 0 }}>
                    <input
                        id="admin-captcha"
                        className="input"
                        type="text"
                        placeholder="请输入右侧 4 位字符"
                        value={props.value}
                        onChange={(event) => props.onChange(event.target.value)}
                    />
                    <button className="input-clear" type="button" aria-label="清除" onClick={() => props.onChange('')}>
                        <IconClear />
                    </button>
                </span>
                <img className="admin-captcha" src={props.url} width={108} height={38} alt="图形验证码" />
                <button
                    aria-label="换一张"
                    className="icon-btn tip"
                    type="button"
                    data-tip="换一张"
                    onClick={props.onRefresh}
                >
                    <IconRefresh />
                </button>
            </div>
            <p className="tiny muted mt-12">验证码由服务端生成，120 秒有效，输错或超时请点击刷新</p>
        </div>
    )
}

/**
 * 运营账号登录页：两段式，两步各一张卡。
 *
 * 第一步「运营账号登录」：账号 + 口令 + 图形验证码，不画任何动态码输入框。
 * 第二步「动态码验证」：后端明确回 401 + `X-TA-Totp: required` 后出现，只画 6 位动态码（账号卡收起），
 * 并带「返回上一步」。未开启动态验证器的账号一次提交就登录成功，第二步不会出现。
 *
 * 图形验证码只在第一步校验：第二张卡带非空动态码，后端把动态码本身当第二凭证，
 * 不再消费验证码。因此「返回上一步」仍要重解一张新图（第一段已消费掉上一张）。
 */
export default function AdminLogin() {
    const navigate = useNavigate()
    const [step, setStep] = useState<LoginStep>('account')
    const [email, setEmail] = useState('')
    const [password, setPassword] = useState('')
    const [captcha, setCaptcha] = useState('')
    const [captchaUrl, setCaptchaUrl] = useState(() => adminApi.captchaUrl())
    const [error, setError] = useState<string | null>(null)
    const [busy, setBusy] = useState(false)
    const [digits, setDigits] = useState<string[]>(Array.from({ length: OTP_LENGTH }, () => ''))
    const otpInputs = useRef<Array<HTMLInputElement | null>>([])

    const refreshCaptcha = () => {
        setCaptcha('')
        setCaptchaUrl(adminApi.captchaUrl())
    }

    const clearDigits = () => setDigits(Array.from({ length: OTP_LENGTH }, () => ''))

    /**
     * 填动态码：单格敲字只填这一格并前进；整串（粘贴验证器 App 里的 6 位码）从当前格起逐格填满。
     * 粘贴是从验证器复制的常见路径，只留最后一位等于把 6 位码吃掉 5 位。
     */
    const onDigit = (index: number, value: string) => {
        const typed = value.replace(/\D/g, '')
        if (typed.length > 1) {
            const filled = typed.slice(0, OTP_LENGTH - index)
            setDigits((current) => {
                const next = current.slice()
                filled.split('').forEach((digit, offset) => {
                    next[index + offset] = digit
                })
                return next
            })
            // 焦点落在填完后的下一格；填满 6 格就停在最后一格
            otpInputs.current[Math.min(index + filled.length, OTP_LENGTH - 1)]?.focus()
            return
        }
        const next = typed.slice(-1)
        setDigits((current) => current.map((item, position) => (position === index ? next : item)))
        if (next && index + 1 < OTP_LENGTH) otpInputs.current[index + 1]?.focus()
    }

    /**
     * 粘贴：格子有 maxLength=1，浏览器会把整串先截成 1 位再触发 change，
     * 所以粘贴必须自己取剪贴板原文再分发，否则 6 位码在 change 里只剩 1 位。
     */
    const onPaste = (index: number, event: ClipboardEvent<HTMLInputElement>) => {
        const text = event.clipboardData?.getData('text') ?? ''
        if (!/\d/.test(text)) return
        event.preventDefault()
        onDigit(index, text)
    }

    /**
     * 退格：本格有值就清本格，本格本来就空就退回去清上一格。
     * 两种情况都把焦点移到上一格，输错不用拿鼠标点回去。
     */
    const onDigitKeyDown = (index: number, event: KeyboardEvent<HTMLInputElement>) => {
        if (event.key !== 'Backspace') return
        event.preventDefault()
        setDigits((current) => {
            const next = current.slice()
            if (next[index]) next[index] = ''
            else if (index > 0) next[index - 1] = ''
            return next
        })
        if (index > 0) otpInputs.current[index - 1]?.focus()
    }

    const signIn = async (totp: string) => {
        const session = await adminApi.login(
            buildLoginPayload(email.trim(), password, captcha.trim(), totp)
        )
        navigate(adminPageUrl('onboarding'), { replace: true, state: { account: session.account } })
    }

    const submit = async (event: FormEvent<HTMLFormElement>) => {
        event.preventDefault()
        if (busy) return
        setBusy(true)
        setError(null)
        try {
            await signIn(step === 'totp' ? digits.join('') : '')
        } catch (err) {
            if (step === 'account' && totpRequired(err)) {
                // 阶段一已过：口令对，只是这次没带动态码。切第二张卡，不把它当失败报。
                setStep('totp')
                clearDigits()
            } else if (step === 'totp' && captchaRejected(err)) {
                // 第二段本不该再验图形码；真回 400（验证码类）说明账号策略在两步之间变了，
                // 回第一步重新过验证码，别把人卡在没有输入框的第二张卡上。
                setStep('account')
                setError(err.message)
            } else {
                setError(err instanceof AdminApiError ? err.message : '登录没有成功，请稍后重试')
            }
            // 这张验证码已被后端消费，下一步要用必须换新的。
            refreshCaptcha()
        } finally {
            setBusy(false)
        }
    }

    /** 返回上一步：账号与口令保留，动态码清空，验证码重解一张（一次性，不复用）。 */
    const backToAccount = () => {
        setStep('account')
        clearDigits()
        setError(null)
        refreshCaptcha()
    }

    return (
        <AdminPage>
            <AdminBrand icon={<IconChart />} title="个人投研系统" />
            {step === 'account' ? (
                <div className="card">
                    <div className="card-head">
                        <h2 className="card-title">
                            <span className="icon-chip chip-amber">
                                <IconLock />
                            </span>
                            运营账号登录
                        </h2>
                        <span className="card-hint">仅限内部人员</span>
                    </div>
                    <form onSubmit={submit} autoComplete="off">
                        <div className="stack">
                            <div>
                                <label className="field-label" htmlFor="admin-email">
                                    账号（邮箱）
                                </label>
                                <span className="input-wrap w-full">
                                    <input
                                        id="admin-email"
                                        className="input"
                                        type="email"
                                        value={email}
                                        autoComplete="off"
                                        onChange={(event) => setEmail(event.target.value)}
                                    />
                                    <button
                                        className="input-clear"
                                        type="button"
                                        aria-label="清除"
                                        onClick={() => setEmail('')}
                                    >
                                        <IconClear />
                                    </button>
                                </span>
                            </div>
                            <div>
                                <label className="field-label" htmlFor="admin-password">
                                    密码
                                </label>
                                <input
                                    id="admin-password"
                                    className="input"
                                    type="password"
                                    value={password}
                                    autoComplete="off"
                                    onChange={(event) => setPassword(event.target.value)}
                                />
                            </div>
                            {captchaField({
                                value: captcha,
                                url: captchaUrl,
                                onChange: setCaptcha,
                                onRefresh: refreshCaptcha,
                            })}
                        </div>
                        {error ? (
                            <div className="admin-alert danger mt-12" role="alert">
                                <IconAlert />
                                <div>{error}</div>
                            </div>
                        ) : null}
                        <button className="btn btn-primary w-full mt-16" type="submit" disabled={busy}>
                            <IconEnter />
                            {busy ? '登录中…' : '登录'}
                        </button>
                    </form>
                    <p className="login-foot">连续 5 次密码错误，账号将锁定 15 分钟。解锁请联系超级管理员重置。</p>
                </div>
            ) : (
                <div className="card">
                    <div className="card-head">
                        <h2 className="card-title">
                            <span className="icon-chip chip-amber">
                                <IconLock />
                            </span>
                            动态码验证
                        </h2>
                        <span className="card-hint">第二步</span>
                    </div>
                    <form onSubmit={submit} autoComplete="off">
                        <div className="stack">
                            <p className="tiny muted">
                                账号 {email.trim()} 需要动态码验证，请填验证器 App 上的 6 位动态码
                            </p>
                            <div className="admin-otp">
                                {digits.map((digit, index) => (
                                    <input
                                        key={index}
                                        ref={(node) => {
                                            otpInputs.current[index] = node
                                        }}
                                        className="input"
                                        type="text"
                                        inputMode="numeric"
                                        maxLength={1}
                                        value={digit}
                                        aria-label={`动态码第 ${index + 1} 位`}
                                        onChange={(event) => onDigit(index, event.target.value)}
                                        onKeyDown={(event) => onDigitKeyDown(index, event)}
                                        onPaste={(event) => onPaste(index, event)}
                                    />
                                ))}
                            </div>
                        </div>
                        {error ? (
                            <div className="admin-alert danger mt-12" role="alert">
                                <IconAlert />
                                <div>{error}</div>
                            </div>
                        ) : null}
                        <button className="btn btn-primary w-full mt-16" type="submit" disabled={busy}>
                            <IconEnter />
                            {busy ? '验证中…' : '验证并登录'}
                        </button>
                        <button className="btn btn-ghost btn-sm mt-12" type="button" onClick={backToAccount}>
                            返回上一步
                        </button>
                    </form>
                    <p className="login-foot">动态码每 30 秒刷新一次。返回上一步需要重新输入图形验证码。</p>
                </div>
            )}
            <p className="foot-note">运营管理端 · 个人投研系统</p>
        </AdminPage>
    )
}
