import { useMemo, useCallback, useEffect, useRef, memo } from 'react'
import {
    ReactFlow,
    Handle,
    Position,
    MarkerType,
    type Node,
    type Edge,
    type NodeProps,
    type NodeTypes,
    type ReactFlowInstance,
} from '@xyflow/react'
import '@xyflow/react/dist/style.css'
import { useAnalysisStore } from '@/stores/analysisStore'
import type { AgentStatus } from '@/types'
import {
    TrendingUp, MessageCircle, Newspaper, Calculator,
    BarChart2, DollarSign, ArrowBigUp, ArrowBigDown,
    Brain, Briefcase, Flame, Scale, Shield, CheckCircle2, Loader2, Layers,
    Activity,
} from 'lucide-react'
import Badge from '@/components/ui/Badge'
import IconChip, { type IconChipTone } from '@/components/ui/IconChip'
import { ReportDisclaimer } from '@/components/ReportViewer'
import { extractVerdict, type Verdict } from '@/utils/reportText'

// ── Agent 元数据 ──────────────────────────────────────────────────────────────

interface AgentMeta {
    name: string
    label: string
    goal: string
    section?: string
    debate?: 'research' | 'risk'
    Icon: React.FC<{ className?: string }>
    /** 设计稿 icon-chip 色系（.chip-<色系>）*/
    chipTone: IconChipTone
}

const META: AgentMeta[] = [
    { name: 'Market Analyst', label: '技术面', goal: '技术指标与价格形态分析', section: 'market_report', Icon: TrendingUp, chipTone: 'blue' },
    { name: 'Social Analyst', label: '舆情', goal: '舆论情绪与社交媒体分析', section: 'sentiment_report', Icon: MessageCircle, chipTone: 'fuchsia' },
    { name: 'News Analyst', label: '新闻', goal: '政策资讯与行业动态分析', section: 'news_report', Icon: Newspaper, chipTone: 'cyan' },
    { name: 'Fundamentals Analyst', label: '基本面', goal: '财务报表与估值分析', section: 'fundamentals_report', Icon: Calculator, chipTone: 'emerald' },
    { name: 'Macro Analyst', label: '宏观', goal: '板块轮动与政策驱动分析', section: 'macro_report', Icon: BarChart2, chipTone: 'violet' },
    { name: 'Smart Money Analyst', label: '主力资金', goal: '机构资金行为与龙虎榜', section: 'smart_money_report', Icon: DollarSign, chipTone: 'amber' },
    { name: 'Volume Price Analyst', label: '量价', goal: '成交量与价格形态分析', section: 'volume_price_report', Icon: Activity, chipTone: 'rose' },
    { name: 'Bull Researcher', label: '多头', goal: '评估投资价值与上行潜力', section: 'investment_plan', debate: 'research', Icon: ArrowBigUp, chipTone: 'emerald' },
    { name: 'Bear Researcher', label: '空头', goal: '评估下行风险与潜在危机', section: 'investment_plan', debate: 'research', Icon: ArrowBigDown, chipTone: 'rose' },
    { name: 'Research Manager', label: '研究总监', goal: '综合多空论据形成投资计划', section: 'investment_plan', debate: 'research', Icon: Brain, chipTone: 'indigo' },
    { name: 'Trader', label: '交易员', goal: '将研究结论转化为可执行指令', section: 'trader_investment_plan', Icon: Briefcase, chipTone: 'orange' },
    { name: 'Aggressive Analyst', label: '激进', goal: '高风险高收益策略约束', section: 'final_trade_decision', debate: 'risk', Icon: Flame, chipTone: 'red' },
    { name: 'Neutral Analyst', label: '中性', goal: '均衡风险收益策略约束', section: 'final_trade_decision', debate: 'risk', Icon: Scale, chipTone: 'slate' },
    { name: 'Conservative Analyst', label: '稳健', goal: '低风险保守策略约束', section: 'final_trade_decision', debate: 'risk', Icon: Shield, chipTone: 'amber' },
    { name: 'Portfolio Manager', label: '组合经理', goal: '综合裁决形成最终决策', section: 'final_trade_decision', debate: 'risk', Icon: CheckCircle2, chipTone: 'teal' },
]

const STATUS_LABEL: Record<AgentStatus, string> = {
    pending: '待命', in_progress: '分析中', completed: '完成', skipped: '跳过', error: '异常',
}

