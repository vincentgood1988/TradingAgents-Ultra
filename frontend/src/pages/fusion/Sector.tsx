import { useCallback, useEffect, useState } from 'react'
import { BarChart3, Flame, GitBranch, ListOrdered, Loader2, Sparkles } from 'lucide-react'
import { callFusionApi, formatNumber, formatPercent, toNumber } from '@/services/fusionApi'
import { useDemoMode } from '@/hooks/useDemoMode'
import Badge from '@/components/ui/Badge'
import Btn from '@/components/ui/Btn'
import Card from '@/components/ui/Card'
import EmptyState from '@/components/ui/EmptyState'
import FootNote from '@/components/ui/FootNote'
import IconChip from '@/components/ui/IconChip'
import SectorSkeleton from '@/components/fusion/SectorSkeleton'

type SectorCell = {
    sector_code: string
    sector_name: string
    change_pct: number | null
    net_inflow: number | null
    net_inflow_5d: number | null
    turnover: number | null
    breadth: number | null
    heat: number | null
    heat_level: string
    direction: string
    rotation_score: number | null
    rotation_state: string
    rank: number | null
    prev_rank: number | null
    theme: string
    leader: string
}

type TrendBar = {
    sector_name: string
    net_inflow_5d: number
    side: string
    width: number
    direction: string
    rotation_state: string
}

type FlowRow = {
    sector_name: string
    net_inflow_5d: number
    change_pct: number | null
    direction: string
    rotation_state: string
    driver: string
}

type Signal = {
    key: string
    title: string
    direction: string
    amount: number
    tone: string
    summary: string
    members: string[]
}

type RotationResponse = {
    status: string
    demo: boolean
    trade_date: string
    data_date: string
    updated_at: string
    degraded: boolean
    message: string
    weights: Record<string, number>
    levels: { min: number; label: string }[]
    sectors: SectorCell[]
    rotation_trend: TrendBar[]
    flow_ranking: FlowRow[]
    signals: Signal[]
    summary: {
        total: number
        up: number
        down: number
        bull: number
        bear: number
        neutral: number
        average_heat: number
        levels: Record<string, number>
    }
}

type AgentReport = {
    agent: string
    focus: string
    stance: string
    confidence: number
    summary: string
    evidence: string[]
}

type AnalyzeResponse = {
    status: string
    demo: boolean
    trade_date: string
    mode: string
    count: number
    message: string
    agents: AgentReport[]
    conclusion: {
        main_line?: string[]
        rotation_in?: string[]
        rotation_out?: string[]
        net_inflow_5d?: number | null
    }
}

function dash(value: string | number | null | undefined): string {
    if (value === null || value === undefined || value === '') return '—'
    return String(value)
}

/** 结论数组字段在降级/空分支下可能缺失，缺失或为空时显示占位符 */
function joinOrDash(value: unknown): string {
    if (!Array.isArray(value) || value.length === 0) return '—'
    return value.join('、') || '—'
}

/** 净流入字段可能缺失或非数字，非有限数一律兜底 */
function yiOrDash(value: unknown): string {
    if (value === null || value === undefined || value === '') return '—'
    const number = Number(value)
    return Number.isFinite(number) ? `${number} 亿` : '—'
}

function formatYi(value: number | null | undefined, digits = 1): string {
    if (value === null || value === undefined || !Number.isFinite(Number(value))) return '—'
    const number = Number(value)
    const sign = number > 0 ? '+' : number < 0 ? '-' : ''
    return `${sign}${Math.abs(number / 1e8).toFixed(digits)} 亿`
}

/** 涨跌配色口径：涨红跌绿，色深表示幅度大 */
function heatClass(change: number | null): string {
    if (change === null) return 'heat-cell bg-[color:var(--slate-500)]'
    if (change >= 3) return 'heat-cell heat-r3'
    if (change >= 2) return 'heat-cell heat-r2'
    if (change > 0) return 'heat-cell heat-r1'
    if (change === 0) return 'heat-cell bg-[color:var(--slate-500)]'
    if (change > -2) return 'heat-cell heat-f1'
    if (change > -3) return 'heat-cell heat-f2'
    return 'heat-cell heat-f3'
}

/** 热力矩阵展示排序：按涨跌幅降序，空值与非数值排最后；同涨跌幅保持后端给的原始顺序 */
function sortedByChangeDesc(sectors: SectorCell[]): SectorCell[] {
    const value = (change: unknown): number | null => {
        // toNumber 把 null 与空串都算成 0，这里先拦掉「没有读数」，避免它们排到中间
        if (change === null || change === undefined) return null
        if (typeof change === 'string' && change.trim() === '') return null
        return toNumber(change)
    }
    return [...sectors].sort((a, b) => {
        const left = value(a.change_pct)
        const right = value(b.change_pct)
        if (left === right) return 0
        if (left === null) return 1
        if (right === null) return -1
        return right - left
    })
}

const TONE_MAP: Record<string, 'rose' | 'emerald' | 'blue'> = {
    rose: 'rose',
    emerald: 'emerald',
}

