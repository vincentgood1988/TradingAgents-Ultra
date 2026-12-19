import { Activity, ArrowRight, ChartLine, CheckCircle, FileText, Shield } from 'lucide-react'
import { useEffect, useState } from 'react'
import { useNavigate } from 'react-router-dom'

import { api } from '@/services/api'
import {
    BATCH_POLL_ERROR_NOTICE,
    BATCH_POLL_INTERVAL_MS,
    batchTerminalCopy,
    isBatchTerminal,
    readActiveBatchJob,
    startBatchPolling,
    writeActiveBatchJob,
} from '@/components/fusion/batchProgressPolling'
import type { ActiveBatchJob, BatchJobSnapshot, BatchTerminalKind } from '@/components/fusion/batchProgressPolling'
import { callFusionApi } from '@/services/fusionApi'
import { useDemoMode } from '@/hooks/useDemoMode'
import IconChip from '@/components/ui/IconChip'
import { useAnalysisStore } from '@/stores/analysisStore'
import { useAuthStore } from '@/stores/authStore'
import type { ActivitySnapshotResponse, Report, TrackingBoardResponse } from '@/types'
import {
    formatChangePct,
    formatHighestLianban,
    formatLimitPair,
    formatMoney,
    formatTradeDate,
    formatTurnover,
    formatTurnoverAverage,
    formatUpdatedAt,
} from '@/utils/activityFormat'

// 三组取数通道各有一条降级链：失败原因按通道点名，不合并成一句泛化提示
const FUNDING_STEP_LABELS: Record<string, string> = {
    limit_up_down: '涨跌停',
    margin: '融资融券',
    turnover: '换手率',
}

/**
 * 后端 `fusion/activity/snapshot.py:73` 的同一句原话，只在读侧比对，不改后端的值。
 * 它说的是「数据源没取到」，本身不带任何补充说明，属于没有信息量的泛化句。
 */
export const SOURCE_DOWN = '资金数据源不可用'

/**
 * 泛化句只按整句精确比对，不做子串匹配：
 * `资金数据源不可用（回落 2026-01-04）` 是带补充说明的整句，会写明看的是哪一天的数据，不能被清掉。
 */
function isBareSourceDown(line: string): boolean {
    return line.trim() === SOURCE_DOWN
}

/**
 * `message` 上屏的形态：只有**整条**说明（去掉首尾空白后）恰好就是泛化句时才算空。
 *
 * 后端把「；」当**句子内部**的分隔符：`snapshot.py:2124` 拼的是
 * `部分指标取数失败，已取到的读数照常落库：a（…）；b（…）`，`:2086` / `:2129` 也按同一个用法
 * 拼 degrade 说明。所以「后端整句不含『；』」这个前提不成立 —— 按「；」切段会把已经成形的
 * 句子切碎，而且只要某一小段恰好整句等于 `SOURCE_DOWN`，那一小段就会连着真信息一起被摘掉。
 *
 * 因此这里只做整句比对：是整句泛化句就返回空串，其余情况**原样返回**，
 * 不 split、不重新 join，句中一个字都不动（首尾空白是排版噪声，顺手去掉）。
 */
export function fundingMessageText(message: string): string {
    const trimmed = (message || '').trim()
    if (trimmed === '' || isBareSourceDown(trimmed)) return ''
    return trimmed
}

/** 步骤 id 的中文组名：表里有就用表里的，缺项时按下划线切成可读词（全文件只在这一处算组名）。 */
function fundingStepLabel(step: string): string {
    const label = FUNDING_STEP_LABELS[step]
    if (label) return label
    const words = step.split('_').filter(word => word !== '')
    return words.length ? words.join(' ') : step
}

/** 同一组通道的两个名字：中文名与步骤 id 指的是同一组（`涨跌停` 与 `limit_up_down`）。 */
function fundingGroupNames(step: string): string[] {
    const label = fundingStepLabel(step)
    return label && label !== step ? [step, label] : [step]
}

/** 标签开头的判定：句首、冒号后、句内分隔符后。认组与换名共用这一份字符集。 */
const NOTE_LABEL_START_CHARS = '：；'

function isNoteLabelStart(text: string, at: number): boolean {
    return at === 0 || NOTE_LABEL_START_CHARS.includes(text[at - 1])
}

