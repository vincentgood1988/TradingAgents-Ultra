import { useCallback, useEffect, useMemo, useState } from 'react'
import { RefreshCw, RotateCcw, Send, ShieldAlert, ShieldCheck, Wallet } from 'lucide-react'
import { useNavigate } from 'react-router-dom'
import { callFusionApi, isLoginExpired } from '@/services/fusionApi'
import { FUSION_PREF_KEYS } from '@/services/fusionPrefs'
import { useFusionPrefs } from '@/hooks/useFusionPrefs'
import { useAuthStore } from '@/stores/authStore'
import Badge, { type BadgeTone } from '@/components/ui/Badge'
import FeatureGate from '@/components/FeatureGate'
import Btn from '@/components/ui/Btn'
import Card from '@/components/ui/Card'
import CheckRow from '@/components/ui/CheckRow'
import { InlineDisclaimer } from '@/components/ui/Disclaimer'
import Divider from '@/components/ui/Divider'
import EmptyState from '@/components/ui/EmptyState'
import IconChip from '@/components/ui/IconChip'
import Kv from '@/components/ui/Kv'
import Modal from '@/components/ui/Modal'
import Toast, { type ToastTone } from '@/components/ui/Toast'
import TradeOrderForm, { EMPTY_DRAFT, type Draft } from './TradeOrderForm'
import { clearFieldError, draftErrorToast, validateDraft, type DraftErrors } from './tradingDraft'
import { ConfirmFailureNotice, applySubmitFailure, goToLogin } from './tradingSubmit'

type GateRow = {
    code: string
    key: string
    name: string
    kind: string
    force: boolean
    rule: string
    config_key: string
    value: string
}

type TradeRow = {
    id: number
    symbol: string
    name: string | null
    side: 'buy' | 'sell'
    side_label: string
    source: 'manual' | 'auto'
    source_label: string
    qty: number
    price: number | null
    price_type: string
    price_type_label: string
    amount: number | null
    status: string
    status_label: string
    order_id: string | null
    is_sim: boolean
    created_at: string
    error_msg: string | null
    gates: GateRow[]
}

type AccountInfo = {
    account_id: string
    account_type: string
    account_label: string
    broker: string
    connected: boolean
    cash: number
    available: number
    market_value: number
    total_assets: number
    position_count: number
}

type Limits = {
    max_order: number
    max_daily: number
    position_pct_max: number
    daily_order_limit: number
    auto_orders_used: number
    auto_orders_left: number
    today_amount: number
    today_orders: number
}

type AccountBody = {
    status: string
    live_enabled: boolean
    auto_enabled: boolean
    mode: 'sim' | 'live'
    is_sim: boolean
    account: AccountInfo
    positions: { symbol: string; quantity: number; can_sell: number; cost_price: number; market_value: number }[]
    limits: Limits
    gates: GateRow[]
    notice: { degraded: boolean; code: string; message: string }
    order_validity: string
    sessions: string
    trades: TradeRow[]
    count: number
}

/** 决策卡/快捷入口跳转带的 ?symbol= 与 ?side=：标的只认六位代码（可带交易所后缀），方向只认 buy / sell */
const QUERY_SYMBOL_RE = /^\d{6}(?:\.(?:SH|SZ|BJ))?$/i

export type TradePrefill = { symbol: string; side: 'buy' | 'sell' }

export function prefillFromQuery(search?: string): TradePrefill {
    const query = search ?? (typeof window === 'undefined' ? '' : window.location?.search ?? '')
    const params = new URLSearchParams(query)
    const raw = (params.get('symbol') || '').trim()
    const symbol = QUERY_SYMBOL_RE.test(raw) ? raw.slice(0, 6) : ''
    // side 只认 buy / sell，缺省或非法值一律按买入处理；数量与价格仍留空由用户填。
    const side: TradePrefill['side'] = params.get('side') === 'sell' ? 'sell' : 'buy'
    return { symbol, side }
}

type ToastState = { message: string; tone: ToastTone; seq: number }

/** 闸门 ① / ⑤ 的兜底拒因说明（后端没有下发 rule 时才用，正常走后端原文） */
/**
 * 闸门 ① / ⑤ 走开关双层模型：状态一律取 ``GET /v1/fusion/prefs`` 的
 * ``operator_enabled`` / ``user_enabled`` / ``effective``，写入走 ``POST /v1/fusion/prefs``。
 * 前端不推导生效值，只按接口返回值决定「可操作 / 置灰」。
 */
/** 闸门 ③⑦⑧ 的兜底数值：接口取不到时按设计稿字面值展示，不凭空改写 */
const FALLBACK_AMOUNT_LIMIT = '单笔 ¥50,000.00 / 日累计 ¥200,000.00'
const FALLBACK_POSITION_CAP = '20%'
const FALLBACK_DAILY_LIMIT = '10 笔 / 已用 0 笔'

const LIVE_OFF_FALLBACK = '关闭时任何下单请求都会被拦在券商通道之外'
const AUTO_OFF_FALLBACK = '关闭时盯盘命中只发通知，打开后还要逐只标的开启才会下单'

function money(value: number | null | undefined): string {
    if (value === null || value === undefined || !Number.isFinite(Number(value))) return '—'
    return `¥${Number(value).toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`
}

function lotLabel(value: number | null | undefined): string {
    if (value === null || value === undefined || !Number.isFinite(Number(value))) return '—'
    return `${Number(value).toLocaleString('zh-CN')} 股`
}

