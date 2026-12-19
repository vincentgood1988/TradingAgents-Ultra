import { useState, useEffect, useLayoutEffect, useRef } from 'react'
import type { CSSProperties } from 'react'
import { useNavigate } from 'react-router-dom'
import {
    Briefcase, Plus, Trash2, TrendingUp, Activity, Search,
    Clock, AlertTriangle, CheckCircle2, XCircle, Loader2, Timer,
    Database, ImagePlus,
} from 'lucide-react'
import { api } from '@/services/api'
import type { WatchlistItem, ScheduledAnalysis, StockSearchResult, Report } from '@/types'
import Badge from '@/components/ui/Badge'
import Btn from '@/components/ui/Btn'
import Card from '@/components/ui/Card'
import EmptyState from '@/components/ui/EmptyState'
import IconChip from '@/components/ui/IconChip'
import Modal from '@/components/ui/Modal'

const HORIZON_LABELS: Record<string, string> = { short: '短线', medium: '中线' }
const WATCHLIST_BATCH_SPLIT_RE = /[,\s，、；;]+/
const SCHEDULED_TEST_TOOLTIP =
    '会立刻对当前勾选的股票批量发起最近交易日分析请求，并自动带上已导入的持仓上下文；若已开启邮箱报告，也可以顺带检查邮箱是否收到结果。不会改动原有定时设置。'

function HorizonSwitch({
    value,
    onChange,
    disabled = false,
    compact = false,
}: {
    value: 'short' | 'medium'
    onChange: (horizon: 'short' | 'medium') => void
    disabled?: boolean
    compact?: boolean
}) {
    const wrapperClass = compact ? 'h-8 w-[124px]' : 'h-10 w-[144px]'
    const knobClass = compact ? 'top-1 left-1 h-6 w-[calc(50%-4px)]' : 'top-1 left-1 h-8 w-[calc(50%-4px)]'
    const labelClass = compact ? 'text-[11px]' : 'tiny'

    return (
        <div className={`relative grid ${wrapperClass} grid-cols-2 rounded-full p-1 transition-colors ${
            disabled
                ? 'bg-[color:var(--slate-200)] dark:bg-[color:var(--slate-700)]'
                : 'bg-[color:var(--bg-surface-3)]'
        }`}>
            <div
                className={`pointer-events-none absolute ${knobClass} rounded-full bg-white shadow-sm ring-1 ring-[color:var(--slate-200)]/80 transition-transform duration-300 dark:bg-[color:var(--slate-900)] dark:ring-[color:var(--slate-700)] ${
                    value === 'medium' ? 'translate-x-full' : ''
                }`}
            />
            {(['short', 'medium'] as const).map(horizon => (
                <button
                    key={horizon}
                    type="button"
                    onClick={() => onChange(horizon)}
                    disabled={disabled}
                    className={`relative z-10 rounded-full px-3 font-medium transition-all duration-200 ${labelClass} ${
                        value === horizon
                            ? 'text-[color:var(--slate-900)] dark:text-white'
                            : 'text-[color:var(--slate-500)] hover:text-[color:var(--slate-700)] dark:text-[color:var(--slate-300)] dark:hover:text-[color:var(--slate-100)]'
                    }`}
                >
                    {HORIZON_LABELS[horizon]}
                </button>
            ))}
        </div>
    )
}