/** 换名时先试长的 id：`margin` 与 `margin_detail` 这类互为前缀的 id 不会吃错。 */
const FUNDING_STEP_IDS = Object.keys(FUNDING_STEP_LABELS).sort((left, right) => right.length - left.length)

/**
 * 从括注的「（」出发，返回配对「）」之后的一位：括注体整段照抄，不进去换名。
 *
 * 原因原文里也可能出现 `：turnover（ths）失败` 这种字样（后端把异常文本原样塞进括注），
 * 那一处不是组名，换掉就违反了「原因文本一字不动」，还会让它跟 `errors` 里的原因对不上。
 * 遇到句内分隔符「；」或括号配不平时返回 `-1`：这条括注不可信，不予照抄，后面照常一处一处看。
 */
function noteBodyEnd(text: string, at: number): number {
    let depth = 0
    for (let index = at; index < text.length; index += 1) {
        const char = text[index]
        // 句内分隔符是硬边界：成形的括注不跨「；」，跨了就是配不平，这一处不跳
        if (char === '；') return -1
        if (char === '（') depth += 1
        else if (char === '）') {
            depth -= 1
            if (depth === 0) return index + 1
        }
    }
    return -1
}

/**
 * 展示层：把括注里的步骤 id 换成中文组名（`limit_up_down（取数失败：…）` → `涨跌停（取数失败：…）`）。
 *
 * 整句是后端成形的句子，不切段也不重排，只在渲染前换掉 id 这一段：原因文本、括注、句内「；」
 * 一字不动。只认 `id（` 且 id 站在标签开头的形态，散落的名字（如 `另有一路 margin 报 …`）不碰；
 * 括注体整段照抄，里面即使出现 `：<id>（` 也不换名。
 */
function relabelNoteGroups(text: string): string {
    if (!text) return text
    let out = ''
    let index = 0
    while (index < text.length) {
        const step = isNoteLabelStart(text, index)
            ? FUNDING_STEP_IDS.find(id => text.startsWith(`${id}（`, index))
            : undefined
        if (!step) {
            out += text[index]
            index += 1
            continue
        }
        out += fundingStepLabel(step)
        index += step.length
        // 括注体整段照抄；括号配不平时只换组名，后面的字符照常一个个看（别把剩下的 id 留在卡片上）
        const bodyEnd = noteBodyEnd(text, index)
        if (bodyEnd >= 0) {
            out += text.slice(index, bodyEnd)
            index = bodyEnd
        }
    }
    return out
}

/** 括注边界：全角括号与句内分隔符。识别与匹配共用这一份字符集，改边界只改这里。 */
const NOTE_BOUNDARY_CHARS = '（）；'

/** 原文里带边界字符时认不出边界，这一路不做去重。 */
function hasBoundaryCharacter(text: string): boolean {
    return [...NOTE_BOUNDARY_CHARS].some(char => text.includes(char))
}

/**
 * 整句里有没有 `组名（…原因…）` 这一条括注。
 *
 * 逐一扫「组名（」的位置，不建正则：原因原文来自后端，拼进正则会遇到元字符与转义口径的坑。
 * 四条边界同时成立才算说过：组名站在一条标签的开头（句首 / 冒号后 / 分隔符后）、括注里没有
 * 别的边界字符、原因整段落在这一条括注的末尾（`项名：原因` 或裸原因）。任何一条不成立都只朝
 * 「不去重」的方向退 —— 宁可重复一句，也不能吞掉一路原因。
 */
function labelsContainReason(message: string, name: string, reason: string): boolean {
    const head = `${name}（`
    let from = 0
    for (;;) {
        const at = message.indexOf(head, from)
        if (at < 0) return false
        from = at + head.length
        if (!isNoteLabelStart(message, at)) continue
        // 括注体按配对取（与换名同一份解析）：`head` 已含「（」，退一格回到「（」本身
        const end = noteBodyEnd(message, at + head.length - 1)
        if (end < 0) continue
        const body = message.slice(at + head.length, end - 1)
        if (hasBoundaryCharacter(body)) continue
        // 括注体是「项名：原因」或裸原因：原因必须整段落在这条括注的末尾，
        // 只做子串判会把 `Timeout` 和 `TimeoutRetry` 认成同一条。两侧都去首尾空白：
        // 原因在逐路那侧已经 trim 过，括注体末尾多一个空格就会对不上，同一路被列两遍；
        // 原因后面还跟着别的字时本来就认不出，那一档按「宁可重复，不吞原因」处理
        const said = body.trim()
        if (said === reason || said.endsWith(`：${reason}`)) return true
    }
}

