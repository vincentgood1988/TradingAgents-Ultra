import { useCallback, useEffect, useState, type ReactNode } from 'react'
import { Compass, LayoutGrid, RefreshCw } from 'lucide-react'
import { callFusionApi } from '@/services/fusionApi'
import { useDemoMode } from '@/hooks/useDemoMode'
import Badge, { type BadgeTone } from '@/components/ui/Badge'
import Btn from '@/components/ui/Btn'
import Card from '@/components/ui/Card'
import CycleStep from '@/components/ui/CycleStep'
import EmptyState from '@/components/ui/EmptyState'
import FootNote from '@/components/ui/FootNote'
import IconChip from '@/components/ui/IconChip'
import MacroSkeleton from '@/components/fusion/MacroSkeleton'

type PhaseStep = {
    phase: string
    asset: string
    active: boolean
}

type Conclusion = {
    key: string
    label: string
    tone: string
}

type CycleBlock = {
    quadrant: string
    subtitle: string
    growth: string
    inflation: string
    asset: string
    sectors?: string
    position: string
    phases: PhaseStep[]
    conclusion: Conclusion[]
    signals?: { growth_score: number; inflation_score: number; reason: string }
}

type StageStep = {
    stage: string
    feature: string
    start_year: number
    end_year: number
    active: boolean
    position: string
}

type Kondratiev = {
    phase: string
    wave: string
    window: string
    /** 数据所属期读不出时后端不下结论，这一档是 ``null``（不是 0，也不是「低置信」）。 */
    confidence: number | null
    stages: StageStep[]
}

type Policy = {
    monetary: string
    fiscal: string
    tone: string
}

type Indicator = {
    key: string
    label: string
    dimension: string
    badge: string
    tone: string
    note: string
    display: string
}

type IndustryRow = {
    industry: string
    basis: string
    outlook: string
    tone: string
    tickers: string[]
}

/**
 * ``/macro/cycle`` 响应体。
 *
 * 后端这一路还会下发 ``dataset_periods``，用户端页面不再消费它（直连清单已迁到运营端），
 * 这里就不声明；真要在这里用，先想清楚它与 ``/macro/stat`` 读的**不是同一份快照**。
 */
type CycleResponse = {
    status: string
    demo: boolean
    snapshot_date: string | null
    data_date: string
    as_of: string | null
    source: string
    stale: boolean
    message: string
    cycle: CycleBlock | Record<string, never>
    kondratiev: Kondratiev | Record<string, never>
    policy: Policy | Record<string, never>
    indicators: Indicator[]
    industry_map: IndustryRow[]
}

type StatResponse = {
    status: string
    demo: boolean
    snapshot_date: string | null
    data_date: string
    stale: boolean
    message: string
    total_rows: number
    indicators: Indicator[]
    sync?: { requested: boolean; live: boolean; fetched: number; errors: number }
}

const TONES: ReadonlySet<string> = new Set<BadgeTone>([
    'emerald',
    'rose',
    'amber',
    'slate',
    'blue',
    'violet',
    'cyan',
    'red',
    'orange',
    'teal',
    'indigo',
    'fuchsia',
])

/** 后端给的 tone 直接映射到设计系统的 .badge-<色系>，认不出的色系统一落 slate */
function ToneBadge({ tone, children }: { tone: string; children: ReactNode }) {
    const picked = (TONES.has(tone) ? tone : 'slate') as BadgeTone
    return <Badge tone={picked}>{children}</Badge>
}

function dash(value: string | number | null | undefined): string {
    if (value === null || value === undefined || value === '') return '—'
    return String(value)
}

function MetaRow({ label, children }: { label: string; children: ReactNode }) {
    return (
        <div className="row mt-12">
            <span className="tiny muted">{label}</span>
            {children}
        </div>
    )
}

