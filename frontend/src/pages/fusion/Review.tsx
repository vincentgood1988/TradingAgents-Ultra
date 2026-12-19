import { useCallback, useEffect, useMemo, useState } from 'react'
import { FileText, GitCompare, Layers, Lightbulb, Loader2, RefreshCw, TrendingUp } from 'lucide-react'
import { callFusionApi, formatNumber, formatPercent, toNumber } from '@/services/fusionApi'
import Badge from '@/components/ui/Badge'
import Btn from '@/components/ui/Btn'
import Card from '@/components/ui/Card'
import DatePicker from '@/components/ui/DatePicker'
import { InlineDisclaimer } from '@/components/ui/Disclaimer'
import EmptyState from '@/components/ui/EmptyState'
import IconChip from '@/components/ui/IconChip'

type MetricBlock = {
    trade_count: number
    win_count: number
    win_rate: number | null
    avg_return_pct: number | null
    profit_loss_ratio: number | null
    max_win: number | null
    max_loss: number | null
    max_win_pct: number | null
    max_loss_pct: number | null
    avg_holding_days: number | null
}

type GroupRow = {
    key: string
    label: string
    trade_count: number
    win_count: number
    win_rate: number | null
    avg_return_pct: number | null
    stance_hit_rate?: number | null
}

type Groups = {
    strategy: GroupRow[]
    analyst: GroupRow[]
    market_phase: GroupRow[]
}

type SummaryBody = {
    status: string
    snapshot_id: number | null
    period_start: string
    period_end: string
    metrics: MetricBlock
    groups: Groups
    accounts: { sim?: number; live?: number }
    sample_sufficient: boolean
    summary: string
    generated_at: string | null
    persisted: boolean
}

type TradeRow = {
    trade_id: number
    symbol: string
    side: string
    qty: number
    price: number | null
    trade_date: string
    expected: string
    pool_label: string | null
    verdict_label: string
    return_pct: number | null
    closed: boolean
}

type TradeBody = {
    count: number
    total: number
    items: TradeRow[]
}

type Suggestion = {
    dimension: string
    dimension_label: string
    key: string
    label: string
    action: string
    action_label: string
    headline: string
    detail: string
}

type FeedbackBody = {
    status: string
    count: number
    baseline_win_rate: number | null
    sample_sufficient: boolean
    suggestions: Suggestion[]
    note: string
    applied: boolean
}

type AttributionAnalyst = {
    agent: string
    verdict: string
    stance: string | null
    key_finding: string
    matched: string
}

type AttributionItem = {
    trade_id: number
    symbol: string | null
    side: string | null
    qty: number
    price: number | null
    is_sim: boolean
    created_at: string | null
    report_id: string | null
    pool_id: number | null
    expected: string
    actual: string
    verdict: string
    verdict_label: string
    reason: string
    analysts: AttributionAnalyst[]
    manual_edited: boolean
}

type AttributionBody = {
    status: string
    snapshot_id: number | null
    period_start?: string
    period_end?: string
    count: number
    items: AttributionItem[]
    message?: string
}

const EMPTY_METRICS: MetricBlock = {
    trade_count: 0,
    win_count: 0,
    win_rate: null,
    avg_return_pct: null,
    profit_loss_ratio: null,
    max_win: null,
    max_loss: null,
    max_win_pct: null,
    max_loss_pct: null,
    avg_holding_days: null,
}

const EMPTY_GROUPS: Groups = { strategy: [], analyst: [], market_phase: [] }

/** 单笔回溯只露最近 5 笔：表头约 36px + 每行约 46px，多出来的在模块内滚动 */
const TRADES_LIMIT = 5
const TRADES_MAX_HEIGHT = 36 + TRADES_LIMIT * 46

function monthStart(): string {
    const now = new Date()
    return new Date(now.getFullYear(), now.getMonth(), 1).toISOString().slice(0, 10)
}

function today(): string {
    return new Date().toISOString().slice(0, 10)
}

