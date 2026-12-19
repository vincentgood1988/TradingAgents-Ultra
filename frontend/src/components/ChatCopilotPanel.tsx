import { FormEvent, useState, useRef, useEffect } from 'react'
import {
    Bot, Loader2, Send, Sparkles, FileText, ChevronRight, Trash2,
    TrendingUp, MessageCircle, Newspaper, Calculator, BarChart2, DollarSign,
    ArrowBigUp, ArrowBigDown, Brain, Briefcase, Flame, Scale, Shield, CheckCircle2,
    Activity, AlertTriangle, RefreshCw,
} from 'lucide-react'
import ReactMarkdown from 'react-markdown'
import remarkGfm from 'remark-gfm'
import { api } from '@/services/api'
import { useAnalysisStore } from '@/stores/analysisStore'
import {
    classifyRecoveredJobStatus,
    DEFAULT_OVERTIME_NOTICE,
    getJobLifecycleUpdate,
    hasRecoveryPollingReachedLimit,
    RECOVERY_POLL_TIMEOUT_MESSAGE,
} from '@/utils/jobLifecycle'
import type {
    AgentReportEvent,
    AgentSnapshotEvent,
    AgentStatusEvent,
    AnalysisReport,
    ReportChunkEvent,
    Report,
} from '@/types'
import IconChip from '@/components/ui/IconChip'
import Modal from '@/components/ui/Modal'
import { pushSiteNotification } from '@/components/NotificationCenter'
import {
    dropLegacyPrompt,
    hasPromptColumn,
    legacyPromptDisposition,
    readBackPrompt,
    readLegacyPrompt,
    type RuntimeConfigUpdateWithPrompt,
} from '@/pages/Settings'

/**
 * 旧版本地提示的去处（面板这一侧）：`none` 没东西要迁、`migrated` 已写进服务端、
 * `server-wins` 服务端已有内容（本地这份不覆盖它）、`unknown` 读不到服务端状态、
 * `not-written` 读到了但这一笔没写进服务端。
 */
export type LegacyPromptMigration = 'none' | 'migrated' | 'server-wins' | 'unknown' | 'not-written'

/**
 * 把旧版本地那份提示迁一次。
 *
 * 提示改成服务端落库之后，迁移原本只在设置页做：从没进过设置页、或配置读取失败的用户，
 * 本地那份既没被迁走、也再没人读——原来能用的提示就不再进分析。
 *
 * 四条口径，与设置页同一份判据（`legacyPromptDisposition` / `hasPromptColumn`）：
 * - 本地没有内容：不动任何东西，连服务端都不问（两边都没有时没有可做的事）；
 * - 服务端读不到（请求失败、或回包里没有这一列）：不猜、不覆盖、本地这份留着；
 * - 服务端已有内容：以服务端为准，本地不覆盖它；
 * - 服务端为空：把本地这份写进服务端，写成功了才删本地。
 * 没拿到服务端状态之前一律不删本地——删了就等于替用户丢掉唯一一份。
 */
export async function migrateLegacyPrompt(deps: {
    readLegacy: () => string
    dropLegacy: () => void
    /** 服务端配置回包：这一列在不在由 hasPromptColumn 判 */
    readServerConfig: () => Promise<unknown>
    writePrompt: (customPrompt: string) => Promise<unknown>
}): Promise<LegacyPromptMigration> {
    const legacy = deps.readLegacy().trim()
    if (!legacy) return 'none'

    let raw: unknown
    try {
        raw = await deps.readServerConfig()
    } catch {
        return 'unknown'
    }
    const config = raw as { custom_prompt?: string | null } | null | undefined
    if (!hasPromptColumn(config)) return 'unknown'

    if (legacyPromptDisposition(readBackPrompt(config), legacy) !== 'keep-as-draft') {
        // 服务端已有内容：以服务端为准，本地这份不是唯一一份，清掉免得下次再问一遍
        deps.dropLegacy()
        return 'server-wins'
    }

    try {
        await deps.writePrompt(legacy)
    } catch {
        // 没写进服务端：本地这份仍是唯一一份，留着下次再试
        return 'not-written'
    }
    deps.dropLegacy()
    return 'migrated'
}

interface ChatCopilotPanelProps {
    onSymbolDetected: (symbol: string) => void
    onShowReport?: (section?: string) => void
    initialInput?: string
    /**
     * 这次挂载要不要立刻把 initialInput 发出去（「重新分析」用）。
     * 默认 false：只把文字填进输入框，?symbol= 深链不会一进页面就自动跑分析。
     */
    autoSubmit?: boolean
}

interface StreamEvent {
    event: StreamEventName
    data: Record<string, unknown>
}

const PRESET_PROMPTS = [
    '分析一下贵州茅台(600519.SH)今天走势',
    '请分析稀土ETF嘉实(516150)在2026-03-03的情况',
    '分析宁德时代300750.SZ，给出交易建议',
]

// 连续 3 次超时或 10 分钟无进度事件即判失败；失败气泡换成失败卡片，停止转圈
const MAX_CONSECUTIVE_OVERTIMES = 3
const ANALYSIS_SILENCE_LIMIT_MS = 10 * 60 * 1000
const FAILED_BUBBLE_PREFIX = '__failed__:'
const SLOW_BUBBLE_PREFIX = '__status:slow:'
const OVERTIME_FAILURE_REASON = `连续 ${MAX_CONSECUTIVE_OVERTIMES} 次超时`
// 超时提示的文案模板：气泡与全局横幅共用一份，避免两处文案各写一遍再漂移
const slowNoticeText = (times: number) => `运行较慢，仍在分析（第 ${times} 次超时）`
const SILENCE_FAILURE_REASON = '连续 10 分钟未收到任何分析进度事件'

// 事件归属的唯一真源：静默判定只认 progress 一格。
//   progress 真正推进分析（任务/agent 的阶段推进与分析产出）—— 只有它续期静默钟；
//   terminal 终态，各自分支撤钟；
//   notice   不代表分析在前进的提示（服务端 ping、job.overtime 超时提示）；
//   signal   只报「某一步要开始了」，不带分析产出（agent.tool_call / agent.writing / agent.snapshot）。
// 四格都写清归属，parseAndDispatch 的 case 标签只认这里的名字：写一个没登记的 case，
// npx tsc --noEmit 直接报 TS2678，所以「新增事件忘了登记 → 静默不续期」走不到运行时。
export const STREAM_EVENT_KINDS = {
    'job.started': 'progress',
    'job.created': 'progress',
    'job.ready': 'progress',
    'job.running': 'progress',
    'agent.status': 'progress',
    'agent.horizon_start': 'progress',
    'agent.horizon_done': 'progress',
    'agent.token': 'progress',
    'agent.report': 'progress',
    'agent.report.chunk': 'progress',
    'agent.milestone': 'progress',
    'agent.debate': 'progress',
    'agent.debate.token': 'progress',
    'job.completed': 'terminal',
    'job.failed': 'terminal',
    'ping': 'notice',
    'job.overtime': 'notice',
    'agent.tool_call': 'signal',
    'agent.writing': 'signal',
    'agent.snapshot': 'signal',
} as const

export type StreamEventName = keyof typeof STREAM_EVENT_KINDS

// 只认表自己的键：`in` 会把 toString / __proto__ 这些原型链上的名字也算进来，
// 那种事件名会穿过守卫落到 default 分支，看起来像「已登记却什么都不做」
const isStreamEventName = (name: string): name is StreamEventName =>
    Object.prototype.hasOwnProperty.call(STREAM_EVENT_KINDS, name)

