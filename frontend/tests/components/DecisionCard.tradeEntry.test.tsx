import { beforeEach, describe, expect, it, vi } from 'vitest'

import { createRenderHarness, withHarnessHooks } from '../test/renderHarness'
import { createAnalysisStoreMock } from '../helpers/analysisStoreMock'

/**
 * 决策标签直达实盘交易。
 *   - 组件层：标签仍是原来的 div，只有传了 onTradeClick 才挂 onClick；
 *     不可点时 title 挂原因，className 只多一个禁用态类，原配色一个字不改；
 *   - 页面层：Analysis 只给买入/卖出接线；Reports 给增持/减持接线，
 *     两者中性/观望都给不可点原因，开关关闭时原因改写。
 * 没有 jsdom：受控 hooks 真挂组件/页面，读数从渲染出来的元素树 props 上取。
 */
const RENDER = createRenderHarness()

vi.mock('react', async (importOriginal) => withHarnessHooks(
    await importOriginal<typeof import('react')>(),
    RENDER,
))

const router = vi.hoisted(() => ({
    search: '',
    setSearch: [] as Record<string, string>[],
    navigations: [] as string[],
}))

vi.mock('react-router-dom', () => ({
    useSearchParams: () => [
        new URLSearchParams(router.search),
        (next: Record<string, string>) => { router.setSearch.push(next) },
    ],
    useNavigate: () => (to: string) => { router.navigations.push(to) },
}))

const apiMock = vi.hoisted(() => ({
    getWatchlist: vi.fn(),
    getReports: vi.fn(),
    getReport: vi.fn(),
    deleteReport: vi.fn(),
}))
vi.mock('@/services/api', () => ({ api: apiMock }))

type ReportWithDecision = {
    symbol?: string
    name?: string
    decision?: string
    direction?: string
    final_trade_decision?: string
}

const store = createAnalysisStoreMock<ReportWithDecision>()

vi.mock('@/stores/analysisStore', () => {
    const useAnalysisStore = () => ({
        ...store.state,
        setCurrentSymbol: (symbol: string) => { store.state.currentSymbol = symbol },
    })
    return { useAnalysisStore: Object.assign(useAnalysisStore, { getState: () => store.state }) }
})

/** 实盘交易开关的读数：页面只调 effectiveOn，用例改 state.effective 模拟开/关。 */
const prefs = vi.hoisted(() => ({
    state: { effective: true },
    effectiveOn(key: string) {
        return key === 'FUSION_ENABLE_TRADING' ? this.state.effective : false
    },
}))

vi.mock('@/hooks/useFusionPrefs', () => ({
    useFusionPrefs: () => ({
        rows: [],
        loading: false,
        error: '',
        rowOf: () => null,
        operatorOn: () => true,
        effectiveOn: (key: string) => prefs.effectiveOn(key),
        reload: async () => {},
        setEnabled: async () => { throw new Error('用例不写开关') },
    }),
}))

vi.mock('@/components/ChatCopilotPanel', () => ({ default: () => null }))
vi.mock('@/components/KlinePanel', () => ({ default: () => null }))
vi.mock('@/components/AgentCollaboration', () => ({ default: () => null }))
vi.mock('@/components/DebateDrawer', () => ({ default: () => null }))
vi.mock('@/components/ReportViewer', () => ({
    default: () => null,
    ReportDisclaimer: () => null,
    REPORT_SECTIONS: [{ key: 'market_report' }, { key: 'final_trade_decision' }],
}))
vi.mock('@/components/RiskRadar', () => ({ default: () => null }))
vi.mock('@/components/KeyMetrics', () => ({ default: () => null }))

const globals = globalThis as unknown as Record<string, unknown>
globals.window = {
    setInterval: () => 1,
    clearInterval: () => {},
    setTimeout: () => 1,
    clearTimeout: () => {},
}
globals.alert = () => {}

const { default: DecisionCard } = await import('@/components/DecisionCard')
const { default: Analysis } = await import('@/pages/Analysis')
const { default: Reports } = await import('@/pages/Reports')

type El = { type: unknown; props: Record<string, any> }

const isEl = (value: unknown): value is El =>
    typeof value === 'object' && value !== null && '$$typeof' in value && 'props' in value

function collect(node: unknown, out: El[] = []): El[] {
    if (Array.isArray(node)) {
        node.forEach(item => collect(item, out))
        return out
    }
    if (!isEl(node)) return out
    out.push(node)
    Object.values(node.props).forEach(value => collect(value, out))
    return out
}

function textOf(node: unknown): string {
    if (typeof node === 'string') return node
    if (typeof node === 'number') return String(node)
    if (Array.isArray(node)) return node.map(textOf).join('')
    if (isEl(node)) return textOf(node.props.children)
    return ''
}

const els = () => collect(RENDER.tree())

