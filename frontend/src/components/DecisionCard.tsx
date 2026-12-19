import { useState } from 'react'
import { TrendingUp, TrendingDown, Target, Shield, ChevronDown, ChevronUp, Info } from 'lucide-react'
import ReactMarkdown from 'react-markdown'
import remarkGfm from 'remark-gfm'
import type { AnalysisReport } from '@/types'
import { sanitizeReportMarkdown } from '@/utils/reportText'
import IconChip from '@/components/ui/IconChip'

interface DecisionCardProps {
    symbol: string
    name?: string
    decision?: 'buy' | 'sell' | 'hold' | 'add' | 'reduce' | 'watch'
    direction?: string
    confidence?: number
    targetPrice?: number
    targetChange?: number
    stopLoss?: number
    stopLossChange?: number
    reasoning?: string
    riskLevel?: 'low' | 'medium' | 'high'
    report?: AnalysisReport
    /** 点决策标签直达实盘交易；不传时标签与改动前完全一致，只是不可点 */
    onTradeClick?: () => void
    /** 不可点原因：挂到同一个标签 div 的 title 上，并加禁用态 class（不覆盖原配色） */
    tradeDisabledReason?: string
}

const decisionConfig: Record<string, { label: string; color: string; icon: typeof TrendingUp }> = {
    buy: { label: '买入', color: 'bg-red-100 dark:bg-red-500/20 text-red-700 dark:text-red-400 border-red-200 dark:border-red-500/30', icon: TrendingUp },
    sell: { label: '卖出', color: 'bg-green-100 dark:bg-green-500/20 text-green-700 dark:text-green-400 border-green-200 dark:border-green-500/30', icon: TrendingDown },
    hold: { label: '持有', color: 'bg-blue-100 dark:bg-blue-500/20 text-blue-700 dark:text-blue-400 border-blue-200 dark:border-blue-500/30', icon: Shield },
    add: { label: '增持', color: 'bg-red-100 dark:bg-red-500/20 text-red-700 dark:text-red-400 border-red-200 dark:border-red-500/30', icon: TrendingUp },
    reduce: { label: '减持', color: 'bg-orange-100 dark:bg-orange-500/20 text-orange-700 dark:text-orange-400 border-orange-200 dark:border-orange-500/30', icon: TrendingDown },
    watch: { label: '观望', color: 'bg-[color:var(--bg-surface-3)] text-[color:var(--slate-700)] dark:text-[color:var(--slate-400)] border-[color:var(--slate-200)] dark:border-[color:var(--slate-600)]', icon: Info },
}

