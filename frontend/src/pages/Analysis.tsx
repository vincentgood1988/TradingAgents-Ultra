import { useEffect, useRef, useState } from 'react'
import { useNavigate, useSearchParams } from 'react-router-dom'
import { RefreshCw, Telescope } from 'lucide-react'
import { api } from '@/services/api'
import Badge, { type BadgeTone } from '@/components/ui/Badge'
import Btn from '@/components/ui/Btn'
import Card from '@/components/ui/Card'
import IconChip from '@/components/ui/IconChip'
import type { AnalysisReport, WatchlistItem } from '@/types'
import AgentCollaboration from '@/components/AgentCollaboration'
import DebateDrawer from '@/components/DebateDrawer'
import ReportViewer, { REPORT_SECTIONS } from '@/components/ReportViewer'
import ChatCopilotPanel from '@/components/ChatCopilotPanel'
import KlinePanel from '@/components/KlinePanel'
import DecisionCard from '@/components/DecisionCard'
import RiskRadar from '@/components/RiskRadar'
import KeyMetrics from '@/components/KeyMetrics'
import { useAnalysisStore } from '@/stores/analysisStore'
import { useFusionPrefs } from '@/hooks/useFusionPrefs'
import { FUSION_PREF_KEYS } from '@/services/fusionPrefs'
import { sanitizeReportMarkdown } from '@/utils/reportText'

// 决策动作 → 设计系统徽标色系（A 股口径：买入/增持=rose，卖出=emerald，减持=amber，持有=blue，观望=slate）
const DECISION_TONE: Record<string, BadgeTone> = {
    buy: 'rose',
    add: 'rose',
    sell: 'emerald',
    reduce: 'amber',
    hold: 'blue',
    watch: 'slate',
}

function mapDecision(decision?: string): 'buy' | 'sell' | 'hold' | 'add' | 'reduce' | 'watch' | undefined {
    if (!decision) return undefined
    const d = decision.toUpperCase()
    if (d.includes('SELL') || d.includes('卖出')) return 'sell'
    if (d.includes('REDUCE') || d.includes('减持')) return 'reduce'
    if (d.includes('WATCH') || d.includes('观望')) return 'watch'
    if (d.includes('HOLD') || d.includes('持有')) return 'hold'
    if (d.includes('ADD') || d.includes('增持')) return 'add'
    if (d.includes('BUY') || d.includes('买入')) return 'buy'
    return undefined
}

function extractConfidence(text?: string): number | undefined {
    if (!text) return undefined
    const m = text.match(/置信度[:：]\s*(\d+)%/i) ?? text.match(/confidence[:：]\s*(\d+)%/i)
    if (m) {
        const v = parseInt(m[1])
        return v >= 0 && v <= 100 ? v : undefined
    }
    return undefined
}

function extractPrice(text: string | undefined, type: 'target' | 'stop'): number | undefined {
    if (!text) return undefined
    const patterns = type === 'target'
        ? [/目标价[:：]\s*[¥$]?\s*([\d.]+)/, /目标价格[:：]\s*[¥$]?\s*([\d.]+)/, /target[:：]\s*[¥$]?\s*([\d.]+)/i]
        : [/止损价[:：]\s*[¥$]?\s*([\d.]+)/, /止损价格[:：]\s*[¥$]?\s*([\d.]+)/, /stop[-\s_]?loss[:：]\s*[¥$]?\s*([\d.]+)/i]
    for (const p of patterns) {
        const m = text.match(p)
        if (m) return parseFloat(m[1])
    }
    return undefined
}

const DEFAULT_ANALYSIS_SYMBOL = '000001.SH'