/** 整句说明里是否已经点过这一路：组名（中文名或步骤 id）与原因落在同一条括注里。 */
function statedInMessage(message: string, step: string, reason: string): boolean {
    if (!message || !reason || hasBoundaryCharacter(reason)) return false
    return fundingGroupNames(step)
        // 组名为空时比不上：空串会退化成「任意括注里出现这个原因」，把真原因吞掉
        .filter(name => name !== '' && !hasBoundaryCharacter(name))
        .some(name => labelsContainReason(message, name, reason))
}

/**
 * 逐路取出返回体里的具名失败原因：`换手率：DataUnavailable` 这样一条一路。
 *
 * `alreadyStated` 传整句说明时，整句已经逐字点名过的那一路不再重复列 —— 同一组、同一原因
 * 只说一遍。重合时保留整句、去掉这条短句：整句是后端成形的句子，不能切段。
 */
export function fundingFailureReasons(
    activity: ActivitySnapshotResponse | null,
    options: { alreadyStated?: string } = {},
): string[] {
    const stated = options.alreadyStated || ''
    const reasons: string[] = []
    for (const entry of activity?.errors ?? []) {
        const step = String(entry?.step ?? '')
        const reason = String(entry?.error ?? '').trim()
        if (!reason) continue
        const line = `${fundingStepLabel(step) || '取数'}：${reason}`
        if (reasons.includes(line)) continue
        if (statedInMessage(stated, step, reason)) continue
        reasons.push(line)
    }
    return reasons
}

/**
 * 卡片顶部提示句：逐路原因与 `message` 一起展示。
 *
 * 两者不在同一个维度：`errors` 是「哪一路取数失败」，`message` 是「这份读数按什么口径读的」
 * （部分缺项、备用源接管、标的没归一到你要的那个），只看 `errors` 会把后者整整一段丢掉。
 * 同一组同一原因只说一遍：整句里已经逐字点名过的那一路，不再重复列一条逐路原因。
 * 唯一的例外是整条 `message` 就是泛化句 `SOURCE_DOWN` —— 它不带任何补充信息，与逐路原因重复。
 */
export function fundingFailureNote({
    activity,
    fetchError,
}: {
    activity: ActivitySnapshotResponse | null
    fetchError: string | null
}): string {
    const message = fundingMessageText(activity?.message || '')
    // 渲染前只换掉括注里的步骤 id：整句原样，换完再按「中文组名 + 原因」去重
    const shown = relabelNoteGroups(message)
    // 整句已经说过的原因不再逐路重列，同一组同一原因只留一份
    const lines = fundingFailureReasons(activity, { alreadyStated: shown })
    // 请求本身失败时没有响应体可读，这条原文就是唯一的失败原因，不能按措辞过滤掉
    if (fetchError) lines.push(fetchError)
    // 整句口径说明原样附在后面：它不能切，也不按措辞过滤
    if (shown) lines.push(shown)
    return lines.join('；')
}

/** 卡片顶部的说明区：失败原因、空快照提示、回放快照的数据日期，三块各自独立成行。 */
export function renderFundingNote({
    activity,
    fetchError,
}: {
    activity: ActivitySnapshotResponse | null
    fetchError: string | null
}) {
    const note = fundingFailureNote({ activity, fetchError })
    const emptyHint = activity && activity.status === 'empty' && !note ? '暂无快照' : ''
    // 三组全失败时接口回放上一份快照：读数照常显示，但必须标明是哪一天的数据
    const staleDate = activity?.stale && activity.trade_date ? `上一份快照，数据日期 ${activity.trade_date}` : ''
    if (!note && !emptyHint && !staleDate) return null
    return (
        <>
            {(note || emptyHint) && (
                <p className="mt-3 rounded-lg bg-orange-50 px-3 py-2 tiny text-orange-700 dark:bg-orange-950/40 dark:text-orange-300">
                    {note || emptyHint}
                </p>
            )}
            {staleDate && <p className="mt-2 small muted">{staleDate}</p>}
        </>
    )
}

