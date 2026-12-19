import { useCallback, useEffect, useMemo, useState } from 'react'
import { Eye, ListOrdered, Loader2, Play, Target, Trash2 } from 'lucide-react'
import { callFusionApi, formatNumber, formatPercent, trendClass } from '@/services/fusionApi'
import Badge, { type BadgeTone } from '@/components/ui/Badge'
import Bar from '@/components/ui/Bar'
import Btn from '@/components/ui/Btn'
import Card from '@/components/ui/Card'
import CheckRow from '@/components/ui/CheckRow'
import DatePicker from '@/components/ui/DatePicker'
import { InlineDisclaimer } from '@/components/ui/Disclaimer'
import EmptyState from '@/components/ui/EmptyState'
import Field from '@/components/ui/Field'
import IconChip from '@/components/ui/IconChip'
import Toast, { type ToastTone } from '@/components/ui/Toast'

type BacktestRecord = {
    date: string
    action: string
    return_pct: number | null
    error: string | null
    decision_summary?: string
    entry_price?: number
    exit_price?: number
}

type BacktestStats = {
    total_signals: number
    win_rate: number | null
    avg_return_pct: number | null
    best_return_pct: number | null
    worst_return_pct: number | null
}

type BacktestJob = {
    job_id: string
    symbol: string
    start_date: string
    end_date: string
    selected_analysts: string[]
    hold_days: number
    sample_interval: number
    status: string
    created_at: string
    started_at?: string
    finished_at?: string
    total_dates: number
    completed_dates: number
    records: BacktestRecord[]
    stats: BacktestStats | null
    error: string | null
}

type BacktestList = { jobs: BacktestJob[]; total: number }

const ANALYSTS: { key: string; label: string }[] = [
    { key: 'market', label: '市场分析' },
    { key: 'social', label: '舆情分析' },
    { key: 'news', label: '新闻分析' },
    { key: 'fundamentals', label: '基本面分析' },
    { key: 'macro', label: '宏观分析' },
    { key: 'smart_money', label: '主力资金' },
    { key: 'volume_price', label: '量价分析' },
]

const DEFAULT_ANALYSTS = ['market', 'social', 'news', 'fundamentals']

const ACTION_LABELS: Record<string, string> = { BUY: '买入', SELL: '卖出', HOLD: '持有' }

/** 两个列表都限 5 条：表头约 36px + 每行约 50px（运行中的行带进度条会略高），超高在模块内滚动，不把整页拉长 */
const FIVE_ROWS_MAX_HEIGHT = 36 + 5 * 50

type ToastState = { message: string; tone: ToastTone; seq: number }

