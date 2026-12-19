import { FileText, Download, Trash2, ChevronLeft, ChevronRight, Layers, Loader2, History, Clock3, Search } from 'lucide-react'
import { useState, useEffect, useCallback, useRef } from 'react'
import { useNavigate, useSearchParams } from 'react-router-dom'
import TaskProgressBanner from '@/components/TaskProgressBanner'
import { api } from '@/services/api'
import type { Report, ReportDetail } from '@/types'
import DecisionCard from '@/components/DecisionCard'
import ReportViewer, { ReportDisclaimer } from '@/components/ReportViewer'
import RiskRadar from '@/components/RiskRadar'
import KeyMetrics from '@/components/KeyMetrics'
import { advanceProgress, getReportRunProgress } from '@/utils/progressFeedback'
import { useFusionPrefs } from '@/hooks/useFusionPrefs'
import { FUSION_PREF_KEYS } from '@/services/fusionPrefs'
import Badge, { type BadgeTone } from '@/components/ui/Badge'
import Btn from '@/components/ui/Btn'
import Card from '@/components/ui/Card'
import EmptyState from '@/components/ui/EmptyState'
import IconChip from '@/components/ui/IconChip'
import Kv from '@/components/ui/Kv'
import SegGroup from '@/components/ui/SegGroup'
import Modal from '@/components/ui/Modal'

type ProgressState = {
    status: 'idle' | 'loading' | 'success' | 'error'
    progress: number
    detail: string | null
}

const IDLE_PROGRESS: ProgressState = {
    status: 'idle',
    progress: 0,
    detail: null,
}

const parseDecision = (decisionText?: string): { action: 'add' | 'reduce' | 'hold'; label: string } => {
    if (!decisionText) return { action: 'hold', label: '观望' }
    const text = decisionText.toUpperCase()
    if (text.includes('BUY') || text.includes('增持') || text.includes('买入')) return { action: 'add', label: '增持' }
    if (text.includes('SELL') || text.includes('减持') || text.includes('卖出')) return { action: 'reduce', label: '减持' }
    return { action: 'hold', label: '持有' }
}

/** 决策口径 → 设计系统色系（A 股：看多=rose 红、看空=emerald 绿、中性=slate） */
const getDecisionColor = (decision?: string): BadgeTone => {
    const { action } = parseDecision(decision)
    if (action === 'add') return 'rose'
    if (action === 'reduce') return 'emerald'
    return 'slate'
}

function getQueueHint(report: Pick<Report, 'status' | 'waiting_ahead_count' | 'scheduled_running_count' | 'scheduled_concurrency_limit'>): string | null {
    if (report.status !== 'pending') return null

    const waitingAhead = report.waiting_ahead_count ?? 0
    const runningCount = report.scheduled_running_count
    const limit = report.scheduled_concurrency_limit

    if (runningCount != null && limit != null) {
        return `前方还有 ${waitingAhead} 项等待，当前 ${runningCount}/${limit} 个任务执行中`
    }

    return `前方还有 ${waitingAhead} 项等待`
}

function ActiveReportStatus({ report }: { report: Report }) {
    const progress = getReportRunProgress({
        status: report.status,
        createdAt: report.created_at,
    })
    const isPending = report.status === 'pending'
    const label = isPending ? '排队中' : '分析中'
    const queueHint = getQueueHint(report)

    return (
        <div className="stack" style={{ minWidth: 148, gap: 6 }}>
            <div className="row-between">
                <Badge tone={isPending ? 'slate' : 'blue'}>
                    <Loader2 size={12} className="animate-spin" />
                    {label}
                </Badge>
                <span className="tiny muted num">{progress}%</span>
            </div>
            <div className="bar" style={{ width: '100%' }}>
                <i style={{ width: `${progress}%` }} />
            </div>
            {queueHint ? (
                <p className="tiny muted" style={{ margin: 0 }}>{queueHint}</p>
            ) : null}
        </div>
    )
}