/** 形参按语义分组（标的 / 价位 / 结论），不占一屏标识符行。 */
export default function DecisionCard({
    symbol, name = symbol, decision: propDecision, direction, confidence,
    targetPrice, targetChange, stopLoss, stopLossChange,
    reasoning, riskLevel, report, onTradeClick, tradeDisabledReason,
}: DecisionCardProps) {
    const [expanded, setExpanded] = useState(false)

    const parseDecision = (text?: string): 'buy' | 'sell' | 'hold' | 'add' | 'reduce' | 'watch' | undefined => {
        if (!text) return propDecision
        const lower = text.toLowerCase()
        if (lower.includes('sell') || lower.includes('卖出')) return 'sell'
        if (lower.includes('reduce') || lower.includes('减持')) return 'reduce'
        if (lower.includes('watch') || lower.includes('观望')) return 'watch'
        if (lower.includes('hold') || lower.includes('持有')) return 'hold'
        if (lower.includes('add') || lower.includes('增持')) return 'add'
        if (lower.includes('buy') || lower.includes('买入')) return 'buy'
        return undefined
    }

    const decision = propDecision || parseDecision(report?.decision || report?.final_trade_decision)
    const config = decision ? (decisionConfig[decision] || decisionConfig.hold) : null
    const DecisionIcon = config?.icon

    const riskLabels: Record<string, string> = { low: '低', medium: '中等', high: '高' }
    const riskColors: Record<string, string> = {
        low: 'text-green-600 dark:text-green-400',
        medium: 'text-yellow-600 dark:text-yellow-400',
        high: 'text-red-600 dark:text-red-400',
    }

    return (
        <div className="card overflow-hidden">
            {/* 头部 */}
            <div className="flex items-center justify-between mb-4">
                <div className="flex items-center gap-3">
                    <IconChip tone="rose" style={{ width: 40, height: 40 }}>
                        <TrendingUp />
                    </IconChip>
                    <div>
                        <h3 className="font-semibold text-[color:var(--text-primary)]">{name}</h3>
                        <p className="small muted">{symbol}</p>
                        {direction && (
                            <p className="tiny muted mt-0.5">方向：{direction}</p>
                        )}
                    </div>
                </div>
                {config && DecisionIcon ? (
                    <div
                        className={`px-4 py-2 rounded-full border font-medium flex items-center gap-1.5 ${config.color}${tradeDisabledReason ? ' cursor-not-allowed' : ''}`}
                        onClick={tradeDisabledReason ? undefined : onTradeClick}
                        title={tradeDisabledReason}
                    >
                        <DecisionIcon className="w-4 h-4" />
                        {config.label}
                    </div>
                ) : (
                    <div className="px-4 py-2 rounded-full border font-medium muted border-[color:var(--border-color)]">
                        等待裁决
                    </div>
                )}
            </div>

            {/* 置信度 */}
            {confidence != null && (
                <div className="mb-4">
                    <div className="flex items-center justify-between mb-2">
                        <span className="small muted">置信度</span>
                        <span className="small font-medium text-[color:var(--text-primary)]">{confidence}%</span>
                    </div>
                    <div className="h-2 bg-[color:var(--slate-200)] dark:bg-[color:var(--slate-700)] rounded-full overflow-hidden">
                        <div
                            className="h-full bg-gradient-to-r from-blue-500 to-cyan-400 rounded-full transition-all duration-1000"
                            style={{ width: `${confidence}%` }}
                        />
                    </div>
                </div>
            )}

            {/* 目标价和止损价 */}
            <div className="grid grid-cols-2 gap-3 mb-4">
                <div className="p-3 rounded-xl bg-red-50 dark:bg-red-500/10 border border-red-100 dark:border-red-500/20">
                    <div className="flex items-center gap-1.5 mb-1">
                        <Target className="w-4 h-4 text-red-600 dark:text-red-400" />
                        <span className="tiny muted">目标价</span>
                    </div>
                    <p className="text-xl font-bold text-red-600 dark:text-red-400">
                        {targetPrice != null ? `¥${targetPrice}` : '--'}
                    </p>
                    {targetChange != null && (
                        <p className="small text-red-600 dark:text-red-400">
                            {targetChange >= 0 ? '+' : ''}{targetChange.toFixed(1)}%
                        </p>
                    )}
                </div>
                <div className="p-3 rounded-xl bg-green-50 dark:bg-green-500/10 border border-green-100 dark:border-green-500/20">
                    <div className="flex items-center gap-1.5 mb-1">
                        <Shield className="w-4 h-4 text-green-600 dark:text-green-400" />
                        <span className="tiny muted">止损价</span>
                    </div>
                    <p className="text-xl font-bold text-green-600 dark:text-green-400">
                        {stopLoss != null ? `¥${stopLoss}` : '--'}
                    </p>
                    {stopLossChange != null && (
                        <p className="small text-green-600 dark:text-green-400">
                            {stopLossChange >= 0 ? '+' : ''}{stopLossChange.toFixed(1)}%
                        </p>
                    )}
                </div>
            </div>

            {/* 展开详情 */}
            {expanded && (reasoning || riskLevel) && (
                <div className="mb-4 p-3 rounded-lg bg-[color:var(--bg-surface-2)] space-y-2">
                    {reasoning && (
                        <div>
                            <span className="small muted">核心逻辑</span>
                            <div className="mt-1 prose prose-sm dark:prose-invert max-w-none text-[color:var(--text-primary)]">
                                <ReactMarkdown remarkPlugins={[remarkGfm]}>
                                    {sanitizeReportMarkdown(reasoning)}
                                </ReactMarkdown>
                            </div>
                        </div>
                    )}
                    {riskLevel && (
                        <div className="flex justify-between">
                            <span className="small muted">风险等级</span>
                            <span className={`small font-medium ${riskColors[riskLevel]}`}>{riskLabels[riskLevel]}</span>
                        </div>
                    )}
                </div>
            )}

            {/* 操作按钮 */}
            <div className="flex flex-wrap gap-2">
                {(reasoning || riskLevel) && (
                    <button
                        onClick={() => setExpanded(!expanded)}
                        className="flex items-center gap-1 px-3 py-1.5 small rounded-lg bg-[color:var(--bg-surface-3)] muted hover:bg-[color:var(--slate-200)] dark:hover:bg-[color:var(--slate-700)] transition-colors"
                    >
                        {expanded ? <ChevronUp className="w-4 h-4" /> : <ChevronDown className="w-4 h-4" />}
                        {expanded ? '收起' : '详情'}
                    </button>
                )}
            </div>
        </div>
    )
}