// 设计稿 .agent-node.is-<status>：只映射 design-system.css 里真实存在的三个状态类，
// skipped / error 在设计系统里没有对应节点态（设计稿的状态点另行着色），留空不发明新类名。
const STATUS_NODE_CLASS: Record<AgentStatus, string> = {
    pending: 'is-pending', in_progress: 'is-in_progress', completed: 'is-completed', skipped: '', error: '',
}

const STATUS_DOT_CLASS: Record<AgentStatus, string> = {
    pending: 'dot-pending', in_progress: 'dot-running', completed: 'dot-completed', skipped: 'dot-skipped', error: 'dot-error',
}

const STATUS_TEXT_CLASS: Record<AgentStatus, string> = {
    pending: 'agent-status-pending', in_progress: 'agent-status-in-progress', completed: 'agent-status-completed',
    skipped: 'agent-status-skipped', error: 'agent-status-error',
}

// 设计稿「方向标签」图例的固定顺序（配色统一由 VERDICT_COLORS 提供）
const VERDICT_LEGEND = ['看多', '偏多', '中性', '偏空', '看空', '谨慎']

const VERDICT_COLORS: Record<string, string> = {
    '看多': 'bg-rose-100 text-rose-700 dark:bg-rose-500/20 dark:text-rose-300',
    '偏多': 'bg-rose-100 text-rose-700 dark:bg-rose-500/20 dark:text-rose-300',
    '中性': 'bg-[color:var(--bg-surface-3)] muted',
    '偏空': 'bg-emerald-100 text-emerald-700 dark:bg-emerald-500/20 dark:text-emerald-300',
    '看空': 'bg-emerald-100 text-emerald-700 dark:bg-emerald-500/20 dark:text-emerald-300',
    '谨慎': 'bg-amber-100 text-amber-700 dark:bg-amber-500/20 dark:text-amber-300', // 向后兼容旧报告
    _default: 'bg-[color:var(--bg-surface-3)] muted',
}

// ── 流程图布局 ────────────────────────────────────────────────────────────────

export const NODE_POSITIONS: Record<string, { x: number; y: number }> = {
    // 左列：数据源分析师
    'Market Analyst':       { x: 0, y: 0 },
    'Social Analyst':       { x: 0, y: 105 },
    'News Analyst':         { x: 0, y: 210 },
    'Fundamentals Analyst': { x: 0, y: 315 },
    'Macro Analyst':        { x: 0, y: 420 },
    'Smart Money Analyst':  { x: 0, y: 525 },
    'Volume Price Analyst': { x: 0, y: 630 },
    // 研究团队（靠近左侧分析师）
    'Bull Researcher':      { x: 470, y: 80 },
    'Research Manager':     { x: 630, y: 240 },
    'Bear Researcher':      { x: 470, y: 400 },
    // 交易员
    'Trader':               { x: 890, y: 240 },
    // 风控团队
    'Aggressive Analyst':   { x: 1180, y: 80 },
    'Neutral Analyst':      { x: 1180, y: 240 },
    'Conservative Analyst': { x: 1180, y: 400 },
    // 组合经理
    'Portfolio Manager':    { x: 1470, y: 240 },
}

// 需要额外 handle 的节点（用于辩论连线）
const BOTTOM_HANDLE_NODES = new Set(['Bull Researcher'])
const TOP_HANDLE_NODES = new Set(['Bear Researcher'])

// 边定义
interface EdgeDef {
    source: string
    target: string
    sourceHandle?: string
    targetHandle?: string
    label?: string
    bidirectional?: boolean
    thin?: boolean
}