const REPORT_SECTION_TITLES: Record<string, string> = {
    market_report: '市场分析报告',
    sentiment_report: '舆情分析报告',
    news_report: '新闻分析报告',
    fundamentals_report: '基本面分析报告',
    macro_report: '宏观分析报告',
    smart_money_report: '主力资金分析报告',
    volume_price_report: '量价分析报告',
    investment_plan: '研究团队投资计划',
    trader_investment_plan: '交易员计划',
    final_trade_decision: '最终交易决策',
}

// Section → Lucide 图标 + 颜色（与 AGENT_META_MAP 保持一致）
const SECTION_META: Record<string, { Icon: React.FC<{ className?: string }>; iconCls: string; bgCls: string }> = {
    market_report:          { Icon: TrendingUp,    iconCls: 'text-blue-500',    bgCls: 'bg-blue-100 dark:bg-blue-500/20' },
    sentiment_report:       { Icon: MessageCircle, iconCls: 'text-fuchsia-500', bgCls: 'bg-fuchsia-100 dark:bg-fuchsia-500/20' },
    news_report:            { Icon: Newspaper,     iconCls: 'text-cyan-500',    bgCls: 'bg-cyan-100 dark:bg-cyan-500/20' },
    fundamentals_report:    { Icon: Calculator,    iconCls: 'text-emerald-500', bgCls: 'bg-emerald-100 dark:bg-emerald-500/20' },
    macro_report:           { Icon: BarChart2,     iconCls: 'text-violet-500',  bgCls: 'bg-violet-100 dark:bg-violet-500/20' },
    smart_money_report:     { Icon: DollarSign,    iconCls: 'text-amber-500',   bgCls: 'bg-amber-100 dark:bg-amber-500/20' },
    volume_price_report:    { Icon: Activity,      iconCls: 'text-rose-500',    bgCls: 'bg-rose-100 dark:bg-rose-500/20' },
    investment_plan:        { Icon: Brain,         iconCls: 'text-indigo-500',  bgCls: 'bg-indigo-100 dark:bg-indigo-500/20' },
    trader_investment_plan: { Icon: Briefcase,     iconCls: 'text-orange-500',  bgCls: 'bg-orange-100 dark:bg-orange-500/20' },
    final_trade_decision:   { Icon: CheckCircle2,  iconCls: 'text-teal-500',    bgCls: 'bg-teal-100 dark:bg-teal-500/20' },
}

// 与 AgentCollaboration.tsx 保持一致的图标 + 颜色体系
const AGENT_META_MAP: Record<string, { Icon: React.FC<{ className?: string }>; iconCls: string; bgCls: string; label: string }> = {
    'Market Analyst':       { Icon: TrendingUp,   iconCls: 'text-blue-500',    bgCls: 'bg-blue-100 dark:bg-blue-500/20',    label: '技术面' },
    'Social Analyst':       { Icon: MessageCircle, iconCls: 'text-fuchsia-500', bgCls: 'bg-fuchsia-100 dark:bg-fuchsia-500/20', label: '舆情' },
    'News Analyst':         { Icon: Newspaper,     iconCls: 'text-cyan-500',    bgCls: 'bg-cyan-100 dark:bg-cyan-500/20',    label: '新闻' },
    'Fundamentals Analyst': { Icon: Calculator,    iconCls: 'text-emerald-500', bgCls: 'bg-emerald-100 dark:bg-emerald-500/20', label: '基本面' },
    'Macro Analyst':        { Icon: BarChart2,     iconCls: 'text-violet-500',  bgCls: 'bg-violet-100 dark:bg-violet-500/20', label: '宏观' },
    'Smart Money Analyst':  { Icon: DollarSign,    iconCls: 'text-amber-500',   bgCls: 'bg-amber-100 dark:bg-amber-500/20',  label: '主力资金' },
    'Volume Price Analyst': { Icon: Activity,      iconCls: 'text-rose-500',    bgCls: 'bg-rose-100 dark:bg-rose-500/20',    label: '量价' },
    'Bull Researcher':      { Icon: ArrowBigUp,    iconCls: 'text-emerald-500', bgCls: 'bg-emerald-100 dark:bg-emerald-500/20', label: '多头' },
    'Bear Researcher':      { Icon: ArrowBigDown,  iconCls: 'text-rose-500',    bgCls: 'bg-rose-100 dark:bg-rose-500/20',    label: '空头' },
    'Research Manager':     { Icon: Brain,         iconCls: 'text-indigo-500',  bgCls: 'bg-indigo-100 dark:bg-indigo-500/20', label: '研究总监' },
    'Trader':               { Icon: Briefcase,     iconCls: 'text-orange-500',  bgCls: 'bg-orange-100 dark:bg-orange-500/20', label: '交易员' },
    'Aggressive Analyst':   { Icon: Flame,         iconCls: 'text-red-500',     bgCls: 'bg-red-100 dark:bg-red-500/20',      label: '激进' },
    'Neutral Analyst':      { Icon: Scale,         iconCls: 'text-[color:var(--slate-500)]',   bgCls: 'bg-[color:var(--slate-100)] dark:bg-[color:var(--slate-500)]/20',  label: '中性' },
    'Conservative Analyst': { Icon: Shield,        iconCls: 'text-amber-500',   bgCls: 'bg-amber-100 dark:bg-amber-500/20',  label: '稳健' },
    'Portfolio Manager':    { Icon: CheckCircle2,  iconCls: 'text-teal-500',    bgCls: 'bg-teal-100 dark:bg-teal-500/20',    label: '组合经理' },
    '意图解析':             { Icon: Bot,            iconCls: 'text-[color:var(--slate-400)]',   bgCls: 'bg-[color:var(--bg-surface-3)]',     label: '意图解析' },
}