/** 按本地年月日拼串：toISOString 会先转 UTC，东八区凌晨会把日期退到前一天，与后端采样日对不上 */
function isoDate(date: Date): string {
    const pad = (n: number) => String(n).padStart(2, '0')
    return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}`
}

function monthsAgo(months: number): string {
    const now = new Date()
    return isoDate(new Date(now.getFullYear(), now.getMonth() - months, now.getDate()))
}

function today(): string {
    return isoDate(new Date())
}

function shortId(jobId: string): string {
    return jobId.slice(0, 8)
}

function splitSymbol(input: string): { symbol: string; name: string } {
    const parts = input.trim().split(/\s+/).filter(Boolean)
    return { symbol: (parts[0] ?? '').toUpperCase(), name: parts.slice(1).join(' ') }
}

/** 与后端 _get_trading_dates 同语义：逐日推进，凑够 intervalDays 个自然日才收下一个交易日 */
function sampleDates(start: string, end: string, intervalDays: number): string[] {
    const step = Math.max(1, Math.trunc(intervalDays) || 1)
    const begin = new Date(`${start}T00:00:00`)
    const finish = new Date(`${end}T00:00:00`)
    if (Number.isNaN(begin.getTime()) || Number.isNaN(finish.getTime()) || begin > finish) return []
    const dates: string[] = []
    const cursor = new Date(begin)
    let last: Date | null = null
    while (cursor <= finish) {
        const weekday = cursor.getDay()
        const gapOk = last === null || (cursor.getTime() - last.getTime()) / 86400000 >= step
        if (weekday !== 0 && weekday !== 6 && gapOk) {
            dates.push(isoDate(cursor))
            last = new Date(cursor)
        }
        cursor.setDate(cursor.getDate() + 1)
    }
    return dates
}

/** 没有成交信号时后端回 null；直接交给 formatPercent 会被 Number(null)=0 算成 0.00%，这里显式回落成「—」 */
function pctOrDash(value: number | null | undefined): string {
    return value === null || value === undefined ? '—' : formatPercent(value)
}

function createdText(value: string): string {
    if (!value) return '—'
    const parsed = new Date(value)
    if (Number.isNaN(parsed.getTime())) return value
    const pad = (n: number) => String(n).padStart(2, '0')
    return `${parsed.getFullYear()}-${pad(parsed.getMonth() + 1)}-${pad(parsed.getDate())} ${pad(parsed.getHours())}:${pad(parsed.getMinutes())}`
}

/** 任务状态 → 设计系统徽标色系（口径与原 badge-red/green/blue/neutral 一致） */
function statusView(job: BacktestJob): { label: string; tone: BadgeTone } {
    const failed = job.status === 'failed' || Boolean(job.error)
    if (failed) return { label: '失败', tone: 'rose' }
    if (job.status === 'completed') return { label: '已完成', tone: 'emerald' }
    if (job.status === 'running') return { label: '运行中', tone: 'blue' }
    return { label: '待运行', tone: 'slate' }
}

function hitView(record: BacktestRecord): { text: string; className: string } {
    if (record.action === 'HOLD' || record.return_pct === null || record.return_pct === undefined) {
        return { text: '—', className: 'muted' }
    }
    const hit = record.action === 'BUY' ? record.return_pct > 0 : record.action === 'SELL' ? record.return_pct < 0 : false
    return hit ? { text: '✔ 命中', className: 'metric-good' } : { text: '✘ 未命中', className: 'metric-bad' }
}

/** 当时决策的文字颜色：买入=红（.quote-up）、卖出=绿（.quote-down）、持有=次级灰 */
function actionClass(action: string): string {
    if (action === 'BUY') return 'quote-up'
    if (action === 'SELL') return 'quote-down'
    return 'muted'
}

function MetricTile({ label, value, tone, hint }: { label: string; value: string; tone: string; hint: string }) {
    return (
        <div className="panel-row" style={{ flexDirection: 'column', alignItems: 'stretch', gap: 2, marginBottom: 0 }}>
            <div className="tiny muted">{label}</div>
            <div className={`num ${tone}`} style={{ fontSize: 21, fontWeight: 700 }}>{value}</div>
            <div className="tiny muted">{hint}</div>
        </div>
    )
}

export default function Backtest() {
    const [symbolInput, setSymbolInput] = useState('')
    const [startDate, setStartDate] = useState(() => monthsAgo(6))
    const [endDate, setEndDate] = useState(() => today())
    const [holdDays, setHoldDays] = useState(5)
    const [intervalDays, setIntervalDays] = useState(7)
    const [analysts, setAnalysts] = useState<string[]>(DEFAULT_ANALYSTS)
    const [jobs, setJobs] = useState<BacktestJob[]>([])
    const [selected, setSelected] = useState<BacktestJob | null>(null)
    const [loading, setLoading] = useState(true)
    const [submitting, setSubmitting] = useState(false)
    const [resultLoading, setResultLoading] = useState(false)
    const [resultLoadingId, setResultLoadingId] = useState('')
    const [error, setError] = useState('')
    const [notice, setNotice] = useState('')
    const [toast, setToast] = useState<ToastState | null>(null)
    const [symbolInvalid, setSymbolInvalid] = useState(false)

    /** 同一个文案连点两次也要重新弹一次，所以带自增序号 */
    const notify = useCallback((message: string, tone: ToastTone = 'info') => {
        setToast(prev => ({ message, tone, seq: (prev?.seq ?? 0) + 1 }))
    }, [])

    const closeToast = useCallback(() => setToast(null), [])

    const loadJobs = useCallback(async () => {
        const body = await callFusionApi<BacktestList>('/v1/backtest')
        setJobs(body.jobs ?? [])
    }, [])

    const loadJob = useCallback(async (jobId: string) => {
        const body = await callFusionApi<BacktestJob>(`/v1/backtest/${jobId}`)
        setSelected(body)
    }, [])

    useEffect(() => {
        let alive = true
        const run = async () => {
            try {
                await loadJobs()
                if (alive) {
                    setError('')
                    setLoading(false)
                }
            } catch (exc) {
                if (alive) {
                    setError(exc instanceof Error ? exc.message : '回测任务读取失败')
                    setLoading(false)
                }
            }
        }
        void run()
        return () => {
            alive = false
        }
    }, [loadJobs])

    const activeCount = jobs.filter(job => job.status === 'running' || job.status === 'pending').length
    const selectedId = selected?.job_id ?? ''

    useEffect(() => {
        if (activeCount === 0) return
        const timer = window.setInterval(() => {
            void loadJobs().catch(() => undefined)
            if (selectedId) void loadJob(selectedId).catch(() => undefined)
        }, 4000)
        return () => window.clearInterval(timer)
    }, [activeCount, loadJob, loadJobs, selectedId])

    const counts = useMemo(() => {
        const tally = { completed: 0, running: 0, pending: 0, failed: 0 }
        jobs.forEach(job => {
            const label = statusView(job).label
            if (label === '已完成') tally.completed += 1
            else if (label === '运行中') tally.running += 1
            else if (label === '失败') tally.failed += 1
            else tally.pending += 1
        })
        return tally
    }, [jobs])

    const estimate = useMemo(
        () => sampleDates(startDate, endDate, intervalDays).length,
        [startDate, endDate, intervalDays],
    )

    const toggleAnalyst = (key: string) => {
        setAnalysts(current => (current.includes(key) ? current.filter(item => item !== key) : [...current, key]))
    }

    const resetForm = () => {
        setSymbolInput('')
        setStartDate(monthsAgo(6))
        setEndDate(today())
        setHoldDays(5)
        setIntervalDays(7)
        setAnalysts(DEFAULT_ANALYSTS)
        setNotice('')
        setError('')
        setSymbolInvalid(false)
        setToast(null)
    }

    const submit = async () => {
        const { symbol } = splitSymbol(symbolInput)
        if (!symbol) {
            // 表单项的前置校验走右下角 toast，不再占页面顶部的位置
            setSymbolInvalid(true)
            notify('请先填写回测标的，如 600519 贵州茅台', 'error')
            return
        }
        if (analysts.length === 0) {
            notify('至少勾选一位参与分析师', 'error')
            return
        }
        setSymbolInvalid(false)
        setSubmitting(true)
        setNotice('')
        try {
            const body = await callFusionApi<{ job_id: string; status: string }>('/v1/backtest', {
                method: 'POST',
                body: JSON.stringify({
                    symbol,
                    start_date: startDate,
                    end_date: endDate,
                    selected_analysts: analysts,
                    hold_days: holdDays,
                    sample_interval: intervalDays,
                }),
            })
            await loadJobs()
            await loadJob(body.job_id)
            setNotice(`已提交回测任务 ${shortId(body.job_id)}，可在下方任务列表实时查看进度`)
            setError('')
            notify('回测任务已提交，进度可在下方任务列表查看', 'success')
        } catch (exc) {
            setError(exc instanceof Error ? exc.message : '提交回测失败')
        } finally {
            setSubmitting(false)
        }
    }

    const remove = async (jobId: string) => {
        try {
            await callFusionApi<{ message: string }>(`/v1/backtest/${jobId}`, { method: 'DELETE' })
            if (selectedId === jobId) setSelected(null)
            await loadJobs()
            setNotice(`已删除回测任务 ${shortId(jobId)}`)
            setError('')
        } catch (exc) {
            setError(exc instanceof Error ? exc.message : '删除回测任务失败')
        }
    }

    /** 点「查看结果」要立刻有反馈：按钮转圈 + 滚到结果区，避免重新拉到同一份数据时看起来没反应 */
    const showResult = async (jobId: string) => {
        setResultLoading(true)
        setResultLoadingId(jobId)
        try {
            await loadJob(jobId)
            setError('')
            document.getElementById('backtest-result')?.scrollIntoView({ behavior: 'smooth', block: 'start' })
        } catch (exc) {
            setError(exc instanceof Error ? exc.message : '回测结果读取失败')
        } finally {
            setResultLoading(false)
            setResultLoadingId('')
        }
    }

    const stats = selected?.stats ?? null
    const records = (selected?.records ?? []).slice(-5).reverse()
    const totalSamples = selected?.total_dates ?? 0
    const signalCount = stats?.total_signals ?? 0
    const failedText = selected && (selected.status === 'failed' || selected.error) ? (selected.error || '任务已中止') : ''
    /** 空结果的两种成因分开说：没取到采样日 ≠ 取了采样日但没出信号（后者曾只显示 0.00% 像正常结果） */
    const emptyText = !selected || failedText
        ? ''
        : totalSamples === 0
            ? '本区间没有取到任何采样交易日，请检查区间与采样间隔'
            : signalCount === 0
                ? `已跑 ${totalSamples} 个采样日，期间没有产生买卖信号`
                : ''
    const runningAhead = jobs.filter(
        job => job.job_id !== selectedId && (job.status === 'running' || job.status === 'pending'),
    ).length

    return (
        <div>
            <div className="page-head">
                <div className="page-head-row">
                    <div>
                        <div className="page-head-title-row">
                            <h1>回测</h1>
                            <InlineDisclaimer>免责声明：回测基于历史行情与历史分析结论，事后收益不代表未来表现，不构成任何投资建议或收益承诺。</InlineDisclaimer>
                        </div>
                        <p>把历史某个交易日的分析结论重跑一次，再看持有若干天后的真实涨跌：用事后结果衡量分析的准确率。</p>
                    </div>
                    <div className="row">
                        <Badge tone="emerald">已完成 {counts.completed} 个</Badge>
                        <Badge tone="blue">运行中 {counts.running} 个</Badge>
                        <Badge tone="slate">待运行 {counts.pending} 个</Badge>
                        <Badge tone="rose">失败 {counts.failed} 个</Badge>
                    </div>
                </div>
            </div>

            {error ? (
                <EmptyState
                    state="error"
                    title={error}
                    description="回测任务或结果没取到时会停在这里；改一下条件再提交，或稍后重试。"
                />
            ) : null}
            {notice ? <p className="tiny muted mt-8">{notice}</p> : null}

            <Card
                className="mt-16"
                title="新建回测"
                icon={<IconChip tone="blue"><Play /></IconChip>}
                hint="按采样间隔在区间内取若干个交易日，每个交易日都跑一次完整分析"
            >
                <div className="grid-3">
                    <Field
                        id="bt-symbol"
                        label="标的"
                        type="text"
                        value={symbolInput}
                        placeholder="输入代码或名称，如 600519 贵州茅台"
                        hint={symbolInvalid ? '这一项是必填的：填代码或名称后再点「开始回测」' : '代码与名称一起填，便于核对'}
                        aria-invalid={symbolInvalid ? 'true' : 'false'}
                        aria-required="true"
                        style={symbolInvalid ? { borderColor: 'var(--rose-500)' } : undefined}
                        onChange={event => {
                            setSymbolInput(event.target.value)
                            if (symbolInvalid && event.target.value.trim()) setSymbolInvalid(false)
                        }}
                    />
                    <DatePicker id="bt-start" label="起始日" hint="区间内第一个采样日" value={startDate} onChange={setStartDate} />
                    <DatePicker id="bt-end" label="结束日" hint="区间内最后一个采样日" value={endDate} onChange={setEndDate} />
                </div>
                <div className="grid-3 mt-16">
                    <Field
                        id="bt-hold"
                        className="num"
                        label="持有天数"
                        type="number"
                        min={1}
                        max={30}
                        value={holdDays}
                        hint="默认 5 个交易日，从决策当天收盘价起算"
                        onChange={event => setHoldDays(Number(event.target.value) || 1)}
                    />
                    <Field
                        id="bt-interval"
                        className="num"
                        label="采样间隔（天）"
                        type="number"
                        min={1}
                        max={30}
                        value={intervalDays}
                        hint="默认每 7 天取一个样本日"
                        onChange={event => setIntervalDays(Number(event.target.value) || 1)}
                    />
                    <div>
                        <span className="field-label">按当前设置预估</span>
                        <div className="panel-row" style={{ marginBottom: 0, alignItems: 'center' }}>
                            <span className="small muted">
                                <span className="num">样本日 {estimate} 个</span> · 每个样本跑 1 次分析
                            </span>
                        </div>
                    </div>
                </div>
                <div className="mt-16">
                    <span className="field-label">参与分析师</span>
                    <div className="row" style={{ gap: 16 }}>
                        {ANALYSTS.map(item => (
                            <CheckRow
                                key={item.key}
                                id={`bt-analyst-${item.key}`}
                                checked={analysts.includes(item.key)}
                                label={item.label}
                                onChange={() => toggleAnalyst(item.key)}
                            />
                        ))}
                    </div>
                    <div className="tiny muted mt-8">默认勾选市场 / 舆情 / 新闻 / 基本面四位；勾得越多，单个采样日越慢。</div>
                </div>
                <div className="row mt-16" style={{ gap: 8 }}>
                    <Btn variant="primary" disabled={submitting} onClick={() => void submit()}>
                        {submitting ? <Loader2 className="animate-spin" /> : <Play />}
                        开始回测
                    </Btn>
                    <Btn variant="secondary" onClick={resetForm}>重置</Btn>
                    <span className="tiny muted">提交后进入下方任务列表，运行中可实时看进度。</span>
                </div>
            </Card>

            <Card
                className="mt-16"
                title="回测任务"
                icon={<IconChip tone="violet"><ListOrdered /></IconChip>}
                hint="进度 = 已跑完的样本日 / 区间内样本日总数"
            >
                {loading ? (
                    <EmptyState state="loading" title="" description="正在读取回测任务列表…" />
                ) : jobs.length === 0 ? (
                    <EmptyState
                        state="empty"
                        title="暂无回测任务"
                        description="在上方新建一笔回测：填好标的与区间后，每个采样日都会跑一次完整分析。"
                    />
                ) : (
                    <div className="table-scroll" style={{ maxHeight: FIVE_ROWS_MAX_HEIGHT, overflowY: 'auto' }}>
                        <table className="table">
                            <thead>
                                <tr>
                                    <th>任务号</th>
                                    <th>标的</th>
                                    <th>区间（起 ~ 止）</th>
                                    <th>持有天数</th>
                                    <th>状态</th>
                                    <th>进度</th>
                                    <th>创建时间</th>
                                    <th className="right">操作</th>
                                </tr>
                            </thead>
                            <tbody>
                                {jobs.map(job => {
                                    const view = statusView(job)
                                    const done = job.completed_dates ?? 0
                                    const total = job.total_dates ?? 0
                                    const percent = total > 0 ? Math.min(100, Math.round((done / total) * 100)) : 0
                                    const { name } = splitSymbol(symbolInput)
                                    const pendingAhead =
                                        job.status === 'pending'
                                            ? jobs.filter(item => item.status === 'running').length
                                            : runningAhead
                                    return (
                                        <tr key={job.job_id}>
                                            <td className="mono muted">{shortId(job.job_id)}</td>
                                            <td>
                                                <span className="strong">{job.symbol}</span>
                                                {name ? <span className="tiny muted mono" style={{ marginLeft: 4 }}>{name}</span> : null}
                                            </td>
                                            <td className="mono muted">{job.start_date} ~ {job.end_date}</td>
                                            <td className="num">{job.hold_days} 天</td>
                                            <td><Badge tone={view.tone}>{view.label}</Badge></td>
                                            <td>
                                                <span className="num small">{done} / {total}</span>
                                                {job.status === 'running' && (
                                                    <>
                                                        <Bar value={percent} className="mt-8" style={{ width: 132 }} />
                                                        <div className="tiny muted mt-8">{percent}% 已完成</div>
                                                    </>
                                                )}
                                                {job.status === 'pending' && (
                                                    <div className="tiny muted mt-8">排队中，前面还有 {Math.max(0, pendingAhead)} 个任务</div>
                                                )}
                                                {(job.status === 'failed' || job.error) && (
                                                    <div className="tiny muted mt-8" style={{ maxWidth: 220 }}>
                                                        {job.error || '任务已中止'}
                                                    </div>
                                                )}
                                            </td>
                                            <td className="mono tiny muted">{createdText(job.created_at)}</td>
                                            <td className="right">
                                                <Btn
                                                    variant="secondary"
                                                    size="sm"
                                                    disabled={resultLoading && resultLoadingId === job.job_id}
                                                    onClick={() => void showResult(job.job_id)}
                                                >
                                                    {resultLoading && resultLoadingId === job.job_id ? <Loader2 className="animate-spin" /> : <Eye />}
                                                    {resultLoading && resultLoadingId === job.job_id ? '读取中…' : '查看结果'}
                                                </Btn>
                                                <Btn variant="ghost" size="sm" onClick={() => void remove(job.job_id)}>
                                                    <Trash2 />
                                                    删除
                                                </Btn>
                                            </td>
                                        </tr>
                                    )
                                })}
                            </tbody>
                        </table>
                    </div>
                )}
            </Card>

            <Card
                id="backtest-result"
                className="mt-16"
                title="回测结果"
                icon={<IconChip tone="emerald"><Target /></IconChip>}
                actions={
                    <>
                        {selected ? <Badge tone={statusView(selected).tone}>{statusView(selected).label}</Badge> : null}
                        <Badge tone="blue">{selected ? selected.symbol : '未选择任务'}</Badge>
                        <Badge tone="slate">
                            {selected ? `${selected.start_date} ~ ${selected.end_date}` : '点击任务列表的查看结果'}
                        </Badge>
                        <Badge tone="slate">{selected ? `持有 ${selected.hold_days} 天` : '持有 —'}</Badge>
                    </>
                }
            >
                <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(150px, 1fr))', gap: 12 }}>
                    <MetricTile
                        label="总信号数"
                        value={`${signalCount} 笔`}
                        tone="metric-neutral"
                        hint="买入或卖出信号，持有不计"
                    />
                    <MetricTile
                        label="胜率"
                        value={stats?.win_rate === null || stats?.win_rate === undefined ? '—' : `${formatNumber(stats.win_rate, 1)}%`}
                        tone="metric-neutral"
                        hint="命中信号占全部信号的比例"
                    />
                    <MetricTile
                        label="平均收益"
                        value={pctOrDash(stats?.avg_return_pct)}
                        tone={trendClass(stats?.avg_return_pct)}
                        hint="全部信号收益率的均值"
                    />
                    <MetricTile
                        label="最佳收益"
                        value={pctOrDash(stats?.best_return_pct)}
                        tone={trendClass(stats?.best_return_pct)}
                        hint="收益最好的一笔"
                    />
                    <MetricTile
                        label="最差收益"
                        value={pctOrDash(stats?.worst_return_pct)}
                        tone={trendClass(stats?.worst_return_pct)}
                        hint="收益最差的一笔"
                    />
                </div>
                {failedText ? (
                    <p className="tiny mt-12" role="alert" style={{ color: 'var(--rose-500)' }}>
                        任务失败原因：{failedText}
                    </p>
                ) : null}
                {emptyText && records.length > 0 ? (
                    <p className="tiny mt-12" role="status" style={{ color: 'var(--amber-400)' }}>
                        {emptyText}
                    </p>
                ) : null}
                <p className="tiny muted mt-12">
                    命中 = 买入后上涨，或卖出后下跌；持有不产生信号，也不计入命中统计。
                </p>
                <div className="row-between mt-16">
                    <h3 className="card-title" style={{ fontSize: 14 }}>逐笔记录</h3>
                    <span className="tiny muted">
                        {selected
                            ? `区间共 ${totalSamples} 个样本日，其中 ${signalCount} 个交易日给出买入或卖出信号；下表为最近 ${records.length} 个样本日`
                            : '选中一笔已完成的任务后，这里展示逐笔记录'}
                    </span>
                </div>
                {records.length === 0 ? (
                    <EmptyState
                        state={selected ? 'no-result' : 'empty'}
                        title={!selected ? '还没有选中任务' : failedText ? '这笔任务没有跑出结果' : '暂无逐笔记录'}
                        description={
                            !selected
                                ? '在任务列表点「查看结果」，这里会列出最近 5 个样本日的决策与收益。'
                                : failedText || emptyText || '这笔任务的区间内还没有给出买入或卖出信号的样本日。'
                        }
                    />
                ) : (
                    <div className="table-scroll mt-12" style={{ maxHeight: FIVE_ROWS_MAX_HEIGHT, overflowY: 'auto' }}>
                        <table className="table">
                            <thead>
                                <tr>
                                    <th>交易日</th>
                                    <th>当时决策</th>
                                    <th>持有天数</th>
                                    <th>实际收益</th>
                                    <th>是否命中</th>
                                </tr>
                            </thead>
                            <tbody>
                                {records.map(record => {
                                    const hit = hitView(record)
                                    return (
                                        <tr key={record.date}>
                                            <td className="mono muted">{record.date}</td>
                                            <td>
                                                <span className={actionClass(record.action)}>
                                                    {ACTION_LABELS[record.action] ?? record.action}
                                                </span>
                                            </td>
                                            <td className="num">{selected ? `${selected.hold_days} 天` : '—'}</td>
                                            <td className={`num ${trendClass(record.return_pct)}`}>
                                                {record.return_pct === null || record.return_pct === undefined
                                                    ? '—'
                                                    : formatPercent(record.return_pct)}
                                            </td>
                                            <td><span className={hit.className}>{hit.text}</span></td>
                                        </tr>
                                    )
                                })}
                            </tbody>
                        </table>
                    </div>
                )}
            </Card>

            <Toast
                key={toast?.seq ?? 0}
                message={toast?.message ?? ''}
                tone={toast?.tone ?? 'info'}
                onClose={closeToast}
            />
        </div>
    )
}