const EDGE_DEFS: EdgeDef[] = [
    // 数据源 → 多空研究员
    ...['Market Analyst', 'Social Analyst', 'News Analyst', 'Fundamentals Analyst', 'Macro Analyst', 'Smart Money Analyst', 'Volume Price Analyst']
        .map(s => ({ source: s, target: 'Bull Researcher', thin: true } as EdgeDef)),
    ...['Market Analyst', 'Social Analyst', 'News Analyst', 'Fundamentals Analyst', 'Macro Analyst', 'Smart Money Analyst', 'Volume Price Analyst']
        .map(s => ({ source: s, target: 'Bear Researcher', thin: true } as EdgeDef)),
    // 多空辩论（双向）
    { source: 'Bull Researcher', target: 'Bear Researcher', sourceHandle: 'bottom', targetHandle: 'top', label: '辩论', bidirectional: true },
    // 研究员 → 研究总监
    { source: 'Bull Researcher', target: 'Research Manager' },
    { source: 'Bear Researcher', target: 'Research Manager' },
    // 研究总监 → 交易员
    { source: 'Research Manager', target: 'Trader', label: '投资计划' },
    // 交易员 → 风控
    { source: 'Trader', target: 'Aggressive Analyst' },
    { source: 'Trader', target: 'Neutral Analyst', label: '交易方案' },
    { source: 'Trader', target: 'Conservative Analyst' },
    // 风控 → 组合经理
    { source: 'Aggressive Analyst', target: 'Portfolio Manager' },
    { source: 'Neutral Analyst', target: 'Portfolio Manager' },
    { source: 'Conservative Analyst', target: 'Portfolio Manager' },
]

// ── 分组标签节点 ──────────────────────────────────────────────────────────────

interface GroupLabelDef {
    id: string
    label: string
    position: { x: number; y: number }
    width: number
    height: number
}

export const GROUP_LABELS: GroupLabelDef[] = [
    { id: 'group-sources', label: '技术分析', position: { x: -16, y: -36 }, width: 248, height: 790 },
    { id: 'group-research', label: '研究团队', position: { x: 454, y: 44 }, width: 410, height: 480 },
    { id: 'group-risk', label: '风控团队', position: { x: 1164, y: 44 }, width: 248, height: 480 },
]

const FIT_VIEW_OPTIONS = {
    padding: 0.06,
    minZoom: 0.72,
    maxZoom: 1,
} as const

// 图内容边界：x −16…1626、y −36…754，即 1642 × 790。
const CANVAS_CONTENT_WIDTH = 1642
const CANVAS_CONTENT_HEIGHT = 790
// 画布高度按内容宽高比跟随容器宽度走，底边贴着内容，不再留固定 720 的空白。
const CANVAS_ASPECT_RATIO = `${CANVAS_CONTENT_WIDTH} / ${CANVAS_CONTENT_HEIGHT}`
// 窗口较窄时 fitView 缩不到 minZoom 以下，再按比例压高度就会把图上下裁掉；
// 高度下限取「内容高 × minZoom」，保证缩到最小时画布仍装得下整张图。
const CANVAS_MIN_HEIGHT = Math.ceil(CANVAS_CONTENT_HEIGHT * FIT_VIEW_OPTIONS.minZoom)

// ── 自定义节点组件 ────────────────────────────────────────────────────────────

interface AgentNodeData {
    meta: AgentMeta
    status: AgentStatus
    verdict: Verdict | null
    isParticipating: boolean
    selected: boolean
    [key: string]: unknown
}

type AgentFlowNode = Node<AgentNodeData, 'agent'>
type GroupLabelNodeData = {
    label: string
    width: number
    height: number
    [key: string]: unknown
}
type GroupLabelFlowNode = Node<GroupLabelNodeData, 'groupLabel'>
type CollaborationNode = AgentFlowNode | GroupLabelFlowNode

// 设计稿节点尺寸（UI-prime/01-智能分析.html：156×88）
export const NODE_WIDTH = 156
export const NODE_HEIGHT = 88