function clockOf(raw: string): string {
    if (!raw) return '—'
    const stamp = new Date(/[Z+]/.test(raw) ? raw : `${raw}Z`)
    if (Number.isNaN(stamp.getTime())) return raw.slice(11, 19)
    return stamp.toLocaleTimeString('zh-CN', { hour12: false })
}

/** 委托状态 → 设计系统徽标色系（口径与原 badge-green/orange/blue/red 一致） */
function statusTone(status: string): BadgeTone {
    if (status === 'filled') return 'emerald'
    if (status === 'partially_filled') return 'amber'
    if (status === 'submitted') return 'blue'
    if (status === 'rejected') return 'rose'
    return 'slate'
}

/** 方向口径按 A 股：买入=红（.quote-up）、卖出=绿（.quote-down） */
function sideClass(side: string): string {
    return side === 'buy' ? 'quote-up' : 'quote-down'
}

function newConfirmToken(): string {
    if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') return crypto.randomUUID()
    return `${Date.now()}-${Math.random().toString(16).slice(2, 18)}`
}

async function fetchAccount(): Promise<AccountBody> {
    return callFusionApi<AccountBody>('/v1/fusion/trading/account?limit=50')
}

export default function Trading() {
    const navigate = useNavigate()
    const logout = useAuthStore((state) => state.logout)
    const [data, setData] = useState<AccountBody | null>(null)
    const [error, setError] = useState('')
    /** 下单流程自己的错误：页面刷新只清 error，不清它；只有下单成功或用户手动关闭才清 */
    const [submitError, setSubmitError] = useState('')
    const [busy, setBusy] = useState(false)
    /** 「同步到持仓」自己的在途状态：只锁这一个按钮，不牵动下单区 */
    const [syncBusy, setSyncBusy] = useState(false)
    // 从决策卡/快捷入口跳进来时带上 ?symbol= 与 ?side=：只在首次挂载预填，非法或空值不落进草稿
    const [draft, setDraft] = useState<Draft>(() => {
        const prefill = prefillFromQuery()
        return { ...EMPTY_DRAFT, symbol: prefill.symbol, side: prefill.side }
    })
    const [confirmOpen, setConfirmOpen] = useState(false)
    const [confirmError, setConfirmError] = useState('')
    const [checked, setChecked] = useState(false)
    /** 二次确认要提交哪份草稿、提交成功后清理哪一块：面板与委托行卖出弹窗共用同一条提交链路 */
    const [pendingDraft, setPendingDraft] = useState<Draft | null>(null)
    const [pendingOrigin, setPendingOrigin] = useState<'panel' | 'sell'>('panel')
    /** 委托行「卖出」：不再跳转，改为原地弹出下单面板 */
    const [sellOpen, setSellOpen] = useState(false)
    const [sellDraft, setSellDraft] = useState<Draft>(EMPTY_DRAFT)
    const [sellErrors, setSellErrors] = useState<DraftErrors>({})
    const [sellNotice, setSellNotice] = useState('')
    const [gateOpen, setGateOpen] = useState(false)
    const {
        rows: prefRows,
        rowOf: prefRowOf,
        loading: prefsLoading,
        error: prefsError,
        reload: reloadPrefs,
        setEnabled: setPrefEnabled,
    } = useFusionPrefs()
    const [switchBusy, setSwitchBusy] = useState<'live' | 'auto' | null>(null)
    const [switchError, setSwitchError] = useState('')
    const [toast, setToast] = useState<ToastState | null>(null)
    const [fieldErrors, setFieldErrors] = useState<DraftErrors>({})
    /** 撤单反馈按委托行保存：按钮在长表格里，结果必须留在该行附近，不能只去顶部错误卡 */
    const [cancelNotice, setCancelNotice] = useState<Record<number, { message: string; tone: ToastTone }>>({})
    /** 提示只保留一条：连点只会换掉当前这条并重新计时，不会叠出第二条 */
    const notify = useCallback((message: string, tone: ToastTone = 'info') => {
        setToast((prev) => ({ message, tone, seq: (prev?.seq ?? 0) + 1 }))
    }, [])
    const closeToast = useCallback(() => setToast(null), [])

    const load = useCallback(async () => {
        try {
            setData(await fetchAccount())
            setError('')
        } catch (exc) {
            setError(exc instanceof Error ? exc.message : '读取交易账户失败')
        }
    }, [])

    useEffect(() => {
        let active = true
        const run = async () => {
            try {
                const body = await fetchAccount()
                if (active) setData(body)
            } catch (exc) {
                if (active) setError(exc instanceof Error ? exc.message : '读取交易账户失败')
            }
        }
        void run()
        return () => {
            active = false
        }
    }, [])

    /** 闸门开关的唯一来源：每次打开弹窗都重新拉一次，不沿用上次的本地状态 */
    const loadSwitches = useCallback(async () => {
        setSwitchError('')
        await reloadPrefs()
    }, [reloadPrefs])

    /** ①⑤ 开关：写入用户层后按接口返回回读，界面只认落库后的状态，不做乐观更新 */
    const toggleGateSwitch = async (key: 'live' | 'auto') => {
        const prefKey = key === 'live' ? FUSION_PREF_KEYS.trading : FUSION_PREF_KEYS.autoExecute
        const current = prefRowOf(prefKey)
        if (!current || switchBusy !== null) return
        setSwitchBusy(key)
        try {
            await setPrefEnabled(prefKey, !current.user_enabled)
            await load()
        } catch (exc) {
            setSwitchError(exc instanceof Error ? exc.message : '写入闸门开关失败')
        } finally {
            setSwitchBusy(null)
        }
    }

    /** 打开闸门弹窗的同时拉一次开关状态，避免沿用上次的本地值 */
    const openGateModal = () => {
        setToast(null)
        setGateOpen(true)
        void loadSwitches()
    }

    const gates = useMemo(() => data?.gates ?? [], [data])
    const trades = useMemo(() => data?.trades ?? [], [data])
    /** 卖出/监控的持仓门槛：symbol → 当前持仓数量（接口已按买入减卖出算好），data 未到时按无持仓 */
    const positionsBySymbol = useMemo(() => {
        const map = new Map<string, number>()
        ;(data?.positions ?? []).forEach((item) => {
            const quantity = Number(item.quantity)
            map.set(item.symbol, Number.isFinite(quantity) ? quantity : 0)
        })
        return map
    }, [data])
    const account = data?.account
    const limits = data?.limits

    const counts = useMemo(() => {
        const bucket = { submitted: 0, partially_filled: 0, filled: 0, cancelled: 0 }
        trades.forEach((item) => {
            if (item.status in bucket) bucket[item.status as keyof typeof bucket] += 1
        })
        return bucket
    }, [trades])

    /** 二次确认展示的是「即将提交的那份草稿」，不是页面面板里的实时草稿 */
    const estimated = useMemo(() => {
        if (!pendingDraft) return null
        const qty = Number(pendingDraft.qty)
        const price = Number(pendingDraft.price)
        if (!Number.isFinite(qty) || !Number.isFinite(price) || qty <= 0 || price <= 0) return null
        return qty * price
    }, [pendingDraft])

    /** 闸门 ① / ⑤ 的拒因原文（后端 rule），用于「为什么没开」的说明位置 */
    const gateRule = useMemo(() => {
        const live = gates.find((item) => item.key === 'live_switch')
        const auto = gates.find((item) => item.key === 'auto_switch')
        return {
            live: live?.rule || LIVE_OFF_FALLBACK,
            auto: auto?.rule || AUTO_OFF_FALLBACK,
        }
    }, [gates])

    /**
     * 一次收全三个输入框的问题：每个框各自标红，提示只弹一条并报出条数，
     * 用户改完一轮就能提交，不必逐项试错。市价单不需要价格，价格项不参与校验。
     * 待提交草稿由调用方传入：页面面板传页面草稿，卖出弹窗传弹窗草稿。
     */
    const openConfirm = (sourceDraft: Draft, origin: 'panel' | 'sell') => {
        setToast(null)
        const errs = validateDraft(sourceDraft)
        if (origin === 'panel') {
            setFieldErrors(errs)
        } else {
            setSellErrors(errs)
        }
        const keys = Object.keys(errs) as Array<keyof DraftErrors>
        if (keys.length > 0) {
            // 校验问题走字段标红 + 提示；不要写进页面错误卡，否则会与下单错误抢同一个位置
            if (origin === 'panel') {
                notify(draftErrorToast(errs), 'error')
            } else {
                // 弹窗的遮罩高于页面 toast，提示留在弹窗里才看得见
                setSellNotice(draftErrorToast(errs))
            }
            return
        }
        setSellNotice('')
        setPendingDraft(sourceDraft)
        setPendingOrigin(origin)
        setChecked(false)
        setConfirmError('')
        setConfirmOpen(true)
    }

    /** 提交成功后按来源清理：面板清面板草稿；弹窗关弹窗并清弹窗草稿。两种场景都刷新账户并提示。 */
    const submitOrder = async (sourceDraft: Draft, origin: 'panel' | 'sell') => {
        if (!checked) return
        setBusy(true)
        try {
            const body = await callFusionApi<{ trade: TradeRow }>('/v1/fusion/trading/order', {
                method: 'POST',
                body: JSON.stringify({
                    symbol: sourceDraft.symbol.trim(),
                    side: sourceDraft.side,
                    qty: Number(sourceDraft.qty),
                    price: Number(sourceDraft.price),
                    price_type: sourceDraft.priceType,
                    confirm_token: newConfirmToken(),
                }),
            })
            setConfirmOpen(false)
            setPendingDraft(null)
            if (origin === 'panel') {
                setDraft(EMPTY_DRAFT)
            } else {
                setSellOpen(false)
                setSellDraft(EMPTY_DRAFT)
                setSellErrors({})
                setSellNotice('')
            }
            setSubmitError('')
            notify(`已生成委托 ${body.trade.order_id ?? ''}（${body.trade.status_label}）`, 'success')
            await load()
        } catch (exc) {
            await applySubmitFailure(exc, {
                setPageError: setSubmitError,
                setConfirmError,
                setConfirmOpen,
                reloadAccount: load,
            })
            // 非登录过期时拒因写在页面顶部；弹窗不关的话会被遮罩挡在后面
            if (origin === 'sell' && !isLoginExpired(exc)) setSellOpen(false)
        } finally {
            setBusy(false)
        }
    }

    /** 表格行「卖出」：原地弹出下单面板，标的固定为该行标的、方向固定卖出；数量与价格保持为空。 */
    const startSellFromRow = (symbol: string) => {
        setSellDraft({ ...EMPTY_DRAFT, symbol, side: 'sell' })
        setSellErrors({})
        setSellNotice('')
        setSellOpen(true)
    }

    const closeSell = () => {
        setSellOpen(false)
        setSellErrors({})
        setSellNotice('')
    }

    const changePanelDraft = (patch: Partial<Draft>) => setDraft((prev) => ({ ...prev, ...patch }))
    const changeSellDraft = (patch: Partial<Draft>) => setSellDraft((prev) => ({ ...prev, ...patch }))
    const clearPanelFieldError = (key: keyof DraftErrors) => setFieldErrors((prev) => clearFieldError(prev, key))
    const clearSellFieldError = (key: keyof DraftErrors) => {
        setSellErrors((prev) => clearFieldError(prev, key))
        setSellNotice('')
    }

    const cancelOrder = async (row: TradeRow) => {
        if (!row.order_id) return
        setBusy(true)
        setCancelNotice((prev) => {
            const next = { ...prev }
            delete next[row.id]
            return next
        })
        try {
            await callFusionApi('/v1/fusion/trading/cancel', {
                method: 'POST',
                body: JSON.stringify({ order_id: row.order_id }),
            })
            setCancelNotice((prev) => ({
                ...prev,
                [row.id]: { message: `委托 ${row.order_id} 已撤单`, tone: 'success' },
            }))
            await load()
        } catch (exc) {
            // 撤单失败留在该行上：顶部错误卡是下单等场景的公共位置，长表格里点完看不到它。
            setCancelNotice((prev) => ({
                ...prev,
                [row.id]: { message: exc instanceof Error ? exc.message : '撤单失败', tone: 'error' },
            }))
            await load()
        } finally {
            setBusy(false)
        }
    }

    const refresh = async () => {
        setBusy(true)
        await load()
        setBusy(false)
    }

    /** 把实盘净持仓写进持仓跟踪的 trading 快照；成功按条数提示，失败贴后端原因。 */
    const syncToPortfolio = async () => {
        if (syncBusy) return
        setSyncBusy(true)
        try {
            const body = await callFusionApi<{ ok: boolean; synced: number; source: string }>(
                '/v1/portfolio/sync-from-trading',
                { method: 'POST' },
            )
            notify(`已同步 ${body.synced} 只标的`, 'success')
        } catch (exc) {
            notify(exc instanceof Error ? exc.message : '同步到持仓失败', 'error')
        } finally {
            setSyncBusy(false)
        }
    }

    const label = data?.mode === 'live' ? '实盘' : '模拟盘'
    const loading = !data && !error
    /** 二次确认弹窗展示的草稿：面板与卖出弹窗打开确认时都会先落进 pendingDraft */
    const confirmDraft = pendingDraft ?? EMPTY_DRAFT

    // 闸门弹窗的展示值：③⑦⑧ 全部取自账户接口，取不到才用设计稿字面值
    const modeText = label
    // 闸门 ① / ⑤ 的可操作性只由接口返回值决定：运营层关 → 置灰；①未生效 → ⑤ 串联置灰
    const livePref = prefRowOf(FUSION_PREF_KEYS.trading)
    const autoPref = prefRowOf(FUSION_PREF_KEYS.autoExecute)
    const liveOperatorOn = livePref?.operator_enabled === true
    const autoOperatorOn = autoPref?.operator_enabled === true
    const liveEffective = livePref?.effective === true
    // 只有「用户层确实关闭、合并值也不为真」才是用户自己关的，页面照常可用，只锁下单区。
    const liveTradingClosed = livePref !== null && livePref.user_enabled === false && !liveEffective
    // 合并值不为真、用户层却没关（字段缺失或数据自相矛盾）：同样锁单，但不能说成「已关闭」。
    const liveTradingUnconfirmed = livePref !== null && livePref.user_enabled !== false && !liveEffective
    // 开关还没读到时也锁住下单区：此时既不知道运营端是否上线，也不知道用户层是否关闭。
    const liveOrderLocked = prefRows === null || liveTradingClosed || liveTradingUnconfirmed

    // 运营端明确关闭、键缺失或开关读完仍没数据时整页拦；读取过程中先渲染页面，
    // 避免静态首屏被门禁的加载卡整页顶掉。用户自己关闭不会走到这里。
    const liveGateBlocks = prefRows === null
        ? !prefsLoading
        : livePref === null || !liveOperatorOn
    if (liveGateBlocks) {
        return (
            <FeatureGate
                switchKey={FUSION_PREF_KEYS.trading}
                mode="operator"
                error={prefsError}
                onRetry={() => { void reloadPrefs() }}
            />
        )
    }
    const autoChainBlocked = !liveEffective
    const switchDisabled = prefsLoading || switchBusy !== null || !livePref || !autoPref
    const liveSwitchDisabled = switchDisabled || !liveOperatorOn
    const autoSwitchDisabled = switchDisabled || !autoOperatorOn || autoChainBlocked
    const amountLimitText = limits
        ? `单笔 ${money(limits.max_order)} / 日累计 ${money(limits.max_daily)}`
        : FALLBACK_AMOUNT_LIMIT
    const positionCapText = limits ? `${limits.position_pct_max}%` : FALLBACK_POSITION_CAP
    const dailyLimitText = limits
        ? `${limits.daily_order_limit} 笔 / 已用 ${limits.auto_orders_used} 笔`
        : FALLBACK_DAILY_LIMIT

    return (
        <div>
            <div className="page-head">
                <div className="page-head-row">
                    <div>
                        <div className="page-head-title-row">
                            <h1>实盘交易</h1>
                            <InlineDisclaimer>免责声明：实盘交易存在本金损失风险，委托一旦成交不可撤销。当前为模拟盘时全部数值来自本地台账，不会发往任何真实券商。</InlineDisclaimer>
                        </div>
                        <p>把分析结论落到委托上：先核对账户与闸门，再填下单面板，弹窗二次确认后才会生成委托单。</p>
                    </div>
                    <div className="row">
                        <Badge tone={data?.live_enabled ? 'emerald' : 'amber'}>
                            {data?.live_enabled ? '实盘通道已开启' : '实盘通道未开启'}
                        </Badge>
                        <Badge tone={data?.auto_enabled ? 'amber' : 'slate'}>
                            自动执行：{data?.auto_enabled ? '已开启' : '已关闭'}
                        </Badge>
                        <Badge tone="blue">当前账户：{label}</Badge>
                        <Btn variant="secondary" size="sm" disabled={busy} onClick={() => void refresh()}>
                            <RefreshCw />
                            刷新账户
                        </Btn>
                        <Btn
                            variant="secondary"
                            size="sm"
                            aria-label="交易安全闸门"
                            title="交易安全闸门"
                            onClick={openGateModal}
                        >
                            <ShieldCheck />
                            闸门
                        </Btn>
                    </div>
                </div>
            </div>

            {/* 刷新账户失败时 error 是刚发生的事，优先展示；旧的下单拒单不清空，但先让位给新错误。
                这样「账户刷新失败」不会被一条更早的拒单提示挡住。 */}
            {error || submitError ? (
                <EmptyState
                    state="error"
                    title={error || submitError}
                    description={
                        error
                            ? '交易账户或闸门判定没取到结果时，下单与撤单都会一并停住；点「刷新账户」再试一次。'
                            : '下单请求被后端拒绝；按上面的原因处理后可重新提交。'
                    }
                    actionLabel={!error && submitError ? '关闭提示' : undefined}
                    onAction={!error && submitError ? () => setSubmitError('') : undefined}
                />
            ) : null}

            <div className="grid-4 mt-16">
                <Card className="card-hover">
                    <div className="row-between">
                        <div>
                            <div className="small muted">账户类型</div>
                            <div className="strong mt-8" style={{ fontSize: 22 }}>{account?.account_label ?? label}</div>
                            {/* 降级原因模拟盘也会有（未装 MiniQMT / 券商不在名单），
                                必须先认 is_sim：只有实盘（is_sim=false）的降级才报未接通。 */}
                            <div className="tiny muted mt-8">
                                {data?.is_sim === false && data?.notice?.degraded
                                    ? '实盘未接通'
                                    : data?.is_sim
                                      ? '未连接真实券商'
                                      : '已接通 MiniQMT'}
                            </div>
                        </div>
                        <IconChip tone="blue"><Wallet /></IconChip>
                    </div>
                </Card>
                <Card className="card-hover">
                    <div className="row-between">
                        <div>
                            <div className="small muted">可用资金</div>
                            <div className="strong num mt-8" style={{ fontSize: 22 }}>{money(account?.available)}</div>
                            <div className="tiny muted mt-8">T+1 可用，含今日卖出回款</div>
                        </div>
                        <IconChip tone="emerald"><Send /></IconChip>
                    </div>
                </Card>
                <Card className="card-hover">
                    <div className="row-between">
                        <div>
                            <div className="small muted">总资产</div>
                            <div className="strong num mt-8" style={{ fontSize: 22 }}>{money(account?.total_assets)}</div>
                            <div className="tiny muted mt-8">现金 + 持仓市值</div>
                        </div>
                        <IconChip tone="violet"><ShieldCheck /></IconChip>
                    </div>
                </Card>
                <Card className="card-hover">
                    <div className="row-between">
                        <div>
                            <div className="small muted">持仓市值</div>
                            <div className="strong num mt-8" style={{ fontSize: 22 }}>{money(account?.market_value)}</div>
                            <div className="tiny muted mt-8">
                                {account?.position_count ?? 0} 只持仓
                                {account && account.total_assets > 0
                                    ? `，占比 ${Math.round((account.market_value / account.total_assets) * 100)}%`
                                    : ''}
                            </div>
                        </div>
                        <IconChip tone="teal"><Wallet /></IconChip>
                    </div>
                </Card>
            </div>

            <div className="grid-2 mt-16">
                <Card
                    title="下单面板"
                    icon={<IconChip tone="blue"><Send /></IconChip>}
                    hint={`${label}撮合`}
                >
                    <TradeOrderForm
                        draft={draft}
                        errors={fieldErrors}
                        disabled={liveOrderLocked}
                        onChange={changePanelDraft}
                        onFieldEdit={clearPanelFieldError}
                    />
                    {prefRows === null ? (
                        <p className="tiny muted mt-12" role="status">正在读取实盘交易开关…</p>
                    ) : liveTradingClosed ? (
                        <div className="row mt-12" style={{ gap: 8 }}>
                            <span className="tiny muted" role="status">
                                实盘交易通道已关闭，去「实盘交易 › 闸门」打开后即可下单
                            </span>
                            <Btn variant="ghost" size="sm" onClick={openGateModal}>去闸门打开</Btn>
                        </div>
                    ) : liveTradingUnconfirmed ? (
                        <div className="row mt-12" style={{ gap: 8 }}>
                            <span className="tiny muted" role="status">
                                实盘交易开关状态暂不可确认，点「重新读取」后再下单
                            </span>
                            <Btn variant="ghost" size="sm" onClick={() => { void reloadPrefs() }}>重新读取</Btn>
                        </div>
                    ) : null}
                    <div className="row mt-16" style={{ gap: 8 }}>
                        <Btn variant="primary" disabled={busy || liveOrderLocked} onClick={() => openConfirm(draft, 'panel')}>
                            <Send />
                            提交订单
                        </Btn>
                        <Btn
                            variant="secondary"
                            onClick={() => {
                                setDraft(EMPTY_DRAFT)
                                setFieldErrors({})
                            }}
                        >
                            <RotateCcw />
                            重置
                        </Btn>
                        <span className="tiny muted">提交后先弹出二次确认，不会直接生成委托。</span>
                    </div>
                </Card>

                <Card
                    title="下达前核对"
                    icon={<IconChip tone="amber"><ShieldCheck /></IconChip>}
                    hint="闸门逐条生效"
                >
                    <Kv label="可用资金" value={money(account?.available)} valueClassName="num" />
                    <Kv label="持仓市值" value={money(account?.market_value)} valueClassName="num" />
                    <Kv label="单笔上限" value={money(limits?.max_order)} valueClassName="num" />
                    <Kv label="委托有效期" value={data?.order_validity ?? '当日有效'} />
                    <Kv label="交易时段" value={data?.sessions ?? '09:30-11:30 / 13:00-15:00'} />
                    <Divider className="mt-12" />
                    <Kv
                        label="实盘交易"
                        value={
                            <span className="row" style={{ gap: 10, justifyContent: 'flex-end' }}>
                                <span className="tiny muted">
                                    {data?.live_enabled ? '已开启，委托可进入实盘通道' : `未开启：${gateRule.live}`}
                                </span>
                                <Badge tone={data?.live_enabled ? 'emerald' : 'amber'}>
                                    {data?.live_enabled ? '已开启' : '未开启'}
                                </Badge>
                            </span>
                        }
                    />
                    <Kv
                        label="自动执行"
                        value={
                            <span className="row" style={{ gap: 10, justifyContent: 'flex-end' }}>
                                <span className="tiny muted">
                                    {data?.auto_enabled ? '已开启，盯盘命中可按规则下单' : `已关闭：${gateRule.auto}`}
                                </span>
                                <Badge tone={data?.auto_enabled ? 'amber' : 'slate'}>
                                    {data?.auto_enabled ? '已开启' : '已关闭'}
                                </Badge>
                            </span>
                        }
                    />
                    <div className="modal-warn">
                        <ShieldAlert />
                        <div>{data?.notice?.message ?? '实盘交易存在本金损失风险，委托一旦成交不可撤销。'}</div>
                    </div>
                </Card>
            </div>

            <Card
                className="mt-16"
                title="委托与成交"
                icon={<IconChip tone="violet"><Wallet /></IconChip>}
                actions={
                    <>
                        <Badge tone="blue">待成交 {counts.submitted}</Badge>
                        <Badge tone="amber">部分成交 {counts.partially_filled}</Badge>
                        <Badge tone="emerald">已成交 {counts.filled}</Badge>
                        <Badge tone="slate">已撤单 {counts.cancelled}</Badge>
                        <Btn
                            variant="secondary"
                            size="sm"
                            disabled={syncBusy}
                            onClick={() => void syncToPortfolio()}
                        >
                            <RefreshCw />
                            同步到持仓
                        </Btn>
                    </>
                }
            >
                {loading ? (
                    <EmptyState state="loading" title="" description="正在读取账户与最近的委托…" />
                ) : trades.length === 0 ? (
                    <EmptyState
                        state="empty"
                        title="暂无委托"
                        description="闸门全绿后提交第一笔，模拟盘会立即撮合或挂单；委托生成后这里会逐笔列出。"
                        actionLabel="刷新账户"
                        onAction={() => void refresh()}
                    />
                ) : (
                    <div className="table-scroll">
                        <table className="table">
                            <thead>
                                <tr>
                                    <th>委托时间</th>
                                    <th>标的</th>
                                    <th>方向</th>
                                    <th>来源</th>
                                    <th>价格类型</th>
                                    <th>数量</th>
                                    <th>委托价</th>
                                    <th>状态</th>
                                    <th className="right">操作</th>
                                </tr>
                            </thead>
                            <tbody>
                                {trades.map((row) => {
                                    const canCancel = Boolean(row.order_id)
                                        && (row.status === 'submitted' || row.status === 'partially_filled')
                                    const canSell = row.status === 'filled' || row.status === 'partially_filled'
                                    const holding = (positionsBySymbol.get(row.symbol) ?? 0) > 0
                                    return (
                                        <tr key={row.id}>
                                            <td className="mono muted">{clockOf(row.created_at)}</td>
                                            <td>
                                                {row.name ? (
                                                    <>
                                                        {row.name} <span className="mono tiny muted">{row.symbol}</span>
                                                    </>
                                                ) : (
                                                    <span className="mono">{row.symbol}</span>
                                                )}
                                            </td>
                                            <td><span className={sideClass(row.side)}>{row.side_label}</span></td>
                                            <td>
                                                <Badge tone={row.source === 'auto' ? 'violet' : 'slate'}>{row.source_label}</Badge>
                                            </td>
                                            <td className="muted">{row.price_type_label}</td>
                                            <td className="num">{lotLabel(row.qty)}</td>
                                            <td className="num">{row.price === null ? '—' : row.price.toFixed(2)}</td>
                                            <td>
                                                <Badge tone={statusTone(row.status)}>{row.status_label}</Badge>
                                                {row.error_msg ? (
                                                    <div className="tiny mt-8 text-rose-500 dark:text-rose-400">{row.error_msg}</div>
                                                ) : null}
                                            </td>
                                            <td className="right">
                                                {canCancel || (holding && canSell) ? (
                                                    <span className="row" style={{ gap: 6, justifyContent: 'flex-end' }}>
                                                        {canCancel ? (
                                                            <Btn variant="ghost" size="sm" onClick={() => void cancelOrder(row)}>
                                                                撤单
                                                            </Btn>
                                                        ) : null}
                                                        {canSell && holding ? (
                                                            <Btn
                                                                variant="ghost"
                                                                size="sm"
                                                                onClick={() => startSellFromRow(row.symbol)}
                                                            >
                                                                卖出
                                                            </Btn>
                                                        ) : null}
                                                        {canSell && holding ? (
                                                            <Btn
                                                                variant="ghost"
                                                                size="sm"
                                                                onClick={() => navigate('/monitor?symbol=' + encodeURIComponent(row.symbol))}
                                                            >
                                                                监控
                                                            </Btn>
                                                        ) : null}
                                                    </span>
                                                ) : (
                                                    <span className="tiny muted">—</span>
                                                )}
                                                {cancelNotice[row.id] ? (
                                                    <div
                                                        className="tiny mt-8"
                                                        role={cancelNotice[row.id].tone === 'error' ? 'alert' : 'status'}
                                                        data-cancel-feedback={cancelNotice[row.id].tone}
                                                        style={{
                                                            color: cancelNotice[row.id].tone === 'error'
                                                                ? 'var(--rose-500)'
                                                                : 'var(--emerald-500)',
                                                        }}
                                                    >
                                                        {cancelNotice[row.id].message}
                                                    </div>
                                                ) : null}
                                            </td>
                                        </tr>
                                    )
                                })}
                            </tbody>
                        </table>
                    </div>
                )}
                <p className="tiny muted mt-12">
                    来源 = 这笔委托从哪来：手动为人工核对后下单；自动为盯盘条件命中后按规则提交，可回查触发它的盯盘条件；自动单同样要先过上面的闸门。
                </p>
            </Card>

            <Modal
                open={sellOpen}
                onClose={closeSell}
                title="卖出下单"
                icon={<IconChip tone="violet"><Send /></IconChip>}
                note="标的与方向已按这笔委托固定；填好数量与价格后点「确定」，再走二次确认。"
                footer={
                    <>
                        <Btn variant="secondary" onClick={closeSell}>取消</Btn>
                        <Btn
                            variant="primary"
                            disabled={busy || liveOrderLocked}
                            onClick={() => openConfirm(sellDraft, 'sell')}
                        >
                            确定
                        </Btn>
                    </>
                }
            >
                {sellNotice ? (
                    <p className="tiny" role="alert" style={{ color: 'var(--rose-500)', margin: '0 0 8px' }}>
                        {sellNotice}
                    </p>
                ) : null}
                <TradeOrderForm
                    idPrefix="sell"
                    draft={sellDraft}
                    errors={sellErrors}
                    disabled={liveOrderLocked}
                    symbolReadOnly
                    sideReadOnly
                    onChange={changeSellDraft}
                    onFieldEdit={clearSellFieldError}
                />
            </Modal>

            <Modal
                open={confirmOpen}
                onClose={() => setConfirmOpen(false)}
                title="请确认本次委托"
                icon={<IconChip tone="rose"><ShieldAlert /></IconChip>}
                note="以下为二次确认内容，逐项核对后方可提交。"
                footer={
                    <>
                        <Btn variant="secondary" onClick={() => setConfirmOpen(false)}>取消</Btn>
                        <Btn
                            variant="primary"
                            disabled={!checked || busy}
                            onClick={() => {
                                if (pendingDraft) void submitOrder(pendingDraft, pendingOrigin)
                            }}
                        >
                            确认提交
                        </Btn>
                    </>
                }
            >
                {confirmError ? (
                    <ConfirmFailureNotice message={confirmError} onLogin={() => goToLogin(navigate, logout)} />
                ) : null}
                <Kv label="标的" value={confirmDraft.symbol} valueClassName="mono" />
                <Kv
                    label="方向"
                    value={<span className={sideClass(confirmDraft.side)}>{confirmDraft.side === 'buy' ? '买入' : '卖出'}</span>}
                />
                <Kv label="数量" value={lotLabel(Number(confirmDraft.qty))} valueClassName="num" />
                <Kv
                    label="价格"
                    value={`${money(Number(confirmDraft.price))} · ${confirmDraft.priceType === 'market' ? '市价' : '限价'}`}
                    valueClassName="num"
                />
                <Kv label="预计金额" value={money(estimated)} valueClassName="num" />
                <div className="modal-warn">
                    <ShieldAlert />
                    <div>
                        风险提示：当前为{label}，{data?.is_sim ? '未连接真实券商；' : ''}委托成交后不可撤销，实盘开启后将产生真实资金变动。
                    </div>
                </div>
                <CheckRow
                    id="trade-confirm"
                    checked={checked}
                    onChange={setChecked}
                    label="我已确认以上标的、方向、数量与价格，并已知悉实盘交易风险"
                />
            </Modal>

            <Modal
                open={gateOpen}
                onClose={() => setGateOpen(false)}
                width={760}
                className="[max-height:80vh] [overflow:auto]"
                title="交易安全闸门"
                icon={<IconChip tone="rose"><ShieldCheck /></IconChip>}
                note="人工确认四道 + 自动执行五道（共九道闸门），逐条可见，任一未满足即无法下单"
            >
                {switchError || prefsError ? (
                    <p className="tiny muted" style={{ margin: '0 0 8px' }}>
                        {switchError || prefsError}
                        <Btn variant="ghost" size="sm" onClick={() => void loadSwitches()}>重试</Btn>
                    </p>
                ) : null}
                <Kv
                    label="① 实盘交易全局开关"
                    value={
                        <span className="row" style={{ gap: 10, justifyContent: 'flex-end' }}>
                            <span className="tiny muted">
                                {liveOperatorOn
                                    ? '关闭时，任何下单请求都会被拦在券商通道之外'
                                    : '运营端未开启'}
                            </span>
                            {liveOperatorOn ? null : <Badge tone="slate">运营端未开启</Badge>}
                            <GateSwitch
                                label="实盘交易全局开关"
                                checked={livePref?.user_enabled === true}
                                disabled={liveSwitchDisabled}
                                busy={switchBusy === 'live'}
                                onToggle={() => void toggleGateSwitch('live')}
                            />
                        </span>
                    }
                />
                <Kv
                    label="② 运行模式"
                    value={
                        <span className="row" style={{ gap: 10, justifyContent: 'flex-end' }}>
                            <span className="tiny muted">未连接真实券商，所有订单只进入模拟撮合</span>
                            <span className="kv-v">{modeText}</span>
                        </span>
                    }
                />
                <Kv
                    label="③ 金额上限"
                    value={
                        <span className="row" style={{ gap: 10, justifyContent: 'flex-end' }}>
                            <span className="tiny muted">单笔超出即拒单；日累计按自然日计算</span>
                            <span className="kv-v num">{amountLimitText}</span>
                        </span>
                    }
                />
                <Kv
                    label="④ 二次确认"
                    value={
                        <span className="row" style={{ gap: 10, justifyContent: 'flex-end' }}>
                            <span className="tiny muted">下单前必须逐项核对并勾选确认</span>
                            <Badge tone="rose">强制开启，不可关闭</Badge>
                        </span>
                    }
                />
                <Divider className="mt-12" />
                <div className="row-between mt-8">
                    <span className="small muted">自动执行叠加在以上四道之上：先过人工确认四道，再过下面五道</span>
                    <Badge tone="slate">当前两组均为关闭 / 模拟盘</Badge>
                </div>
                <Kv
                    label="⑤ 自动执行总开关"
                    value={
                        <span className="row" style={{ gap: 10, justifyContent: 'flex-end' }}>
                            <span className="tiny muted">
                                {!autoOperatorOn
                                    ? '运营端未开启'
                                    : autoChainBlocked
                                      ? '闸门①未开启，自动执行不生效'
                                      : '关闭时盯盘命中只发通知；打开后还要逐只标的开启才会下单'}
                            </span>
                            {autoOperatorOn ? null : <Badge tone="slate">运营端未开启</Badge>}
                            <GateSwitch
                                label="自动执行总开关"
                                checked={autoPref?.user_enabled === true}
                                disabled={autoSwitchDisabled}
                                busy={switchBusy === 'auto'}
                                onToggle={() => void toggleGateSwitch('auto')}
                            />
                        </span>
                    }
                />
                <Kv
                    label="⑥ 双开关串联"
                    value={
                        <span className="row" style={{ gap: 10, justifyContent: 'flex-end' }}>
                            <span className="tiny muted">实盘交易开关与自动执行开关同时开启才会下真实单；任一关闭，自动单只进模拟撮合</span>
                            <Badge tone="blue">两个都要开</Badge>
                        </span>
                    }
                />
                <Kv
                    label="⑦ 单标的仓位上限"
                    value={
                        <span className="row" style={{ gap: 10, justifyContent: 'flex-end' }}>
                            <span className="tiny muted">超过上限时先截断到上限再下单，不报错也不拒单</span>
                            <span className="kv-v num">{positionCapText}</span>
                        </span>
                    }
                />
                <Kv
                    label="⑧ 日自动下单笔数上限 / 已用"
                    value={
                        <span className="row" style={{ gap: 10, justifyContent: 'flex-end' }}>
                            <span className="tiny muted">用满即停，需人工重置</span>
                            <span className="kv-v num">{dailyLimitText}</span>
                        </span>
                    }
                />
                <Kv
                    label="⑨ 全量审计"
                    value={
                        <span className="row" style={{ gap: 10, justifyContent: 'flex-end' }}>
                            <span className="tiny muted">每笔自动单都记录触发它的盯盘来源与决策理由，可逐笔回溯</span>
                            <Badge tone="rose">强制开启，不可关闭</Badge>
                        </span>
                    }
                />
                <p className="tiny muted mt-8" style={{ marginBottom: 0 }}>
                    闸门状态只读展示：实盘开关关闭时订单只进入模拟撮合，不会触达任何真实券商通道。
                </p>
            </Modal>

            <Toast
                key={toast?.seq ?? 0}
                message={toast?.message ?? ''}
                tone={toast?.tone ?? 'info'}
                onClose={closeToast}
            />
        </div>
    )
}

/** 闸门 ①⑤ 的开关：走设计系统 .switch / .switch.on，语义挂 role="switch" + aria-checked */
function GateSwitch({
    label,
    checked,
    disabled = false,
    busy = false,
    onToggle,
}: {
    label: string
    checked: boolean
    disabled?: boolean
    busy?: boolean
    onToggle: () => void
}) {
    return (
        <button
            type="button"
            role="switch"
            aria-checked={checked}
            aria-label={label}
            aria-busy={busy || undefined}
            disabled={disabled}
            onClick={onToggle}
            className={checked ? 'switch on' : 'switch'}
            style={{
                border: 'none',
                padding: 0,
                cursor: disabled ? 'not-allowed' : 'pointer',
                opacity: disabled && !busy ? 0.6 : 1,
            }}
        />
    )
}
