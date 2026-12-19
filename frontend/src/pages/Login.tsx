import { FormEvent, useEffect, useMemo, useState } from 'react'
import { ArrowRight, Loader2, Mail, Radar, ShieldCheck, Sparkles } from 'lucide-react'
import { api } from '@/services/api'
import { useAuthStore } from '@/stores/authStore'
import { useLocation, useNavigate } from 'react-router-dom'
import Badge, { type BadgeTone } from '@/components/ui/Badge'
import Btn from '@/components/ui/Btn'
import Card from '@/components/ui/Card'
import Field from '@/components/ui/Field'
import IconChip from '@/components/ui/IconChip'
import Tag from '@/components/ui/Tag'

/**
 * 登录页背景的承载类：`.login-wrap` 限宽 1440px，宽屏时只占中间那一条，背景留在它身上就被裁成一条；
 * 挂到 body 上会传播到整个视口画布。不用 `body:has(.login-wrap)` —— 不支持 :has() 的浏览器
 * 会把整条规则丢掉，渐变会静默变成 --bg-page 纯色，所以由这一页自己给 body 挂类。
 */
export const LOGIN_CANVAS_CLASS = 'login-canvas'

/** 邀请码在浏览器里的暂存键：地址栏带进来的码放这里，登录成功后清掉。 */
export const INVITE_STORAGE_KEY = 'ta-invite-code'

/** 从查询串里取邀请码（去空白）；没有就是空串。链接解析只保留这一处口径。 */
export function inviteFromSearch(search: string): string {
    return (new URLSearchParams(search).get('invite') ?? '').trim()
}

/** 读写暂存都吞掉存储异常：隐私模式 / 配额满时当作没有邀请码，不拦登录。 */
export function readStoredInvite(): string {
    // 渲染期会调到这里；非浏览器环境（SSR / 构建期扫描）直接当作没有码。
    if (typeof window === 'undefined') return ''
    try {
        return (window.sessionStorage.getItem(INVITE_STORAGE_KEY) ?? '').trim()
    } catch {
        return ''
    }
}

/** 写暂存；写不进去返回 false（隐私模式 / 配额满），调用方据此决定要不要清地址栏。 */
function rememberInvite(code: string): boolean {
    if (typeof window === 'undefined') return false
    try {
        window.sessionStorage.setItem(INVITE_STORAGE_KEY, code)
        return true
    } catch {
        return false
    }
}

/** 登录成功即清：绑不绑定由后端判定，前端留着只会让下一次登录带上旧码。 */
export function forgetInvite(): void {
    if (typeof window === 'undefined') return
    try {
        window.sessionStorage.removeItem(INVITE_STORAGE_KEY)
    } catch {
        // 同 rememberInvite：存储不可用时无事可做
    }
}

const SIGNALS = [
    { label: '研究框架', value: '15 个 Agent' },
    { label: '工作区', value: '私有' },
    { label: '报告流', value: '实时' },
]

const AGENT_GROUPS: { title: string; count: string; tone: BadgeTone; items: string[]; description: string }[] = [
    {
        title: '分析团队',
        count: '7',
        tone: 'blue',
        items: ['市场分析', '舆情分析', '新闻分析', '基本面分析', '宏观分析', '主力资金', '量价分析'],
        description: '围绕行情、情绪、新闻、财务、宏观、资金与量价建立初始判断。',
    },
    {
        title: '研究团队',
        count: '3',
        tone: 'violet',
        items: ['多头研究', '空头研究', '研究总监'],
        description: '组织多空辩论，收敛成投资计划与核心分歧。',
    },
    {
        title: '交易与风控',
        count: '4',
        tone: 'amber',
        items: ['交易员', '激进风控', '中性风控', '稳健风控'],
        description: '生成执行方案，并从不同风险偏好给出约束。',
    },
    {
        title: '组合决策',
        count: '1',
        tone: 'emerald',
        items: ['组合经理'],
        description: '综合研究与风控结论，输出最终决策与研究报告。',
    },
]

