import { FileText, Download, ChevronDown, ChevronRight, Loader2, MousePointerClick } from 'lucide-react'
import { useState, useEffect } from 'react'
import ReactMarkdown from 'react-markdown'
import remarkGfm from 'remark-gfm'
import { useAnalysisStore } from '@/stores/analysisStore'
import type { ReportDetail } from '@/types'
import { sanitizeReportMarkdown } from '@/utils/reportText'
import IconChip from '@/components/ui/IconChip'

export const REPORT_SECTIONS = [
    { key: 'market_report', title: '市场分析报告', team: '分析团队' },
    { key: 'sentiment_report', title: '舆情分析报告', team: '分析团队' },
    { key: 'news_report', title: '新闻分析报告', team: '分析团队' },
    { key: 'fundamentals_report', title: '基本面分析报告', team: '分析团队' },
    { key: 'macro_report', title: '宏观板块报告', team: '分析团队' },
    { key: 'smart_money_report', title: '主力资金报告', team: '分析团队' },
    { key: 'volume_price_report', title: '量价分析报告', team: '分析团队' },
    // 博弈论报告：展示名沿用仓库既有称谓「博弈裁判」（阶段名，见 skills/tradingagents-analysis/SKILL.md
    // 第 2 阶段与 api/announcements.json 的 Agent 名），后端与前端都没有为该字段另起中文名
    { key: 'game_theory_report', title: '博弈裁判报告', team: '博弈裁判' },
    { key: 'investment_plan', title: '研究团队决策', team: '研究团队' },
    { key: 'trader_investment_plan', title: '交易团队计划', team: '交易团队' },
    { key: 'final_trade_decision', title: '最终交易决策', team: '组合管理' },
]

const REPORT_DISCLAIMER =
    '> 免责声明：以下内容由模型基于公开数据、历史信息与预设规则自动生成，仅供研究参考，不构成任何投资建议、收益承诺或实际交易指令。'

/** 免责声明 amber 框：文案与样式只此一份，报告详情页与智能分析页共用 */
export function ReportDisclaimer() {
    return (
        <div className="rounded-2xl border border-amber-200/80 bg-amber-50/80 px-4 py-3 tiny leading-6 text-amber-800 dark:border-amber-500/20 dark:bg-amber-500/10 dark:text-amber-200">
            <ReactMarkdown remarkPlugins={[remarkGfm]}>{REPORT_DISCLAIMER}</ReactMarkdown>
        </div>
    )
}

const MD_COMPONENTS = {
    table: ({ children }: { children?: React.ReactNode }) => (
        <table className="w-full border-collapse border border-[color:var(--slate-300)] dark:border-[color:var(--slate-600)] my-4">{children}</table>
    ),
    thead: ({ children }: { children?: React.ReactNode }) => (
        <thead className="bg-[color:var(--bg-surface-3)]">{children}</thead>
    ),
    th: ({ children }: { children?: React.ReactNode }) => (
        <th className="border border-[color:var(--slate-300)] dark:border-[color:var(--slate-600)] px-3 py-2 text-left font-semibold text-[color:var(--text-primary)]">{children}</th>
    ),
    td: ({ children }: { children?: React.ReactNode }) => (
        <td className="border border-[color:var(--slate-300)] dark:border-[color:var(--slate-600)] px-3 py-2 muted">{children}</td>
    ),
    tr: ({ children }: { children?: React.ReactNode }) => (
        <tr className="even:bg-[color:var(--bg-surface-2)]">{children}</tr>
    ),
}

interface ReportViewerProps {
    /** 传入后进入分析报告模式，不读取 store */
    reportData?: ReportDetail
    /** 当前选中章节（实时模式：点哪个智能体就显示哪个） */
    activeSection?: string
    /** 是否在页尾渲染免责声明；由页面自行放置免责声明时关掉，默认保持原有行为 */
    showDisclaimer?: boolean
}