function decisionBadge(label: string): El {
    const found = els().filter(el => el.type === 'div'
        && typeof el.props.className === 'string'
        && el.props.className.includes('rounded-full')
        && textOf(el.props.children).includes(label))
    expect(found, `找不到决策标签「${label}」`).toHaveLength(1)
    return found[0]
}

function renderCard(props: Record<string, unknown>): void {
    RENDER.reset()
    RENDER.mount(() => (DecisionCard as unknown as (p: Record<string, unknown>) => unknown)(props))
    RENDER.round()
}

const BASE_PROPS = { symbol: '000031.SZ', name: '深振业A', decision: 'sell', reasoning: '减仓' }

describe('DecisionCard 决策标签 · 结构与点击', () => {
    it('不传 onTradeClick：仍是原来的 div，无 onClick、无禁用类', () => {
        renderCard({ ...BASE_PROPS })
        const badge = decisionBadge('卖出')

        expect(badge.props.onClick).toBeUndefined()
        expect(badge.props.title).toBeUndefined()
        expect(String(badge.props.className)).not.toContain('cursor-not-allowed')
    })

    it('传 onTradeClick：className 与改动前逐字相同，点击调回调；全文按钮数仍为 1', () => {
        renderCard({ ...BASE_PROPS })
        const baseline = decisionBadge('卖出').props.className
        const baselineButtons = els().filter(el => el.type === 'button').length
        expect(baselineButtons, '改前只有详情/收起一个按钮').toBe(1)

        const onClick = vi.fn()
        renderCard({ ...BASE_PROPS, onTradeClick: onClick })
        const badge = decisionBadge('卖出')

        expect(badge.props.className).toBe(baseline)
        expect(typeof badge.props.onClick).toBe('function')
        badge.props.onClick()
        expect(onClick).toHaveBeenCalledTimes(1)
        expect(els().filter(el => el.type === 'button')).toHaveLength(baselineButtons)
    })

    it('有不可点原因：title 挂原因并加禁用态类，原配色保留；即便同时传了回调也不触发', () => {
        renderCard({ ...BASE_PROPS })
        const baseline = decisionBadge('卖出').props.className

        const onClick = vi.fn()
        renderCard({
            ...BASE_PROPS,
            onTradeClick: onClick,
            tradeDisabledReason: '中性结论不提供交易入口',
        })
        const badge = decisionBadge('卖出')

        expect(badge.props.title).toBe('中性结论不提供交易入口')
        expect(badge.props.onClick).toBeUndefined()
        expect(badge.props.className).toBe(`${baseline} cursor-not-allowed`)
        // 原配色的四段类名一个不少
        for (const token of ['bg-green-100', 'text-green-700', 'border-green-200']) {
            expect(String(badge.props.className)).toContain(token)
        }
    })
})

describe('Analysis 页 · 决策标签接线', () => {
    const settle = async (turns = 20) => {
        for (let turn = 0; turn < turns; turn += 1) {
            await Promise.resolve()
            RENDER.round()
        }
    }

    function mountAnalysis(): void {
        RENDER.mount(() => (Analysis as unknown as () => unknown)())
        RENDER.round()
    }

    const lastDecision = () => {
        const found = els().filter(el => el.type === DecisionCard)
        expect(found.length, '找不到决策卡').toBeGreaterThan(0)
        return found[found.length - 1]
    }

    beforeEach(() => {
        RENDER.reset()
        store.reset()
        router.search = ''
        router.navigations.length = 0
        prefs.state.effective = true
        apiMock.getWatchlist.mockReset()
        apiMock.getWatchlist.mockResolvedValue({ items: [] })
    })

    it('卖出结论：传给卡片的回调把标的带到 /trading，且无不可点原因', async () => {
        store.state.report = { symbol: '600519.SH', name: '贵州茅台', decision: 'SELL' }
        mountAnalysis()
        await settle()

        const props = lastDecision().props
        expect(props.tradeDisabledReason).toBeUndefined()
        expect(typeof props.onTradeClick).toBe('function')
        props.onTradeClick()
        expect(router.navigations).toEqual(['/trading?symbol=600519.SH'])
    })

    it('报告只有 final_trade_decision 时：接线跟着卡片解析出的方向，不给死标签', async () => {
        store.state.report = { symbol: '600519.SH', name: '贵州茅台', final_trade_decision: '结论：卖出' }
        mountAnalysis()
        await settle()

        const props = lastDecision().props
        expect(props.decision).toBeUndefined()
        expect(typeof props.onTradeClick).toBe('function')
        props.onTradeClick()
        expect(router.navigations).toEqual(['/trading?symbol=600519.SH'])
    })

    it('买入结论：同样直达 /trading 并带当前标的', async () => {
        store.state.report = { symbol: '000031.SZ', name: '深振业A', decision: '买入' }
        mountAnalysis()
        await settle()

        const props = lastDecision().props
        expect(props.tradeDisabledReason).toBeUndefined()
        expect(typeof props.onTradeClick).toBe('function')
        props.onTradeClick()
        expect(router.navigations).toEqual(['/trading?symbol=000031.SZ'])
    })

    it.each(['HOLD', 'WATCH'])('中性结论 %s：不传回调，原因含「中性结论不提供交易入口」', async (decision) => {
        store.state.report = { symbol: '600519.SH', name: '贵州茅台', decision }
        mountAnalysis()
        await settle()

        const props = lastDecision().props
        expect(props.onTradeClick).toBeUndefined()
        expect(String(props.tradeDisabledReason)).toContain('中性结论不提供交易入口')
    })

    it('实盘交易开关关闭：买卖结论也不可点，原因改写为「实盘交易未启用」', async () => {
        prefs.state.effective = false
        store.state.report = { symbol: '600519.SH', name: '贵州茅台', decision: 'SELL' }
        mountAnalysis()
        await settle()

        const props = lastDecision().props
        expect(props.onTradeClick).toBeUndefined()
        expect(String(props.tradeDisabledReason)).toContain('实盘交易未启用')

        // 中性结论在开关关闭时同样先说开关
        store.state.report = { symbol: '600519.SH', name: '贵州茅台', decision: 'HOLD' }
        mountAnalysis()
        await settle()
        expect(String(lastDecision().props.tradeDisabledReason)).toContain('实盘交易未启用')
    })
})