export interface BatchProgressReading {
    job: ActiveBatchJob | null
    snapshot: BatchJobSnapshot | null
    error: string | null
    terminal: BatchTerminalKind | null
    /** 单只分析这一路：没有批次时用它把首卡补成 1 / 1，批次存在时让位给批次进度。 */
    single?: SingleAnalysisReading
}

export interface SingleAnalysisReading {
    isAnalyzing: boolean
    hasReport: boolean
}

export interface BatchProgressCardText {
    label: string
    main: string
    sub: string
}

function batchStatusLine(status: string, failed: number): string {
    const state = status === 'completed' ? '已完成' : status === 'failed' ? '已中止' : '进行中'
    return failed > 0 ? `${state} · 失败 ${failed} 只` : state
}

/**
 * 首卡文案：没有批次时给空态，不显示 0 / 0 这种假读数。
 * 快照已是终态时，轮询终态不参与渲染 —— 与弹窗 resolveBatchReadings 同一条口径。
 */
export function batchProgressCardText(reading: BatchProgressReading): BatchProgressCardText {
    const { job, snapshot, error, terminal, single } = reading
    const label = '批量分析进度'
    if (!job && !snapshot) {
        // 单只分析走 /v1/jobs/{id}，与批次的 total/done 结构不同；这里只按 store 的状态补 1 / 1，
        // 不给单只作业建批次号，也不去轮询批次接口。批次存在时这段永远走不到，优先级低于批次。
        if (single?.isAnalyzing) return { label, main: '1 / 1 只', sub: '进行中' }
        if (single?.hasReport) return { label, main: '1 / 1 只', sub: '已完成' }
        return { label, main: '暂无进行中的批次', sub: '在选股中心勾选标的后发起批量分析' }
    }
    const total = snapshot ? snapshot.total : job?.total ?? 0
    const done = snapshot ? snapshot.done : 0
    const failed = snapshot ? snapshot.failed : 0
    const main = `已完成 ${done} / ${total} 只`
    if (snapshot && isBatchTerminal(snapshot.status)) {
        return { label, main, sub: batchStatusLine(snapshot.status, failed) }
    }
    if (terminal) return { label, main, sub: batchTerminalCopy(terminal).notice }
    if (error) return { label, main, sub: error }
    if (snapshot) return { label, main, sub: batchStatusLine(snapshot.status, failed) }
    return { label, main, sub: '正在读取批次进度' }
}

/** 首卡正文：渲染与用例共用同一份，避免断言只落在文案函数的副本上。 */
export function BatchProgressCardBody({ reading }: { reading: BatchProgressReading }) {
    const text = batchProgressCardText(reading)
    return (
        <div className="row-between">
            <div>
                <div className="small muted">{text.label}</div>
                <div className="strong mt-8" style={{ fontSize: '22px' }}>{text.main}</div>
                <div className="tiny muted mt-8">{text.sub}</div>
            </div>
            <IconChip tone="blue"><Activity /></IconChip>
        </div>
    )
}

/** 控制台首卡自己的轮询：批号来自持久化，终态后清掉存储但保留本次页面的读数。 */
function useBatchProgress(): BatchProgressReading {
    const [job] = useState<ActiveBatchJob | null>(() => readActiveBatchJob())
    const [snapshot, setSnapshot] = useState<BatchJobSnapshot | null>(null)
    const [error, setError] = useState<string | null>(null)
    const [terminal, setTerminal] = useState<BatchTerminalKind | null>(null)

    useEffect(() => {
        if (!job) return undefined
        const polling = startBatchPolling({
            fetchSnapshot: () => callFusionApi<BatchJobSnapshot>(`/v1/fusion/batch/${job.id}`),
            intervalMs: BATCH_POLL_INTERVAL_MS,
            onSnapshot: next => {
                setSnapshot(next)
                setError(null)
                setTerminal(null)
                if (isBatchTerminal(next.status)) writeActiveBatchJob(null)
            },
            onError: () => setError(BATCH_POLL_ERROR_NOTICE),
            onTerminal: kind => {
                setError(null)
                setTerminal(kind)
                // unknown 不构成终态：轮询还会继续，批号也留着；其余几类再也查不回来
                if (kind !== 'unknown') writeActiveBatchJob(null)
            },
        })
        return () => polling.stop()
    }, [job])

    return { job, snapshot, error, terminal }
}