function ReportCard({
    section,
    content,
    streaming,
    onOpen,
}: {
    section: string
    content: string
    streaming: boolean
    onOpen: () => void
}) {
    const title = REPORT_SECTION_TITLES[section] || section
    const meta = SECTION_META[section]
    const preview = content.replace(/^#+\s*/gm, '').replace(/\*\*/g, '').slice(0, 80)

    const IconEl = meta?.Icon || FileText
    const iconCls = meta?.iconCls || 'text-[color:var(--slate-400)]'
    const bgCls = meta?.bgCls || 'bg-[color:var(--bg-surface-3)]'

    if (streaming) {
        return (
            <div className="flex items-center gap-2.5 px-3 py-2 rounded-xl bg-blue-500/10 border border-blue-500/20 small">
                <span className={`inline-flex items-center justify-center w-7 h-7 rounded-lg ${bgCls} shrink-0`}>
                    <IconEl className={`w-4 h-4 ${iconCls}`} />
                </span>
                <span className="text-blue-300 font-medium tiny">{title}</span>
                <Loader2 className="w-3.5 h-3.5 text-blue-400 animate-spin shrink-0 ml-auto" />
            </div>
        )
    }

    return (
        <button
            onClick={onOpen}
            className="w-full flex items-center gap-2.5 px-3 py-2.5 rounded-xl bg-[color:var(--bg-surface-2)] border border-[color:var(--border-color)] hover:border-blue-400 dark:hover:border-blue-500/40 hover:bg-blue-50 dark:hover:bg-[color:var(--slate-800)] transition-all text-left group"
        >
            <span className={`inline-flex items-center justify-center w-7 h-7 rounded-lg ${bgCls} shrink-0`}>
                <IconEl className={`w-4 h-4 ${iconCls}`} />
            </span>
            <div className="flex-1 min-w-0">
                <p className="small font-medium text-[color:var(--text-primary)] group-hover:text-blue-600 dark:group-hover:text-blue-300 transition-colors">{title}</p>
                <p className="tiny muted truncate mt-0.5">{preview}...</p>
            </div>
            <ChevronRight className="w-4 h-4 text-[color:var(--text-muted)] group-hover:text-blue-400 shrink-0 transition-colors" />
        </button>
    )
}

export default function ChatCopilotPanel({ onSymbolDetected, onShowReport, initialInput, autoSubmit = false }: ChatCopilotPanelProps) {
    const [input, setInput] = useState(initialInput || '')
    const [streaming, setStreaming] = useState(false)
    // Tracks agent bubbles waiting for their first token (shows "正在推理分析中..." spinner)
    const pendingAgentMsgIdsRef = useRef<Set<string>>(new Set())
    // Only used to trigger re-render when pending status changes
    const [, forceUpdate] = useState(0)
    const [expandedAgentMsgId, setExpandedAgentMsgId] = useState<string | null>(null)
    /** 清空对话的站内确认弹窗；取消只关弹窗，不碰会话 */
    const [clearDialogOpen, setClearDialogOpen] = useState(false)
    /** 确认后到弹窗关闭之间的防重闸：连点「确定」只清一次会话 */
    const clearConfirmRef = useRef(false)
    // Use global default analysts from Settings (read-only here)
    const selectedAnalysts = (() => {
        try {
            const stored = localStorage.getItem('tradingagents-settings')
            if (!stored) return ['market', 'social', 'news', 'fundamentals', 'macro', 'smart_money', 'volume_price']
            const parsed = JSON.parse(stored) as { defaultAnalysts?: string[] }
            if (Array.isArray(parsed.defaultAnalysts) && parsed.defaultAnalysts.length > 0) {
                return parsed.defaultAnalysts
            }
        } catch {}
        return ['market', 'social', 'news', 'fundamentals', 'macro', 'smart_money', 'volume_price']
    })()
    // track which section IDs have been added to chatMessages and whether they're done
    const streamingReportIds = useRef<Map<string, boolean>>(new Map()) // section → isComplete
    const agentMessageMapRef = useRef<Record<string, string>>({})
    const firstTokenMapRef = useRef<Record<string, boolean>>({})
    const sectionToMsgIdsRef = useRef<Record<string, string[]>>({}) // section → all agent bubble msgIds
    const typingIndicatorIdRef = useRef<string | null>(null)
    const overtimeCountRef = useRef(0)
    const silenceTimerRef = useRef<number | null>(null)
    const recoveryAbortRef = useRef<AbortController | null>(null)
    const messagesEndRef = useRef<HTMLDivElement>(null)
    const messagesContainerRef = useRef<HTMLDivElement>(null)

    const {
        chatMessages,
        isAnalyzing,
        analysisOvertimeNotice,
        setCurrentJobId,
        setCurrentSymbol,
        setIsAnalyzing,
        setIsConnected,
        setAnalysisRunState,
        setAnalysisOvertimeNotice,
        setCurrentHorizon,
        updateAgentStatus,
        updateAgentSnapshot,
        addAgentReport,
        addReportChunk,
        addChatMessage,
        appendToChatMessage,
        setMessageContent,
        setReport,
        setStructuredData,
        markAgentMessagesComplete,
        clearSession,
        addDebateMessage,
        appendDebateToken,
        reset,
    } = useAnalysisStore()

    // 重试沿用会话里最后一条用户提问：从 chatMessages 派生，不再存 ref。
    // ref 变化不触发重渲染，组件重新挂载后（store 里还留着失败卡片）按钮会变成死键。
    const lastUserPrompt = chatMessages.reduce(
        (found, message) => (message.role === 'user' ? message.content : found),
        '',
    )

    const sleepUntilRetry = (ms: number, signal: AbortSignal) => new Promise<boolean>(resolve => {
        if (signal.aborted) {
            resolve(false)
            return
        }
        const timer = window.setTimeout(() => {
            signal.removeEventListener('abort', onAbort)
            resolve(true)
        }, ms)
        const onAbort = () => {
            window.clearTimeout(timer)
            resolve(false)
        }
        signal.addEventListener('abort', onAbort, { once: true })
    })

    const recoverInterruptedJob = async (signal: AbortSignal) => {
        const { currentJobId } = useAnalysisStore.getState()
        if (!currentJobId) return false
        let recoveryPollAttempts = 0

        pushSystem(`分析流中断，正在回查任务状态：${currentJobId}`)
        setIsConnected(false)
        setIsAnalyzing(true)
        setAnalysisRunState('running')

        while (!signal.aborted) {
            if (hasRecoveryPollingReachedLimit(recoveryPollAttempts)) {
                pushAssistant(RECOVERY_POLL_TIMEOUT_MESSAGE)
                setCurrentHorizon(null)
                setIsAnalyzing(false)
                setAnalysisRunState('failed', RECOVERY_POLL_TIMEOUT_MESSAGE)
                return true
            }
            recoveryPollAttempts += 1

            try {
                const status = await api.getJobStatus(currentJobId)
                if (signal.aborted) return false
                const disposition = classifyRecoveredJobStatus(status.status, status.error)

                if (disposition === 'completed') {
                    const result = await api.getJobResult(currentJobId)
                    if (signal.aborted) return false
                    setReport(result.result)

                    const symbol = result.result.symbol
                    const tradeDate = result.result.trade_date
                    if (symbol) {
                        setCurrentSymbol(symbol)
                        onSymbolDetected(symbol)
                    }

                    try {
                        const history = await api.getReports(symbol, 0, 10)
                        const matched = history.reports.find((item: Report) => item.trade_date === tradeDate) ?? history.reports[0]
                        if (matched) {
                            setStructuredData({
                                riskItems: matched.risk_items,
                                keyMetrics: matched.key_metrics,
                                confidence: matched.confidence,
                                targetPrice: matched.target_price,
                                stopLoss: matched.stop_loss_price,
                            })
                        }
                    } catch {
                        // 分析报告回填失败时，至少保留主报告正文
                    }

                    pendingAgentMsgIdsRef.current = new Set()
                    forceUpdate(n => n + 1)
                    markAgentMessagesComplete()
                    pushAssistant(
                        `**分析完成（已从中断连接恢复）**\n\n方向倾向：**${String(result.result.direction || '未知')}**\n\n执行动作：**${String(result.decision || 'HOLD')}**\n\n> 免责声明：以上内容由模型基于公开数据与规则生成，仅供研究参考，不构成任何投资建议或收益承诺。`
                    )
                    setCurrentHorizon(null)
                    setIsAnalyzing(false)
                    setAnalysisRunState('completed')
                    return true
                }

                if (disposition === 'failed') {
                    pushAssistant(`分析失败：${status.error || 'unknown error'}`)
                    setCurrentHorizon(null)
                    setIsAnalyzing(false)
                    setAnalysisRunState('failed', status.error || 'unknown error')
                    return true
                }

                if (status.overtime || status.status === 'failed') {
                    setAnalysisOvertimeNotice(DEFAULT_OVERTIME_NOTICE)
                }
            } catch (error) {
                if (signal.aborted) return false
                console.warn('任务状态回查失败，将继续重试:', error)
            }

            if (!await sleepUntilRetry(3000, signal)) return false
        }

        return false
    }

    useEffect(() => {
        const container = messagesContainerRef.current
        if (!container) return
        container.scrollTo({
            top: container.scrollHeight,
            behavior: 'smooth',
        })
    }, [chatMessages])

    useEffect(() => () => {
        recoveryAbortRef.current?.abort()
        if (silenceTimerRef.current !== null) {
            window.clearTimeout(silenceTimerRef.current)
            silenceTimerRef.current = null
        }
    }, [])

    const pushAssistant = (content: string) => {
        addChatMessage({
            id: `${Date.now()}-${Math.random()}`,
            role: 'assistant',
            content,
            timestamp: new Date().toISOString(),
        })
    }

    const pushSystem = (content: string) => {
        addChatMessage({
            id: `${Date.now()}-${Math.random()}`,
            role: 'system',
            content,
            timestamp: new Date().toISOString(),
        })
    }

    const clearSilenceTimer = () => {
        if (silenceTimerRef.current !== null) {
            window.clearTimeout(silenceTimerRef.current)
            silenceTimerRef.current = null
        }
    }

    // 判失败只走这一个出口：停转圈、清状态、把状态气泡替换成失败卡片
    const failAnalysis = (reason: string) => {
        clearSilenceTimer()
        setCurrentHorizon(null)
        setIsAnalyzing(false)
        setStreaming(false)
        setAnalysisRunState('failed', reason)
        setAnalysisOvertimeNotice(null)
        pendingAgentMsgIdsRef.current = new Set()
        forceUpdate(n => n + 1)
        markAgentMessagesComplete()

        const content = `${FAILED_BUBBLE_PREFIX}${reason}`
        const bubbleId = typingIndicatorIdRef.current
        typingIndicatorIdRef.current = null
        if (bubbleId) {
            setMessageContent(bubbleId, content)
        } else {
            addChatMessage({
                id: `fail-${Date.now()}`,
                role: 'assistant',
                content,
                timestamp: new Date().toISOString(),
            })
        }
    }

    // 只有进度事件会续期，服务端心跳 ping 不算（否则静默死亡永远判不出来）
    const armSilenceTimer = () => {
        clearSilenceTimer()
        silenceTimerRef.current = window.setTimeout(() => {
            silenceTimerRef.current = null
            failAnalysis(SILENCE_FAILURE_REASON)
        }, ANALYSIS_SILENCE_LIMIT_MS)
    }

    const parseAndDispatch = (event: StreamEvent) => {
        const { event: eventName, data } = event
        // 只有进度事件续期；终态事件由各自分支撤掉定时器，其余事件（心跳、超时提示、噪音）都不动它
        if (STREAM_EVENT_KINDS[eventName] === 'progress') {
            if (eventName === 'job.started' || eventName === 'job.created' || eventName === 'job.ready' || eventName === 'job.running') {
                overtimeCountRef.current = 0
            }
            armSilenceTimer()
        }
        const lifecycleUpdate = getJobLifecycleUpdate(eventName, data)
        if (lifecycleUpdate) {
            setIsAnalyzing(lifecycleUpdate.isAnalyzing)
            setAnalysisRunState(
                lifecycleUpdate.runState,
                eventName === 'job.failed' ? String(data.error || 'unknown error') : null,
            )
            // 超时提示只留一处，但「留哪一处」取决于状态气泡还在不在 —— 那是 job.overtime
            // 分支才知道的事实（气泡 id 在 ref 里），所以这里不再替它清横幅，交给分支自己定
            if (eventName !== 'job.overtime') {
                setAnalysisOvertimeNotice(lifecycleUpdate.overtimeNotice)
            }
        }

        switch (eventName) {
            case 'job.ready':
                setIsConnected(true)
                if (data.job_id) setCurrentJobId(String(data.job_id))
                // 把 typing indicator 换成"解析中"提示，告知用户正在识别标的
                if (typingIndicatorIdRef.current) {
                    setMessageContent(typingIndicatorIdRef.current, '__parsing__')
                }
                break
            case 'job.created': {
                const jobId = String(data.job_id || '')
                const symbol = String(data.symbol || '')
                if (jobId) setCurrentJobId(jobId)
                if (symbol) {
                    setCurrentSymbol(symbol)
                    onSymbolDetected(symbol)
                }
                // 切换 indicator 到"采集数据"阶段
                if (typingIndicatorIdRef.current) {
                    setMessageContent(typingIndicatorIdRef.current, `__status:collecting:${symbol}__`)
                }
                streamingReportIds.current.clear()
                agentMessageMapRef.current = {}
                firstTokenMapRef.current = {}
                sectionToMsgIdsRef.current = {}
                pendingAgentMsgIdsRef.current = new Set(); forceUpdate(n => n + 1)
                break
            }
            case 'job.running':
                // 切换 indicator 到"分析启动"阶段
                if (typingIndicatorIdRef.current) {
                    setMessageContent(typingIndicatorIdRef.current, '__status:analyzing__')
                }
                break
            case 'job.overtime': {
                overtimeCountRef.current += 1
                if (overtimeCountRef.current >= MAX_CONSECUTIVE_OVERTIMES) {
                    failAnalysis(OVERTIME_FAILURE_REASON)
                    break
                }
                // Soft timeout: keep the stream and the spinner alive, only the copy changes.
                // 同一时刻只亮一处，且亮的那一处必须真的写进去：气泡还在就写气泡、不亮横幅；
                // 气泡已被 agent.status / 首个 token 摘掉时只能靠全局横幅，否则这一轮超时提示
                // 会彻底不可见（默认超时 1800 秒，到那会儿通常早已开过工）。
                // 横幅这一侧不取服务端的 message：同一时刻只亮一处，两处文案必须是同一份模板，
                // 切过去才不会跳字；服务端原话仍由 getJobLifecycleUpdate 供 legacy 软超时与回查路径
                const slowBubbleId = typingIndicatorIdRef.current
                if (slowBubbleId) {
                    setMessageContent(slowBubbleId, `${SLOW_BUBBLE_PREFIX}${overtimeCountRef.current}__`)
                    setAnalysisOvertimeNotice(null)
                } else {
                    setAnalysisOvertimeNotice(slowNoticeText(overtimeCountRef.current))
                }
                break
            }
            case 'agent.horizon_start': {
                const h = String(data.horizon || '')
                setCurrentHorizon(h || null)
                break
            }
            case 'agent.horizon_done':
                // keep currentHorizon until job completes so badge stays visible
                break
            case 'job.completed': {
                clearSilenceTimer()
                setCurrentHorizon(null)
                // 任务结束：所有 agent 消息标记为已完成（持久化到 store）
                pendingAgentMsgIdsRef.current = new Set()
                forceUpdate(n => n + 1)
                markAgentMessagesComplete()
                if (typeof data.result === 'object' && data.result && 'symbol' in data.result) {
                    const symbol = String((data.result as Record<string, unknown>).symbol || '')
                    if (symbol) {
                        setCurrentSymbol(symbol)
                        onSymbolDetected(symbol)
                    }
                }
                setReport((data.result || null) as AnalysisReport | null)
                setStructuredData({
                    riskItems: data.risk_items as never,
                    keyMetrics: data.key_metrics as never,
                    confidence: data.confidence as number | null,
                    targetPrice: data.target_price as number | null,
                    stopLoss: data.stop_loss_price as number | null,
                })
                pushAssistant(
                    `**分析完成**\n\n方向倾向：**${String(data.direction || '未知')}**\n\n执行动作：**${String(data.decision || 'HOLD')}**\n\n> 免责声明：以上内容由模型基于公开数据与规则生成，仅供研究参考，不构成任何投资建议或收益承诺。`
                )
                // 分析完成写一条站内通知：顶栏铃铛的清单里能看到，不再打扰浏览器通知权限。
                // 抽屉条目是纯文本、没有跳转回调，所以文案只说去哪儿看，不承诺「点开看报告」。
                pushSiteNotification({
                    title: 'TradingAgents 分析完成',
                    body: data.direction
                        ? `方向：${String(data.direction)} · 动作：${String(data.decision || 'HOLD')}`
                        : '完整内容见对话里的分析结果',
                })
                break
            }
            case 'job.failed':
                if (classifyRecoveredJobStatus('failed', typeof data.error === 'string' ? data.error : null) === 'running') {
                    break
                }
                // 失败只走 failAnalysis 一个出口：它内部已经停转圈、清状态，并把状态气泡换成失败卡片
                // （气泡已被摘掉时新建一张）。再 pushAssistant 一条「分析失败：…」会让用户看到两张卡。
                failAnalysis(String(data.error || 'unknown error'))
                break
            case 'agent.status': {
                const statusData = data as unknown as { agent: string; status: string; horizon?: string }
                const agentKey2 = `${statusData.agent}-${statusData.horizon || 'main'}`

                if (statusData.status === 'in_progress') {
                    // 第一个 agent 开始工作，移除状态指示器
                    if (typingIndicatorIdRef.current) {
                        useAnalysisStore.setState(state => ({
                            chatMessages: state.chatMessages.filter(m => m.id !== typingIndicatorIdRef.current)
                        }))
                        typingIndicatorIdRef.current = null
                    }

                    const agentName = statusData.agent
                    const horizon = statusData.horizon ? `(${statusData.horizon === 'short' ? '短线' : '中线'})` : ''
                    const msgId = `chat-agent-msg-${agentName}-${statusData.horizon || 'main'}-${Date.now()}`

                    agentMessageMapRef.current[agentKey2] = msgId
                    firstTokenMapRef.current[msgId] = true

                    addChatMessage({
                        id: msgId,
                        role: 'assistant',
                        agent: agentName,
                        content: `**${agentName}** ${horizon} 正在思考并撰写报告中...`,
                        timestamp: new Date().toISOString()
                    })
                    pendingAgentMsgIdsRef.current.add(msgId); forceUpdate(n => n + 1)
                } else if (statusData.status === 'completed' || statusData.status === 'skipped') {
                    // Agent 完成/跳过 → 移出 pending，标记为已完成（持久化）
                    const existingMsgId = agentMessageMapRef.current[agentKey2]
                    if (existingMsgId) {
                        pendingAgentMsgIdsRef.current.delete(existingMsgId)
                        forceUpdate(n => n + 1)
                        markAgentMessagesComplete([existingMsgId])
                    }
                }
                updateAgentStatus(statusData as unknown as AgentStatusEvent)
                break
            }
            case 'agent.token': {
                const tokenData = data as unknown as { agent: string; report: string; token: string; horizon?: string }

                // 意图解析的原始 JSON 不在对话框显示（parsing indicator 已提供 UX）
                if (tokenData.agent === '意图解析') break

                // 第一个 agent token 到达时移除 parsing/typing indicator
                if (typingIndicatorIdRef.current) {
                    useAnalysisStore.setState(state => ({
                        chatMessages: state.chatMessages.filter(m => m.id !== typingIndicatorIdRef.current)
                    }))
                    typingIndicatorIdRef.current = null
                }

                const agentKey = `${tokenData.agent}-${tokenData.horizon || 'main'}`
                let targetMsgId = agentMessageMapRef.current[agentKey]

                // Fallback: create bubble on first token if agent.status was missed or arrived late
                if (!targetMsgId) {
                    const horizonSuffix = tokenData.horizon ? `(${tokenData.horizon === 'short' ? '短线' : '中线'})` : ''
                    targetMsgId = `chat-agent-msg-${tokenData.agent}-${tokenData.horizon || 'main'}-${Date.now()}`
                    agentMessageMapRef.current[agentKey] = targetMsgId
                    firstTokenMapRef.current[targetMsgId] = true
                    addChatMessage({
                        id: targetMsgId,
                        role: 'assistant',
                        agent: tokenData.agent,
                        content: `**${tokenData.agent}** ${horizonSuffix} 正在思考并撰写报告中...`,
                        timestamp: new Date().toISOString(),
                    })
                    pendingAgentMsgIdsRef.current.add(targetMsgId); forceUpdate(n => n + 1)
                }

                // 记录 section → msgId 映射（多值），用于后续转换成 ReportCard
                if (tokenData.report) {
                    const ids = sectionToMsgIdsRef.current[tokenData.report] ||= []
                    if (!ids.includes(targetMsgId)) ids.push(targetMsgId)
                }

                if (firstTokenMapRef.current[targetMsgId]) {
                    const horizonText = tokenData.horizon ? `(${tokenData.horizon === 'short' ? '短线' : '中线'})` : ''
                    setMessageContent(targetMsgId, `### ${tokenData.agent} ${horizonText}\n\n${tokenData.token}`)
                    firstTokenMapRef.current[targetMsgId] = false
                    // 第一个 token 到达，移出 pending 状态
                    pendingAgentMsgIdsRef.current.delete(targetMsgId)
                } else {
                    appendToChatMessage(targetMsgId, tokenData.token)
                }
                break
            }
            case 'agent.snapshot':
                updateAgentSnapshot(data as unknown as AgentSnapshotEvent)
                break
            case 'agent.report':
                addAgentReport(data as unknown as AgentReportEvent)
                break
            case 'agent.report.chunk': {
                const chunkData = data as unknown as ReportChunkEvent
                const { section, is_complete } = chunkData
                addReportChunk(chunkData) // 更新报告面板的打字机效果

                if (is_complete && !streamingReportIds.current.get(section)) {
                    streamingReportIds.current.set(section, true)
                    const msgIds = sectionToMsgIdsRef.current[section] || []
                    const lastMsgId = msgIds[msgIds.length - 1]
                    const earlierMsgIds = msgIds.slice(0, -1)

                    if (lastMsgId) {
                        // 最后一个 agent bubble 转换成已完成的 ReportCard
                        useAnalysisStore.setState(state => ({
                            chatMessages: state.chatMessages.map(m =>
                                m.id === lastMsgId
                                    ? { ...m, role: 'report' as const, section, complete: true }
                                    : m
                            )
                        }))
                        // 早期 agent bubble 标记为已完成（保留为 assistant 卡片）
                        if (earlierMsgIds.length > 0) {
                            markAgentMessagesComplete(earlierMsgIds)
                        }
                    } else {
                        // 兜底：没找到对应气泡，直接创建 ReportCard
                        const buffer = useAnalysisStore.getState().streamingSections[section]?.buffer || ''
                        addChatMessage({
                            id: `stream:${section}`,
                            role: 'report',
                            section,
                            content: buffer,
                            complete: true,
                            timestamp: new Date().toISOString(),
                        })
                    }
                }
                break
            }
            case 'agent.tool_call':
                // 工具调用信息不再在对话框显示，减少噪音
                break
            case 'agent.writing':
                // 气泡已经表示 agent 正在撰写，不再额外发系统消息
                break
            case 'agent.milestone': {
                const { stage, title, summary } = data as { stage: string; title: string; summary: string }
                if (stage === 'final_decision') {
                    pushAssistant(`**${title}**\n\n${summary}`)
                }
                break
            }
            case 'agent.debate.token': {
                const raw = data as Record<string, unknown>
                const debate = raw.debate
                const token = raw.token
                if (
                    (debate !== 'research' && debate !== 'risk') ||
                    typeof raw.agent !== 'string' ||
                    typeof raw.round !== 'number' ||
                    typeof token !== 'string'
                ) break
                appendDebateToken(
                    debate, raw.agent, raw.round, token,
                    typeof raw.horizon === 'string' ? raw.horizon : undefined,
                )
                break
            }
            case 'agent.debate': {
                const raw = data as Record<string, unknown>
                const debate = raw.debate
                const agent = raw.agent
                const round = raw.round
                const content = raw.content
                if (
                    (debate !== 'research' && debate !== 'risk') ||
                    typeof agent !== 'string' ||
                    typeof round !== 'number' ||
                    typeof content !== 'string'
                ) {
                    console.warn('[SSE] Malformed agent.debate payload, skipping:', raw)
                    break
                }
                addDebateMessage({
                    debate,
                    agent,
                    round,
                    content,
                    isVerdict: raw.is_verdict === true,
                    horizon: typeof raw.horizon === 'string' ? raw.horizon : undefined,
                })
                break
            }
            default:
                break
        }
    }

    const streamChat = async (prompt: string) => {
        const response = await api.chatCompletion(
            [{ role: 'user', content: prompt }],
            true,
            selectedAnalysts,
        )

        if (!response.body) throw new Error('SSE stream unavailable')

        const reader = response.body.getReader()
        const decoder = new TextDecoder()
        let buffer = ''
        let currentEvent = 'message'
        let terminalReceived = false

        while (true) {
            const { value, done } = await reader.read()
            if (done) break
            buffer += decoder.decode(value, { stream: true })

            const blocks = buffer.split('\n\n')
            buffer = blocks.pop() || ''

            for (const block of blocks) {
                const lines = block.split('\n')
                let dataLine = ''
                for (const raw of lines) {
                    const line = raw.trim()
                    if (!line) continue
                    if (line.startsWith('event:')) currentEvent = line.slice(6).trim()
                    else if (line.startsWith('data:')) dataLine = line.slice(5).trim()
                }

                if (!dataLine) continue
                if (dataLine === '[DONE]' || currentEvent === 'done') {
                    setIsConnected(false)
                    return terminalReceived
                }
                
                if (currentEvent === 'ping') {
                    continue
                }

                if (!isStreamEventName(currentEvent)) {
                    continue
                }

                try {
                    const data = JSON.parse(dataLine) as Record<string, unknown>
                    parseAndDispatch({ event: currentEvent, data })
                    if (
                        currentEvent === 'job.completed' ||
                        (currentEvent === 'job.failed' && classifyRecoveredJobStatus(
                            'failed',
                            typeof data.error === 'string' ? data.error : null,
                        ) === 'failed')
                    ) {
                        terminalReceived = true
                    }
                } catch {
                    console.error('SSE解析失败:', dataLine.slice(0, 120))
                }
            }
        }

        setIsConnected(false)
        return terminalReceived
    }

    const handleSubmit = (e: FormEvent) => {
        e.preventDefault()
        void submitPrompt(input.trim())
    }

    // 提交与重试共用这一条入口，失败卡片的重试按钮不再另起一套发起逻辑
    const submitPrompt = async (prompt: string) => {
        if (!prompt || streaming || isAnalyzing) return

        // 自定义分析提示由后端按用户配置注入（全部分析入口同一份），这里不再自带一份
        setInput('')
        addChatMessage({
            id: `${Date.now()}-${Math.random()}`,
            role: 'user',
            content: prompt,
            timestamp: new Date().toISOString(),
        })

        reset()
        streamingReportIds.current.clear()
        pendingAgentMsgIdsRef.current = new Set(); forceUpdate(n => n + 1)

        // 立刻插入 typing indicator，让用户知道系统正在响应
        const typingId = `typing-${Date.now()}`
        typingIndicatorIdRef.current = typingId
        addChatMessage({
            id: typingId,
            role: 'assistant',
            content: '__typing__',
            timestamp: new Date().toISOString(),
        })

        overtimeCountRef.current = 0
        setStreaming(true)
        setIsAnalyzing(true)
        setIsConnected(false)
        setAnalysisRunState('running')
        armSilenceTimer()
        recoveryAbortRef.current?.abort()
        const recoveryController = new AbortController()
        recoveryAbortRef.current = recoveryController

        try {
            // 旧版本地那份提示先迁一次：只有落进服务端，后端装配这次分析时才读得到它。
            // 服务端读不到就什么都不做（不猜、不删），这次照旧按服务端现有那份走。
            // 放在分析请求之前、静默钟与气泡之后：界面照旧立刻响应，迁移只挡这一笔请求。
            await migrateLegacyPrompt({
                readLegacy: readLegacyPrompt,
                dropLegacy: dropLegacyPrompt,
                readServerConfig: () => api.getConfig(),
                writePrompt: (customPrompt) => {
                    const payload: RuntimeConfigUpdateWithPrompt = {
                        custom_prompt: customPrompt,
                        warmup: false,
                        force_warmup: false,
                    }
                    return api.updateConfig(payload)
                },
            })
            const terminalReceived = await streamChat(prompt)
            if (!terminalReceived) {
                const recovered = await recoverInterruptedJob(recoveryController.signal)
                if (!recovered && !recoveryController.signal.aborted) {
                    setIsAnalyzing(false)
                    setAnalysisRunState('failed', '分析流在任务编号返回前中断')
                    pushAssistant('请求中断：未能取得任务编号，无法继续回查任务状态。')
                }
            }
        } catch (error) {
            // 出错时清理 typing indicator
            if (typingIndicatorIdRef.current) {
                useAnalysisStore.setState(state => ({
                    chatMessages: state.chatMessages.filter(m => m.id !== typingIndicatorIdRef.current)
                }))
                typingIndicatorIdRef.current = null
            }
            const errorMessage = error instanceof Error ? error.message : 'unknown error'
            const canRecover = Boolean(useAnalysisStore.getState().currentJobId)
            if (canRecover) {
                const recovered = await recoverInterruptedJob(recoveryController.signal)
                if (!recovered) {
                    if (!recoveryController.signal.aborted) {
                        setIsAnalyzing(false)
                        setAnalysisRunState('failed', errorMessage)
                        pushAssistant(`请求中断：${errorMessage}\n\n后端任务可能仍在执行，请稍后到分析报告中查看结果。`)
                    }
                }
            } else {
                setIsAnalyzing(false)
                setAnalysisRunState('failed', errorMessage)
                pushAssistant(`请求失败：${errorMessage}`)
            }
            setIsConnected(false)
        } finally {
            if (recoveryAbortRef.current === recoveryController) {
                recoveryAbortRef.current = null
            }
            // 这一次尝试到这里就结束了（成功、失败、还是放弃回查）：静默钟必须跟着撤，
            // 否则十分钟后会在一个已经收掉的任务上再补一张失败卡片
            clearSilenceTimer()
            setStreaming(false)
        }
    }

    const retryFailedAnalysis = () => {
        if (!lastUserPrompt) return
        void submitPrompt(lastUserPrompt)
    }

    // 「重新分析」用：挂载后把 initialInput 走既有 submitPrompt 入口发一次。
    // 守卫在调用之前置位，所以同一次挂载只发一次 —— 流式期间的重渲染或父组件重渲染
    // 都不会再发第二次。autoSubmit 为假（含 ?symbol= 深链的默认输入）时只填输入框。
    const autoSubmittedRef = useRef(false)
    useEffect(() => {
        if (autoSubmittedRef.current || !autoSubmit) return
        const seed = (initialInput || '').trim()
        if (!seed) return
        autoSubmittedRef.current = true
        void submitPrompt(seed)
        // 只认挂载时那一次：属性后来再变不算「这次挂载」，也不该补发
        // eslint-disable-next-line react-hooks/exhaustive-deps
    }, [])

    const openClearDialog = () => {
        clearConfirmRef.current = false
        setClearDialogOpen(true)
    }

    const confirmClearSession = () => {
        if (clearConfirmRef.current || streaming || isAnalyzing) return
        clearConfirmRef.current = true
        clearSession()
        setClearDialogOpen(false)
    }

    const hasAnyReport = chatMessages.some(m => m.role === 'report')

    return (
        <aside className="card h-full min-h-0 flex flex-col overflow-hidden">
            <div className="card-head">
                <h2 className="card-title">
                    <IconChip tone="blue"><Bot /></IconChip>
                    AI 投研助手
                </h2>
                <div className="flex items-center gap-2">
                    {onShowReport && hasAnyReport && (
                        <button
                            onClick={() => onShowReport()}
                            className="tiny px-2 py-1 rounded bg-blue-100 dark:bg-blue-500/20 text-blue-600 dark:text-blue-400 hover:bg-blue-200 dark:hover:bg-blue-500/30 transition-colors flex items-center gap-1"
                        >
                            <FileText className="w-3 h-3" />
                            查看报告
                        </button>
                    )}
                    <button
                        onClick={openClearDialog}
                        disabled={streaming || isAnalyzing}
                        className="tiny px-2 py-1 rounded bg-[color:var(--bg-surface-3)] text-[color:var(--text-muted)] hover:bg-red-100 dark:hover:bg-red-500/20 hover:text-red-600 dark:hover:text-red-400 transition-colors flex items-center gap-1 disabled:opacity-30 disabled:cursor-not-allowed disabled:hover:bg-[color:var(--bg-surface-3)] disabled:hover:text-[color:var(--text-muted)]"
                        title="清空对话"
                    >
                        <Trash2 className="w-3 h-3" />
                    </button>
                    {streaming && (
                        <span className="badge-blue inline-flex items-center gap-1">
                            <Loader2 className="w-3 h-3 animate-spin" />
                            分析中
                        </span>
                    )}
                </div>
            </div>

            <div className="tiny muted mb-3 flex items-center gap-1">
                <Sparkles className="w-3 h-3" />
                示例：分析贵州茅台 600519.SH 今天走势
            </div>

            {/* 快速提示 */}
            <div className="flex flex-wrap gap-2 mb-3">
                {PRESET_PROMPTS.map((prompt) => (
                    <button
                        key={prompt}
                        onClick={() => setInput(prompt)}
                        className="tiny px-2.5 py-1 rounded-md border border-[color:var(--slate-200)] dark:border-[color:var(--slate-600)] text-[color:var(--text-muted)] hover:border-blue-400 dark:hover:border-blue-500 hover:text-[color:var(--slate-900)] dark:hover:text-[color:var(--slate-200)]"
                    >
                        {prompt}
                    </button>
                ))}
            </div>

            {analysisOvertimeNotice && (
                <div
                    role="status"
                    className="mb-3 flex items-start gap-2 rounded-lg border border-amber-300 bg-amber-50 px-3 py-2 tiny text-amber-800 dark:border-amber-500/40 dark:bg-amber-500/10 dark:text-amber-300"
                >
                    <Loader2 className="mt-0.5 h-3.5 w-3.5 shrink-0 animate-spin" />
                    <span>{analysisOvertimeNotice}</span>
                </div>
            )}

            {/* 聊天内容 */}
            <div ref={messagesContainerRef} className="flex-1 min-h-0 overflow-y-auto space-y-2 pr-1">
                {chatMessages.map((msg) => {
                    // Report card
                    if (msg.role === 'report' && msg.section) {
                        return (
                            <ReportCard
                                key={msg.id}
                                section={msg.section}
                                content={msg.content}
                                streaming={!msg.complete}
                                onOpen={() => onShowReport?.(msg.section)}
                            />
                        )
                    }

                    // 失败卡片：状态气泡在这里收口，卡片本身就是停止转圈后的终态
                    if (msg.content.startsWith(FAILED_BUBBLE_PREFIX)) {
                        const reason = msg.content.slice(FAILED_BUBBLE_PREFIX.length)
                        return (
                            <div
                                key={msg.id}
                                role="alert"
                                data-testid="analysis-failed-card"
                                className="rounded-xl border border-red-200 bg-red-50 px-3 py-2.5 dark:border-red-500/30 dark:bg-red-500/10"
                            >
                                <div className="flex items-start gap-2">
                                    <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0 text-red-500" />
                                    <div className="min-w-0 flex-1">
                                        <p className="tiny font-medium text-red-600 dark:text-red-300">分析失败</p>
                                        <p className="tiny muted mt-0.5 break-words">{reason}</p>
                                    </div>
                                </div>
                                <button
                                    type="button"
                                    onClick={retryFailedAnalysis}
                                    disabled={!lastUserPrompt || streaming || isAnalyzing}
                                    className="mt-2 inline-flex items-center gap-1 rounded-md border border-red-300 px-2 py-1 tiny text-red-600 transition-colors hover:bg-red-100 disabled:cursor-not-allowed disabled:opacity-40 dark:border-red-500/40 dark:text-red-300 dark:hover:bg-red-500/20"
                                >
                                    <RefreshCw className="h-3 w-3" />
                                    重试
                                </button>
                            </div>
                        )
                    }

                    // Status indicator（提交后立即显示，随 SSE 事件切换阶段）
                    if (msg.content.startsWith('__')) {
                        const c = msg.content
                        let label = ''
                        let icon: 'dots' | 'spin' = 'dots'
                        let colorCls = 'bg-[color:var(--bg-surface-3)] border-[color:var(--border-color)] text-[color:var(--slate-500)]'

                        if (c === '__typing__') {
                            label = ''
                            icon = 'dots'
                        } else if (c === '__parsing__') {
                            label = '正在识别标的与意图...'
                            icon = 'spin'
                            colorCls = 'bg-blue-50 dark:bg-blue-500/10 border-blue-200 dark:border-blue-500/30 text-blue-500 dark:text-blue-400'
                        } else if (c.startsWith('__status:collecting:')) {
                            const sym = c.replace('__status:collecting:', '').replace('__', '')
                            label = `已识别 ${sym}，正在采集行情数据...`
                            icon = 'spin'
                            colorCls = 'bg-cyan-50 dark:bg-cyan-500/10 border-cyan-200 dark:border-cyan-500/30 text-cyan-500 dark:text-cyan-400'
                        } else if (c === '__status:analyzing__') {
                            label = '数据就绪，多智能体协作分析启动中...'
                            icon = 'spin'
                            colorCls = 'bg-emerald-50 dark:bg-emerald-500/10 border-emerald-200 dark:border-emerald-500/30 text-emerald-500 dark:text-emerald-400'
                        } else if (c.startsWith(SLOW_BUBBLE_PREFIX)) {
                            // 写侧模板固定是 "...slow:<n>__"：显式剥掉结尾的 __ 再取值，
                            // 取不到正整数就退回不带次数的文案，不拿 || 1 把畸形内容吞成「第 1 次」
                            const rawTimes = c.slice(SLOW_BUBBLE_PREFIX.length).replace(/__$/, '')
                            const times = Number(rawTimes)
                            label = Number.isInteger(times) && times > 0
                                ? slowNoticeText(times)
                                : '运行较慢，仍在分析'
                            icon = 'spin'
                            colorCls = 'bg-amber-50 dark:bg-amber-500/10 border-amber-200 dark:border-amber-500/30 text-amber-600 dark:text-amber-400'
                        }

                        return (
                            <div key={msg.id} className="flex items-center gap-2">
                                <div className={`flex items-center gap-2 px-3 py-2 rounded-xl border tiny transition-colors duration-300 ${colorCls}`}>
                                    {icon === 'spin' ? (
                                        <>
                                            <Loader2 className="w-3.5 h-3.5 animate-spin shrink-0" />
                                            <span className="animate-pulse">{label}</span>
                                        </>
                                    ) : (
                                        <>
                                            <span className="w-1.5 h-1.5 rounded-full bg-current animate-bounce" style={{ animationDelay: '0ms' }} />
                                            <span className="w-1.5 h-1.5 rounded-full bg-current animate-bounce" style={{ animationDelay: '150ms' }} />
                                            <span className="w-1.5 h-1.5 rounded-full bg-current animate-bounce" style={{ animationDelay: '300ms' }} />
                                        </>
                                    )}
                                </div>
                            </div>
                        )
                    }

                    // Agent streaming messages → compact card with live preview
                    const agentMeta = msg.agent ? AGENT_META_MAP[msg.agent] : null
                    const isPending = pendingAgentMsgIdsRef.current.has(msg.id)
                    const isCompleted = !!msg.complete
                    const isExpanded = expandedAgentMsgId === msg.id

                    if (msg.agent && agentMeta && msg.role === 'assistant') {
                        // Extract preview text: strip markdown headers, bold, collapse whitespace
                        const textOnly = msg.content
                            .replace(/^#{1,4}\s+.*$/gm, '')
                            .replace(/\*\*/g, '')
                            .replace(/\n{2,}/g, ' ')
                            .trim()
                        const preview = textOnly.slice(0, 80)

                        // 已完成的 agent 卡片 → 和 ReportCard 视觉统一
                        if (isCompleted) {
                            return (
                                <div key={msg.id} className="rounded-xl bg-[color:var(--bg-surface-2)] border border-[color:var(--border-color)] overflow-hidden transition-all">
                                    <button
                                        onClick={() => setExpandedAgentMsgId(prev => prev === msg.id ? null : msg.id)}
                                        className="w-full flex items-center gap-2.5 px-3 py-2.5 text-left hover:border-blue-400 dark:hover:bg-[color:var(--slate-800)] transition-colors group"
                                    >
                                        <span className={`inline-flex items-center justify-center w-7 h-7 rounded-lg ${agentMeta.bgCls} shrink-0`}>
                                            <agentMeta.Icon className={`w-4 h-4 ${agentMeta.iconCls}`} />
                                        </span>
                                        <div className="flex-1 min-w-0">
                                            <p className="small font-medium text-[color:var(--text-primary)] group-hover:text-blue-600 dark:group-hover:text-blue-300 transition-colors">{agentMeta.label}</p>
                                            <p className="tiny muted truncate mt-0.5">{preview}...</p>
                                        </div>
                                        <ChevronRight className={`w-4 h-4 shrink-0 transition-transform ${isExpanded ? 'rotate-90 text-blue-400' : 'text-[color:var(--text-muted)] group-hover:text-blue-400'}`} />
                                    </button>
                                    {isExpanded && (
                                        <div className="px-3 pb-2 border-t border-[color:var(--border-color)] max-h-60 overflow-y-auto">
                                            <div className="prose dark:prose-invert prose-xs max-w-none mt-2 text-[12px] leading-relaxed">
                                                <ReactMarkdown remarkPlugins={[remarkGfm]}>
                                                    {msg.content}
                                                </ReactMarkdown>
                                            </div>
                                        </div>
                                    )}
                                </div>
                            )
                        }

                        // 进行中的 agent 卡片（pending / streaming）
                        return (
                            <div key={msg.id} className="rounded-xl bg-[color:var(--bg-surface-2)] border border-[color:var(--border-color)] transition-all overflow-hidden">
                                <button
                                    onClick={() => !isPending && setExpandedAgentMsgId(prev => prev === msg.id ? null : msg.id)}
                                    className="w-full flex items-center gap-2.5 px-3 py-2 text-left hover:bg-[color:var(--bg-surface-3)] transition-colors"
                                >
                                    <span className={`inline-flex items-center justify-center w-7 h-7 rounded-lg ${agentMeta.bgCls} shrink-0`}>
                                        <agentMeta.Icon className={`w-4 h-4 ${agentMeta.iconCls}`} />
                                    </span>
                                    <div className="flex-1 min-w-0">
                                        <p className="tiny font-medium text-[color:var(--text-primary)]">{agentMeta.label}</p>
                                        {isPending ? (
                                            <p className="text-[11px] muted animate-pulse">正在推理分析中...</p>
                                        ) : (
                                            <p className="text-[11px] muted truncate" dir="rtl">
                                                <bdi>{textOnly.slice(-120) || '撰写中...'}</bdi>
                                            </p>
                                        )}
                                    </div>
                                    {isPending ? (
                                        <Loader2 className="w-3.5 h-3.5 text-blue-400 animate-spin shrink-0" />
                                    ) : (
                                        <span className="text-[10px] text-emerald-500 dark:text-emerald-400 font-medium shrink-0 animate-pulse">撰写中</span>
                                    )}
                                </button>
                                {isExpanded && !isPending && (
                                    <div className="px-3 pb-2 border-t border-[color:var(--border-color)] max-h-60 overflow-y-auto">
                                        <div className="prose dark:prose-invert prose-xs max-w-none mt-2 text-[12px] leading-relaxed">
                                            <ReactMarkdown remarkPlugins={[remarkGfm]}>
                                                {msg.content}
                                            </ReactMarkdown>
                                        </div>
                                    </div>
                                )}
                            </div>
                        )
                    }

                    // Normal messages (user / assistant without agent / system)
                    return (
                        <div key={msg.id} className={`flex flex-col ${msg.role === 'user' ? 'items-end' : 'items-start'}`}>
                            <div
                                className={`max-w-[92%] rounded-xl px-3 py-2 small leading-relaxed ${
                                    msg.role === 'user'
                                        ? 'bg-blue-100 dark:bg-blue-500/20 border border-blue-300 dark:border-blue-500/30 text-[color:var(--text-primary)]'
                                        : msg.role === 'system'
                                            ? 'bg-[color:var(--bg-surface-2)] border border-[color:var(--border-color)] muted italic tiny'
                                            : 'bg-[color:var(--bg-surface-3)] border border-[color:var(--border-color)] text-[color:var(--text-primary)]'
                                }`}
                            >
                                {msg.role === 'user' ? (
                                    msg.content
                                ) : (
                                    <div className="prose dark:prose-invert prose-sm max-w-none">
                                        <ReactMarkdown
                                            remarkPlugins={[remarkGfm]}
                                            components={{
                                                table: ({ children }) => (
                                                    <table className="w-full border-collapse border border-[color:var(--slate-300)] dark:border-[color:var(--slate-600)] my-2 tiny">{children}</table>
                                                ),
                                                thead: ({ children }) => (
                                                    <thead className="bg-[color:var(--bg-surface-3)]">{children}</thead>
                                                ),
                                                th: ({ children }) => (
                                                    <th className="border border-[color:var(--slate-300)] dark:border-[color:var(--slate-600)] px-2 py-1 text-left font-semibold text-[color:var(--text-primary)]">{children}</th>
                                                ),
                                                td: ({ children }) => (
                                                    <td className="border border-[color:var(--slate-300)] dark:border-[color:var(--slate-600)] px-2 py-1 muted">{children}</td>
                                                ),
                                                tr: ({ children }) => (
                                                    <tr className="even:bg-[color:var(--bg-surface-2)]">{children}</tr>
                                                ),
                                            }}
                                        >
                                            {msg.content}
                                        </ReactMarkdown>
                                    </div>
                                )}
                            </div>
                        </div>
                    )
                })}
                <div ref={messagesEndRef} />
            </div>

            {/* 输入框 */}
            <form onSubmit={handleSubmit} className="mt-3 shrink-0">
                <div className="flex items-center gap-2">
                    <input
                        value={input}
                        onChange={(e) => setInput(e.target.value)}
                        onKeyDown={(e) => {
                            if ((e.ctrlKey || e.metaKey) && e.key === 'Enter') {
                                e.preventDefault()
                                handleSubmit(e as unknown as FormEvent)
                            }
                        }}
                        placeholder="直接描述你的分析需求..."
                        className="input flex-1"
                        title="Enter 发送，Ctrl+Enter 也可发送"
                    />
                    <button
                        type="submit"
                        disabled={!input.trim() || streaming || isAnalyzing}
                        className="btn btn-primary btn-sm"
                    >
                        <Send className="w-4 h-4" />
                        发送
                    </button>
                </div>
            </form>

            <Modal
                open={clearDialogOpen}
                title="清空对话"
                onClose={() => setClearDialogOpen(false)}
                footer={
                    <>
                        <button className="btn btn-ghost" type="button" onClick={() => setClearDialogOpen(false)}>
                            取消
                        </button>
                        <button
                            className="btn btn-primary"
                            type="button"
                            disabled={streaming || isAnalyzing}
                            onClick={confirmClearSession}
                        >
                            确定
                        </button>
                    </>
                }
            >
                <p className="small m-0">确定要清空对话和分析结果吗？</p>
            </Modal>
        </aside>
    )
}