function AgentNodeComponent({ data }: NodeProps<AgentFlowNode>) {
    const { meta, status, verdict, isParticipating, selected } = data
    const active = status === 'in_progress'
    const { Icon } = meta

    const className = [
        'agent-node',
        STATUS_NODE_CLASS[status],
        !isParticipating ? 'opacity-40 grayscale' : '',
        selected ? 'ring-2 ring-blue-400/40' : '',
    ].filter(Boolean).join(' ')

    // 判定理由改为 title 提示：设计稿节点只有四行（名称 / 目标 / 状态 / 英文名），
    // 理由不丢，悬停即可看到完整文本。
    const title = verdict
        ? `${meta.label} · ${verdict.direction}｜${verdict.reason}`
        : `${meta.label} · ${STATUS_LABEL[status]}`

    return (
        <div
            className={className}
            style={{ position: 'relative', width: NODE_WIDTH, minHeight: NODE_HEIGHT }}
            title={title}
        >
            {/* Handles */}
            <Handle type="target" position={Position.Left} id="left"
                className="!w-2 !h-2 !bg-[color:var(--slate-300)] dark:!bg-[color:var(--slate-600)] !border-0 !min-w-0 !min-h-0" />
            <Handle type="source" position={Position.Right} id="right"
                className="!w-2 !h-2 !bg-[color:var(--slate-300)] dark:!bg-[color:var(--slate-600)] !border-0 !min-w-0 !min-h-0" />

            {BOTTOM_HANDLE_NODES.has(meta.name) && (
                <Handle type="source" position={Position.Bottom} id="bottom"
                    className="!w-2 !h-2 !bg-[color:var(--slate-300)] dark:!bg-[color:var(--slate-600)] !border-0 !min-w-0 !min-h-0" />
            )}
            {TOP_HANDLE_NODES.has(meta.name) && (
                <Handle type="target" position={Position.Top} id="top"
                    className="!w-2 !h-2 !bg-[color:var(--slate-300)] dark:!bg-[color:var(--slate-600)] !border-0 !min-w-0 !min-h-0" />
            )}

            {/* 第一行：图标 + 名称（设计稿 .icon-chip，节点内 20px） */}
            <div className="agent-node-head">
                <IconChip tone={meta.chipTone} style={{ width: 20, height: 20 }} className="shrink-0">
                    {active
                        ? <Loader2 className="h-3 w-3 animate-spin" />
                        : <Icon className="h-3 w-3" />}
                </IconChip>
                <span className="agent-node-name">{meta.label}</span>
            </div>

            {/* 第二行：目标 */}
            <div className="agent-node-goal">{meta.goal}</div>

            {/* 第三行：状态 + 方向标签 */}
            <div className="agent-node-foot">
                <span className="row" style={{ gap: 4, flexWrap: 'nowrap' }}>
                    <span className={`status-dot ${STATUS_DOT_CLASS[status]}`} />
                    <span className={`tiny ${STATUS_TEXT_CLASS[status]}`}>{STATUS_LABEL[status]}</span>
                </span>
                {verdict ? (
                    <span className={`shrink-0 text-[10px] font-black px-1.5 py-0.5 rounded-full leading-none ${VERDICT_COLORS[verdict.direction] ?? VERDICT_COLORS._default}`}>
                        {verdict.direction}
                    </span>
                ) : null}
            </div>

            {/* 第四行：英文名（设计稿的 agent-node-source） */}
            <span className="agent-node-source">{meta.name}</span>
        </div>
    )
}

// 分组背景标签节点
function GroupLabelNode({ data }: NodeProps<GroupLabelFlowNode>) {
    return (
        <div
            className="rounded-2xl border-2 border-dashed border-[color:var(--border-color)] pointer-events-none"
            style={{ width: data.width, height: data.height }}
        >
            <div className="absolute -top-3 left-4 px-2 bg-white dark:bg-[color:var(--slate-900)]">
                <span className="text-[10px] font-bold muted uppercase tracking-widest">
                    {data.label}
                </span>
            </div>
        </div>
    )
}

const nodeTypes: NodeTypes = {
    agent: memo(AgentNodeComponent),
    groupLabel: memo(GroupLabelNode),
}

// ── 主组件 ────────────────────────────────────────────────────────────────────

interface AgentCollaborationProps {
    onSelectSection: (section?: string) => void
    onOpenDebate: (debate: 'research' | 'risk') => void
    selectedSection?: string
}