export default function Portfolio() {
    const [watchlist, setWatchlist] = useState<WatchlistItem[]>([])
    const [scheduled, setScheduled] = useState<ScheduledAnalysis[]>([])
    const [latestReports, setLatestReports] = useState<Record<string, Report>>({})
    const [loading, setLoading] = useState(true)
    const [loadError, setLoadError] = useState<string | null>(null)
    const [selectedScheduledIds, setSelectedScheduledIds] = useState<string[]>([])
    const [batchHorizon, setBatchHorizon] = useState<'short' | 'medium'>('short')
    const [batchTriggerTime, setBatchTriggerTime] = useState('20:00')
    const [scheduledBatchBusyAction, setScheduledBatchBusyAction] = useState<string | null>(null)
    /** 批量删除确认弹窗开关；与快照分开，避免「快照空=弹窗关」把错误分支变成不可达 */
    const [batchDeleteOpen, setBatchDeleteOpen] = useState(false)
    /** 打开时快照要删的任务 id：正文与请求都只认这份快照；取消只关闭，不发请求 */
    const [batchDeleteIds, setBatchDeleteIds] = useState<string[]>([])
    /** 弹窗打开期间连点「确定」的防重闸 */
    const batchDeleteInFlightRef = useRef(false)
    const [pendingHorizonTaskIds, setPendingHorizonTaskIds] = useState<Record<string, boolean>>({})

    // Search state
    const [searchQuery, setSearchQuery] = useState('')
    const [searchResults, setSearchResults] = useState<StockSearchResult[]>([])
    const [searchLoading, setSearchLoading] = useState(false)
    const [showDropdown, setShowDropdown] = useState(false)
    const [addingWatchlist, setAddingWatchlist] = useState(false)
    const [vlmParsing, setVlmParsing] = useState(false)
    const watchlistFileInputRef = useRef<HTMLInputElement>(null)
    const watchlistListRef = useRef<HTMLDivElement>(null)
    /** 自选列表单行实测高度：列表上限 = 该值 × 4，随首行尺寸变化重算 */
    const [watchlistRowHeight, setWatchlistRowHeight] = useState(0)
    const [watchlistFeedback, setWatchlistFeedback] = useState<{
        tone: 'success' | 'warning' | 'error'
        message: string
        details: string[]
    } | null>(null)
    const searchTimerRef = useRef<ReturnType<typeof setTimeout>>()
    const dropdownRef = useRef<HTMLDivElement>(null)

    const navigate = useNavigate()
    const trimmedQuery = searchQuery.trim()
    const isBatchInput = trimmedQuery.length > 0 && WATCHLIST_BATCH_SPLIT_RE.test(trimmedQuery)
    const selectedScheduledIdSet = new Set(selectedScheduledIds)
    const selectedScheduledCount = scheduled.filter(task => selectedScheduledIdSet.has(task.id)).length
    const hasSelectedScheduled = selectedScheduledCount > 0
    const allScheduledSelected = scheduled.length > 0 && selectedScheduledCount === scheduled.length
    const isScheduledBatchBusy = scheduledBatchBusyAction !== null
    /** 首行身份：首条被替换/重排时重挂行高观察器，仅切 has_scheduled 等数组刷新不重挂 */
    const firstWatchlistId = watchlist[0]?.id
    /** 自选列表上限：首行实测高度 × 4；未量到行高时不设上限（首帧后立刻量到） */
    const watchlistListStyle: CSSProperties | undefined = watchlistRowHeight > 0
        ? ({ 'max-height': `${watchlistRowHeight * 4}px` } as CSSProperties)
        : undefined

    const fetchAll = async () => {
        setLoading(true)
        setLoadError(null)
        try {
            const overview = await api.getPortfolioOverview()
            setWatchlist(overview.watchlist)
            setScheduled(overview.scheduled)
            const reportMap: Record<string, Report> = {}
            for (const report of overview.latest_reports) {
                reportMap[report.symbol] = report
            }
            setLatestReports(reportMap)
        } catch (error) {
            console.error('Failed to load portfolio overview:', error)
            setLoadError(error instanceof Error ? error.message : '加载自选与定时分析数据失败')
        }
        finally {
            setLoading(false)
        }
    }

    useEffect(() => { void fetchAll() }, [])

    // 自选列表最多 4 行：按首行实测高度 × 4 设上限，不写死像素。
    // 观察首行自身尺寸（窗口变窄导致换行时高度会变），只在高度真正变化时更新，
    // 避免「改 max-height → 容器变 → 再测 → 再改」的循环。
    useLayoutEffect(() => {
        const list = watchlistListRef.current
        const firstRow = list?.firstElementChild as HTMLElement | null | undefined
        if (!firstRow) {
            setWatchlistRowHeight(0)
            return
        }
        const measure = () => {
            const next = firstRow.getBoundingClientRect().height
            setWatchlistRowHeight(prev => (Math.abs(prev - next) < 0.5 ? prev : next))
        }
        measure()
        const observer = new ResizeObserver(measure)
        observer.observe(firstRow)
        return () => observer.disconnect()
    }, [firstWatchlistId])

    // Close dropdown on outside click
    useEffect(() => {
        const handler = (e: MouseEvent) => {
            if (dropdownRef.current && !dropdownRef.current.contains(e.target as Node)) {
                setShowDropdown(false)
            }
        }
        document.addEventListener('mousedown', handler)
        return () => document.removeEventListener('mousedown', handler)
    }, [])

    useEffect(() => {
        const validIds = new Set(scheduled.map(task => task.id))
        setSelectedScheduledIds(current => current.filter(id => validIds.has(id)))
    }, [scheduled])

    useEffect(() => {
        if (selectedScheduledIds.length !== 1) return
        const selectedTask = scheduled.find(task => task.id === selectedScheduledIds[0])
        if (!selectedTask) return
        setBatchHorizon(selectedTask.horizon === 'medium' ? 'medium' : 'short')
        setBatchTriggerTime(selectedTask.trigger_time || '20:00')
    }, [scheduled, selectedScheduledIds])

    // Debounced search
    useEffect(() => {
        if (searchTimerRef.current) clearTimeout(searchTimerRef.current)
        if (!trimmedQuery || isBatchInput) {
            setSearchResults([])
            setShowDropdown(false)
            setSearchLoading(false)
            return
        }
        setSearchLoading(true)
        searchTimerRef.current = setTimeout(async () => {
            try {
                const res = await api.searchStocks(trimmedQuery)
                setSearchResults(res.results)
                setShowDropdown(true)
            } catch (error) {
                console.error('Failed to search stocks:', error)
                setShowDropdown(false)
            }
            setSearchLoading(false)
        }, 300)
    }, [trimmedQuery, isBatchInput])

    const addToWatchlist = async (symbol: string) => {
        try {
            const response = await api.addToWatchlist(symbol)
            const item = response.results.find(result => result.status === 'added')?.item
            if (!item) {
                throw new Error(response.results[0]?.message || '添加失败')
            }
            setSearchQuery('')
            setShowDropdown(false)
            setWatchlistFeedback(null)
            fetchAll()
        } catch (e) {
            alert(e instanceof Error ? e.message : '添加失败')
        }
    }

    const submitWatchlistInput = async () => {
        if (!trimmedQuery) return
        setAddingWatchlist(true)
        setWatchlistFeedback(null)
        try {
            const response = await api.addToWatchlist(trimmedQuery)
            const details = response.results
                .filter(item => item.status !== 'added')
                .slice(0, 6)
                .map(item => `${item.input}：${item.message}`)
            const tone =
                response.summary.failed > 0 && response.summary.added === 0 && response.summary.duplicate === 0
                    ? 'error'
                    : response.summary.failed > 0 || response.summary.duplicate > 0
                        ? 'warning'
                        : 'success'
            setWatchlistFeedback({
                tone,
                message: response.message,
                details,
            })
            if (response.summary.added > 0) {
                await fetchAll()
            }
            if (response.summary.failed === 0) {
                setSearchQuery('')
                setShowDropdown(false)
            }
        } catch (e) {
            alert(e instanceof Error ? e.message : '批量添加失败')
        } finally {
            setAddingWatchlist(false)
        }
    }

    const handleWatchlistImageUpload = async (e: React.ChangeEvent<HTMLInputElement>) => {
        const file = e.target.files?.[0]
        if (!file) return
        e.target.value = ''

        setVlmParsing(true)
        setWatchlistFeedback(null)
        try {
            const result = await api.parsePositionImage(file)
            if (result.positions.length === 0) {
                setWatchlistFeedback({ tone: 'error', message: '未从截图中识别到股票信息', details: [] })
                return
            }
            const symbols = result.positions.map(p => p.symbol).join(',')
            setSearchQuery(symbols)
            setWatchlistFeedback({
                tone: 'success',
                message: `已识别 ${result.positions.length} 只股票，请点击"批量添加"确认`,
                details: result.positions.map(p => `${p.symbol} ${p.name || ''}`).slice(0, 10),
            })
        } catch (err) {
            setWatchlistFeedback({
                tone: 'error',
                message: err instanceof Error ? err.message : '图片解析失败',
                details: [],
            })
        } finally {
            setVlmParsing(false)
        }
    }

    const removeFromWatchlist = async (id: string) => {
        try {
            await api.removeFromWatchlist(id)
            await fetchAll()
        } catch (error) {
            console.error('Failed to remove watchlist item:', error)
            alert(error instanceof Error ? error.message : '移除自选失败')
        }
    }

    const toggleScheduled = async (symbol: string, hasScheduled: boolean) => {
        try {
            if (hasScheduled) {
                const task = scheduled.find(s => s.symbol === symbol)
                if (task) await api.deleteScheduled(task.id)
            } else {
                await api.createScheduled(symbol, 'short', '20:00')
            }
            fetchAll()
        } catch (e) {
            alert(e instanceof Error ? e.message : '操作失败')
        }
    }

    const updateWatchlistScheduledFlags = (symbols: string[], hasScheduled: boolean) => {
        if (symbols.length === 0) return
        const symbolSet = new Set(symbols)
        setWatchlist(current =>
            current.map(item => (
                symbolSet.has(item.symbol)
                    ? { ...item, has_scheduled: hasScheduled }
                    : item
            ))
        )
    }

    const mergeScheduledTask = (nextTask: ScheduledAnalysis) => {
        setScheduled(current =>
            current.map(task => (task.id === nextTask.id ? { ...task, ...nextTask } : task))
        )
    }

    const mergeScheduledTasks = (nextTasks: ScheduledAnalysis[]) => {
        const taskMap = new Map(nextTasks.map(task => [task.id, task]))
        setScheduled(current =>
            current.map(task => {
                const nextTask = taskMap.get(task.id)
                return nextTask ? { ...task, ...nextTask } : task
            })
        )
    }

    const removeScheduledTasksFromState = (itemIds: string[]) => {
        if (itemIds.length === 0) return
        const itemIdSet = new Set(itemIds)
        const removedSymbols = scheduled
            .filter(task => itemIdSet.has(task.id))
            .map(task => task.symbol)

        setScheduled(current => current.filter(task => !itemIdSet.has(task.id)))
        setSelectedScheduledIds(current => current.filter(id => !itemIdSet.has(id)))
        updateWatchlistScheduledFlags(removedSymbols, false)
    }

    const toggleScheduledSelection = (taskId: string) => {
        setSelectedScheduledIds(current => (
            current.includes(taskId)
                ? current.filter(id => id !== taskId)
                : [...current, taskId]
        ))
    }

    const toggleSelectAllScheduled = () => {
        setSelectedScheduledIds(current => (
            current.length === scheduled.length
                ? []
                : scheduled.map(task => task.id)
        ))
    }

    const updateScheduledHorizon = async (id: string, horizon: string) => {
        const previousTask = scheduled.find(task => task.id === id)
        if (!previousTask || previousTask.horizon === horizon) return

        setPendingHorizonTaskIds(current => ({ ...current, [id]: true }))
        mergeScheduledTask({ ...previousTask, horizon })
        try {
            const updatedTask = await api.updateScheduled(id, { horizon })
            mergeScheduledTask(updatedTask)
        } catch (e) {
            mergeScheduledTask(previousTask)
            alert(e instanceof Error ? e.message : '切换分析周期失败')
        } finally {
            setPendingHorizonTaskIds(current => {
                const next = { ...current }
                delete next[id]
                return next
            })
        }
    }

    const updateScheduledTime = async (id: string, trigger_time: string) => {
        const previousTask = scheduled.find(task => task.id === id)
        if (!previousTask || previousTask.trigger_time === trigger_time) return

        mergeScheduledTask({ ...previousTask, trigger_time })
        try {
            const updatedTask = await api.updateScheduled(id, { trigger_time })
            mergeScheduledTask(updatedTask)
        } catch (e) {
            mergeScheduledTask(previousTask)
            alert(e instanceof Error ? e.message : '时间设置失败（需在交易时段外）')
        }
    }

    const toggleScheduledActive = async (id: string, active: boolean) => {
        const previousTask = scheduled.find(task => task.id === id)
        if (!previousTask || previousTask.is_active === active) return

        mergeScheduledTask({ ...previousTask, is_active: active })
        try {
            const updatedTask = await api.updateScheduled(id, { is_active: active })
            mergeScheduledTask(updatedTask)
        } catch (e) {
            mergeScheduledTask(previousTask)
            alert(e instanceof Error ? e.message : '状态切换失败')
        }
    }

    const deleteScheduledTask = async (id: string) => {
        const targetTask = scheduled.find(task => task.id === id)
        if (!targetTask) return
        try {
            await api.deleteScheduled(id)
            removeScheduledTasksFromState([id])
        } catch (e) {
            alert(e instanceof Error ? e.message : '删除失败')
        }
    }

    const applyBatchScheduledUpdate = async (
        actionKey: string,
        updates: { is_active?: boolean; horizon?: string; trigger_time?: string },
        errorMessage: string,
    ) => {
        const selectedTasks = scheduled.filter(task => selectedScheduledIdSet.has(task.id))
        if (selectedTasks.length === 0) {
            alert('请先勾选要批量设置的定时任务')
            return
        }

        setScheduledBatchBusyAction(actionKey)
        mergeScheduledTasks(selectedTasks.map(task => ({ ...task, ...updates })))
        try {
            const result = await api.updateScheduledBatch(
                selectedTasks.map(task => task.id),
                updates,
            )
            mergeScheduledTasks(result.items)
        } catch (e) {
            mergeScheduledTasks(selectedTasks)
            alert(e instanceof Error ? e.message : errorMessage)
        } finally {
            setScheduledBatchBusyAction(null)
        }
    }

    const applyBatchScheduledDelete = () => {
        // 弹窗开着时不再重新快照：正文上的数量与真正要删的 id 必须是同一份
        if (batchDeleteOpen) return
        const selectedTasks = scheduled.filter(task => selectedScheduledIdSet.has(task.id))
        if (selectedTasks.length === 0) {
            alert('请先勾选要批量删除的定时任务')
            return
        }
        setBatchDeleteIds(selectedTasks.map(task => task.id))
        setBatchDeleteOpen(true)
    }

    const confirmBatchScheduledDelete = async () => {
        if (batchDeleteInFlightRef.current) return
        const taskIds = batchDeleteIds
        if (taskIds.length === 0) {
            // 正常流程走不到：打开弹窗时一定带非空快照；这里只做静默收口
            setBatchDeleteOpen(false)
            return
        }
        batchDeleteInFlightRef.current = true

        setScheduledBatchBusyAction('delete')
        try {
            const result = await api.deleteScheduledBatch(taskIds)
            removeScheduledTasksFromState(result.deleted_ids)
            if (result.missing_ids.length > 0) {
                await fetchAll()
            }
        } catch (e) {
            alert(e instanceof Error ? e.message : '批量删除失败')
        } finally {
            batchDeleteInFlightRef.current = false
            setScheduledBatchBusyAction(null)
            setBatchDeleteOpen(false)
            setBatchDeleteIds([])
        }
    }

    const closeBatchDeleteDialog = () => {
        if (batchDeleteInFlightRef.current) return
        setBatchDeleteOpen(false)
        setBatchDeleteIds([])
    }

    const triggerScheduledTest = async () => {
        const selectedTasks = scheduled.filter(task => selectedScheduledIdSet.has(task.id))
        if (selectedTasks.length === 0) {
            alert('请先勾选要测试的定时任务')
            return
        }

        setScheduledBatchBusyAction('trigger-test')
        try {
            const result = await api.triggerScheduledBatch(selectedTasks.map(task => task.id))
            const summaryText = result.summary.with_position_context > 0
                ? `已触发 ${result.summary.total} 个分析请求，其中 ${result.summary.with_position_context} 个已带入持仓上下文。`
                : `已触发 ${result.summary.total} 个分析请求。`
            alert(summaryText)
            navigate('/reports')
        } catch (e) {
            alert(e instanceof Error ? e.message : '测试触发失败')
        } finally {
            setScheduledBatchBusyAction(null)
        }
    }

    if (loading) {
        return (
            <Card>
                <EmptyState
                    state="loading"
                    title="加载自选与定时任务中…"
                    description="正在获取自选列表、定时任务与最近一次分析结论。"
                />
            </Card>
        )
    }

    return (
        <div>
            <div className="page-head">
                <div className="page-head-row">
                    <div>
                        <h1>{'自选 & 定时分析'}</h1>
                        <p>为关注标的创建每日自动分析任务</p>
                    </div>
                    <div className="row">
                        <Badge tone="blue">自选 {watchlist.length} / 50</Badge>
                        <Badge tone="cyan">定时任务 {scheduled.length} / 10</Badge>
                        <Btn variant="secondary" size="sm" onClick={() => navigate('/picker')}>
                            打开选股中心 →
                        </Btn>
                    </div>
                </div>
            </div>

            {loadError && (
                <Card className="mt-16">
                    <EmptyState
                        state="error"
                        title="自选与定时分析加载失败"
                        description={loadError}
                        actionLabel="重试"
                        onAction={() => { void fetchAll() }}
                    />
                </Card>
            )}

            <div className="grid-2 mt-16">
                {/* Left: Watchlist */}
                <div className="stack">
                    {/* Stock search */}
                    <Card
                        className="space-y-3"
                        title="添加自选"
                        icon={<span className="icon-chip chip-blue"><Search /></span>}
                        hint="支持代码、名称、批量粘贴与截图识别"
                    >
                        <div className="space-y-3" ref={dropdownRef}>
                            <div className="input-row">
                                <div className="relative flex-1">
                                    <Search className="absolute left-3 top-1/2 -translate-y-1/2 w-4 h-4 muted" />
                                    <input
                                        type="text"
                                        value={searchQuery}
                                        onChange={e => setSearchQuery(e.target.value)}
                                        onFocus={() => searchResults.length > 0 && !isBatchInput && setShowDropdown(true)}
                                        onKeyDown={e => e.key === 'Enter' && trimmedQuery && submitWatchlistInput()}
                                        placeholder="搜索代码/名称，批量粘贴，或点右侧按钮上传截图识别"
                                        className={`input has-leading-icon w-full${searchLoading && !vlmParsing ? ' has-trailing-icon' : ''}`}
                                    />
                                    <input
                                        ref={watchlistFileInputRef}
                                        type="file"
                                        accept="image/*"
                                        className="hidden"
                                        onChange={handleWatchlistImageUpload}
                                    />
                                    {searchLoading && !vlmParsing && <Loader2 className="absolute right-3 top-1/2 -translate-y-1/2 w-4 h-4 animate-spin muted" />}
                                </div>
                                <Btn
                                    variant="secondary"
                                    title="上传截图批量添加"
                                    onClick={() => watchlistFileInputRef.current?.click()}
                                    disabled={vlmParsing}
                                >
                                    {vlmParsing ? <Loader2 className="w-4 h-4 animate-spin" /> : <ImagePlus className="w-4 h-4" />}
                                    截图
                                </Btn>
                                <Btn
                                    variant="primary"
                                    onClick={submitWatchlistInput}
                                    disabled={!trimmedQuery || addingWatchlist}
                                >
                                    {addingWatchlist ? <Loader2 className="w-4 h-4 animate-spin" /> : <Plus className="w-4 h-4" />}
                                    {isBatchInput ? '批量添加' : '添加'}
                                </Btn>
                            </div>

                            {watchlistFeedback && (
                                <div className={`rounded-xl border px-3 py-3 small ${
                                    watchlistFeedback.tone === 'success'
                                        ? 'border-emerald-200 bg-emerald-50 text-emerald-700 dark:border-emerald-500/20 dark:bg-emerald-500/10 dark:text-emerald-300'
                                        : watchlistFeedback.tone === 'warning'
                                            ? 'border-amber-200 bg-amber-50 text-amber-700 dark:border-amber-500/20 dark:bg-amber-500/10 dark:text-amber-300'
                                            : 'border-rose-200 bg-rose-50 text-rose-700 dark:border-rose-500/20 dark:bg-rose-500/10 dark:text-rose-300'
                                }`}>
                                    <div>{watchlistFeedback.message}</div>
                                    {watchlistFeedback.details.length > 0 && (
                                        <div className="mt-2 space-y-1 tiny opacity-90">
                                            {watchlistFeedback.details.map(detail => (
                                                <div key={detail}>{detail}</div>
                                            ))}
                                        </div>
                                    )}
                                </div>
                            )}

                            {/* Search dropdown */}
                            {showDropdown && searchResults.length > 0 && (
                                <div className="border border-[color:var(--border-color)] rounded-lg bg-[color:var(--bg-card)] shadow-lg max-h-60 overflow-y-auto">
                                    {searchResults.map(r => (
                                        <button
                                            key={r.symbol}
                                            onClick={() => addToWatchlist(r.symbol)}
                                            className="w-full flex items-center gap-3 px-3 py-2 text-left hover:bg-[color:var(--slate-50)] dark:hover:bg-[color:var(--slate-700)]/50 transition-colors"
                                        >
                                            <span className="small font-medium text-[color:var(--text-primary)]">{r.name}</span>
                                            <span className="tiny muted">{r.symbol}</span>
                                            <Plus className="w-3.5 h-3.5 text-blue-500 ml-auto" />
                                        </button>
                                    ))}
                                </div>
                            )}
                        </div>
                    </Card>

                    {/* Watchlist */}
                    <Card
                        title={`自选列表（${watchlist.length} / 50）`}
                        icon={<IconChip tone="violet"><Briefcase /></IconChip>}
                        hint="点「定时」为该标的开启每日自动分析"
                    >

                        {watchlist.length === 0 ? (
                            <EmptyState
                                state="empty"
                                title="还没有关注的股票"
                                description="在上方搜索框输入代码或名称即可添加，也支持批量粘贴与截图识别一次加入多只。"
                            />
                        ) : (
                            <div
                                ref={watchlistListRef}
                                className="overflow-y-auto"
                                style={watchlistListStyle}
                            >
                                {watchlist.map(item => {
                                    const report = latestReports[item.symbol]
                                    return (
                                        <div
                                            key={item.id}
                                            className="row-between"
                                            style={{ padding: '10px 0', borderBottom: '1px dashed var(--border-soft)' }}
                                        >
                                            <div className="row" style={{ gap: 10 }}>
                                                <IconChip tone="blue" style={{ width: 30, height: 30 }}>
                                                    <TrendingUp />
                                                </IconChip>
                                                <span>
                                                    <span className="small strong">{item.name}</span>{' '}
                                                    <span className="tiny muted mono">{item.symbol}</span>
                                                    {report && (
                                                        <>
                                                            <br />
                                                            <span className="tiny muted">
                                                                最近：{report.trade_date} · {report.direction || report.decision || '—'}
                                                            </span>
                                                        </>
                                                    )}
                                                </span>
                                            </div>
                                            <div className="row" style={{ gap: 6 }}>
                                                {/* Schedule toggle */}
                                                <button
                                                    type="button"
                                                    onClick={() => toggleScheduled(item.symbol, item.has_scheduled)}
                                                    className={item.has_scheduled ? 'tag tag-btn active' : 'tag tag-btn'}
                                                    title={item.has_scheduled ? '已开启定时分析' : '开启定时分析'}
                                                >
                                                    <Timer />
                                                    定时
                                                </button>
                                                {/* Analyze */}
                                                <button
                                                    type="button"
                                                    onClick={() => navigate(`/analysis?symbol=${item.symbol}`)}
                                                    className="tag"
                                                >
                                                    <Activity />
                                                    分析
                                                </button>
                                                {/* Buy */}
                                                <button
                                                    type="button"
                                                    onClick={() => navigate(`/trading?symbol=${item.symbol}&side=buy`)}
                                                    className="tag"
                                                >
                                                    <TrendingUp />
                                                    买入
                                                </button>
                                                {/* Delete */}
                                                <button
                                                    type="button"
                                                    onClick={() => removeFromWatchlist(item.id)}
                                                    className="icon-btn"
                                                    title="移除自选"
                                                >
                                                    <Trash2 />
                                                </button>
                                            </div>
                                        </div>
                                    )
                                })}
                            </div>
                        )}
                    </Card>
                </div>

                {/* Right: Scheduled Analysis */}
                <Card
                    id="scheduled-panel"
                    className="flex flex-col min-[901px]:h-full min-[901px]:min-h-0"
                    title={`定时分析（${scheduled.length} / 10）`}
                    icon={<IconChip tone="emerald"><Clock /></IconChip>}
                    hint="每个交易日在设定时间自动执行（允许 20:00~次日 08:00）"
                >
                    <div className="flex flex-col min-[901px]:flex-[1_1_0] min-[901px]:min-h-0">

                    {scheduled.length > 0 && (
                        <div className="mb-4 flex shrink-0 flex-wrap items-center gap-2 rounded-xl border border-[color:var(--slate-200)]/80 bg-[color:var(--bg-surface-2)] px-3 py-2 dark:border-[color:var(--slate-700)]">
                            <label className="inline-flex items-center gap-1.5 tiny font-medium text-[color:var(--text-primary)]">
                                <input
                                    type="checkbox"
                                    checked={allScheduledSelected}
                                    onChange={toggleSelectAllScheduled}
                                    disabled={isScheduledBatchBusy}
                                    className="h-3.5 w-3.5 rounded border-[color:var(--slate-300)] text-blue-600 focus:ring-blue-500"
                                />
                                {hasSelectedScheduled ? `已选 ${selectedScheduledCount} 项` : '全选'}
                            </label>

                            {hasSelectedScheduled && (
                                <>
                                    <span className="mx-1 h-4 w-px bg-[color:var(--slate-200)] dark:bg-[color:var(--slate-700)]" />
                                    <HorizonSwitch
                                        value={batchHorizon}
                                        compact
                                        disabled={isScheduledBatchBusy}
                                        onChange={horizon => {
                                            setBatchHorizon(horizon)
                                            void applyBatchScheduledUpdate(`horizon-${horizon}`, { horizon }, '批量切换周期失败')
                                        }}
                                    />
                                    <div className="inline-flex items-center gap-1">
                                        <input
                                            type="time"
                                            value={batchTriggerTime}
                                            onChange={e => setBatchTriggerTime(e.target.value)}
                                            disabled={isScheduledBatchBusy}
                                            className="input mono"
                                            style={{ width: 96, textAlign: 'center' }}
                                        />
                                        <button
                                            type="button"
                                            onClick={() => void applyBatchScheduledUpdate('time', { trigger_time: batchTriggerTime }, '批量修改时间失败')}
                                            disabled={isScheduledBatchBusy}
                                            className="tag"
                                        >
                                            {scheduledBatchBusyAction === 'time' ? <Loader2 className="h-3 w-3 animate-spin" /> : '应用'}
                                        </button>
                                    </div>
                                </>
                            )}

                            <div className="ml-auto inline-flex items-center gap-1.5">
                                {hasSelectedScheduled && (
                                    <>
                                        <button
                                            type="button"
                                            onClick={() => void triggerScheduledTest()}
                                            disabled={isScheduledBatchBusy}
                                            title={SCHEDULED_TEST_TOOLTIP}
                                            className="tag"
                                        >
                                            {scheduledBatchBusyAction === 'trigger-test' ? <Loader2 className="h-3 w-3 animate-spin" /> : '测试'}
                                        </button>
                                        <button
                                            type="button"
                                            onClick={() => void applyBatchScheduledUpdate('enable', { is_active: true }, '批量启用失败')}
                                            disabled={isScheduledBatchBusy}
                                            className="tag"
                                        >
                                            {scheduledBatchBusyAction === 'enable' ? <Loader2 className="h-3 w-3 animate-spin" /> : '启用'}
                                        </button>
                                        <button
                                            type="button"
                                            onClick={() => void applyBatchScheduledUpdate('disable', { is_active: false }, '批量停用失败')}
                                            disabled={isScheduledBatchBusy}
                                            className="tag"
                                        >
                                            {scheduledBatchBusyAction === 'disable' ? <Loader2 className="h-3 w-3 animate-spin" /> : '停用'}
                                        </button>
                                        <button
                                            type="button"
                                            onClick={() => void applyBatchScheduledDelete()}
                                            disabled={isScheduledBatchBusy}
                                            className="tag"
                                        >
                                            {scheduledBatchBusyAction === 'delete' ? <Loader2 className="h-3 w-3 animate-spin" /> : '删除'}
                                        </button>
                                    </>
                                )}
                            </div>
                        </div>
                    )}

                    {scheduled.length === 0 ? (
                        <EmptyState
                            state="empty"
                            title="暂无定时任务"
                            description="在自选列表中点击「定时」，即可为该标的开启每日自动分析。"
                        />
                    ) : (
                        <div className="space-y-3 min-[901px]:flex-[1_1_0] min-[901px]:min-h-0 min-[901px]:overflow-y-auto">
                            {scheduled.map(task => (
                                <div
                                    key={task.id}
                                    className={`rounded-xl border p-3 transition-all ${
                                        selectedScheduledIdSet.has(task.id)
                                            ? 'border-blue-300 bg-blue-50/60 ring-2 ring-blue-200/70 dark:border-blue-500/40 dark:bg-blue-500/10 dark:ring-blue-500/20'
                                            : !task.is_active
                                            ? 'border-[color:var(--border-color)] bg-[color:var(--bg-surface-2)] opacity-60'
                                            : 'border-[color:var(--border-color)] bg-[color:var(--bg-card)]'
                                    }`}
                                >
                                    <div className="flex items-center gap-3">
                                        <input
                                            type="checkbox"
                                            checked={selectedScheduledIdSet.has(task.id)}
                                            onChange={() => toggleScheduledSelection(task.id)}
                                            disabled={isScheduledBatchBusy}
                                            className="h-4 w-4 rounded border-[color:var(--slate-300)] text-blue-600 focus:ring-blue-500"
                                        />

                                        <div className="flex-1 min-w-0">
                                            <div className="row">
                                                <span className="small strong">{task.name}</span>
                                                <span className="tiny muted mono">{task.symbol}</span>
                                            </div>
                                            <div className="row mt-8">
                                                {/* Horizon badge */}
                                                <Badge tone="blue">
                                                    {HORIZON_LABELS[task.horizon] || task.horizon}
                                                </Badge>
                                                {/* Trigger time */}
                                                <Badge tone="cyan">
                                                    <Clock size={12} />
                                                    {task.trigger_time}
                                                </Badge>
                                                {/* Last run status */}
                                                {task.last_run_date && (
                                                    <Badge
                                                        tone={
                                                            task.last_run_status === 'success'
                                                                ? 'emerald'
                                                                : task.last_run_status === 'failed'
                                                                    ? 'rose'
                                                                    : task.last_run_status === 'covered'
                                                                        ? 'amber'
                                                                        : 'slate'
                                                        }
                                                    >
                                                        {task.last_run_status === 'success' ? (
                                                            <CheckCircle2 size={12} />
                                                        ) : task.last_run_status === 'failed' ? (
                                                            <XCircle size={12} />
                                                        ) : null}
                                                        {task.last_run_status === 'covered'
                                                            ? '已被持仓定时任务覆盖'
                                                            : task.last_run_date}
                                                    </Badge>
                                                )}
                                            </div>
                                            {task.consecutive_failures >= 3 && (
                                                <div className="tiny mt-8">
                                                    <Badge tone="rose">
                                                        <AlertTriangle size={12} />
                                                        连续失败 {task.consecutive_failures} 次，已自动停用
                                                    </Badge>
                                                </div>
                                            )}
                                            {task.has_imported_context && (
                                                <div className="tiny muted row mt-8">
                                                    <Database size={12} />
                                                    <span>已带入持仓上下文</span>
                                                    {task.imported_current_position != null && <span>· 持仓 {task.imported_current_position}</span>}
                                                    {task.imported_average_cost != null && <span>· 成本 {task.imported_average_cost}</span>}
                                                    {(task.imported_trade_points_count || 0) > 0 && <span>· 买卖点 {task.imported_trade_points_count}</span>}
                                                </div>
                                            )}
                                        </div>

                                        {/* Horizon switch */}
                                        <HorizonSwitch
                                            value={task.horizon === 'medium' ? 'medium' : 'short'}
                                            compact
                                            disabled={Boolean(pendingHorizonTaskIds[task.id]) || isScheduledBatchBusy}
                                            onChange={horizon => updateScheduledHorizon(task.id, horizon)}
                                        />

                                        {/* Time picker */}
                                        <input
                                            type="time"
                                            value={task.trigger_time}
                                            onChange={e => updateScheduledTime(task.id, e.target.value)}
                                            disabled={isScheduledBatchBusy}
                                            className="input mono"
                                            style={{ width: 96, textAlign: 'center' }}
                                        />

                                        {/* Active toggle */}
                                        <button
                                            type="button"
                                            onClick={() => toggleScheduledActive(task.id, !task.is_active)}
                                            disabled={isScheduledBatchBusy}
                                            className={`relative w-9 h-5 rounded-full transition-colors shrink-0 ${
                                                task.is_active ? 'bg-emerald-500' : 'bg-[color:var(--slate-300)] dark:bg-[color:var(--slate-600)]'
                                            }`}
                                        >
                                            <div className={`absolute top-0.5 w-4 h-4 bg-white rounded-full shadow transition-transform ${
                                                task.is_active ? 'translate-x-4' : 'translate-x-0.5'
                                            }`} />
                                        </button>

                                        {/* Delete */}
                                        <button
                                            type="button"
                                            onClick={() => deleteScheduledTask(task.id)}
                                            disabled={isScheduledBatchBusy}
                                            className="icon-btn"
                                            title="删除定时任务"
                                        >
                                            <Trash2 />
                                        </button>
                                    </div>

                                    {task.last_report_id &&
                                        (task.last_run_status === 'success' || task.last_run_status === 'covered') && (
                                        <button
                                            type="button"
                                            onClick={() => navigate(`/reports?report=${task.last_report_id}`)}
                                            className="tiny mt-8"
                                            style={{ color: 'var(--blue-400)' }}
                                        >
                                            {task.last_run_status === 'covered' ? '查看覆盖报告 →' : '查看最近报告 →'}
                                        </button>
                                    )}
                                </div>
                            ))}
                        </div>
                    )}
                    </div>
                </Card>
            </div>

            <Modal
                open={batchDeleteOpen}
                title="删除定时任务"
                onClose={closeBatchDeleteDialog}
                footer={
                    <>
                        <button
                            className="btn btn-ghost"
                            type="button"
                            disabled={isScheduledBatchBusy}
                            onClick={closeBatchDeleteDialog}
                        >
                            取消
                        </button>
                        <button
                            className="btn btn-primary"
                            type="button"
                            disabled={isScheduledBatchBusy}
                            onClick={() => { void confirmBatchScheduledDelete() }}
                        >
                            确定
                        </button>
                    </>
                }
            >
                <p className="small m-0">{`确定删除选中的 ${batchDeleteIds.length} 个定时任务吗？`}</p>
            </Modal>
        </div>
    )
}