export default function ReportViewer({ reportData, activeSection, showDisclaimer = true }: ReportViewerProps = {}) {
    const { report, streamingSections, isAnalyzing } = useAnalysisStore()
    const [expandedSections, setExpandedSections] = useState<string[]>([])
    const isHistorical = !!reportData

    const getSectionContent = (key: string): string => {
        if (isHistorical) {
            return sanitizeReportMarkdown((reportData?.[key as keyof ReportDetail] as string | undefined) || '')
        }
        const s = streamingSections[key]
        return sanitizeReportMarkdown(s?.displayed || (report?.[key as keyof typeof report] as string | undefined) || '')
    }

    const getSectionState = (key: string) => {
        if (isHistorical) return { isStreaming: false, isComplete: true }
        const s = streamingSections[key]
        return {
            isStreaming: s?.isTyping || false,
            isComplete: s?.isComplete || !!(report?.[key as keyof typeof report]),
        }
    }

    // 是否真有任何章节正文：只看 REPORT_SECTIONS 里的章节字段（report 上的 symbol / trade_date
    // 等元数据不算正文），判据与 Analysis.tsx 的自动选中一致——都按正文去掉空白后非空。
    // 空态文案、导出按钮、等待提示都读这一个判据，同一屏不会再出现两种口径
    const hasSectionContent = REPORT_SECTIONS.some(s => getSectionContent(s.key).trim().length > 0)

    // 未选中章节时，卡头提示与空态正文共用同一份文案：
    // 有正文才引导去点智能体卡片，确实没有正文时两处都只陈述事实
    const emptyHint = hasSectionContent ? '点击上方智能体卡片查看完整报告' : '本次分析暂无报告正文'

    // ── Historical mode: auto-expand first 2 sections with content ────────────
    useEffect(() => {
        if (!isHistorical) return
        const withContent = REPORT_SECTIONS
            .filter(s => sanitizeReportMarkdown((reportData?.[s.key as keyof ReportDetail] as string | undefined) || '').trim().length > 0)
            .map(s => s.key)
        setExpandedSections(withContent.slice(0, 2))
    }, [isHistorical, reportData])

    // Historical mode: accordion toggle
    const toggleSection = (key: string) =>
        setExpandedSections(prev => prev.includes(key) ? prev.filter(k => k !== key) : [...prev, key])

    // 导出与界面显示共用 getSectionContent 这一份取数口径（已 sanitize），判空同样走 trim：
    // 只含机器标记的章节在界面上不显示，导出里也不能变成空节
    const handleExport = () => {
        if (!isHistorical && !report) return
        const text = REPORT_SECTIONS
            .map(section => ({ title: section.title, content: getSectionContent(section.key).trim() }))
            .filter(section => section.content.length > 0)
            .map(section => `## ${section.title}\n\n${section.content}`)
            .join('\n\n---\n\n') + `\n\n---\n\n${REPORT_DISCLAIMER}\n`
        const blob = new Blob([text], { type: 'text/markdown' })
        const url = URL.createObjectURL(blob)
        const a = document.createElement('a')
        a.href = url
        a.download = `analysis-${isHistorical ? reportData?.symbol : report?.symbol || 'report'}.md`
        document.body.appendChild(a)
        a.click()
        document.body.removeChild(a)
        URL.revokeObjectURL(url)
    }

    // ── Historical mode: full accordion ──────────────────────────────────────
    if (isHistorical) {
        if (!hasSectionContent) {
            return (
                <div className="flex items-center justify-center py-12">
                    <div className="text-center">
                        <FileText className="w-12 h-12 text-[color:var(--slate-300)] dark:text-[color:var(--slate-600)] mx-auto mb-4" />
                        <p className="muted">暂无分析报告</p>
                    </div>
                </div>
            )
        }
        return (
            <div className="space-y-2">
                <div className="card-head">
                    <h2 className="card-title">
                        <IconChip tone="blue"><FileText /></IconChip>
                        分析报告
                    </h2>
                    <button onClick={handleExport} className="btn btn-secondary btn-sm">
                        <Download className="w-4 h-4" />
                        导出
                    </button>
                </div>
                <div className="space-y-3">
                    {REPORT_SECTIONS.map((section) => {
                        const content = getSectionContent(section.key)
                        if (!content.trim()) return null
                        const isExpanded = expandedSections.includes(section.key)
                        return (
                            <div key={section.key} className="border border-[color:var(--border-color)] rounded-2xl overflow-hidden bg-white dark:bg-[color:var(--slate-900)]/40">
                                <button
                                    onClick={() => toggleSection(section.key)}
                                    className="w-full flex items-center justify-between p-4 bg-[color:var(--bg-surface-2)] hover:bg-[color:var(--bg-surface-3)] transition-colors"
                                >
                                    <div className="flex items-center gap-2">
                                        {isExpanded ? <ChevronDown className="w-4 h-4 muted" /> : <ChevronRight className="w-4 h-4 muted" />}
                                        <span className="font-medium text-[color:var(--text-primary)]">{section.title}</span>
                                        <span className="tiny muted">{section.team}</span>
                                    </div>
                                    <span className="tiny text-green-500">✓</span>
                                </button>
                                {isExpanded && (
                                    <div className="p-5 bg-[color:var(--bg-card)]">
                                        <div className="prose dark:prose-invert prose-sm md:prose-base max-w-none">
                                            <ReactMarkdown remarkPlugins={[remarkGfm]} components={MD_COMPONENTS}>{content}</ReactMarkdown>
                                        </div>
                                    </div>
                                )}
                            </div>
                        )
                    })}
                    {showDisclaimer && <ReportDisclaimer />}
                </div>
            </div>
        )
    }

    // ── Live mode: single-section viewer ─────────────────────────────────────
    const activeMeta = activeSection ? REPORT_SECTIONS.find(s => s.key === activeSection) : null
    const activeContent = activeSection ? getSectionContent(activeSection) : ''
    // sanitizeReportMarkdown 只做替换不去空白，只含机器标记的正文 sanitize 后仍是空白字符：
    // 正文与免责声明都读这个 trim 过的判据，与 hasSectionContent 同口径
    const hasActiveContent = activeContent.trim().length > 0
    const { isStreaming: activeStreaming } = activeSection ? getSectionState(activeSection) : { isStreaming: false }

    return (
        <div
            data-testid="report-panel"
            className="card flex-1 flex flex-col min-h-0 ring-1 ring-[color:var(--slate-200)]/70 dark:ring-[color:var(--slate-800)] shadow-[0_16px_40px_rgba(15,23,42,0.06)] dark:shadow-none">
            {/* Header */}
            <div className="card-head">
                <h2 className="card-title">
                    <IconChip tone="blue"><FileText /></IconChip>
                    {activeMeta ? activeMeta.title : '分析报告'}
                </h2>
                <div className="flex items-center gap-2">
                    {isAnalyzing && (
                        <span className="badge-orange animate-pulse">生成中</span>
                    )}
                    {hasSectionContent && (
                        <button onClick={handleExport} className="btn btn-secondary btn-sm">
                            <Download className="w-4 h-4" />
                            导出全部
                        </button>
                    )}
                </div>
            </div>
            {activeMeta ? (
                <p data-testid="report-header-hint" className="tiny muted">
                    {activeMeta.team} · 点击其他智能体切换报告
                </p>
            ) : (
                <p data-testid="report-header-hint" className="tiny muted">
                    {emptyHint}
                </p>
            )}

            {/* Body */}
            <div className="flex-1 overflow-y-auto min-h-0">
                {!activeMeta ? (
                    /* Empty state */
                    <div className="flex flex-col items-center justify-center py-16 gap-3">
                        {hasSectionContent ? (
                            <MousePointerClick className="w-10 h-10 text-[color:var(--slate-300)] dark:text-[color:var(--slate-600)]" />
                        ) : (
                            <FileText className="w-10 h-10 text-[color:var(--slate-300)] dark:text-[color:var(--slate-600)]" />
                        )}
                        <p data-testid="report-empty-hint" className="small font-medium muted">
                            {emptyHint}
                        </p>
                        {isAnalyzing && !hasSectionContent && (
                            <div className="flex items-center gap-1.5 mt-1 tiny muted">
                                <Loader2 className="w-3 h-3 animate-spin" />
                                等待首个章节输出...
                            </div>
                        )}
                    </div>
                ) : (
                    /* Single section content */
                    <div className="space-y-4">
                        <div className="border border-[color:var(--border-color)] rounded-2xl overflow-hidden bg-white dark:bg-[color:var(--slate-900)]/40">
                            <div className="p-5 bg-[color:var(--bg-card)]">
                                {hasActiveContent ? (
                                    <div className="prose dark:prose-invert prose-sm md:prose-base max-w-none">
                                        <ReactMarkdown remarkPlugins={[remarkGfm]} components={MD_COMPONENTS}>
                                            {activeContent}
                                        </ReactMarkdown>
                                        {activeStreaming && (
                                            <span className="inline-block w-2 h-4 bg-blue-500 animate-pulse ml-1" />
                                        )}
                                    </div>
                                ) : (
                                    <div className="flex items-center justify-center py-10 muted">
                                        <Loader2 className="w-4 h-4 animate-spin mr-2" />
                                        正在生成报告...
                                    </div>
                                )}
                            </div>
                        </div>

                        {showDisclaimer && hasActiveContent && <ReportDisclaimer />}
                    </div>
                )}
            </div>
        </div>
    )
}
