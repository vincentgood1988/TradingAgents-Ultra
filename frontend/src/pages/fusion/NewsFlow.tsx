import { useCallback, useEffect, useState } from 'react'
import { Activity, Bell, Gauge, Rss, Tags } from 'lucide-react'
import { callFusionApi, formatNumber } from '@/services/fusionApi'
import { useDemoMode } from '@/hooks/useDemoMode'
import Badge from '@/components/ui/Badge'
import Bar from '@/components/ui/Bar'
import Btn from '@/components/ui/Btn'
import Card from '@/components/ui/Card'
import EmptyState from '@/components/ui/EmptyState'
import FootNote from '@/components/ui/FootNote'
import IconChip from '@/components/ui/IconChip'
import Kv from '@/components/ui/Kv'
import NewsFlowSkeleton from '@/components/fusion/NewsFlowSkeleton'

type Topic = {
    topic: string
    heat: number
    freq: number
    platform_count: number
    rank: number
    sentiment_label?: string
}

type PlatformRow = {
    index: number
    key: string
    name: string
    category: string
    category_label: string
    weight: number
    category_weight: number
    channel: string
    channel_label: string
    online: boolean
}

type PlatformGroup = {
    category: string
    label: string
    category_weight: number
    count: number
    platforms: PlatformRow[]
}

type HotResponse = {
    status: string
    topics: Topic[]
    total_items: number
    platform_total: number
    platform_online: number
    platform_groups: PlatformGroup[]
    heat_formula: { scale: number; cap: number; bonus: Array<{ platforms: number; bonus: number }> }
}

type NewsItem = {
    platform: string
    platform_name: string
    title: string
    stance_label: string
    fetched_at: string | null
    url?: string | null
}

type PlatformBrief = {
    name: string
    caption: string
    surge_pct?: number
} | null

type SentimentResponse = {
    status: string
    news: {
        score: number
        label: string
        bullish: number
        bearish: number
        neutral: number
        total: number
        top_platform: PlatformBrief
        abnormal_platform: PlatformBrief
    }
    market_sentiment: {
        ar: number | null
        br: number | null
        arbr_verdict: string | null
        fear_greed: number | null
        fear_greed_label: string | null
        advancers: number | null
        decliners: number | null
        unchanged: number | null
        index_name: string | null
        index_value: number | null
        index_pct: number | null
    }
    items: NewsItem[]
}

type AlertItem = {
    alert_type: string
    label: string
    topic: string
    level: string
    level_label: string
    confidence: number
    channels: string[]
    created_at: string | null
}

type AlertsResponse = {
    total: number
    alerts: AlertItem[]
    confidence_gate: number
}

/** 新闻流列表定高：610(左侧两卡+gap) − 72(标题栏) = 538，与左侧卡片组等高 */
const NEWS_FLOW_MAX_HEIGHT = 538

const LEVEL_TONE: Record<string, 'blue' | 'amber' | 'rose'> = {
    info: 'blue',
    warning: 'amber',
    danger: 'rose',
}

const STANCE_TONE: Record<string, 'rose' | 'emerald' | 'blue'> = {
    利好: 'rose',
    利空: 'emerald',
    中性: 'blue',
}

const CATEGORY_TONE: Record<string, 'violet' | 'blue' | 'emerald' | 'amber'> = {
    social: 'violet',
    news: 'blue',
    finance: 'emerald',
    tech: 'amber',
}

function dash(value: string | number | null | undefined): string {
    if (value === null || value === undefined || value === '') return '—'
    return String(value)
}

function clockOf(stamp: string | null | undefined): string {
    if (!stamp) return '—'
    const text = String(stamp).replace(' ', 'T')
    const date = new Date(text)
    if (Number.isNaN(date.getTime())) return dash(stamp)
    return `${String(date.getHours()).padStart(2, '0')}:${String(date.getMinutes()).padStart(2, '0')}`
}