function ratioText(value: number | null): string {
    return value === null || value === undefined ? '—' : `${formatNumber(value)} 倍`
}

function daysText(value: number | null): string {
    return value === null || value === undefined ? '—' : `${formatNumber(value, 1)} 天`
}

/** 涨跌色按 A 股口径走设计系统的 .quote-up / .quote-down */
function quoteClass(value: unknown): string {
    const number = toNumber(value)
    if (number === null) return 'muted'
    if (number > 0) return 'quote-up'
    if (number < 0) return 'quote-down'
    return ''
}

/** 反哺建议的三种动作映射到设计系统的三种徽标色系 */
function actionTone(action: string): 'emerald' | 'amber' | 'blue' {
    if (action === 'raise') return 'emerald'
    if (action === 'lower') return 'amber'
    return 'blue'
}

const ATTRIBUTION_PATH = '/v1/fusion/review/attribution'

/** 有快照编号就精确取这一次复盘；留空由后端取最新一次，与后端口径一致 */
export function attributionQuery(snapshotId: number | null): string {
    return snapshotId === null || snapshotId === undefined ? '' : `?snapshot_id=${snapshotId}`
}

export async function readReviewReadings(start: string, end: string) {
    const query = `start=${start}&end=${end}`
    const [overview, trail, advice] = await Promise.all([
        callFusionApi<SummaryBody>(`/v1/fusion/review/summary?${query}`),
        callFusionApi<TradeBody>(`/v1/fusion/review/trades?${query}&limit=50`),
        callFusionApi<FeedbackBody>('/v1/fusion/review/feedback', {
            method: 'POST',
            body: JSON.stringify({ start, end }),
        }),
    ])
    const attribution = await callFusionApi<AttributionBody>(
        `${ATTRIBUTION_PATH}${attributionQuery(overview.snapshot_id ?? null)}`,
    )
    return { overview, trail, advice, attribution }
}

function verdictTone(verdict: string | null): 'emerald' | 'rose' | 'amber' | 'slate' {
    if (verdict === 'right') return 'emerald'
    if (verdict === 'wrong') return 'rose'
    if (verdict === 'partial') return 'amber'
    return 'slate'
}

const ANALYST_MATCH_LABELS: Record<string, string> = {
    right: '方向一致',
    wrong: '方向相反',
    partial: '持平',
    unknown: '无法判定',
}

export function AttributionPanel({ body }: { body: AttributionBody | null }) {
    const items = body?.items ?? []
    const snapshotId = body?.snapshot_id ?? null
    const hint =
        snapshotId === null
            ? '复盘跑完即出归因，逐笔对照当时的判断与实际走势'
            : `快照 #${snapshotId} · 区间 ${body?.period_start ?? '—'} ~ ${body?.period_end ?? '—'} · 共 ${body?.count ?? 0} 笔`

    return (
        <Card
            className="mt-16"
            title="逐笔归因"
            icon={<IconChip tone="cyan"><GitCompare /></IconChip>}
            hint={hint}
        >
            {body === null ? (
                <EmptyState state="loading" title="加载中…" />
            ) : items.length === 0 ? (
                <EmptyState
                    state="empty"
                    title="还没有可归因的复盘"
                    description={body.message ?? '先跑一次复盘，或换一个区间；这里会逐笔对照当时的判断与实际走势。'}
                />
            ) : (
                items.map(item => (
                    <div key={`attribution-${item.trade_id}`} className="panel-row">
                        <div>
                            <div className="strong small">
                                {item.symbol ?? '—'} · {item.side === 'sell' ? '卖出' : '买入'} {item.qty} 股
                                {item.created_at ? (
                                    <span className="tiny muted mono"> {String(item.created_at).slice(0, 10)}</span>
                                ) : null}
                            </div>
                            <div className="tiny muted mt-8">当时论据：{item.expected || '—'}</div>
                            <div className="tiny muted mt-8">实际走势：{item.actual || '—'}</div>
                            <div className="tiny muted mt-8">{item.reason || '—'}</div>
                            {item.analysts.length > 0 ? (
                                <div className="row mt-8">
                                    {item.analysts.map((analyst, index) => (
                                        <Badge key={`${item.trade_id}-${index}`} tone={verdictTone(analyst.matched)}>
                                            {analyst.agent} · {ANALYST_MATCH_LABELS[analyst.matched] ?? '无法判定'}
                                        </Badge>
                                    ))}
                                </div>
                            ) : null}
                        </div>
                        <Badge tone={verdictTone(item.verdict)}>{item.verdict_label}</Badge>
                    </div>
                ))
            )}
        </Card>
    )
}