export default function Login() {
    const navigate = useNavigate()
    const location = useLocation()
    const { pathname, search, hash } = location
    const { setAuth } = useAuthStore()
    const [email, setEmail] = useState('')
    const [code, setCode] = useState('')
    const [step, setStep] = useState<'email' | 'code'>('email')
    const [loading, setLoading] = useState(false)
    const [message, setMessage] = useState<string | null>(null)
    const [error, setError] = useState<string | null>(null)
    /**
     * 邀请码：挂载时取地址栏或暂存值；/login 只换 search 时不重建实例，后续由 effect 同步进来。
     * 登录成功后由 forgetInvite() 清 sessionStorage，页面随即跳走。
     */
    const [inviteCode, setInviteCode] = useState(
        () => inviteFromSearch(location.search) || readStoredInvite(),
    )

    const submitLabel = useMemo(() => step === 'email' ? '发送验证码' : '进入研究终端', [step])

    /** 挂载时给 body 挂背景承载类，离场时摘掉：别的页面不该带着登录页的渐变。 */
    useEffect(() => {
        document.body.classList.add(LOGIN_CANVAS_CLASS)
        return () => document.body.classList.remove(LOGIN_CANVAS_CLASS)
    }, [])

    /**
     * 邀请链接落在 /login?invite=xxx：读到即写进 sessionStorage，并用 replace 把该参数从地址栏
     * 清掉（刷新不再重复处理，复制出去的地址也不会一直带着邀请码）。地址栏没有时沿用暂存值。
     */
    useEffect(() => {
        const fromUrl = inviteFromSearch(search)
        if (!fromUrl) return
        // 地址栏是本组件的外部输入：同一实例上 search 变了，输入得同步进 state。
        // eslint-disable-next-line react-hooks/set-state-in-effect -- 外部输入（URL）同步到本地快照，非派生状态
        setInviteCode(fromUrl)
        // 存不住就先把地址栏留着：清掉后下一次渲染读不到这个码，邀请关系就丢了。
        if (!rememberInvite(fromUrl)) return
        const rest = new URLSearchParams(search)
        rest.delete('invite')
        const query = rest.toString()
        navigate(`${pathname}${query ? `?${query}` : ''}${hash}`, { replace: true })
    }, [pathname, search, hash, navigate])

    const handleRequestCode = async (e?: { preventDefault: () => void }) => {
        e?.preventDefault()
        setLoading(true)
        setError(null)
        setMessage(null)
        try {
            const res = await api.requestLoginCode(email)
            setStep('code')
            // dev_code 只在后端显式打开 TA_DEV_ECHO_CODE 且非生产时出现；没有该字段就只提示查收。
            const devCode = typeof res.dev_code === 'string' ? res.dev_code : ''
            setMessage(devCode ? `开发环境验证码：${devCode}` : '验证码已发送，请查收邮箱。')
        } catch (err) {
            setError(err instanceof Error ? err.message : '发送验证码失败')
        } finally {
            setLoading(false)
        }
    }

    const handleVerify = async (e: FormEvent) => {
        e.preventDefault()
        setLoading(true)
        setError(null)
        try {
            const res = await api.verifyLoginCode(email, code, inviteCode || undefined)
            setAuth(res.access_token, res.user)
            forgetInvite()
            navigate('/', { replace: true })
        } catch (err) {
            setError(err instanceof Error ? err.message : '登录失败')
        } finally {
            setLoading(false)
        }
    }

    const backToEmailStep = () => {
        setCode('')
        setStep('email')
        setMessage(null)
        setError(null)
    }

    return (
        <div>
            <div className="login-wrap">
                <section className="login-brand">
                    <span className="login-badge">
                        <Radar size={14} />
                        天枢智投 · 多智能体投研工作台
                    </span>

                    <h1 aria-label="为投研决策 设计的智能工作台" className="login-title">
                        为投研决策
                        <span>设计的智能工作台</span>
                    </h1>

                    <p className="login-lead">
                        从市场、舆情、新闻、基本面、宏观到主力资金，把 15 个 Agent 的协作过程沉淀为可追踪、可复盘、可持续更新的研究链路。
                    </p>

                    <div className="grid-3">
                        {SIGNALS.map((item) => (
                            <Card key={item.label}>
                                <div className="tiny muted" style={{ letterSpacing: '.16em' }}>{item.label}</div>
                                <div className="strong mt-8" style={{ fontSize: 20 }}>{item.value}</div>
                            </Card>
                        ))}
                    </div>

                    <Card
                        title="研究框架 · 协同分工"
                        icon={<IconChip tone="cyan"><Sparkles /></IconChip>}
                        hint="进入后逐节点可见"
                    >
                        <div className="grid-2">
                            {AGENT_GROUPS.map((group) => (
                                <div
                                    key={group.title}
                                    className="panel-row"
                                    style={{ flexDirection: 'column', alignItems: 'stretch', gap: 6 }}
                                >
                                    <div className="row-between">
                                        <span className="strong small">{group.title}</span>
                                        <Badge tone={group.tone}>{group.count} 名</Badge>
                                    </div>
                                    <div className="row" style={{ gap: 6 }}>
                                        {group.items.map((item) => (
                                            <Tag key={item}>{item}</Tag>
                                        ))}
                                    </div>
                                    <div className="tiny muted">{group.description}</div>
                                </div>
                            ))}
                        </div>
                    </Card>
                </section>

                <div className="login-panel">
                    <Card className="login-card">
                        <div className="row-between">
                            <div>
                                <div className="tiny muted" style={{ letterSpacing: '.2em' }}>身份验证</div>
                                <h2 className="card-title mt-8" style={{ fontSize: 20 }}>进入个人研究空间</h2>
                            </div>
                            <IconChip tone="blue" style={{ width: 40, height: 40 }}>
                                <ShieldCheck />
                            </IconChip>
                        </div>

                        <div className="login-step mt-16">
                            <span
                                className={step === 'email' ? 'active' : undefined}
                                aria-current={step === 'email' ? 'step' : undefined}
                            >
                                邮箱验证
                            </span>
                            <span
                                className={step === 'code' ? 'active' : undefined}
                                aria-current={step === 'code' ? 'step' : undefined}
                            >
                                输入验证码
                            </span>
                        </div>

                        <form onSubmit={step === 'email' ? handleRequestCode : handleVerify} className="mt-16">
                            <Field
                                label="邮箱地址"
                                type="email"
                                value={email}
                                onChange={(e) => setEmail(e.target.value)}
                                placeholder="you@example.com"
                                disabled={loading || step === 'code'}
                                required
                                inline
                                hint="验证码发送到邮箱，10 分钟内有效；未收到可重新发送。"
                            >
                                {step === 'code' ? (
                                    <Btn variant="secondary" type="button" onClick={backToEmailStep}>
                                        <Mail />
                                        重新获取验证码
                                    </Btn>
                                ) : null}
                            </Field>

                            {inviteCode ? (
                                <div className="mt-16">
                                    <Field
                                        label="推荐码"
                                        type="text"
                                        value={inviteCode}
                                        readOnly
                                        disabled
                                        className="mono"
                                    />
                                </div>
                            ) : null}

                            {step === 'code' && (
                                <div className="mt-16">
                                    <Field
                                        label="验证码"
                                        type="text"
                                        value={code}
                                        onChange={(e) => setCode(e.target.value)}
                                        placeholder="输入 6 位验证码"
                                        maxLength={6}
                                        required
                                        className="mono"
                                        autoComplete="one-time-code"
                                    />
                                </div>
                            )}

                            {message && (
                                <div className="panel-row mt-16">
                                    <span className="tiny" style={{ color: 'var(--emerald-400)' }}>{message}</span>
                                </div>
                            )}

                            {error && (
                                <div className="panel-row mt-16">
                                    <span className="tiny" style={{ color: 'var(--rose-400)' }}>{error}</span>
                                </div>
                            )}

                            <Btn variant="primary" type="submit" block className="mt-16" disabled={loading}>
                                {loading ? <Loader2 className="animate-spin" /> : <ArrowRight />}
                                {submitLabel}
                            </Btn>
                        </form>

                        <div className="login-foot">
                            登录后可持续保存研究历史、模型配置与分析上下文，用于跟踪同一标的在不同日期下的判断演进。
                        </div>
                    </Card>
                </div>
            </div>

            <div className="foot-note">
                &copy; {new Date().getFullYear()} 天枢·智投 &middot; {' '} &middot;{' '}
            </div>
        </div>
    )
}