function ActiveDetailStatusCard({ report }: { report: ReportDetail }) {
    const progress = getReportRunProgress({
        status: report.status,
        createdAt: report.created_at,
    })
    const isPending = report.status === 'pending'
    const title = isPending ? '排队处理中...' : '深度分析中...'
    const queueHint = getQueueHint(report)
    const detail = isPending
        ? (queueHint || '任务已进入队列，正在等待分析资源。')
        : '正在汇总各路 Agent 的观点，请稍后。'

    return (
        <div className="card" style={{ minHeight: 320 }}>
            <div className="center" style={{ padding: '32px 0' }}>
                <IconChip tone="blue" style={{ width: 56, height: 56 }}>
                    <Clock3 />
                </IconChip>
                <h3 className="strong mt-12" style={{ fontSize: 16, margin: '12px 0 0' }}>{title}</h3>
                <p className="small muted" style={{ margin: '8px 0 0' }}>{detail}</p>
                <div style={{ maxWidth: 280, margin: '16px auto 0', textAlign: 'left' }}>
                    <div className="row-between small">
                        <span className="muted">当前进度</span>
                        <span className="strong num">{progress}%</span>
                    </div>
                    <div className="bar mt-8" style={{ width: '100%' }}>
                        <i style={{ width: `${progress}%` }} />
                    </div>
                </div>
                <p className="tiny muted mt-12" style={{ margin: 0 }}>
                    页面会自动刷新任务状态，完成后这里会直接切换为分析结果。
                </p>
            </div>
        </div>
    )
}

const renderStatusBadge = (report: Report) => {
    switch (report.status) {
        case 'pending':
            return <ActiveReportStatus report={report} />
        case 'running':
            return <ActiveReportStatus report={report} />
        case 'failed':
            return (
                <span title={report.error?.split('\n')[0]}>
                    <Badge tone="rose">任务失败</Badge>
                </span>
            )
        default: {
            const { label } = parseDecision(report.decision)
            return <Badge tone={getDecisionColor(report.decision)}>{label}</Badge>
        }
    }
}

function exportReport(report: ReportDetail) {
    const sections = [
        { key: 'market_report', title: '市场分析报告' },
        { key: 'sentiment_report', title: '舆情分析报告' },
        { key: 'news_report', title: '新闻分析报告' },
        { key: 'fundamentals_report', title: '基本面分析报告' },
        { key: 'investment_plan', title: '研究团队决策' },
        { key: 'trader_investment_plan', title: '交易团队计划' },
        { key: 'final_trade_decision', title: '最终交易决策' },
    ]
    const text = sections
        .filter(s => report[s.key as keyof ReportDetail])
        .map(s => `## ${s.title}\n\n${report[s.key as keyof ReportDetail]}`)
        .join('\n\n---\n\n')
    const blob = new Blob([text], { type: 'text/markdown' })
    const url = URL.createObjectURL(blob)
    const a = document.createElement('a')
    a.href = url
    a.download = `analysis-${report.symbol}-${report.trade_date}.md`
    document.body.appendChild(a)
    a.click()
    document.body.removeChild(a)
    URL.revokeObjectURL(url)
}

/** 搜索区下方的筛选标签：文案逐字对齐设计稿 02-分析报告（注意「近 7 日」中间有空格） */
const REPORT_FILTERS = [
    { key: 'all', label: '全部' },
    { key: 'today', label: '今日' },
    { key: 'week', label: '近 7 日' },
    { key: 'done', label: '已生成' },
    { key: 'running', label: '生成中' },
    { key: 'failed', label: '失败' },
] as const

type ReportFilterKey = (typeof REPORT_FILTERS)[number]['key']

/**
 * 批量入口暂时隐藏：Boss 指示保留代码（后续可能要恢复批量），只关入口，
 * 不删 BatchView、状态、分支与后端批次接口；恢复时把这个常量改回 true 即可。
 */
const SHOW_BATCH_ENTRY = false

/** 报告时间取本地时区的日期（生成时间优先，老数据没有生成时间就用分析日期） */
function localDay(value?: string | null): string {
    if (!value) return ''
    const parsed = new Date(value)
    if (Number.isNaN(parsed.getTime())) return value.slice(0, 10)
    const pad = (n: number) => String(n).padStart(2, '0')
    return `${parsed.getFullYear()}-${pad(parsed.getMonth() + 1)}-${pad(parsed.getDate())}`
}

function matchReportFilter(report: Report, key: ReportFilterKey): boolean {
    if (key === 'all') return true
    if (key === 'done') return report.status === 'completed'
    if (key === 'running') return report.status === 'running' || report.status === 'pending'
    if (key === 'failed') return report.status === 'failed'
    const day = localDay(report.created_at || report.trade_date)
    if (!day) return false
    const todayDay = localDay(new Date().toISOString())
    if (key === 'today') return day === todayDay
    const weekAgo = localDay(new Date(Date.now() - 6 * 24 * 60 * 60 * 1000).toISOString())
    return day >= weekAgo && day <= todayDay
}