function GroupTableHead({ columns }: { columns: string[] }) {
    return (
        <thead>
            <tr>
                {columns.map(column => (
                    <th key={column}>{column}</th>
                ))}
            </tr>
        </thead>
    )
}

export default function Review() {
    const [start, setStart] = useState(monthStart)
    const [end, setEnd] = useState(today)
    const [summary, setSummary] = useState<SummaryBody | null>(null)
    const [trades, setTrades] = useState<TradeRow[]>([])
    const [feedback, setFeedback] = useState<FeedbackBody | null>(null)
    const [attribution, setAttribution] = useState<AttributionBody | null>(null)
    const [busy, setBusy] = useState(false)
    const [error, setError] = useState('')
    const [notice, setNotice] = useState('')

    const loadReadings = useCallback(async () => {
        const readings = await readReviewReadings(start, end)
        setSummary(readings.overview)
        setTrades(readings.trail.items ?? [])
        setFeedback(readings.advice)
        setAttribution(readings.attribution)
    }, [start, end])

    useEffect(() => {
        let alive = true
        const run = async () => {
            try {
                await loadReadings()
                if (alive) setError('')
            } catch (exc) {
                if (alive) setError(exc instanceof Error ? exc.message : '复盘读数失败')
            }
        }
        void run()
        return () => {
            alive = false
        }
    }, [loadReadings])

    const rerun = async () => {
        setBusy(true)
        setNotice('')
        try {
            const body = await callFusionApi<{ snapshot_id: number; trade_count: number; summary: string }>(
                '/v1/fusion/review/run',
                { method: 'POST', body: JSON.stringify({ start, end, scope: 'all' }) },
            )
            await loadReadings()
            setNotice(`已重新复盘 ${body.trade_count} 笔已平仓成交（快照 #${body.snapshot_id}）`)
            setError('')
        } catch (exc) {
            setError(exc instanceof Error ? exc.message : '复盘失败')
        } finally {
            setBusy(false)
        }
    }

    const metrics = summary?.metrics ?? EMPTY_METRICS
    const groups = summary?.groups ?? EMPTY_GROUPS
    const accounts = summary?.accounts ?? {}
    const closedCount = metrics.trade_count
    const simCount = accounts.sim ?? 0
    const liveCount = accounts.live ?? 0
    const visibleTrades = useMemo(() => trades.slice(0, TRADES_LIMIT), [trades])

    return (
        <div>
            <div className="page-head">
                <div className="page-head-row">
                    <div>
                        <div className="page-head-title-row">
                            <h1>复盘</h1>
                            <InlineDisclaimer>免责声明：复盘基于已成交记录与当时的分析结论，事后统计不代表未来表现，不构成任何投资建议或收益承诺。</InlineDisclaimer>
                        </div>
                        <p>收盘后把当天的交易与当时的判断摆在一起看：赚在哪、亏在哪、哪一类判断可以再加码，哪一类该收一收。</p>
                    </div>
                    <div className="row">
                        <DatePicker style={{ width: 140 }} value={start} onChange={setStart} />
                        <span className="tiny muted">~</span>
                        <DatePicker style={{ width: 140 }} value={end} onChange={setEnd} />
                        <Badge tone="blue">已平仓 {closedCount} 笔</Badge>
                        <Badge tone="slate">模拟盘 {simCount} 笔 · 实盘 {liveCount} 笔</Badge>
                        <Btn variant="primary" size="sm" onClick={() => void rerun()} disabled={busy}>
                            {busy ? <Loader2 className="animate-spin" /> : <RefreshCw />}
                            重新复盘
                        </Btn>
                    </div>
                </div>
            </div>

            {error ? <EmptyState state="error" title={error} description="复盘读数暂时取不到，稍后点「重新复盘」再试一次。" /> : null}
            {notice ? <p className="tiny muted mt-8">{notice}</p> : null}

            <Card
                className="mt-16"
                title="绩效概览"
                icon={<IconChip tone="emerald"><TrendingUp /></IconChip>}
                hint={`区间 ${start} ~ ${end} · 只统计已平仓的成交`}
            >
                <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(170px, 1fr))', gap: 12 }}>
                    <div className="panel-row" style={{ flexDirection: 'column', alignItems: 'stretch', gap: 2, marginBottom: 0 }}>
                        <div className="tiny muted">胜率</div>
                        <div className="num" style={{ fontSize: 21, fontWeight: 700 }}>
                            {metrics.win_rate === null ? '—' : `${formatNumber(metrics.win_rate)}%`}
                        </div>
                        <div className="tiny muted">
                            {metrics.win_count} 笔盈利 / {metrics.trade_count} 笔已平仓
                        </div>
                    </div>
                    <div className="panel-row" style={{ flexDirection: 'column', alignItems: 'stretch', gap: 2, marginBottom: 0 }}>
                        <div className="tiny muted">盈亏比</div>
                        <div className="num" style={{ fontSize: 21, fontWeight: 700 }}>
                            {ratioText(metrics.profit_loss_ratio)}
                        </div>
                        <div className="tiny muted">平均盈利额 ÷ 平均亏损额</div>
                    </div>
                    <div className="panel-row" style={{ flexDirection: 'column', alignItems: 'stretch', gap: 2, marginBottom: 0 }}>
                        <div className="tiny muted">平均收益率</div>
                        <div className={`num ${quoteClass(metrics.avg_return_pct)}`} style={{ fontSize: 21, fontWeight: 700 }}>
                            {formatPercent(metrics.avg_return_pct)}
                        </div>
                        <div className="tiny muted">{metrics.trade_count} 笔已平仓的均值</div>
                    </div>
                    <div className="panel-row" style={{ flexDirection: 'column', alignItems: 'stretch', gap: 2, marginBottom: 0 }}>
                        <div className="tiny muted">最大单笔盈亏</div>
                        <div className={`num ${quoteClass(metrics.max_win_pct)}`} style={{ fontSize: 21, fontWeight: 700 }}>
                            {formatPercent(metrics.max_win_pct)}
                        </div>
                        <div className="tiny muted">
                            最差一笔 <span className={`num ${quoteClass(metrics.max_loss_pct)}`}>{formatPercent(metrics.max_loss_pct)}</span>
                        </div>
                    </div>
                    <div className="panel-row" style={{ flexDirection: 'column', alignItems: 'stretch', gap: 2, marginBottom: 0 }}>
                        <div className="tiny muted">平均持仓天数</div>
                        <div className="num" style={{ fontSize: 21, fontWeight: 700 }}>
                            {daysText(metrics.avg_holding_days)}
                        </div>
                        <div className="tiny muted">从建仓日到平仓日</div>
                    </div>
                </div>
                <p className="tiny muted mt-12">
                    胜率 = 盈利笔数 ÷ 已平仓笔数，盈利按扣除费用后的净额判定；盈亏比为平均盈利额 ÷ 平均亏损额（取绝对值），
                    区间内没有亏损交易时留空、不显示无穷大；已平仓不足 5 笔时只出指标、不出结论。
                </p>
            </Card>

            <Card
                className="mt-16"
                title="归因分组"
                icon={<IconChip tone="violet"><Layers /></IconChip>}
                hint="同一批成交按三个维度再看一遍：谁贡献了收益，谁拖了后腿"
            >
                <div className="grid-2">
                    <div>
                        <div className="row-between">
                            <h3 className="card-title" style={{ fontSize: 14 }}>按选股策略</h3>
                            <span className="tiny muted">按每笔成交入池时用的策略归组</span>
                        </div>
                        {groups.strategy.length === 0 ? (
                            <EmptyState
                                state="empty"
                                title="区间内还没有可归因的已平仓成交"
                                description="先完成几笔平仓，这一栏才会按策略分组给出胜率与平均收益率。"
                            />
                        ) : (
                            <div className="table-scroll mt-8">
                                <table className="table">
                                    <GroupTableHead columns={['策略名', '信号数', '胜率', '平均收益率']} />
                                    <tbody>
                                        {groups.strategy.map(item => (
                                            <tr key={`strategy-${item.key}`}>
                                                <td>
                                                    <span className="strong">{item.label}</span>
                                                </td>
                                                <td className="num">{item.trade_count}</td>
                                                <td className="num">{item.win_rate === null ? '—' : `${formatNumber(item.win_rate)}%`}</td>
                                                <td>
                                                    <span className={`num ${quoteClass(item.avg_return_pct)}`}>
                                                        {formatPercent(item.avg_return_pct)}
                                                    </span>
                                                </td>
                                            </tr>
                                        ))}
                                    </tbody>
                                </table>
                            </div>
                        )}
                    </div>

                    <div>
                        <div className="row-between">
                            <h3 className="card-title" style={{ fontSize: 14 }}>按分析师</h3>
                            <span className="tiny muted">按该笔分析里参与发言的分析师归组</span>
                        </div>
                        {groups.analyst.length === 0 ? (
                            <EmptyState
                                state="empty"
                                title="区间内还没有带分析师发言的成交"
                                description="带分析师发言的成交平仓后，这一栏按参与者给出决策胜率。"
                            />
                        ) : (
                            <div className="table-scroll mt-8">
                                <table className="table">
                                    <GroupTableHead columns={['分析师名', '参与次数', '该分析师参与的决策胜率']} />
                                    <tbody>
                                        {groups.analyst.map(item => (
                                            <tr key={`analyst-${item.key}`}>
                                                <td>
                                                    <span className="strong">{item.label}</span>
                                                </td>
                                                <td className="num">{item.trade_count}</td>
                                                <td className="num">{item.win_rate === null ? '—' : `${formatNumber(item.win_rate)}%`}</td>
                                            </tr>
                                        ))}
                                    </tbody>
                                </table>
                            </div>
                        )}
                    </div>
                </div>

                <div className="row-between mt-16">
                    <h3 className="card-title" style={{ fontSize: 14 }}>按市场阶段</h3>
                    <span className="tiny muted">以当日宏观快照的时钟象限为准</span>
                </div>
                {groups.market_phase.length === 0 ? (
                    <EmptyState
                        state="empty"
                        title="区间内还没有可归因的已平仓成交"
                        description="当日没有宏观快照的成交归入「未识别」单列，不按指数涨跌临时补阶段。"
                    />
                ) : (
                    <div className="table-scroll mt-8">
                        <table className="table">
                            <GroupTableHead columns={['市场阶段', '已平仓笔数', '胜率', '平均收益率']} />
                            <tbody>
                                {groups.market_phase.map(item => (
                                    <tr key={`phase-${item.key}`}>
                                        <td>
                                            <span className="strong">{item.label}</span>
                                        </td>
                                        <td className="num">{item.trade_count}</td>
                                        <td className="num">{item.win_rate === null ? '—' : `${formatNumber(item.win_rate)}%`}</td>
                                        <td>
                                            <span className={`num ${quoteClass(item.avg_return_pct)}`}>
                                                {formatPercent(item.avg_return_pct)}
                                            </span>
                                        </td>
                                    </tr>
                                ))}
                            </tbody>
                        </table>
                    </div>
                )}
                <p className="tiny muted mt-12">
                    当日没有宏观快照的成交归入「未识别」单列，不按指数涨跌临时补一个阶段；区间内没有「未识别」成交时该列不显示。
                </p>
            </Card>

            <AttributionPanel body={attribution} />

            <Card
                className="mt-16"
                title="单笔回溯"
                icon={<IconChip tone="blue"><FileText /></IconChip>}
                hint="每一笔成交都能回到当时的分析结论与入池的来处"
            >
                {trades.length === 0 ? (
                    <EmptyState
                        state="empty"
                        title="区间内还没有成交记录"
                        description="改一下复盘区间，或先在实盘交易里落一笔成交；平仓后这里会给出盈亏与是否命中。"
                    />
                ) : (
                    <div className="table-scroll" style={{ maxHeight: TRADES_MAX_HEIGHT, overflowY: 'auto' }}>
                        <table className="table">
                            <GroupTableHead
                                columns={['交易日期', '标的', '方向', '盈亏', '当时的分析结论', '候选池轮次', '是否命中']}
                            />
                            <tbody>
                                {visibleTrades.map(item => (
                                    <tr key={`trade-${item.trade_id}`}>
                                        <td className="mono muted">{item.trade_date}</td>
                                        <td>
                                            <span className="strong">{item.symbol}</span>{' '}
                                            <span className="tiny muted mono">{item.qty} 股</span>
                                        </td>
                                        <td>
                                            <span className={item.side === 'buy' ? 'quote-up' : 'quote-down'}>
                                                {item.side === 'buy' ? '买入' : '卖出'}
                                            </span>
                                        </td>
                                        <td>
                                            <span className={`num ${quoteClass(item.return_pct)}`}>
                                                {item.closed ? formatPercent(item.return_pct) : '—'}
                                            </span>
                                        </td>
                                        <td className="tiny muted">{item.expected}</td>
                                        <td className="tiny muted">{item.pool_label ?? '—'}</td>
                                        <td>
                                            {!item.closed ? (
                                                <span className="tiny muted">—</span>
                                            ) : item.verdict_label === '命中' ? (
                                                <span className="metric-good">✔ 命中</span>
                                            ) : item.verdict_label === '未命中' ? (
                                                <span className="metric-bad">✘ 未命中</span>
                                            ) : (
                                                <span className="tiny muted">{item.verdict_label}</span>
                                            )}
                                        </td>
                                    </tr>
                                ))}
                            </tbody>
                        </table>
                    </div>
                )}
                <p className="tiny muted mt-12">
                    手动下单若没有关联到当时的分析，就归入「无分析来源」一档参与统计，不反推、也不补一份最像的报告；
                    命中 = 当时的判断方向与持仓期收益一致。
                </p>
                {trades.length > TRADES_LIMIT ? (
                    <p className="tiny muted mt-8">
                        表中只列最近 {TRADES_LIMIT} 笔成交，本次区间共 {trades.length} 笔；改小复盘区间可换成更早的记录。
                    </p>
                ) : null}
            </Card>

            <Card
                className="card-soft mt-16"
                title="反哺建议"
                icon={<IconChip tone="amber"><Lightbulb /></IconChip>}
                hint="只出建议，不会自动改任何参数"
            >
                {(feedback?.suggestions ?? []).length === 0 ? (
                    <EmptyState
                        state="empty"
                        title="区间内还没有足够的样本给出建议"
                        description={feedback?.note ?? '样本少的时候直接调参容易过拟合，先多积累几笔已平仓成交。'}
                    />
                ) : (
                    (feedback?.suggestions ?? []).map(item => (
                        <div key={`${item.dimension}-${item.key}`} className="panel-row">
                            <div>
                                <div className="strong small">{item.headline}</div>
                                <div className="tiny muted mt-8">{item.detail}</div>
                            </div>
                            <Badge tone={actionTone(item.action)}>{item.action_label}</Badge>
                        </div>
                    ))
                )}
                <p className="tiny muted mt-12">
                    {feedback?.note ?? '建议只作参考：样本少的时候直接调参容易过拟合，改参数需要人工确认，确认后才会生效。'}
                </p>
            </Card>

        </div>
    )
}
