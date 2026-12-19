import { useCallback, useEffect, useMemo, useState } from 'react'
import { Loader2, RefreshCw, Sparkles, Trophy, Wallet } from 'lucide-react'
import {
    callFusionApi,
    formatAmount,
    formatNumber,
    formatPercent,
    toNumber,
} from '@/services/fusionApi'
import Badge from '@/components/ui/Badge'
import Btn from '@/components/ui/Btn'
import Card from '@/components/ui/Card'
import DatePicker from '@/components/ui/DatePicker'
import Drawer from '@/components/ui/Drawer'
import EmptyState from '@/components/ui/EmptyState'
import FootNote from '@/components/ui/FootNote'
import IconChip from '@/components/ui/IconChip'

type RankItem = {
    trade_date: string
    symbol: string
    name: string
    score: number
    rank: number
    verdict: string
    detail: {
        reason?: string
        pct_chg?: number | null
        turnover?: number | null
        net_amt?: number
        seat_count?: number
        history_count?: number
    }
}

type SeatRow = {
    seat: string
    seat_type: string
    alias?: string | null
    buy_amt: number
    sell_amt: number
    net_amt: number
}

type Summary = {
    listed_stocks?: number
    institution_net?: number
    youzi_net?: number
    worst_net?: number
}

type RankingResponse = {
    trade_date: string
    count: number
    items: RankItem[]
    summary: Summary
    seats: SeatRow[]
}

type AnalyzeItem = RankItem & {
    reasons: string[]
    seats: SeatRow[]
    youzi: { alias: string | null; seat: string }[]
}

type AnalyzeResponse = {
    trade_date: string
    count: number
    mode: string
    note: string
    items?: AnalyzeItem[]
    summary: Summary
    youzi_tracking?: SeatRow[]
    seat_profile: SeatRow[]
}

const FALLBACK_SUMMARY: Summary = {
    listed_stocks: 0,
    institution_net: 0,
    youzi_net: 0,
    worst_net: 0,
}

function shiftTradingDay(day: string): string {
    const base = day ? new Date(`${day}T00:00:00`) : new Date()
    do {
        base.setDate(base.getDate() - 1)
    } while (base.getDay() === 0 || base.getDay() === 6)
    return base.toISOString().slice(0, 10)
}

/** 涨红跌绿按 A 股口径走设计系统的 .quote-up / .quote-down */
function quoteClass(value: unknown): string {
    const number = toNumber(value)
    if (number === null) return 'muted'
    if (number > 0) return 'quote-up'
    if (number < 0) return 'quote-down'
    return ''
}

/** 上榜原因列：单行省略（样式负责），title 给完整文本；缺失时只显示占位符，不产生空 title */
export function reasonCell(reason?: string | null): { text: string; title?: string } {
    const text = (reason ?? '').trim()
    return text ? { text, title: text } : { text: '—' }
}