function BatchView({ onOpenPicker }: { onOpenPicker: () => void }) {
    return (
        <Card
            className="mt-16"
            title="批量分析记录"
            icon={<IconChip tone="violet"><History /></IconChip>}
            hint="暂无记录"
        >
            <div className="center">
                <IconChip tone="slate" style={{ width: 44, height: 44 }}>
                    <Layers />
                </IconChip>
                <EmptyState
                    state="empty"
                    title="暂无批量分析记录"
                    description="批量分析结果可在提交后弹出的进度窗口查看；历史批次暂不在这里留存。"
                    actionLabel="去选股中心发起批量分析"
                    onAction={onOpenPicker}
                />
            </div>
        </Card>
    )
}

export default function Reports() {
    const [searchParams, setSearchParams] = useSearchParams()
    const setSearchParamsRef = useRef(setSearchParams)
    setSearchParamsRef.current = setSearchParams
    const PAGE_SIZE = 20
    const [searchQuery, setSearchQuery] = useState('')
    /** 点「搜索」或回车后才生效的关键词：输入框内容不直接过滤，避免边打字边抖列表 */
    const [appliedQuery, setAppliedQuery] = useState('')
    const [filterKey, setFilterKey] = useState<ReportFilterKey>('all')
    const [page, setPage] = useState(0)
    const [reports, setReports] = useState<Report[]>([])
    const [total, setTotal] = useState(0)
    const [selectedReport, setSelectedReport] = useState<ReportDetail | null>(null)
    const [loading, setLoading] = useState(false)
    const [detailLoading, setDetailLoading] = useState(false)
    const [error, setError] = useState<string | null>(null)
    const [deleting, setDeleting] = useState<string | null>(null)
    /** 待确认删除的报告：非空即弹窗打开；取消只清这一位，不发请求 */
    const [pendingDeleteId, setPendingDeleteId] = useState<string | null>(null)
    /** 弹窗打开期间连点「确定」的防重闸：request 在飞行中时后一次点击直接返回 */
    const deleteInFlightRef = useRef(false)
    const [symbolHistory, setSymbolHistory] = useState<Report[]>([])
    const [listProgress, setListProgress] = useState<ProgressState>(IDLE_PROGRESS)
    const [detailProgress, setDetailProgress] = useState<ProgressState>(IDLE_PROGRESS)

    const [statusStats, setStatusStats] = useState({ completed: 0, running: 0, failed: 0 })
    const [reportView, setReportView] = useState<'single' | 'batch'>('single')
    const navigate = useNavigate()
    const { effectiveOn } = useFusionPrefs()
    // 交易入口只看现有开关的合并生效值：读不到按未启用处理，与智能分析页同一口径
    const tradingEnabled = effectiveOn(FUSION_PREF_KEYS.trading)

    const totalPages = Math.max(1, Math.ceil(total / PAGE_SIZE))

    useEffect(() => {
        let alive = true
        api.getReports(undefined, 0, 200)
            .then(res => {
                if (!alive) return
                const items = res.reports ?? []
                setStatusStats({
                    completed: items.filter(item => item.status === 'completed').length,
                    running: items.filter(item => item.status === 'pending' || item.status === 'running').length,
                    failed: items.filter(item => item.status === 'failed').length,
                })
            })
            .catch(() => {
                if (alive) setStatusStats({ completed: 0, running: 0, failed: 0 })
            })
        return () => {
            alive = false
        }
    }, [total])

    const exportCsv = () => {
        const header = ['代码', '名称', '分析日期', '决策建议', '置信度', '目标价', '止损价', '生成时间']
        const rows = filteredReports.map(report => [
            report.symbol,
            report.name ?? '',
            report.trade_date,
            parseDecision(report.decision).label,
            report.confidence === null || report.confidence === undefined ? '' : String(report.confidence),
            report.target_price === null || report.target_price === undefined ? '' : String(report.target_price),
            report.stop_loss_price === null || report.stop_loss_price === undefined ? '' : String(report.stop_loss_price),
            report.created_at ?? '',
        ])
        const csv = [header, ...rows]
            .map(row => row.map(cell => `"${String(cell).replace(/"/g, '""')}"`).join(','))
            .join('\n')
        const blob = new Blob([`\ufeff${csv}`], { type: 'text/csv;charset=utf-8' })
        const url = URL.createObjectURL(blob)
        const a = document.createElement('a')
        a.href = url
        a.download = `reports-${new Date().toISOString().slice(0, 10)}.csv`
        document.body.appendChild(a)
        a.click()
        document.body.removeChild(a)
        URL.revokeObjectURL(url)
    }

    useEffect(() => {
        if (listProgress.status !== 'loading') return

        const timer = window.setInterval(() => {
            setListProgress((prev) => prev.status === 'loading'
                ? { ...prev, progress: advanceProgress(prev.progress) }
                : prev)
        }, 180)

        return () => window.clearInterval(timer)
    }, [listProgress.status])

    useEffect(() => {
        if (detailProgress.status !== 'loading') return

        const timer = window.setInterval(() => {
            setDetailProgress((prev) => prev.status === 'loading'
                ? { ...prev, progress: advanceProgress(prev.progress) }
                : prev)
        }, 180)

        return () => window.clearInterval(timer)
    }, [detailProgress.status])

    const fetchReports = useCallback(async (targetPage: number, options?: { silent?: boolean }) => {
        const silent = options?.silent === true
        if (!silent) {
            setLoading(true)
            setError(null)
            setListProgress({
                status: 'loading',
                progress: 12,
                detail: `正在加载第 ${targetPage + 1} 页报告列表...`,
            })
        }
        try {
            const response = await api.getReports(undefined, targetPage * PAGE_SIZE, PAGE_SIZE)
            setReports(response.reports)
            setTotal(response.total)
            if (!silent) {
                setListProgress({
                    status: 'success',
                    progress: 100,
                    detail: `已获取 ${response.reports.length} 条报告记录`,
                })
            }
        } catch (err) {
            const message = err instanceof Error ? err.message : '获取报告失败'
            if (!silent) {
                setError(message)
                setListProgress({
                    status: 'error',
                    progress: 100,
                    detail: message,
                })
            }
        } finally {
            if (!silent) {
                setLoading(false)
            }
        }
    }, [])

    useEffect(() => { fetchReports(page) }, [fetchReports, page])

    const handleDelete = (e: React.MouseEvent, reportId: string) => {
        e.stopPropagation()
        // 一笔删除还在飞时不再换目标：否则第一笔的 finally 会把新开的弹窗一起关掉
        if (deleteInFlightRef.current) return
        setPendingDeleteId(reportId)
    }

    const confirmDelete = async () => {
        const reportId = pendingDeleteId
        if (!reportId || deleteInFlightRef.current) return
        deleteInFlightRef.current = true
        setDeleting(reportId)
        try {
            await api.deleteReport(reportId)
            setReports(prev => prev.filter(r => r.id !== reportId))
            setTotal(prev => {
                const newTotal = prev - 1
                // Go to prev page if current page is now empty
                if (reports.length === 1 && page > 0) setPage(p => p - 1)
                return newTotal
            })
        } catch (err) {
            alert(err instanceof Error ? err.message : '删除失败')
        } finally {
            deleteInFlightRef.current = false
            setDeleting(null)
            setPendingDeleteId(null)
        }
    }

    const closeDeleteDialog = () => {
        if (deleteInFlightRef.current) return
        setPendingDeleteId(null)
    }

    const loadReportDetail = useCallback(async (
        reportId: string,
        options?: { silent?: boolean; preserveHistory?: boolean },
    ) => {
        const silent = options?.silent === true
        const preserveHistory = options?.preserveHistory === true

        if (!silent) {
            setDetailLoading(true)
            if (!preserveHistory) {
                setSymbolHistory([])
            }
            setDetailProgress({
                status: 'loading',
                progress: 14,
                detail: preserveHistory ? '正在恢复你刚刚打开的报告...' : '正在打开报告详情...',
            })
        }

        try {
            const detail = await api.getReport(reportId)
            setSelectedReport(detail)
            setReports(prev => prev.map(report => report.id === detail.id ? { ...report, ...detail } : report))

            if (!silent || !preserveHistory) {
                const history = await api.getReports(detail.symbol, 0, 20)
                setSymbolHistory(history.reports)
            } else {
                setSymbolHistory(prev => prev.map(report => report.id === detail.id ? { ...report, ...detail } : report))
            }

            if (!silent) {
                setSearchParamsRef.current({ report: reportId })
                setDetailProgress({
                    status: 'success',
                    progress: 100,
                    detail: `${detail.name || detail.symbol} 报告已就绪`,
                })
            }
        } catch (err) {
            const message = err instanceof Error ? err.message : '获取报告详情失败'
            if (!silent) {
                setDetailProgress({
                    status: 'error',
                    progress: 100,
                    detail: message,
                })
                alert(message)
            }
            throw err
        } finally {
            if (!silent) {
                setDetailLoading(false)
            }
        }
    }, [])

    const handleSelectReport = async (report: Pick<Report, 'id' | 'symbol'>) => {
        try {
            await loadReportDetail(report.id)
        } catch {}
    }

    // Only on mount: restore report from URL
    const initialReportId = useRef(searchParams.get('report'))
    useEffect(() => {
        const reportId = initialReportId.current
        if (reportId) {
            void loadReportDetail(reportId, { preserveHistory: true })
        }
    // eslint-disable-next-line react-hooks/exhaustive-deps
    }, [])

    // 前端过滤：关键词与筛选标签都是本地条件，不改接口、不分页
    const filteredReports = reports.filter(r => {
        const q = appliedQuery.trim().toLowerCase()
        const hitQuery = !q || r.symbol.toLowerCase().includes(q) || (r.name?.toLowerCase().includes(q) ?? false)
        return hitQuery && matchReportFilter(r, filterKey)
    })
    const hasFilter = Boolean(appliedQuery.trim()) || filterKey !== 'all'
    const clearFilters = () => {
        setSearchQuery('')
        setAppliedQuery('')
        setFilterKey('all')
    }
    const hasActiveReport = reports.some(report => report.status === 'pending' || report.status === 'running')

    useEffect(() => {
        if (loading || detailLoading || selectedReport || !hasActiveReport) return

        const timer = window.setInterval(() => {
            void fetchReports(page, { silent: true })
        }, 4000)

        return () => window.clearInterval(timer)
    }, [detailLoading, fetchReports, hasActiveReport, loading, page, selectedReport])

    const selectedReportRef = useRef(selectedReport)
    selectedReportRef.current = selectedReport

    useEffect(() => {
        if (!selectedReport || detailLoading) return
        if (selectedReport.status !== 'pending' && selectedReport.status !== 'running') return

        const timer = window.setInterval(() => {
            const current = selectedReportRef.current
            if (!current || (current.status !== 'pending' && current.status !== 'running')) return
            void loadReportDetail(current.id, { silent: true, preserveHistory: true })
        }, 4000)

        return () => window.clearInterval(timer)
    }, [detailLoading, loadReportDetail, selectedReport?.id, selectedReport?.status])

    // ─── 详情视图 ────────────────────────────────────────────────────────────
    if (detailLoading) {
        return (
            <div className="center" style={{ padding: '64px 0' }}>
                <Loader2 size={28} className="animate-spin" style={{ color: 'var(--blue-500)' }} />
            </div>
        )
    }

    if (selectedReport) {
        const { action, label: decisionLabel } = parseDecision(selectedReport.decision)
        const selectedReportProgressStatus = selectedReport.status === 'pending' || selectedReport.status === 'running'
            ? 'loading'
            : selectedReport.status === 'failed'
                ? 'error'
                : 'success'
        const selectedReportProgressValue = getReportRunProgress({
            status: selectedReport.status,
            createdAt: selectedReport.created_at,
        })
        const selectedReportProgressDetail = selectedReport.status === 'failed'
            ? (selectedReport.error || '任务执行失败')
            : selectedReport.status === 'completed'
                ? `${selectedReport.name || selectedReport.symbol} 报告已完成`
                : selectedReport.status === 'pending'
                    ? (getQueueHint(selectedReport) || '任务排队中 · 进度会自动刷新')
                    : '多智能体正在协同分析 · 进度会自动刷新'

        return (
            <div>
                {(selectedReport.status === 'pending' || selectedReport.status === 'running') && (
                    <TaskProgressBanner
                        status={selectedReportProgressStatus}
                        progress={selectedReportProgressValue}
                        label={selectedReport.status === 'pending' ? '报告任务排队中...' : '报告生成中...'}
                        detail={selectedReportProgressDetail}
                    />
                )}

                <Card
                    className="mt-16"
                    title={`报告详情 · ${selectedReport.symbol} ${selectedReport.name || ''}`}
                    icon={<IconChip tone="violet"><FileText /></IconChip>}
                    actions={
                        <>
                            <Btn
                                variant="secondary"
                                size="sm"
                                onClick={() => {
                                    setSelectedReport(null)
                                    setSearchParams({})
                                }}
                            >
                                <ChevronLeft />
                                返回列表
                            </Btn>
                            <Btn variant="secondary" size="sm" onClick={() => exportReport(selectedReport)}>
                                <Download />
                                导出报告
                            </Btn>
                            <Btn variant="primary" size="sm" onClick={() => navigate('/analysis')}>
                                在智能分析页查看报告全文 →
                            </Btn>
                        </>
                    }
                >
                    <div className="grid-3">
                        <div>
                            <Kv label="分析日期" value={selectedReport.trade_date} valueClassName="num" />
                            <Kv
                                label="生成时间"
                                value={selectedReport.created_at ? new Date(selectedReport.created_at).toLocaleString('zh-CN') : '-'}
                                valueClassName="num"
                            />
                        </div>
                        <div>
                            <Kv label="决策建议" value={decisionLabel} valueClassName="num" />
                            <Kv
                                label="置信度"
                                value={selectedReport.confidence != null ? `${selectedReport.confidence}%` : '-'}
                                valueClassName="num"
                            />
                        </div>
                        <div>
                            <Kv
                                label="目标价"
                                value={selectedReport.target_price != null ? `¥${selectedReport.target_price}` : '-'}
                                valueClassName="num"
                            />
                            <Kv
                                label="止损价"
                                value={selectedReport.stop_loss_price != null ? `¥${selectedReport.stop_loss_price}` : '-'}
                                valueClassName="num"
                            />
                        </div>
                    </div>
                    <div className="divider" />
                    <p className="small muted" style={{ margin: 0 }}>
                        报告全文包含市场 / 舆情 / 新闻 / 基本面 / 宏观板块 / 主力资金 / 量价分析、研究团队决策、交易团队计划与最终交易决策共 10 章，可在此页下方的报告区逐章展开阅读。
                    </p>
                </Card>

                {/* 历史决策时间线 */}
                {symbolHistory.length > 1 && (
                    <Card
                        className="mt-16"
                        title={`${selectedReport.name || selectedReport.symbol} 历史决策`}
                        icon={<IconChip tone="slate"><History /></IconChip>}
                        hint="点击任一时间点切换到该份报告"
                    >
                        <div className="row" style={{ gap: 8, overflowX: 'auto', paddingBottom: 4 }}>
                            {symbolHistory.slice().reverse().map(r => {
                                const { action: a } = parseDecision(r.decision)
                                const dotCls = a === 'add'
                                    ? 'status-dot dot-error'
                                    : a === 'reduce'
                                        ? 'status-dot dot-completed'
                                        : 'status-dot dot-pending'
                                const isCurrent = r.id === selectedReport.id
                                return (
                                    <button
                                        key={r.id}
                                        onClick={() => !isCurrent && handleSelectReport(r)}
                                        className="preset"
                                        style={{
                                            display: 'flex',
                                            flexDirection: 'column',
                                            alignItems: 'center',
                                            gap: 4,
                                            flex: '0 0 auto',
                                            ...(isCurrent ? { borderColor: 'var(--blue-400)', color: 'var(--text-primary)' } : null),
                                        }}
                                    >
                                        <span className={dotCls} />
                                        <span className="tiny num">{r.trade_date}</span>
                                        {r.confidence != null && <span className="tiny muted num">{r.confidence}%</span>}
                                    </button>
                                )
                            })}
                        </div>
                    </Card>
                )}

                <div className="mt-16">
                    <ReportDisclaimer />
                </div>

                {/* 主体：概要卡片 + 报告全文 */}
                <div className="grid-3 mt-16" style={{ alignItems: 'start' }}>
                    {selectedReport.status === 'completed' ? (
                        <DecisionCard
                            symbol={selectedReport.symbol}
                            name={selectedReport.name}
                            decision={action}
                            direction={selectedReport.direction}
                            confidence={selectedReport.confidence ?? undefined}
                            targetPrice={selectedReport.target_price ?? undefined}
                            stopLoss={selectedReport.stop_loss_price ?? undefined}
                            reasoning={selectedReport.final_trade_decision?.slice(0, 300) ?? undefined}
                            onTradeClick={tradingEnabled && action !== 'hold'
                                ? () => navigate('/trading?symbol=' + selectedReport.symbol)
                                : undefined}
                            tradeDisabledReason={!tradingEnabled
                                ? '实盘交易未启用'
                                : action === 'hold' ? '中性结论不提供交易入口' : undefined}
                        />
                    ) : selectedReport.status === 'failed' ? (
                        <div className="card" style={{ minHeight: 320 }}>
                            <div className="center" style={{ padding: '32px 0' }}>
                                <IconChip tone="rose" style={{ width: 48, height: 48 }}>
                                    <Trash2 />
                                </IconChip>
                                <h3 className="strong mt-12" style={{ fontSize: 16, margin: '12px 0 0' }}>分析失败</h3>
                                <p className="small muted" style={{ margin: '8px 0 0' }}>
                                    {selectedReport.error?.slice(0, 80) || '未知错误'}
                                </p>
                            </div>
                        </div>
                    ) : (
                        <ActiveDetailStatusCard report={selectedReport} />
                    )}
                    <RiskRadar items={selectedReport.risk_items ?? undefined} />
                    <KeyMetrics items={selectedReport.key_metrics ?? undefined} />
                </div>

                <Card className="mt-16">
                    <ReportViewer reportData={selectedReport} showDisclaimer={false} />
                </Card>
            </div>
        )
    }

    // ─── 列表视图 ────────────────────────────────────────────────────────────
    return (
        <div>
            <div className="page-head">
                <div className="page-head-row">
                    <div>
                        <h1>分析报告</h1>
                        <p>
                            {`您的私有分析记录 · 共 ${total} 份分析报告`}
                        </p>
                    </div>
                    <div className="row">
                        <Badge tone="emerald">已生成 {statusStats.completed}</Badge>
                        <Badge tone="blue">生成中 {statusStats.running}</Badge>
                        <Badge tone="rose">失败 {statusStats.failed}</Badge>
                        <Btn variant="secondary" size="sm" onClick={exportCsv}>
                            <Download />
                            导出 CSV
                        </Btn>
                    </div>
                </div>
            </div>

            {SHOW_BATCH_ENTRY && (
                <Card className="mt-16">
                    <div className="row-between">
                        <SegGroup<'single' | 'batch'>
                            ariaLabel="报告视图切换"
                            value={reportView}
                            onChange={setReportView}
                            options={[
                                { value: 'single', label: '单股报告' },
                                { value: 'batch', label: '批量视图' },
                            ]}
                        />
                        <span className="tiny muted">单股报告按标的逐份查看 · 批量视图按每一次批量分析汇总查看</span>
                    </div>
                </Card>
            )}

            {reportView === 'batch' ? (
                <BatchView onOpenPicker={() => navigate('/picker')} />
            ) : (
                <>
                    {/* 搜索 + 筛选（口径对齐设计稿 02-分析报告：input-row 一行，下面一排 tag） */}
                    <Card className="mt-16">
                        <div className="input-row">
                            <input
                                className="input"
                                type="text"
                                value={searchQuery}
                                onChange={e => setSearchQuery(e.target.value)}
                                onKeyDown={e => {
                                    if (e.key === 'Enter') setAppliedQuery(searchQuery.trim())
                                }}
                                placeholder="搜索股票代码或名称..."
                                aria-label="搜索股票代码或名称"
                            />
                            <button
                                type="button"
                                className="btn btn-secondary"
                                onClick={() => setAppliedQuery(searchQuery.trim())}
                            >
                                <Search />
                                搜索
                            </button>
                        </div>
                        <div className="row mt-12" style={{ gap: 6 }}>
                            <span className="tiny muted">筛选</span>
                            {REPORT_FILTERS.map(item => (
                                <button
                                    key={item.key}
                                    type="button"
                                    className={filterKey === item.key ? 'tag active' : 'tag'}
                                    aria-pressed={filterKey === item.key}
                                    onClick={() => setFilterKey(item.key)}
                                >
                                    {item.label}
                                </button>
                            ))}
                        </div>
                    </Card>

                    {/* 加载中 */}
                    {loading && (
                        <Card className="mt-16">
                            <EmptyState
                                state="loading"
                                title="加载报告中..."
                                description="正在获取最近的分析报告列表。"
                            />
                        </Card>
                    )}

                    {/* 错误 */}
                    {error && !loading && (
                        <Card className="mt-16">
                            <EmptyState
                                state="error"
                                title="报告列表加载失败"
                                description={error}
                                actionLabel="重试"
                                onAction={() => fetchReports(page)}
                            />
                        </Card>
                    )}

                    {/* 报告表格 */}
                    {!loading && !error && (
                        <Card
                            className="mt-16"
                            title="报告列表"
                            icon={<IconChip tone="blue"><FileText /></IconChip>}
                            hint="点击任意一行查看报告详情与逐节分析"
                        >
                            <div className="table-scroll">
                                <table className="table">
                                    <thead>
                                        <tr>
                                            <th>股票</th>
                                            <th>分析日期</th>
                                            <th>决策建议</th>
                                            <th>置信度</th>
                                            <th>目标价 / 止损价</th>
                                            <th>生成时间</th>
                                            <th className="right">操作</th>
                                        </tr>
                                    </thead>
                                    <tbody>
                                        {filteredReports.map((report) => {
                                            return (
                                                <tr
                                                    key={report.id}
                                                    style={{ cursor: 'pointer' }}
                                                    onClick={() => handleSelectReport(report)}
                                                >
                                                    <td>
                                                        <span className="row" style={{ gap: 10 }}>
                                                            <IconChip tone="blue" style={{ width: 30, height: 30 }}>
                                                                <FileText />
                                                            </IconChip>
                                                            <span>
                                                                <span className="strong">{report.name || report.symbol}</span>
                                                                {report.name && report.name !== report.symbol && (
                                                                    <>
                                                                        <br />
                                                                        <span className="tiny muted mono">{report.symbol}</span>
                                                                    </>
                                                                )}
                                                            </span>
                                                        </span>
                                                    </td>
                                                    <td className="muted mono">{report.trade_date}</td>
                                                    <td>{renderStatusBadge(report)}</td>
                                                    <td>
                                                        {report.confidence != null ? (
                                                            <span className="row" style={{ gap: 8 }}>
                                                                <span className="bar" style={{ width: 64 }}>
                                                                    <i style={{ width: `${report.confidence}%` }} />
                                                                </span>
                                                                <span className="small muted num">{report.confidence}%</span>
                                                            </span>
                                                        ) : (
                                                            <span className="muted">-</span>
                                                        )}
                                                    </td>
                                                    <td className="mono muted">
                                                        {report.target_price != null ? `¥${report.target_price}` : '-'} / {report.stop_loss_price != null ? `¥${report.stop_loss_price}` : '-'}
                                                    </td>
                                                    <td className="mono tiny muted">
                                                        {report.created_at ? new Date(report.created_at).toLocaleString('zh-CN') : '-'}
                                                    </td>
                                                    <td className="right">
                                                        <span className="row" style={{ gap: 8, justifyContent: 'flex-end' }}>
                                                            <button
                                                                type="button"
                                                                className="icon-btn"
                                                                onClick={e => { e.stopPropagation(); handleSelectReport(report) }}
                                                                title="查看详情"
                                                                aria-label="查看详情"
                                                            >
                                                                <FileText />
                                                            </button>
                                                            <button
                                                                type="button"
                                                                className="icon-btn"
                                                                onClick={e => handleDelete(e, report.id)}
                                                                disabled={deleting === report.id}
                                                                title="删除"
                                                                aria-label="删除"
                                                                style={deleting === report.id ? { opacity: 0.5 } : undefined}
                                                            >
                                                                {deleting === report.id
                                                                    ? <Loader2 className="animate-spin" />
                                                                    : <Trash2 />
                                                                }
                                                            </button>
                                                        </span>
                                                    </td>
                                                </tr>
                                            )
                                        })}
                                    </tbody>
                                </table>
                            </div>

                            {filteredReports.length === 0 && (
                                <div className="center">
                                    <IconChip tone="slate" style={{ width: 44, height: 44 }}>
                                        <FileText />
                                    </IconChip>
                                    <EmptyState
                                        state={hasFilter ? 'no-result' : 'empty'}
                                        title={hasFilter ? '暂无匹配的报告' : '暂无报告'}
                                        description={
                                            hasFilter
                                                ? '换个关键词，或把筛选切回「全部」再看；也可以到智能分析页发起一次新的分析任务。'
                                                : '到智能分析页发起一次新的分析任务，报告生成后会出现在这里。'
                                        }
                                        actionLabel={hasFilter ? '清除搜索与筛选' : '去发起分析'}
                                        onAction={hasFilter ? clearFilters : () => navigate('/analysis')}
                                    />
                                </div>
                            )}

                            {/* Pagination */}
                            {totalPages > 1 && (
                                <div className="row-between mt-12">
                                    <span className="tiny muted">
                                        第 {page + 1} / {totalPages} 页，共 {total} 条
                                    </span>
                                    <span className="row" style={{ gap: 8 }}>
                                        <button
                                            type="button"
                                            className="icon-btn"
                                            onClick={() => setPage(p => p - 1)}
                                            disabled={page === 0}
                                            title="上一页"
                                            aria-label="上一页"
                                            style={page === 0 ? { opacity: 0.4, cursor: 'not-allowed' } : undefined}
                                        >
                                            <ChevronLeft />
                                        </button>
                                        <button
                                            type="button"
                                            className="icon-btn"
                                            onClick={() => setPage(p => p + 1)}
                                            disabled={page >= totalPages - 1}
                                            title="下一页"
                                            aria-label="下一页"
                                            style={page >= totalPages - 1 ? { opacity: 0.4, cursor: 'not-allowed' } : undefined}
                                        >
                                            <ChevronRight />
                                        </button>
                                    </span>
                                </div>
                            )}
                        </Card>
                    )}
                </>
            )}

            <Modal
                open={pendingDeleteId !== null}
                title="删除报告"
                onClose={closeDeleteDialog}
                footer={
                    <>
                        <button
                            className="btn btn-ghost"
                            type="button"
                            disabled={deleting !== null}
                            onClick={closeDeleteDialog}
                        >
                            取消
                        </button>
                        <button
                            className="btn btn-primary"
                            type="button"
                            disabled={deleting !== null}
                            onClick={() => { void confirmDelete() }}
                        >
                            确定
                        </button>
                    </>
                }
            >
                <p className="small m-0">确定要删除这份报告吗？</p>
            </Modal>
        </div>
    )
}