function TrendRow({ bar }: { bar: TrendBar }) {
    const value = Math.max(0, Math.min(100, bar.width))
    const up = bar.side === 'up'
    return (
        <div className="trend-row">
            <span className="trend-name">{bar.sector_name}</span>
            <span className="trend-bar">
                <i
                    className={up ? 'trend-fill-up' : 'trend-fill-down'}
                    style={up ? { left: '50%', width: `${value / 2}%` } : { right: '50%', width: `${value / 2}%` }}
                />
            </span>
            <span className={`trend-val ${trendTone(bar.net_inflow_5d)}`}>{formatYi(bar.net_inflow_5d)}</span>
        </div>
    )
}

function trendTone(value: unknown): string {
    const number = toNumber(value)
    if (number === null || number === 0) return 'muted'
    return number > 0 ? 'quote-up' : 'quote-down'
}

export default function Sector() {
    const demo = useDemoMode()
    const [data, setData] = useState<RotationResponse | null>(null)
    const [loading, setLoading] = useState(true)
    const [message, setMessage] = useState('')
    const [analysis, setAnalysis] = useState<AnalyzeResponse | null>(null)
    const [analyzing, setAnalyzing] = useState(false)

    useEffect(() => {
        let active = true

        const load = async () => {
            try {
                const body = await callFusionApi<RotationResponse>(
                    `/v1/fusion/sector/rotation${demo ? '?demo=true' : ''}`
                )
                if (!active) return
                setData(body)
                if (body.status === 'empty') {
                    setMessage(body.message || '本地尚无板块信号，等待定时任务写入。')
                }
            } catch (error) {
                if (active) setMessage(error instanceof Error ? error.message : '板块轮动读取失败')
            } finally {
                if (active) setLoading(false)
            }
        }

        void load()
        return () => {
            active = false
        }
    }, [demo])

    const runAnalyze = useCallback(async () => {
        setAnalyzing(true)
        setMessage('')
        try {
            setAnalysis(
                await callFusionApi<AnalyzeResponse>('/v1/fusion/sector/analyze', {
                    method: 'POST',
                    body: JSON.stringify({ top_n: 10, demo }),
                }),
            )
        } catch (error) {
            setMessage(error instanceof Error ? error.message : '研判失败')
        } finally {
            setAnalyzing(false)
        }
    }, [demo])

    const sectors = sortedByChangeDesc(data?.sectors ?? [])
    const trend = data?.rotation_trend ?? []
    const flow = data?.flow_ranking ?? []
    const signals = data?.signals ?? []
    const summary = data?.summary
    const tradeDate = data?.trade_date || data?.data_date || ''

    return (
        <div>
            <div className="page-head">
                <div className="page-head-row">
                    <div>
                        <h1>板块轮动</h1>
                        <p>用热力图看板块强弱，用趋势条看轮动方向，用资金榜看主力净流入，帮助判断当日主线。</p>
                    </div>
                    <div className="row">
                        <Btn variant="secondary" size="sm" onClick={() => void runAnalyze()} disabled={analyzing}>
                            {analyzing ? <Loader2 className="animate-spin" /> : <Sparkles />}
                            四维研判
                        </Btn>
                        <Badge tone="blue">{tradeDate ? `${tradeDate} 收盘` : '暂无数据'}</Badge>
                        <Badge tone={data?.degraded ? 'amber' : 'emerald'}>
                            {data?.demo ? '样例数据' : data?.degraded ? '数据降级' : '收盘后已更新'}
                        </Badge>
                    </div>
                </div>
            </div>

            {message && (
                <Card className="mt-16">
                    <EmptyState
                        state={data ? 'empty' : 'error'}
                        title={data ? '暂无板块轮动数据' : '板块轮动读取失败'}
                        description={message}
                    />
                </Card>
            )}

            <Card
                className="mt-16"
                title="板块热力矩阵"
                icon={<IconChip tone="violet"><Flame /></IconChip>}
                actions={
                    <>
                        <span className="heat-legend">
                            <i className="heat-f3" />
                            <i className="heat-f2" />
                            <i className="heat-f1" />
                            跌
                        </span>
                        <span className="heat-legend">
                            <i className="heat-r1" />
                            <i className="heat-r2" />
                            <i className="heat-r3" />
                            涨
                        </span>
                        <span className="card-hint">涨红跌绿 · 色深表示幅度大</span>
                    </>
                }
            >
                {sectors.length === 0 ? (
                    loading ? (
                        <SectorSkeleton variant="heat" />
                    ) : (
                        <EmptyState
                            state="empty"
                            title="暂无板块信号"
                            description="收盘后由定时任务写入当日板块快照。"
                        />
                    )
                ) : (
                    <div className={sectors.length > 54 ? 'heat-grid heat-grid-compact' : 'heat-grid'}>
                        {sectors.map(item => (
                            <div key={item.sector_code || item.sector_name} className={heatClass(item.change_pct)}>
                                <div className="heat-name">{item.sector_name}</div>
                                <div className="heat-val">{formatPercent(item.change_pct)}</div>
                            </div>
                        ))}
                    </div>
                )}
            </Card>

            <div className="grid-2 mt-16">
                <Card
                    title="轮动趋势"
                    icon={<IconChip tone="cyan"><GitBranch /></IconChip>}
                    hint="近 5 日板块资金净流入"
                >
                    {trend.length === 0 ? (
                        loading ? (
                            <SectorSkeleton variant="trend" />
                        ) : (
                            <EmptyState
                                state="empty"
                                title="暂无趋势数据"
                                description="趋势条按近 5 日板块资金净流入绘制，数据就绪后自动出现。"
                            />
                        )
                    ) : (
                        <div>
                            {trend.map(bar => (
                                <TrendRow key={bar.sector_name} bar={bar} />
                            ))}
                        </div>
                    )}
                </Card>

                <Card
                    title="资金流向榜"
                    icon={<IconChip tone="amber"><BarChart3 /></IconChip>}
                    hint="净流入 / 涨跌幅 / 驱动"
                >
                    {flow.length === 0 ? (
                        loading ? (
                            <SectorSkeleton variant="flow" />
                        ) : (
                            <EmptyState
                                state="empty"
                                title="暂无资金流数据"
                                description="榜单按板块净流入排序，数据就绪后自动出现。"
                            />
                        )
                    ) : (
                        <div className="table-scroll">
                            <table className="table">
                                <thead>
                                    <tr>
                                        <th>板块</th>
                                        <th>净流入</th>
                                        <th>涨跌幅</th>
                                        <th>驱动</th>
                                    </tr>
                                </thead>
                                <tbody>
                                    {flow.map(row => (
                                        <tr key={row.sector_name}>
                                            <td>{row.sector_name}</td>
                                            <td>
                                                <span className={`num ${trendTone(row.net_inflow_5d)}`}>{formatYi(row.net_inflow_5d)}</span>
                                            </td>
                                            <td>
                                                <span className={`num ${trendTone(row.change_pct)}`}>{formatPercent(row.change_pct)}</span>
                                            </td>
                                            <td className="muted">{dash(row.driver)}</td>
                                        </tr>
                                    ))}
                                </tbody>
                            </table>
                        </div>
                    )}
                </Card>
            </div>

            <Card
                className="mt-16"
                title="轮动信号解读"
                icon={<IconChip tone="blue"><ListOrdered /></IconChip>}
                hint={
                    summary
                        ? `上涨板块 ${summary.up} / 下跌板块 ${summary.down} · 平均热度 ${formatNumber(summary.average_heat)}`
                        : '暂无信号'
                }
            >
                {signals.length === 0 ? (
                    loading ? (
                        <SectorSkeleton variant="signal" />
                    ) : (
                        <EmptyState
                            state="empty"
                            title="暂无轮动信号"
                            description="信号由当日板块资金流与热度共同判定，出现后按强弱排列。"
                        />
                    )
                ) : (
                    <div className="stack">
                        {signals.map(signal => (
                            <div key={signal.key} className="panel-row">
                                <div>
                                    <div className="panel-row-title">
                                        {signal.title}{' '}
                                        <Badge tone={TONE_MAP[signal.tone] ?? 'blue'} style={{ fontSize: 11 }}>
                                            {signal.direction}
                                        </Badge>
                                    </div>
                                    <div className="panel-row-desc">{signal.summary}</div>
                                </div>
                                <span className={`num ${trendTone(signal.amount)}`}>{formatYi(signal.amount)}</span>
                            </div>
                        ))}
                    </div>
                )}
            </Card>

            {analysis && (
                <Card
                    className="mt-16"
                    title="四维研判"
                    icon={<IconChip tone="indigo"><Sparkles /></IconChip>}
                    hint={`规则研判 · 命中 ${analysis.count} 个板块`}
                >
                    {analysis.agents.length === 0 ? (
                        <EmptyState
                            state="empty"
                            title="暂无研判结论"
                            description={analysis.message || '本地尚无板块信号，先刷新一次板块数据。'}
                        />
                    ) : (
                        <div className="stack">
                            {analysis.agents.map(report => (
                                <div key={report.agent} className="panel-row">
                                    <div>
                                        <div className="panel-row-title">
                                            {report.agent}{' '}
                                            <Badge tone="indigo" style={{ fontSize: 11 }}>
                                                {report.stance}
                                            </Badge>
                                        </div>
                                        <div className="panel-row-desc">
                                            {report.focus} · {report.summary}
                                        </div>
                                    </div>
                                    <span className="num muted">置信 {formatNumber(report.confidence)}</span>
                                </div>
                            ))}
                        </div>
                    )}
                    <div className="row mt-12">
                        <span className="tiny muted">主线：{joinOrDash(analysis.conclusion.main_line)}</span>
                        <span className="tiny muted">轮入：{joinOrDash(analysis.conclusion.rotation_in)}</span>
                        <span className="tiny muted">轮出：{joinOrDash(analysis.conclusion.rotation_out)}</span>
                        <span className="tiny muted">5 日净流入：{yiOrDash(analysis.conclusion.net_inflow_5d)}</span>
                    </div>
                </Card>
            )}

            <FootNote>热力矩阵与资金榜为当日收盘快照；涨红跌绿，色深表示幅度大。</FootNote>
        </div>
    )
}