export default function Longhubang() {
    const [tradeDate, setTradeDate] = useState('')
    const [items, setItems] = useState<RankItem[]>([])
    const [summary, setSummary] = useState<Summary>(FALLBACK_SUMMARY)
    const [seats, setSeats] = useState<SeatRow[]>([])
    const [active, setActive] = useState<{ symbol: string; name: string } | null>(null)
    const [loading, setLoading] = useState(false)
    const [fetching, setFetching] = useState(false)
    const [failed, setFailed] = useState(false)
    const [collapsed, setCollapsed] = useState(false)
    const [message, setMessage] = useState('')
    const [analysis, setAnalysis] = useState<AnalyzeResponse | null>(null)
    const [analysisOpen, setAnalysisOpen] = useState(false)
    const [analyzeError, setAnalyzeError] = useState('')
    const [analyzing, setAnalyzing] = useState(false)

    const fetchRanking = useCallback(async (day: string, symbol?: string) => {
        const query = new URLSearchParams({ limit: '50' })
        if (day) query.set('trade_date', day)
        if (symbol) query.set('symbol', symbol)
        return callFusionApi<RankingResponse>(`/v1/fusion/longhubang/ranking?${query.toString()}`)
    }, [])

    const applyRanking = useCallback((data: RankingResponse) => {
        setItems(data.items ?? [])
        setSummary(data.summary ?? FALLBACK_SUMMARY)
        setSeats(data.seats ?? [])
        if (data.trade_date) setTradeDate(data.trade_date)
        if (!data.items?.length) setMessage('当日尚无榜单数据，点「拉取榜单」抓取一次。')
    }, [])

    const loadRanking = useCallback(
        async (day: string, symbol?: string) => {
            setLoading(true)
            setMessage('')
            setFailed(false)
            try {
                applyRanking(await fetchRanking(day, symbol))
            } catch (error) {
                setFailed(true)
                setMessage(error instanceof Error ? error.message : '榜单读取失败')
            } finally {
                setLoading(false)
            }
        },
        [applyRanking, fetchRanking],
    )

    useEffect(() => {
        fetchRanking('')
            .then(data => {
                applyRanking(data)
                setFailed(false)
            })
            .catch((error: unknown) => {
                setFailed(true)
                setMessage(error instanceof Error ? error.message : '榜单读取失败')
            })
    }, [applyRanking, fetchRanking])

    const pullBoard = useCallback(async () => {
        setFetching(true)
        setMessage('')
        try {
            const body: Record<string, unknown> = { top_n: 20, include_seats: true }
            if (tradeDate) body.trade_date = tradeDate
            const data = await callFusionApi<{
                trade_date: string
                status: string
                count: number
                seat_rows: number
                message: string
            }>('/v1/fusion/longhubang/fetch', {
                method: 'POST',
                body: JSON.stringify(body),
            })
            setActive(null)
            await loadRanking(data.trade_date)
            setMessage(`${data.message}（榜单 ${data.count} 只 · 席位 ${data.seat_rows} 条）`)
        } catch (error) {
            setMessage(error instanceof Error ? error.message : '拉取失败')
        } finally {
            setFetching(false)
        }
    }, [loadRanking, tradeDate])

    const runAnalyze = useCallback(async () => {
        setAnalyzing(true)
        setAnalysis(null)
        setMessage('')
        setAnalyzeError('')
        setAnalysisOpen(true)
        try {
            const body: Record<string, unknown> = { top_n: 10 }
            if (tradeDate) body.trade_date = tradeDate
            setAnalysis(
                await callFusionApi<AnalyzeResponse>('/v1/fusion/longhubang/analyze', {
                    method: 'POST',
                    body: JSON.stringify(body),
                }),
            )
        } catch (error) {
            setAnalyzeError(error instanceof Error ? error.message : '研判失败')
        } finally {
            setAnalyzing(false)
        }
    }, [tradeDate])

    const pick = useCallback(
        (item: RankItem) => {
            setActive({ symbol: item.symbol, name: item.name })
            setCollapsed(false)
            void loadRanking(item.trade_date, item.symbol)
        },
        [loadRanking],
    )

    // 研判结果绑定交易日：页面日期换了就别再拿上一日的结果当本轮结论（空日期视为未指定）
    const picked = analysis && (!tradeDate || !analysis.trade_date || analysis.trade_date === tradeDate) ? analysis : null
    const analysisItems = picked?.items ?? []
    const youziTracking = picked?.youzi_tracking ?? []

    const visible = useMemo(() => items.slice(0, 50), [items])
    const activeItem = useMemo(
        () => visible.find(item => item.symbol === active?.symbol) ?? null,
        [active, visible],
    )

    const closeDrawer = useCallback(() => {
        setActive(null)
        setCollapsed(true)
        void loadRanking(tradeDate)
    }, [loadRanking, tradeDate])

    const stats = [
        { label: '上榜家数', value: String(summary.listed_stocks ?? 0), tone: '' },
        { label: '机构专用席位净买入', value: formatAmount(summary.institution_net), tone: quoteClass(summary.institution_net) },
        { label: '游资席位净买入', value: formatAmount(summary.youzi_net), tone: quoteClass(summary.youzi_net) },
        { label: '净卖出榜首位', value: formatAmount(summary.worst_net), tone: quoteClass(summary.worst_net) },
    ]

    return (
        <div>
            <div className="page-head">
                <div className="page-head-row">
                    <div>
                        <h1>龙虎榜</h1>
                        <p>查看当日活跃席位与净买入排行，点开任一标的可查看席位明细与历史上榜记录。</p>
                    </div>
                    <div className="row">
                        <DatePicker style={{ width: 150 }} value={tradeDate} onChange={setTradeDate} />
                        <Btn variant="secondary" size="sm" onClick={() => setTradeDate(shiftTradingDay(tradeDate))}>
                            上一交易日
                        </Btn>
                        <Btn variant="secondary" size="sm" onClick={() => void runAnalyze()} disabled={analyzing}>
                            {analyzing ? <Loader2 className="animate-spin" /> : <Sparkles />}
                            {analyzing ? '研判中…' : picked ? `已研判 ${analysisItems.length} 只` : '规则研判'}
                        </Btn>
                        <Btn variant="primary" size="sm" onClick={() => void pullBoard()} disabled={fetching}>
                            {fetching ? <Loader2 className="animate-spin" /> : <RefreshCw />}
                            拉取榜单
                        </Btn>
                    </div>
                </div>
            </div>

            <div className="grid-4 mt-16">
                {stats.map(item => (
                    <div key={item.label} className="card">
                        <div className="card-head">
                            <span className="tiny muted">{item.label}</span>
                        </div>
                        <div className={['num strong', item.tone].filter(Boolean).join(' ')} style={{ fontSize: 22 }}>
                            {item.value}
                        </div>
                    </div>
                ))}
            </div>

            <Card
                className="mt-16"
                title="龙虎榜榜单"
                icon={<IconChip tone="amber"><Trophy /></IconChip>}
                hint={`${tradeDate || '—'} · 命中 ${items.length} 条`}
            >
                {visible.length === 0 ? (
                    failed ? (
                        <EmptyState
                            state="error"
                            title="榜单读取失败"
                            description="服务暂时取不到龙虎榜数据，先点「拉取榜单」触发一次，仍不行就稍后再试。"
                        />
                    ) : loading ? (
                        <EmptyState state="loading" title="" description="正在读取当日榜单…" />
                    ) : (
                        <EmptyState
                            state="empty"
                            title="当日尚无榜单数据"
                            description="点右上角「拉取榜单」抓取一次；交易日 15:30 后榜单与席位数据才齐全。"
                        />
                    )
                ) : (
                    <div className="table-scroll table-scroll--leaderboard">
                        <table className="table">
                            <colgroup>
                                <col style={{ width: 96 }} />
                                <col style={{ width: 120 }} />
                                <col style={{ width: 96 }} />
                                <col />
                                <col style={{ width: 128 }} />
                                <col style={{ width: 80 }} />
                            </colgroup>
                            <thead>
                                <tr>
                                    <th>代码</th>
                                    <th>名称</th>
                                    <th>涨跌幅</th>
                                    <th>上榜原因</th>
                                    <th>净买入</th>
                                    <th>换手</th>
                                </tr>
                            </thead>
                            <tbody>
                                {visible.map(item => {
                                    const reason = reasonCell(item.detail?.reason)
                                    return (
                                        <tr
                                            key={`${item.trade_date}-${item.symbol}`}
                                            className="cursor-pointer"
                                            onClick={() => pick(item)}
                                        >
                                            <td className="mono">{item.symbol}</td>
                                            <td>{item.name || '—'}</td>
                                            <td>
                                                <span className={`num ${quoteClass(item.detail?.pct_chg)}`}>
                                                    {formatPercent(item.detail?.pct_chg)}
                                                </span>
                                            </td>
                                            <td className="muted reason-cell" title={reason.title}>
                                                {reason.text}
                                            </td>
                                            <td>
                                                <span className={`num ${quoteClass(item.detail?.net_amt)}`}>
                                                    {formatAmount(item.detail?.net_amt)}
                                                </span>
                                            </td>
                                            <td className="num">{formatNumber(item.detail?.turnover)}%</td>
                                        </tr>
                                    )
                                })}
                            </tbody>
                        </table>
                    </div>
                )}
                <FootNote className="mt-12">点上榜标的一行，右侧滑出席位明细。</FootNote>
            </Card>

            <Drawer
                className="mt-16"
                open={Boolean(active) || (seats.length > 0 && !collapsed)}
                onClose={closeDrawer}
                title={`席位明细${active ? ` · ${active.symbol} ${active.name}` : ''}`}
                icon={<IconChip tone="orange"><Wallet /></IconChip>}
                actions={activeItem ? <Badge tone="orange">评分 {formatNumber(activeItem.score)}</Badge> : null}
            >
                {seats.length === 0 ? (
                    <EmptyState
                        state="empty"
                        title="该标的暂无席位明细"
                        description="席位数据随当日榜单一起入库；换一个标的或先拉取一次榜单。"
                    />
                ) : (
                    <div className="table-scroll">
                        <table className="table">
                            <thead>
                                <tr>
                                    <th style={{ width: 40 }}>#</th>
                                    <th>营业部</th>
                                    <th>席位类型</th>
                                    <th>买卖金额</th>
                                </tr>
                            </thead>
                            <tbody>
                                {seats.map((row, index) => (
                                    <tr key={`${row.seat}-${index}`}>
                                        <td className="muted">{index + 1}</td>
                                        <td className="muted">{row.alias ? `${row.alias} · ${row.seat}` : row.seat}</td>
                                        <td>{row.seat_type}</td>
                                        <td>
                                            <span className={`num ${quoteClass(row.net_amt)}`}>
                                                {formatAmount(row.net_amt)}
                                            </span>
                                        </td>
                                    </tr>
                                ))}
                            </tbody>
                        </table>
                    </div>
                )}
                <FootNote className="mt-8">席位数据仅作研究参考，不构成任何投资建议。</FootNote>
            </Drawer>

            <Drawer
                className="mt-16"
                open={analysisOpen}
                onClose={() => setAnalysisOpen(false)}
                title={`规则研判 · ${tradeDate || '—'}`}
                icon={<IconChip tone="teal"><Sparkles /></IconChip>}
            >
                {picked?.note ? <p className="tiny muted">{picked.note}</p> : null}
                {analyzeError ? (
                    <EmptyState state="error" title="研判失败" description={analyzeError} />
                ) : analyzing ? (
                    <EmptyState state="loading" title="" description="正在研判当日榜单…" />
                ) : analysisItems.length === 0 ? (
                    <EmptyState state="empty" title="暂无可研判的榜单，先拉取一次榜单" />
                ) : (
                    <div className="stack">
                        {analysisItems.map(item => (
                            <div key={`${item.trade_date}-${item.symbol}`} className="panel-row">
                                <div>
                                    <div className="panel-row-title">
                                        {item.symbol} {item.name || '—'}{' '}
                                        <Badge tone="teal" style={{ fontSize: 11 }}>
                                            评分 {formatNumber(item.score)}
                                        </Badge>
                                    </div>
                                    <div className="panel-row-desc">
                                        {(item.reasons ?? []).join('；') || '—'}
                                    </div>
                                </div>
                                <span className={`num ${quoteClass(item.detail?.net_amt)}`}>
                                    {formatAmount(item.detail?.net_amt)}
                                </span>
                            </div>
                        ))}
                    </div>
                )}
                {youziTracking.length > 0 && (
                    <FootNote className="mt-8">
                        游资席位：
                        {youziTracking.map(row => row.alias || row.seat).join('、')}
                    </FootNote>
                )}
            </Drawer>

            {message && <p className="tiny muted mt-8">{message}</p>}
        </div>
    )
}