export default function NewsFlow() {
    const demo = useDemoMode()
    const [hot, setHot] = useState<HotResponse | null>(null)
    const [sentiment, setSentiment] = useState<SentimentResponse | null>(null)
    const [alerts, setAlerts] = useState<AlertsResponse | null>(null)
    const [loading, setLoading] = useState(true)
    const [message, setMessage] = useState('')
    const [weightOpen, setWeightOpen] = useState(false)

    const load = useCallback(async () => {
        const query = demo ? '?demo=true' : ''
        try {
            const [hotData, sentimentData, alertData] = await Promise.all([
                callFusionApi<HotResponse>(`/v1/fusion/news/hot${query}`),
                callFusionApi<SentimentResponse>(`/v1/fusion/news/sentiment${query}`),
                callFusionApi<AlertsResponse>(`/v1/fusion/news/alerts${query}`),
            ])
            setHot(hotData)
            setSentiment(sentimentData)
            setAlerts(alertData)
            setMessage(hotData.status === 'empty' ? '本地尚无新闻数据，等待定时采集任务写入。' : '')
        } catch (error) {
            setMessage(error instanceof Error ? error.message : '新闻流量读取失败')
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

    useEffect(() => {
        if (!weightOpen) return
        const onKey = (event: KeyboardEvent) => {
            if (event.key === 'Escape') setWeightOpen(false)
        }
        document.addEventListener('keydown', onKey)
        return () => document.removeEventListener('keydown', onKey)
    }, [weightOpen])

    const topics = hot?.topics ?? []
    const groups = hot?.platform_groups ?? []
    const total = hot?.platform_total ?? 0
    const online = hot?.platform_online ?? 0
    const market = sentiment?.market_sentiment
    const news = sentiment?.news
    const stream = sentiment?.items ?? []
    const alertList = alerts?.alerts ?? []
    const fearGreed = market?.fear_greed ?? null

    return (
        <div>
            <div className="page-head">
                <div className="page-head-row">
                    <div>
                        <h1>新闻流量</h1>
                        <p>按平台权重聚合 {total} 个已启用信息源的新闻流，逐条标注情绪与热度，快速看清当日舆情焦点。</p>
                    </div>
                    <div className="row">
                        <button type="button" className="badge badge-cyan" onClick={() => setWeightOpen(true)} style={{ cursor: 'pointer', border: 0 }}>
                            平台 {total} / {online} 在线
                        </button>
                        <Badge tone="blue">今日采集 {formatNumber(hot?.total_items ?? 0, 0)} 条</Badge>
                    </div>
                </div>
            </div>

            <div className="grid-2 mt-16">
                <div className="stack">
                    <Card
                        title="市场情绪"
                        icon={<IconChip tone="amber"><Gauge /></IconChip>}
                        hint="ARBR × 恐慌贪婪 × 大盘"
                    >
                        {loading ? (
                            <NewsFlowSkeleton variant="sentiment" />
                        ) : (
                            <>
                                <Kv
                                    label="ARBR 人气意愿"
                                    valueClassName="num"
                                    value={`AR ${dash(market?.ar === null || market?.ar === undefined ? null : formatNumber(market.ar, 1))} / BR ${dash(market?.br === null || market?.br === undefined ? null : formatNumber(market.br, 1))}`}
                                />
                                <Kv label="ARBR 判定" value={dash(market?.arbr_verdict)} />
                                <Kv
                                    label="恐慌贪婪指数"
                                    valueClassName={`num ${fearGreed !== null && fearGreed >= 50 ? 'quote-up' : ''}`.trim()}
                                    value={`${dash(fearGreed)} ${market?.fear_greed_label ? `· ${market.fear_greed_label}` : ''}`.trim()}
                                />
                                <Kv
                                    label="大盘涨跌家数"
                                    valueClassName="num"
                                    value={`涨 ${dash(market?.advancers)} / 跌 ${dash(market?.decliners)} / 平 ${dash(market?.unchanged)}`}
                                />
                                <Kv
                                    label="大盘情绪"
                                    valueClassName="num"
                                    value={[
                                        market?.index_name ? market.index_name : '',
                                        dash(market?.index_value === null || market?.index_value === undefined ? null : formatNumber(market.index_value, 2)),
                                        market?.index_pct === null || market?.index_pct === undefined ? '' : `（${formatNumber(market.index_pct, 2)}%）`,
                                    ].join('')}
                                />
                                <Bar className="mt-12" value={fearGreed ?? 0} />
                                <p className="tiny muted mt-8">恐慌贪婪区间：0 极度恐慌 ～ 100 极度贪婪。</p>
                            </>
                        )}
                    </Card>

                    <Card
                        title="新闻情绪结果"
                        icon={<IconChip tone="amber"><Activity /></IconChip>}
                        hint="聚合后"
                    >
                        {loading ? (
                            <NewsFlowSkeleton variant="sentiment" />
                        ) : (
                            <>
                                <Kv
                                    label="加权情绪分"
                                    valueClassName={`num ${(news?.score ?? 0) >= 0 ? 'quote-up' : 'quote-down'}`}
                                    value={news ? `${news.score > 0 ? '+' : ''}${formatNumber(news.score, 2)}` : '—'}
                                />
                                <Kv label="利好条数" valueClassName="num" value={formatNumber(news?.bullish ?? 0, 0)} />
                                <Kv label="利空条数" valueClassName="num" value={formatNumber(news?.bearish ?? 0, 0)} />
                                <Kv
                                    label="最高权重平台"
                                    value={news?.top_platform ? `${news.top_platform.name}（${news.top_platform.caption}）` : '—'}
                                />
                                <Kv
                                    label="异常波动平台"
                                    value={news?.abnormal_platform ? `${news.abnormal_platform.name}（讨论量 +${news.abnormal_platform.surge_pct ?? 0}%）` : '—'}
                                />
                                <Bar className="mt-12" value={Math.round(Math.abs(news?.score ?? 0) * 100)} />
                                <p className="tiny muted mt-8">情绪分区间：-1 极度悲观 ～ +1 极度乐观。</p>
                            </>
                        )}
                    </Card>
                </div>

                <Card
                    className="flex min-h-[420px] flex-col"
                    title="新闻流"
                    icon={<IconChip tone="blue"><Rss /></IconChip>}
                    hint="实时滚动 · 来源标签 + 时间 + 标题 + 情绪"
                >
                    {stream.length === 0 ? (
                        loading ? (
                            <NewsFlowSkeleton variant="stream" />
                        ) : (
                            <EmptyState
                                state="empty"
                                title="暂无新闻流数据"
                                description="新闻按平台权重聚合，定时采集任务写入后自动出现。"
                            />
                        )
                    ) : (
                        <div
                            className="min-h-0 flex-1 space-y-2 overflow-y-auto pr-1"
                            style={{ maxHeight: NEWS_FLOW_MAX_HEIGHT }}
                        >
                            {stream.map((item, index) => (
                                <div key={`${item.platform}-${index}`} className="panel-row">
                                    <div style={{ minWidth: 0 }}>
                                        <div className="row" style={{ gap: 8 }}>
                                            <Badge tone="cyan" style={{ fontSize: 11 }}>{item.platform_name}</Badge>
                                            <span className="timeline-time">{clockOf(item.fetched_at)}</span>
                                            <Badge tone={STANCE_TONE[item.stance_label] ?? 'blue'} style={{ fontSize: 11 }}>
                                                {item.stance_label}
                                            </Badge>
                                        </div>
                                        <div className="panel-row-title mt-8">{item.title}</div>
                                    </div>
                                </div>
                            ))}
                        </div>
                    )}
                </Card>
            </div>

            <Card
                className="mt-16"
                title="高置信告警"
                icon={<IconChip tone="rose"><Bell /></IconChip>}
                actions={
                    <>
                        <Badge tone="violet">AI 研判 {alertList.length} 条</Badge>
                        <span className="card-hint">7 类规则 · 置信度门控 {alerts?.confidence_gate ?? 0.6}</span>
                    </>
                }
            >
                {alertList.length === 0 ? (
                    loading ? (
                        <NewsFlowSkeleton variant="alerts" />
                    ) : (
                        <EmptyState
                            state="empty"
                            title="当前没有达到置信度门控的告警"
                            description="低于置信度门控的告警不推送，命中后会按时间排在告警列表里。"
                        />
                    )
                ) : (
                    <div>
                        {alertList.map(item => (
                            <Kv
                                key={`${item.alert_type}-${item.topic}`}
                                label={`${item.label} · ${item.topic}`}
                                value={
                                    <span className="row" style={{ gap: 8 }}>
                                        <Badge tone={LEVEL_TONE[item.level] ?? 'blue'}>{item.level_label}</Badge>
                                        <span className="num">置信度 {formatNumber(item.confidence, 2)}</span>
                                        <span className="muted">· {item.channels.join('/')}</span>
                                        <span className="num muted">· {clockOf(item.created_at)}</span>
                                    </span>
                                }
                            />
                        ))}
                    </div>
                )}
                <FootNote className="mt-12">告警等级：提示 / 警告 / 危险；低于置信度门控的告警不推送。</FootNote>
            </Card>

            <Card
                className="mt-16"
                title="话题聚合"
                icon={<IconChip tone="violet"><Tags /></IconChip>}
                hint={`${total} 平台标题词频 Top 20 · 跨平台加权`}
            >
                {topics.length === 0 ? (
                    loading ? (
                        <NewsFlowSkeleton variant="topics" />
                    ) : (
                        <EmptyState
                            state="empty"
                            title="暂无话题数据"
                            description="话题由当日新闻标题词频聚合，采集完成后自动出现。"
                        />
                    )
                ) : (
                    <div className="table-scroll" style={{ maxHeight: 434, overflowY: 'auto' }}>
                        <table className="table">
                            <thead>
                                <tr>
                                    <th style={{ width: 48 }}>#</th>
                                    <th>话题</th>
                                    <th>热度</th>
                                    <th>词频</th>
                                    <th>跨平台</th>
                                </tr>
                            </thead>
                            <tbody>
                                {topics.map(item => (
                                    <tr key={item.topic}>
                                        <td className="num tiny muted">{item.rank}</td>
                                        <td>{item.topic}</td>
                                        <td>
                                            <div className="row" style={{ gap: 6 }}>
                                                <span className="num">{formatNumber(item.heat, 1)}</span>
                                                <Bar style={{ width: 70 }} value={item.heat} />
                                            </div>
                                        </td>
                                        <td className="num">{item.freq}</td>
                                        <td className="num">{item.platform_count}</td>
                                    </tr>
                                ))}
                            </tbody>
                        </table>
                    </div>
                )}
                <FootNote className="mt-12">热度 = 词频占比 × 1000（上限 100）；跨 ≥5 平台 +20，≥3 平台 +10。</FootNote>
            </Card>

            {message && <p className="tiny muted mt-16">{message}</p>}

            {weightOpen && (
                <div
                    className="modal-mask show"
                    onClick={event => {
                        if (event.target === event.currentTarget) setWeightOpen(false)
                    }}
                >
                    <div className="modal" style={{ maxWidth: 1060, maxHeight: '80vh', display: 'flex', flexDirection: 'column', overflow: 'hidden' }}>
                        <div className="modal-head">
                            <div>
                                <h2 className="modal-title">
                                    <IconChip tone="cyan"><Tags /></IconChip>
                                    平台权重表
                                </h2>
                                <p className="modal-note">{total} 个平台分四类加权 · 平台权重 × 类目权重 · 用于情绪加权打分</p>
                            </div>
                            <Btn variant="ghost" size="sm" onClick={() => setWeightOpen(false)}>
                                关闭
                            </Btn>
                        </div>
                        <div className="modal-body" style={{ marginTop: 12, overflow: 'auto', minHeight: 0, paddingRight: 4 }}>
                            <div className="table-scroll">
                                <table className="table">
                                    <thead>
                                        <tr>
                                            <th style={{ width: 40 }}>#</th>
                                            <th>平台</th>
                                            <th>类目</th>
                                            <th>平台权重</th>
                                            <th>类目权重</th>
                                            <th>状态</th>
                                        </tr>
                                    </thead>
                                    <tbody>
                                        {groups.filter(group => group.count > 0).map(group => (
                                            <GroupRows key={group.category} group={group} />
                                        ))}
                                    </tbody>
                                </table>
                            </div>
                            <p className="tiny muted mt-8">
                                加权热度 = 平台权重 × 类目权重：财经 1.5 / 社交 1.2 / 新闻 1.0 / 科技 0.8，类目权重体现不同信息源在情绪加权中的转化率差异。
                            </p>
                        </div>
                    </div>
                </div>
            )}
        </div>
    )
}

function GroupRows({ group }: { group: PlatformGroup }) {
    return (
        <>
            <tr>
                <td colSpan={6} className="strong" style={{ background: 'rgba(59,130,246,.12)' }}>
                    {group.label} · {group.count} 个平台 · 类目权重 {group.category_weight}
                </td>
            </tr>
            {group.platforms.map(row => (
                <tr key={row.key}>
                    <td className="num tiny muted">{row.index}</td>
                    <td>{row.name}</td>
                    <td>
                        <Badge tone={CATEGORY_TONE[row.category] ?? 'blue'}>{row.category_label}</Badge>
                    </td>
                    <td>
                        <div className="row" style={{ gap: 6 }}>
                            <span className="num">{row.weight}</span>
                            <Bar style={{ width: 70 }} value={row.weight * 10} />
                        </div>
                    </td>
                    <td className="num">{row.category_weight}</td>
                    <td>
                        <Badge tone={row.online ? 'emerald' : 'amber'}>{row.online ? '在线' : '待采集'}</Badge>
                    </td>
                </tr>
            ))}
        </>
    )
}