export default function Dashboard() {
    const { isAnalyzing, report } = useAnalysisStore()
    const batchProgress = useBatchProgress()
    const singleAnalysis = { isAnalyzing, hasReport: Boolean(report) }
    const { user } = useAuthStore()
    const [reportTotal, setReportTotal] = useState<number | null>(null)
    const [recentReports, setRecentReports] = useState<Report[]>([])
    const [trackingBoard, setTrackingBoard] = useState<TrackingBoardResponse | null>(null)
    const [dashboardError, setDashboardError] = useState<string | null>(null)
    const navigate = useNavigate()

    useEffect(() => {
        if (!user?.id) return
        let cancelled = false

        api.getReports(undefined, 0, 5)
            .then(res => {
                if (cancelled) return
                setReportTotal(res.total)
                setRecentReports(res.reports)
            })
            .catch(error => {
                if (cancelled) return
                console.error('Failed to load recent reports:', error)
                setReportTotal(null)
                setDashboardError(prev => prev || (error instanceof Error ? error.message : '加载控制台数据失败'))
            })

        api.getDashboardTrackingBoard()
            .then(res => {
                if (cancelled) return
                setTrackingBoard(res)
            })
            .catch(error => {
                if (cancelled) return
                console.error('Failed to load tracking board summary:', error)
                setTrackingBoard(null)
                setDashboardError(prev => prev || (error instanceof Error ? error.message : '加载持仓摘要失败'))
            })

        return () => {
            cancelled = true
        }
    }, [user?.id])

    return (
        <div className="space-y-6">
            {dashboardError && (
                <div className="rounded-2xl border border-rose-200 bg-rose-50 px-4 py-3 small text-rose-600 dark:border-rose-900/50 dark:bg-rose-950/30 dark:text-rose-300">
                    {dashboardError}
                </div>
            )}
            <div className="flex items-center justify-between">
                <div>
                    <h1 className="text-2xl font-bold text-[color:var(--text-primary)]">控制台</h1>
                    <p className="mt-1 muted">欢迎使用天枢 · 智能分析系统</p>
                </div>
                <button
                    type="button"
                    onClick={() => navigate('/analysis')}
                    className="flex items-center gap-1 small text-blue-600 hover:underline dark:text-blue-400"
                >
                    开始新分析 <ArrowRight className="h-3.5 w-3.5" />
                </button>
            </div>

            {/* 四张统计卡：按设计稿 index.html 的 card > row-between > (small muted / strong mt-8 / tiny muted mt-8) + icon-chip 结构 */}
            <div className="grid grid-cols-1 gap-4 md:grid-cols-2 lg:grid-cols-4">
                <div className="card card-hover">
                    <BatchProgressCardBody reading={{ ...batchProgress, single: singleAnalysis }} />
                </div>
                <div className="card card-hover">
                    <div className="row-between">
                        <div>
                            <div className="small muted">分析任务</div>
                            <div className="strong mt-8" style={{ fontSize: '22px' }}>{isAnalyzing ? '分析中' : '空闲'}</div>
                            <div className="tiny muted mt-8">{isAnalyzing ? '请稍候...' : '准备就绪'}</div>
                        </div>
                        <IconChip tone="emerald"><CheckCircle /></IconChip>
                    </div>
                </div>
                <div className="card card-hover">
                    <div className="row-between">
                        <div>
                            <div className="small muted">累计报告</div>
                            <div className="strong mt-8" style={{ fontSize: '22px' }}>{reportTotal !== null ? `${reportTotal}` : '-'}</div>
                            <div className="tiny muted mt-8">份分析报告</div>
                        </div>
                        <IconChip tone="violet"><FileText /></IconChip>
                    </div>
                </div>
                <div className="card card-hover">
                    <div className="row-between">
                        <div>
                            <div className="small muted">系统状态</div>
                            <div className="strong mt-8" style={{ fontSize: '22px' }}>正常</div>
                            <div className="tiny muted mt-8">所有服务运行中</div>
                        </div>
                        <IconChip tone="emerald"><Shield /></IconChip>
                    </div>
                </div>
            </div>

            <FundingActivityCard onOpen={() => navigate('/sector')} />

            <TrackingBoardSummary
                trackingBoard={trackingBoard}
                onOpen={() => navigate('/portfolio-jobs')}
            />

            <div className="card">
                <div className="card-head">
                    <h2 className="card-title">
                        <IconChip tone="violet"><FileText /></IconChip>
                        最近分析
                    </h2>
                    {recentReports.length > 0 && (
                        <button
                            onClick={() => navigate('/reports')}
                            className="flex items-center gap-1 small text-blue-600 hover:underline dark:text-blue-400"
                        >
                            查看全部 <ArrowRight className="h-3.5 w-3.5" />
                        </button>
                    )}
                </div>

                {recentReports.length === 0 ? (
                    <p className="py-8 text-center muted">
                        暂无分析记录，
                        <button onClick={() => navigate('/analysis')} className="text-blue-500 hover:underline">
                            开始新分析
                        </button>
                    </p>
                ) : (
                    <div className="divide-y divide-[color:var(--slate-100)] dark:divide-[color:var(--slate-700)]">
                        {recentReports.slice(0, 5).map(report => {
                            const decisionColor = report.decision?.toUpperCase().includes('BUY') || report.decision?.includes('增持')
                                ? 'text-red-600 dark:text-red-400'
                                : report.decision?.toUpperCase().includes('SELL') || report.decision?.includes('减持')
                                    ? 'text-green-600 dark:text-green-400'
                                    : 'muted'
                            return (
                                <div
                                    key={report.id}
                                    className="mx-[-1rem] flex cursor-pointer items-center justify-between px-4 py-3 transition-colors hover:bg-[color:var(--bg-surface-2)]"
                                    onClick={() => navigate(`/reports?report=${report.id}`)}
                                >
                                    <div className="flex items-center gap-3">
                                        <IconChip tone="blue" style={{ width: 30, height: 30 }}>
                                            <FileText />
                                        </IconChip>
                                        <div>
                                            <p className="font-medium text-[color:var(--text-primary)] small">{report.name || report.symbol}</p>
                                            <p className="tiny muted">{report.trade_date}</p>
                                        </div>
                                    </div>
                                    <div className="flex items-center gap-4">
                                        <span className={`small font-medium ${decisionColor}`}>
                                            {report.decision || '-'}
                                        </span>
                                        {report.confidence != null && (
                                            <span className="tiny muted">{report.confidence}%</span>
                                        )}
                                        <p className="hidden tiny muted sm:block">
                                            {report.created_at ? new Date(report.created_at).toLocaleString('zh-CN', { month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit' }) : ''}
                                        </p>
                                    </div>
                                </div>
                            )
                        })}
                    </div>
                )}
            </div>
        </div>
    )
}

function FundingActivityCard({ onOpen }: { onOpen: () => void }) {
    const demo = useDemoMode()
    const [activity, setActivity] = useState<ActivitySnapshotResponse | null>(null)
    const [activityError, setActivityError] = useState<string | null>(null)

    useEffect(() => {
        let cancelled = false
        const query = demo ? '?demo=true' : ''
        callFusionApi<ActivitySnapshotResponse>(`/v1/fusion/activity/snapshot${query}`)
            .then(res => {
                if (cancelled) return
                setActivity(res)
                setActivityError(null)
            })
            .catch(error => {
                if (cancelled) return
                setActivity(null)
                setActivityError(error instanceof Error ? error.message : '加载资金活跃度失败')
            })
        return () => {
            cancelled = true
        }
    }, [demo])

    return (
        <div className="card">
            <div className="flex flex-col gap-4 lg:flex-row lg:items-start lg:justify-between">
                <div>
                    <div className="card-head">
                        <h2 className="card-title">
                            <IconChip tone="amber"><ChartLine /></IconChip>
                            资金活跃度
                        </h2>
                    </div>
                    <p className="small muted">
                        涨跌停、融资融券与换手率三类资金面指标，按交易日汇总。
                    </p>
                </div>
                <button
                    type="button"
                    onClick={onOpen}
                    className="flex items-center gap-1 small text-blue-600 hover:underline dark:text-blue-400"
                >
                    查看完整明细 <ArrowRight className="h-3.5 w-3.5" />
                </button>
            </div>

            {renderFundingNote({ activity, fetchError: activityError })}

            <div className="mt-4 grid grid-cols-1 gap-3 md:grid-cols-2 xl:grid-cols-4">
                <MetaCard
                    label="涨跌停统计"
                    value={formatLimitPair(activity?.limit_up.count, activity?.limit_down.count)}
                    subValue={formatHighestLianban(activity?.limit_up.lianban_dist)}
                />
                <MetaCard
                    label="融资融券"
                    value={formatMoney(activity?.margin.balance)}
                    subValue={formatChangePct(activity?.margin.change_pct)}
                />
                <MetaCard
                    label="换手率"
                    value={formatTurnover(activity?.turnover.current)}
                    subValue={formatTurnoverAverage(activity?.turnover.ma5)}
                />
                <MetaCard
                    label="更新时间"
                    value={formatUpdatedAt(activity?.updated_at)}
                    subValue={formatTradeDate(activity?.trade_date)}
                />
            </div>
        </div>
    )
}

function TrackingBoardSummary({
    trackingBoard,
    onOpen,
}: {
    trackingBoard: TrackingBoardResponse | null
    onOpen: () => void
}) {
    const itemCount = trackingBoard?.items.length ?? 0
    const quotedCount = trackingBoard?.items.filter(item => item.quote_source).length ?? 0
    const latestQuoteTime = trackingBoard?.items
        .map(item => item.quote_time)
        .filter((value): value is string => Boolean(value))[0] ?? null

    return (
        <div className="card">
            <div className="flex flex-col gap-4 lg:flex-row lg:items-start lg:justify-between">
                <div>
                    <div className="card-head">
                        <h2 className="card-title">
                            <IconChip tone="cyan"><Activity /></IconChip>
                            持仓摘要
                        </h2>
                    </div>
                    <p className="small muted">
                        控制台仅展示元数据，持仓明细、区间图和交易建议请进入持仓跟踪查看。
                    </p>
                </div>
                <button
                    type="button"
                    onClick={onOpen}
                    className="flex items-center gap-1 small text-blue-600 hover:underline dark:text-blue-400"
                >
                    查看完整持仓跟踪 <ArrowRight className="h-3.5 w-3.5" />
                </button>
            </div>

            <div className="mt-4 grid grid-cols-1 gap-3 md:grid-cols-2 xl:grid-cols-4">
                <MetaCard
                    label="跟踪标的"
                    value={`${itemCount} 只`}
                    subValue={itemCount > 0 ? `共 ${itemCount} 只标的` : '尚未导入持仓'}
                />
                <MetaCard
                    label="价格覆盖"
                    value={itemCount > 0 ? `${quotedCount}/${itemCount}` : '--'}
                    subValue={trackingBoard ? `刷新间隔 ${trackingBoard.refresh_interval_seconds}s` : '等待看板数据'}
                />
                <MetaCard
                    label="最近更新"
                    value={formatDashboardTime(latestQuoteTime)}
                    subValue={trackingBoard?.previous_trade_date ? `上一交易日 ${trackingBoard.previous_trade_date}` : '暂无交易日信息'}
                />
                <MetaCard
                    label="状态"
                    value={itemCount > 0 ? '已就绪' : '待导入'}
                    subValue={itemCount > 0 ? '明细已收起，点击进入查看' : '前往持仓跟踪导入持仓'}
                />
            </div>
        </div>
    )
}

function MetaCard({
    label,
    value,
    subValue,
}: {
    label: string
    value: string
    subValue: string
}) {
    return (
        <div className="rounded-2xl border border-[color:var(--border-color)] bg-[color:var(--bg-surface-2)] px-4 py-3">
            <p className="tiny uppercase tracking-[0.14em] muted">{label}</p>
            <p className="mt-2 text-xl font-semibold text-[color:var(--text-primary)]">{value}</p>
            <p className="mt-1 tiny muted">{subValue}</p>
        </div>
    )
}

function formatDashboardTime(value?: string | null): string {
    if (!value) return '--'
    const parsed = new Date(value.replace(' ', 'T'))
    if (Number.isNaN(parsed.getTime())) return value
    return parsed.toLocaleString('zh-CN', {
        month: '2-digit',
        day: '2-digit',
        hour: '2-digit',
        minute: '2-digit',
    })
}