export default function Macro() {
    const demo = useDemoMode()
    const [cycle, setCycle] = useState<CycleResponse | null>(null)
    const [stat, setStat] = useState<StatResponse | null>(null)
    const [loading, setLoading] = useState(true)
    const [syncing, setSyncing] = useState(false)
    const [message, setMessage] = useState('')

    const load = useCallback(async () => {
        const query = demo ? '?demo=true' : ''
        try {
            const [cycleData, statData] = await Promise.all([
                callFusionApi<CycleResponse>(`/v1/fusion/macro/cycle${query}`),
                callFusionApi<StatResponse>(`/v1/fusion/macro/stat${query}`),
            ])
            setCycle(cycleData)
            setStat(statData)
            setMessage(cycleData.message || statData.message)
        } catch (error) {
            setMessage(error instanceof Error ? error.message : '宏观周期读取失败')
        } finally {
            setLoading(false)
        }
    }, [demo])

    useEffect(() => {
        const timer = window.setTimeout(() => {
            void load()
        }, 0)
        return () => window.clearTimeout(timer)
    }, [load])

    const sync = useCallback(async () => {
        setSyncing(true)
        try {
            const suffix = demo ? '&demo=true' : ''
            const result = await callFusionApi<StatResponse>(`/v1/fusion/macro/stat?sync=true${suffix}`)
            setStat(result)
            if (result.message) setMessage(result.message)
            if (!demo) await load()
        } catch (error) {
            setMessage(error instanceof Error ? error.message : '同步失败')
        } finally {
            setSyncing(false)
        }
    }, [demo, load])

    const block = (cycle?.cycle ?? {}) as CycleBlock
    const kondratiev = (cycle?.kondratiev ?? {}) as Kondratiev
    const policy = (cycle?.policy ?? {}) as Policy
    const phases = block.phases ?? []
    const conclusions = block.conclusion ?? []
    const indicators = cycle?.indicators ?? stat?.indicators ?? []
    const industryMap = cycle?.industry_map ?? []
    const dataDate = cycle?.data_date || stat?.data_date || ''
    const activePhase = phases.findIndex(item => item.active)

    return (
        <div>
            <div className="page-head">
                <div className="page-head-row">
                    <div>
                        <h1>宏观周期</h1>
                        <p>用康波周期与投资时钟定位当前所处阶段，逐月跟踪增长、通胀、流动性与信用四类宏观指标。</p>
                    </div>
                    <div className="row">
                        <Badge tone="blue">数据截止 {dash(dataDate)}</Badge>
                        <Btn variant="secondary" size="sm" onClick={() => void sync()} disabled={syncing}>
                            {syncing ? <RefreshCw className="animate-spin" /> : <RefreshCw />}
                            手动同步
                        </Btn>
                    </div>
                </div>
            </div>

            {message && <p className="tiny muted mt-12">{message}</p>}

            {loading ? (
                <MacroSkeleton />
            ) : (
                <>
                    <Card
                        className="mt-16"
                        title="周期阶段指针"
                        icon={<IconChip tone="violet"><Compass /></IconChip>}
                        hint={`当前判定：${block.quadrant ? `${block.quadrant}（${block.subtitle}）` : '暂无快照'}`}
                    >
                        {phases.length === 0 ? (
                            loading ? (
                                <EmptyState state="loading" title="" description="正在读取周期判定…" />
                            ) : (
                                <EmptyState
                                    state="empty"
                                    title="暂无周期判定"
                                    description="周期指针随宏观快照一起生成；点「手动同步」拉一次最新月度数据。"
                                />
                            )
                        ) : (
                            <CycleStep
                                steps={phases.map(item => ({ key: item.phase, label: item.phase, sub: item.asset }))}
                                active={activePhase}
                            />
                        )}

                        <MetaRow label="康波长波">
                            <ToneBadge tone="slate">{dash(kondratiev.phase)}</ToneBadge>
                            <span className="tiny muted">{dash(kondratiev.window)}</span>
                        </MetaRow>
                        <MetaRow label="政策取向">
                            <ToneBadge tone="blue">货币：{dash(policy.monetary)}</ToneBadge>
                            <ToneBadge tone="amber">财政：{dash(policy.fiscal)}</ToneBadge>
                            <span className="card-hint">近期基调：{dash(policy.tone)}</span>
                        </MetaRow>
                        <MetaRow label="阶段结论">
                            {conclusions.length === 0 && <span className="tiny muted">—</span>}
                            {conclusions.map(item => (
                                <ToneBadge key={item.key} tone={item.tone}>
                                    {item.label}
                                </ToneBadge>
                            ))}
                        </MetaRow>
                    </Card>

                    <div className="grid-3 mt-16">
                        {indicators.length === 0 && (
                            <div style={{ gridColumn: '1 / -1' }}>
                                {loading ? (
                                    <EmptyState state="loading" title="" description="正在读取宏观指标…" />
                                ) : (
                                    <EmptyState
                                        state="empty"
                                        title="暂无宏观指标读数"
                                        description="增长、通胀、流动性、信用四类指标随月度快照一起入库，缺失时以「—」占位。"
                                    />
                                )}
                            </div>
                        )}
                        {indicators.map(item => (
                            <div key={item.key} className="card card-hover">
                                <div className="card-head" style={{ marginBottom: 6 }}>
                                    <span className="tiny muted">{item.label}</span>
                                    <ToneBadge tone={item.tone}>{item.badge}</ToneBadge>
                                </div>
                                <div className="num strong" style={{ fontSize: 22 }}>
                                    {item.display}
                                </div>
                                <p className="tiny muted" style={{ margin: '6px 0 0' }}>
                                    {item.note}
                                </p>
                            </div>
                        ))}
                    </div>
                </>
            )}

            <Card
                className="mt-16"
                title="行业映射 · 标的推荐"
                icon={<IconChip tone="teal"><LayoutGrid /></IconChip>}
                hint="宏观指标落到行业，再落到个股"
            >
                {industryMap.length === 0 ? (
                    loading ? (
                        <EmptyState state="loading" title="" description="正在读取行业映射…" />
                    ) : (
                        <EmptyState
                            state="empty"
                            title="暂无行业映射"
                            description="行业映射由当日宏观快照推导；没有快照时这一块为空。"
                        />
                    )
                ) : (
                    <div className="table-scroll">
                        <table className="table">
                            <thead>
                                <tr>
                                    <th>行业</th>
                                    <th>映射依据</th>
                                    <th>景气判断</th>
                                    <th>代表标的</th>
                                </tr>
                            </thead>
                            <tbody>
                                {industryMap.map(item => (
                                    <tr key={item.industry}>
                                        <td>{item.industry}</td>
                                        <td className="muted">{item.basis}</td>
                                        <td>
                                            <ToneBadge tone={item.tone}>{item.outlook}</ToneBadge>
                                        </td>
                                        <td>{item.tickers.join('、')}</td>
                                    </tr>
                                ))}
                            </tbody>
                        </table>
                    </div>
                )}
                <FootNote className="mt-8">映射结果随当日宏观快照一并存档，供分析与复盘引用</FootNote>
            </Card>
        </div>
    )
}