/**
 * 报告页：决策卡接交易入口（本轮卡片）。
 * 详情页通过 ?report= 恢复，读的是渲染树里的 DecisionCard props，不是源码字符串。
 */
const REPORT_DETAIL = {
    id: 'r1',
    name: '贵州茅台',
    symbol: '600519.SH',
    trade_date: '2026-11-21',
    status: 'completed',
    decision: 'BUY',
    confidence: 80,
    target_price: 1800,
    stop_loss_price: 1500,
    created_at: '2026-11-21T10:00:00Z',
}

describe('Reports 页 · 决策标签接线', () => {
    const settleReports = async (turns = 60) => {
        for (let turn = 0; turn < turns; turn += 1) {
            await Promise.resolve()
            RENDER.round()
        }
    }

    async function mountReports(): Promise<void> {
        RENDER.mount(() => (Reports as unknown as (p: Record<string, unknown>) => unknown)({}))
        RENDER.round()
        await settleReports()
    }

    const reportDecisionCard = (): El => {
        const found = els().filter(el => el.type === DecisionCard)
        expect(found, '找不到报告页的决策卡').toHaveLength(1)
        return found[0]
    }

    beforeEach(() => {
        RENDER.reset()
        router.search = 'report=r1'
        router.setSearch.length = 0
        router.navigations.length = 0
        prefs.state.effective = true
        apiMock.getReports.mockReset()
        apiMock.getReport.mockReset()
        apiMock.getReports.mockResolvedValue({ reports: [REPORT_DETAIL], total: 1 })
        apiMock.getReport.mockResolvedValue(REPORT_DETAIL)
    })

    it('增持结论：点标签把该标的带到 /trading，且无不可点原因', async () => {
        await mountReports()
        const props = reportDecisionCard().props

        expect(props.decision).toBe('add')
        expect(props.tradeDisabledReason).toBeUndefined()
        expect(typeof props.onTradeClick).toBe('function')
        props.onTradeClick()
        expect(router.navigations).toEqual(['/trading?symbol=600519.SH'])
    })

    it('减持结论：同样直达 /trading 并带上该标的', async () => {
        apiMock.getReport.mockResolvedValue({ ...REPORT_DETAIL, decision: 'SELL' })
        await mountReports()
        const props = reportDecisionCard().props

        expect(props.decision).toBe('reduce')
        expect(typeof props.onTradeClick).toBe('function')
        props.onTradeClick()
        expect(router.navigations).toEqual(['/trading?symbol=600519.SH'])
    })

    it.each(['HOLD', '持有'])('中性结论 %s：不传回调，原因含「中性结论不提供交易入口」', async (decision) => {
        apiMock.getReport.mockResolvedValue({ ...REPORT_DETAIL, decision })
        await mountReports()
        const props = reportDecisionCard().props

        expect(props.onTradeClick).toBeUndefined()
        expect(String(props.tradeDisabledReason)).toContain('中性结论不提供交易入口')
    })

    it('实盘交易开关关闭：买卖结论也不可点，原因改写为「实盘交易未启用」', async () => {
        prefs.state.effective = false
        await mountReports()
        const props = reportDecisionCard().props

        expect(props.onTradeClick).toBeUndefined()
        expect(String(props.tradeDisabledReason)).toContain('实盘交易未启用')
    })

    it('列表视图不再渲染批量切换器，也不出现批量空态', async () => {
        router.search = ''
        await mountReports()
        const text = textOf(RENDER.tree())

        expect(text).toContain('贵州茅台')
        expect(text).not.toContain('批量视图')
        expect(text).not.toContain('单股报告')
        expect(text).not.toContain('暂无批量分析记录')
    })
})