export default function Analysis() {
    const [searchParams] = useSearchParams()
    const querySymbol = (searchParams.get('symbol') || '').trim().toUpperCase()
    // 用户在本页明确选中的标的（自选按钮 / K 线切换 / 分析识别）。
    // 连同挑选时的 URL 上下文一起记：深链换成别的标的时，以新的深链为准，不被旧选择压住。
    const [picked, setPicked] = useState<{ symbol: string; forQuery: string } | null>(null)
    const pickedSymbol = picked && picked.forQuery === querySymbol ? picked.symbol : null
    const [activeSection, setActiveSection] = useState<string | undefined>()
    const [debateDrawer, setDebateDrawer] = useState<'research' | 'risk' | null>(null)
    const [watchlist, setWatchlist] = useState<WatchlistItem[]>([])
    const [chatKey, setChatKey] = useState(0)
    const [rerunSeed, setRerunSeed] = useState('')
    const reportRef = useRef<HTMLDivElement | null>(null)
    const navigate = useNavigate()
    const {
        report,
        currentSymbol,
        setCurrentSymbol,
        jobConfidence,
        jobTargetPrice,
        jobStopLoss,
        riskItems,
        keyMetrics,
        agents,
        isAnalyzing,
        streamingSections,
    } = useAnalysisStore()
    const { effectiveOn } = useFusionPrefs()
    // 实盘交易入口只看现有开关的合并生效值：读不到按未启用处理，不在前端重算两层
    const tradingEnabled = effectiveOn(FUSION_PREF_KEYS.trading)

    // 自动补选标记：本轮是否已由用户接管选择。用户点卡片（含取消选中）与自动补选都会置位，
    // 置位后正文再流式到达也不会把用户取消掉的选择重新选上
    const autoPickedRef = useRef(false)

    // activeSymbol 跟着「当前选中标的」走：本页选过的 → URL 深链 → 页面当前那份报告的标的
    // → 自选里选中的那只（上一轮标的就是自选里的就取它，否则取自选首个）
    // → store 上一轮标的 → 默认指数。不再固定 000001.SH；默认值只在上面这些来源都为空时才用。
    // 报告排在自选前面：页面正在显示的就是这份（持久化恢复的）报告，K 线/决策卡跟它一致才不会错位。
    // store 里的当前标的若还是初始占位值就不算「来源」，这时才回退到自选首个；
    // 已经是真实标的（哪怕不在自选里）就压过自选首个，避免新一轮 reset 到 job.created
    // 之间把 K 线瞬移到一只无关股票上。
    const watchlistSymbol = watchlist.find(item => item.symbol === currentSymbol)?.symbol
        ?? (currentSymbol === DEFAULT_ANALYSIS_SYMBOL ? watchlist[0]?.symbol : undefined)
    const activeSymbol = pickedSymbol || querySymbol || report?.symbol
        || watchlistSymbol || currentSymbol || DEFAULT_ANALYSIS_SYMBOL
    // 决策卡片标题：报告里的名字 → 自选里同代码的名字 → 代码本身，最后一级保住不留空白
    const activeName = report?.name
        || watchlist.find(item => item.symbol === activeSymbol)?.name
        || activeSymbol

    // 所有「用户选了某只标的」的入口都走这里
    const pickSymbol = (symbol: string) => {
        if (!symbol) return
        setPicked({ symbol, forQuery: querySymbol })
    }

    // 报告区定位：只滚动，不动选择
    const scrollToReport = () => {
        reportRef.current?.scrollIntoView({ behavior: 'smooth', block: 'start' })
    }

    // 用户明确点了某个章节（智能体卡片、对话里的报告卡）：记为本轮已接管，之后不再自动补选
    const handleSelectSection = (section?: string) => {
        autoPickedRef.current = true
        setActiveSection(section)
        scrollToReport()
    }

    // 「查看报告」按钮不带章节：不置位、也不清空选择，交给自动补选挑第一个有正文的章节。
    // 带章节时（对话里的报告卡）按显式点击处理
    const handleShowReport = (section?: string) => {
        if (section) {
            handleSelectSection(section)
            return
        }
        scrollToReport()
    }

    const initialChatInput = rerunSeed || (querySymbol ? `分析 ${querySymbol} 今日走势` : undefined)

    useEffect(() => {
        let alive = true
        api.getWatchlist()
            .then(res => {
                if (alive) setWatchlist(res.items ?? [])
            })
            .catch(() => {
                if (alive) setWatchlist([])
            })
        return () => {
            alive = false
        }
    }, [])

    const agentTotal = agents.length || 15
    const completedCount = agents.filter(agent => agent.status === 'completed').length
    const decisionLabel = mapDecision(report?.decision)
    // 卡片在没有 decision 时会自己从 final_trade_decision 里解析方向；接线跟着同一份方向走，
    // 否则会出现「标签显示卖出、点了却没反应」的死标签
    const cardDecision = decisionLabel ?? mapDecision(report?.final_trade_decision)
    // 只有买入/卖出两个方向能直达下单；持有/观望按中性处理，标签留在原位但不可点
    const tradeableDecision = cardDecision === 'buy' || cardDecision === 'sell'
    const neutralDecision = cardDecision === 'hold' || cardDecision === 'watch'

    // 报告数据被清空（开新一轮分析、退出登录）时，一并清掉上一轮的选中与自动补选标记，
    // 这样新一轮的正文一到位就能重新默认选中
    const hasReportData = !!report || Object.keys(streamingSections).length > 0
    useEffect(() => {
        if (hasReportData) return
        setActiveSection(undefined)
        autoPickedRef.current = false
        // 只清章节选择：分析标的是 picked，跨轮保留（新一轮的 job.created 会把它改成本轮标的）
    }, [hasReportData])

    // 报告正文一到位就默认选中第一个有内容的章节，用户点智能体卡片时照旧覆盖。
    // 每轮只自动补选一次：用户点过卡片（哪怕点成取消选中）后不回填。
    useEffect(() => {
        if (!hasReportData || activeSection || autoPickedRef.current) return
        const firstWithContent = REPORT_SECTIONS.find(section => {
            const streamed = streamingSections[section.key]?.displayed
            const finished = report?.[section.key as keyof AnalysisReport]
            // 与 ReportViewer 取同一份正文（流式优先、其次落库），并同样剥掉机器标记后再判空
            return sanitizeReportMarkdown(streamed || (typeof finished === 'string' ? finished : '')).trim().length > 0
        })
        if (!firstWithContent) return
        autoPickedRef.current = true
        setActiveSection(firstWithContent.key)
    }, [report, streamingSections, activeSection, hasReportData])

    const finalDecision = report?.final_trade_decision
    const confidence = jobConfidence ?? extractConfidence(finalDecision)
    const targetPrice = jobTargetPrice ?? extractPrice(finalDecision, 'target')
    const stopLoss = jobStopLoss ?? extractPrice(finalDecision, 'stop')

    return (
        <div>
            <div className="page-head">
                <div className="page-head-row">
                    <div>
                        <h1>智能分析</h1>
                        <p>从对话、K线、Agent 协作工作流，到风险雷达、关键指标与报告全文，一个页面看完一次完整分析。</p>
                    </div>
                    <div className="row">
                        <Badge tone={isAnalyzing ? 'blue' : 'emerald'}>
                            {isAnalyzing ? '分析中' : '分析完成'} · {completedCount}/{agentTotal} 节点
                        </Badge>
                        {decisionLabel && <Badge tone={DECISION_TONE[decisionLabel] ?? 'slate'}>{decisionLabel}</Badge>}
                        <Btn
                            variant="secondary"
                            size="sm"
                            disabled={isAnalyzing}
                            onClick={() => {
                                setRerunSeed(`分析 ${activeSymbol} 今日走势`)
                                setChatKey(current => current + 1)
                            }}
                        >
                            <RefreshCw className="h-3.5 w-3.5" />
                            重新分析
                        </Btn>
                    </div>
                </div>
            </div>

            <Card className="mt-12" style={{ padding: '10px 16px' }}>
                <div className="row">
                    <span className="tiny muted">自选标的</span>
                    {watchlist.slice(0, 8).map(item => (
                        <button
                            key={item.symbol}
                            type="button"
                            className={item.symbol === activeSymbol ? 'seg-item active' : 'seg-item'}
                            onClick={() => {
                                pickSymbol(item.symbol)
                                setCurrentSymbol(item.symbol)
                            }}
                        >
                            {item.name}
                            <span className="tiny muted mono" style={{ marginLeft: 6 }}>{item.symbol}</span>
                        </button>
                    ))}
                    {watchlist.length === 0 && (
                        <span className="tiny muted">自选列表为空，可先去「自选 &amp; 定时分析」添加标的</span>
                    )}
                   
                </div>
            </Card>

            <div className="analysis-grid mt-16">
                <div className="analysis-left">
                    <div className="chat-panel">
                        <ChatCopilotPanel
                            key={chatKey}
                            onSymbolDetected={(symbol) => {
                                pickSymbol(symbol)
                                setCurrentSymbol(symbol)
                            }}
                            onShowReport={handleShowReport}
                            initialInput={initialChatInput}
                            autoSubmit={Boolean(rerunSeed)}
                        />
                    </div>
                </div>

                <div className="stack">
                    <div className="kline-panel">
                        <KlinePanel
                            symbol={activeSymbol}
                            onSymbolChange={(symbol) => {
                                pickSymbol(symbol)
                                setCurrentSymbol(symbol)
                            }}
                        />
                    </div>

                    <Card
                        title="深入分析"
                        icon={<IconChip tone="violet"><Telescope className="h-3.5 w-3.5" /></IconChip>}
                        hint="从当前结论继续下钻"
                    >
                        <div className="grid-4">
                            {/* 设计稿 01-智能分析「深入分析」四块：标题 → 说明 → 「打开 →」竖排，打开落在每块最下方 */}
                            <button
                                type="button"
                                className="panel-row text-left"
                                style={{ display: 'block' }}
                                onClick={() => navigate('/longhubang')}
                            >
                                <span className="panel-row-title block">龙虎榜</span>
                                <span className="panel-row-desc block">活跃席位与净买入排行</span>
                                <span className="page-card-link block mt-8">打开 →</span>
                            </button>
                            <button
                                type="button"
                                className="panel-row text-left"
                                style={{ display: 'block' }}
                                onClick={() => navigate('/sector')}
                            >
                                <span className="panel-row-title block">板块轮动</span>
                                <span className="panel-row-desc block">板块热力、轮动趋势与资金流向</span>
                                <span className="page-card-link block mt-8">打开 →</span>
                            </button>
                            <button
                                type="button"
                                className="panel-row text-left"
                                style={{ display: 'block' }}
                                onClick={() => navigate('/macro')}
                            >
                                <span className="panel-row-title block">宏观周期</span>
                                <span className="panel-row-desc block">周期阶段定位与宏观指标跟踪</span>
                                <span className="page-card-link block mt-8">打开 →</span>
                            </button>
                            <button
                                type="button"
                                className="panel-row text-left"
                                style={{ display: 'block' }}
                                onClick={() => navigate('/news-flow')}
                            >
                                <span className="panel-row-title block">新闻流量</span>
                                <span className="panel-row-desc block">平台权重、新闻流与情绪热度</span>
                                <span className="page-card-link block mt-8">打开 →</span>
                            </button>
                        </div>
                    </Card>

                    <AgentCollaboration onSelectSection={handleSelectSection} onOpenDebate={setDebateDrawer} selectedSection={activeSection} />

                    <div className="grid-3">
                        <DecisionCard
                            symbol={activeSymbol}
                            name={activeName}
                            report={report || undefined}
                            decision={mapDecision(report?.decision)}
                            direction={report?.direction}
                            confidence={confidence}
                            targetPrice={targetPrice}
                            stopLoss={stopLoss}
                            reasoning={finalDecision?.slice(0, 300)}
                            onTradeClick={tradingEnabled && tradeableDecision
                                ? () => navigate('/trading?symbol=' + activeSymbol)
                                : undefined}
                            tradeDisabledReason={!tradingEnabled
                                ? '实盘交易未启用'
                                : neutralDecision ? '中性结论不提供交易入口' : undefined}
                        />
                        <RiskRadar items={riskItems} />
                        <KeyMetrics items={keyMetrics} />
                    </div>

                    <div ref={reportRef}>
                        <ReportViewer activeSection={activeSection} showDisclaimer={false} />
                    </div>
                </div>
            </div>

            <DebateDrawer debate={debateDrawer} onClose={() => setDebateDrawer(null)} />
        </div>
    )
}