export default function AgentCollaboration({ onSelectSection, onOpenDebate, selectedSection }: AgentCollaborationProps) {
    const { agents, isAnalyzing, streamingSections, report, currentHorizon } = useAnalysisStore()
    const flowInstanceRef = useRef<ReactFlowInstance<CollaborationNode, Edge> | null>(null)

    const fitGraph = useCallback((duration = 300) => {
        void flowInstanceRef.current?.fitView({
            ...FIT_VIEW_OPTIONS,
            duration,
        })
    }, [])

    // Completed agent cards are taller than pending cards. Re-fit once the
    // analysis settles so the bottom Volume Price node remains fully visible.
    useEffect(() => {
        if (isAnalyzing) return
        const frameId = window.requestAnimationFrame(() => fitGraph())
        return () => window.cancelAnimationFrame(frameId)
    }, [isAnalyzing, fitGraph])

    // Keep the complete workflow visible when the browser window changes size.
    useEffect(() => {
        let timeoutId: ReturnType<typeof window.setTimeout> | undefined
        const handleResize = () => {
            if (timeoutId !== undefined) window.clearTimeout(timeoutId)
            timeoutId = window.setTimeout(() => fitGraph(0), 120)
        }
        window.addEventListener('resize', handleResize)
        return () => {
            window.removeEventListener('resize', handleResize)
            if (timeoutId !== undefined) window.clearTimeout(timeoutId)
        }
    }, [fitGraph])

    const cards = useMemo(() => META.map((meta) => {
        const agent = agents.find(a => a.name === meta.name)
        const streamState = meta.section ? streamingSections[meta.section] : undefined
        const stored = meta.section ? (report?.[meta.section as keyof typeof report] as string | undefined) : undefined
        const src = streamState?.displayed || stored || ''
        const isParticipating = isAnalyzing ? (agent ? agent.status !== 'skipped' : false) : true

        return {
            meta,
            status: (agent?.status ?? 'pending') as AgentStatus,
            isStreaming: !!streamState?.isTyping,
            verdict: extractVerdict(src),
            isParticipating,
        }
    }), [agents, report, streamingSections, isAnalyzing])

    const cardMap = useMemo(() => new Map(cards.map(c => [c.meta.name, c])), [cards])
    const doneN = cards.filter(c => c.status === 'completed').length
    const runningN = cards.filter(c => c.status === 'in_progress').length
    const pendingN = cards.filter(c => c.status === 'pending').length
    const participatingCount = cards.filter(c => c.status !== 'skipped').length

    // 构建 React Flow 节点
    const nodes: CollaborationNode[] = useMemo(() => {
        const agentNodes: AgentFlowNode[] = cards.map(card => ({
            id: card.meta.name,
            type: 'agent',
            position: NODE_POSITIONS[card.meta.name] ?? { x: 0, y: 0 },
            data: {
                meta: card.meta,
                status: card.status,
                verdict: card.verdict,
                isParticipating: card.isParticipating,
                selected: !!card.meta.section && card.meta.section === selectedSection,
            } satisfies AgentNodeData,
        }))

        const labelNodes: GroupLabelFlowNode[] = GROUP_LABELS.map(g => ({
            id: g.id,
            type: 'groupLabel',
            position: g.position,
            data: { label: g.label, width: g.width, height: g.height },
            selectable: false,
            draggable: false,
            zIndex: -1,
        }))

        return [...labelNodes, ...agentNodes]
    }, [cards, selectedSection])

    // 构建 React Flow 边
    const edges: Edge[] = useMemo(() => {
        return EDGE_DEFS.map((def, i) => {
            const sourceCard = cardMap.get(def.source)
            const targetCard = cardMap.get(def.target)
            const sourceDone = sourceCard?.status === 'completed'
            const targetActive = targetCard?.status === 'in_progress'

            const color = sourceDone ? '#10b981' : targetActive ? '#3b82f6' : '#cbd5e1'

            return {
                id: `e-${i}`,
                source: def.source,
                target: def.target,
                sourceHandle: def.sourceHandle ?? 'right',
                targetHandle: def.targetHandle ?? 'left',
                type: 'default',
                animated: targetActive,
                label: def.label,
                labelStyle: { fontSize: 10, fontWeight: 600, fill: '#64748b' },
                labelBgStyle: { fill: 'white', fillOpacity: 0.85 },
                labelBgPadding: [4, 2] as [number, number],
                labelBgBorderRadius: 4,
                style: {
                    stroke: color,
                    strokeWidth: def.thin ? 1 : 1.5,
                    opacity: def.thin ? 0.6 : 1,
                },
                markerEnd: {
                    type: MarkerType.ArrowClosed,
                    color,
                    width: 16,
                    height: 16,
                },
                ...(def.bidirectional && {
                    markerStart: {
                        type: MarkerType.ArrowClosed,
                        color,
                        width: 16,
                        height: 16,
                    },
                }),
            } satisfies Edge
        })
    }, [cardMap])

    // 节点点击
    const handleNodeClick = useCallback((_: React.MouseEvent, node: Node) => {
        const card = cardMap.get(node.id)
        if (!card) return
        if (card.status !== 'completed' && card.status !== 'in_progress') return

        if (card.meta.debate) {
            onOpenDebate(card.meta.debate)
            if (card.meta.section) onSelectSection(card.meta.section)
        } else if (card.meta.section) {
            onSelectSection(card.meta.section === selectedSection ? undefined : card.meta.section)
        }
    }, [cardMap, selectedSection, onSelectSection, onOpenDebate])

    return (
        <>
        <section className="card relative overflow-hidden">
            {/* 卡头：设计稿 workflow-panel 的 card-head / card-title / card-hint + 状态徽标 */}
            <div className="card-head">
                <h2 className="card-title">
                    <IconChip tone="blue"><Layers className="h-3.5 w-3.5" /></IconChip>
                    Agent 协作工作流
                </h2>
                <div className="row">
                    <span className="card-hint">15 个 Agent · 有向协作图 · 一屏可见</span>
                    <Badge tone="blue">{runningN} 分析中</Badge>
                    <Badge tone="emerald">{doneN} 完成</Badge>
                    <Badge tone="slate">{pendingN} 待命</Badge>
                    {isAnalyzing && currentHorizon && (
                        <span className={`px-3 py-1 rounded-full text-[11px] font-black tracking-widest border animate-in fade-in duration-300 ${
                            currentHorizon === 'short'
                                ? 'bg-blue-600/10 text-blue-600 dark:text-blue-400 border-blue-400/30'
                                : 'bg-purple-600/10 text-purple-600 dark:text-purple-400 border-purple-400/30'
                        }`}>
                            {currentHorizon === 'short' ? '⚡ 短线视角' : '🔭 中线视角'}
                        </span>
                    )}
                    {isAnalyzing && (
                        <span className="tiny muted">
                            分析总进度{' '}
                            <span className="text-base font-black text-blue-500 tabular-nums">
                                {participatingCount > 0 ? Math.round((doneN / participatingCount) * 100) : 0}%
                            </span>
                        </span>
                    )}
                </div>
            </div>

            {/* 状态与方向图例 */}
            <div className="row" style={{ gap: 14, marginBottom: 10 }}>
                {(['pending', 'in_progress', 'completed', 'skipped', 'error'] as AgentStatus[]).map(s => (
                    <span key={s} className="row" style={{ gap: 5 }}>
                        <span className={`status-dot ${STATUS_DOT_CLASS[s]}`} />
                        <span className="tiny muted">{STATUS_LABEL[s]}</span>
                    </span>
                ))}
                <span className="tiny muted">方向标签：</span>
                {VERDICT_LEGEND.map(d => (
                    <span key={d} className={`text-[10px] font-black px-1.5 py-0.5 rounded-full leading-none ${VERDICT_COLORS[d] ?? VERDICT_COLORS._default}`}>
                        {d}
                    </span>
                ))}
            </div>

            {/* React Flow 画布（设计稿 agent-canvas-wrap / agent-canvas-fit / agent-canvas） */}
            <div className="agent-canvas-wrap">
                <div className="agent-canvas-fit">
                    <div className="agent-canvas" style={{ width: '100%', aspectRatio: CANVAS_ASPECT_RATIO, minHeight: CANVAS_MIN_HEIGHT }}>
                        <ReactFlow
                            nodes={nodes}
                            edges={edges}
                            nodeTypes={nodeTypes}
                            onNodeClick={handleNodeClick}
                            onInit={(instance) => {
                                flowInstanceRef.current = instance
                            }}
                            fitView
                            fitViewOptions={FIT_VIEW_OPTIONS}
                            nodesDraggable={false}
                            nodesConnectable={false}
                            nodesFocusable={false}
                            edgesFocusable={false}
                            panOnDrag={true}
                            panOnScroll={false}
                            zoomOnScroll={false}
                            zoomOnPinch={false}
                            zoomOnDoubleClick={false}
                            preventScrolling={false}
                            translateExtent={[[-300, -160], [2050, 900]]}
                            proOptions={{ hideAttribution: true }}
                        />
                    </div>
                </div>
            </div>
        </section>
        {/* 免责声明在工作流卡片之外、卡片正下方：同宽，随页面滚动 */}
        <div className="mt-3">
            <ReportDisclaimer />
        </div>
        </>
    )
}
