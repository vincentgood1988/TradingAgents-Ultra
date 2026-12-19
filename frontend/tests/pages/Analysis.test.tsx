import { beforeEach, describe, expect, it, vi } from 'vitest'

import { createRenderHarness, withHarnessHooks } from '../test/renderHarness'
import { createAnalysisStoreMock } from '../helpers/analysisStoreMock'

/**
 * V4-18 页面侧：智能分析把「重新分析」的 seed 交给面板、并且只在这条路上自动发送；
 * 分析标的跟随当前选中标的（深链 / 自选），默认指数只在来源为空时才用。
 *
 * 这是受控 hooks 渲染器：页面函数被直接调用，子树以元素形式留在树上，
 * 子组件全部换成桩，从元素的 props 读页面传了什么。
 */
const RENDER = createRenderHarness()

const refs = vi.hoisted(() => ({ slots: [] as { current: unknown }[], cursor: 0 }))
const useRefStub = (initial: unknown) => {
    const at = refs.cursor++
    if (!refs.slots[at]) refs.slots[at] = { current: initial }
    return refs.slots[at]
}

vi.mock('react', async (importOriginal) => ({
    ...withHarnessHooks(await importOriginal<typeof import('react')>(), RENDER),
    useRef: useRefStub,
}))

const router = vi.hoisted(() => ({ search: '' }))
vi.mock('react-router-dom', () => ({
    useSearchParams: () => [new URLSearchParams(router.search)],
    useNavigate: () => () => {},
}))

const apiMock = vi.hoisted(() => ({ getWatchlist: vi.fn() }))
vi.mock('@/services/api', () => ({ api: apiMock }))

const store = createAnalysisStoreMock<{ symbol?: string; name?: string }>()

vi.mock('@/stores/analysisStore', () => {
    const useAnalysisStore = () => ({
        ...store.state,
        setCurrentSymbol: (symbol: string) => { store.state.currentSymbol = symbol },
    })
    return { useAnalysisStore: Object.assign(useAnalysisStore, { getState: () => store.state }) }
})

const stubs = vi.hoisted(() => {
    const make = (name: string) => {
        const Stub = () => null
        Stub.displayName = name
        return Stub
    }
    return { chat: make('ChatStub'), kline: make('KlineStub'), decision: make('DecisionStub') }
})

vi.mock('@/components/ChatCopilotPanel', () => ({ default: stubs.chat }))
vi.mock('@/components/KlinePanel', () => ({ default: stubs.kline }))
vi.mock('@/components/DecisionCard', () => ({ default: stubs.decision }))
vi.mock('@/components/AgentCollaboration', () => ({ default: () => null }))
vi.mock('@/components/DebateDrawer', () => ({ default: () => null }))
vi.mock('@/components/ReportViewer', async (importOriginal) => {
    const actual = await importOriginal<typeof import('@/components/ReportViewer')>()
    return {
        default: () => null,
        REPORT_SECTIONS: [{ key: 'market_report' }, { key: 'final_trade_decision' }],
        // 新用例要挂真的 Agent 协作画布：它内部 import 这个组件，桩里得留着真的免责声明
        ReportDisclaimer: actual.ReportDisclaimer,
    }
})
vi.mock('@/components/RiskRadar', () => ({ default: () => null }))
vi.mock('@/components/KeyMetrics', () => ({ default: () => null }))

// 画布组件只把 ReactFlow 当元素放进树里，新用例要用真组件核对免责声明处数，不挂真图形库
vi.mock('@xyflow/react', () => ({
    ReactFlow: () => null,
    Handle: () => null,
    Position: { Left: 'left', Right: 'right', Top: 'top', Bottom: 'bottom' },
    MarkerType: { ArrowClosed: 'arrowClosed' },
}))

const { default: Analysis } = await import('@/pages/Analysis')
const { default: Btn } = await import('@/components/ui/Btn')

type El = { type: unknown; props: Record<string, unknown> }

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

function mount() {
    RENDER.mount(() => {
        refs.cursor = 0
        return (Analysis as unknown as () => unknown)()
    })
    RENDER.round()
}

async function settle(turns = 20) {
    for (let turn = 0; turn < turns; turn += 1) {
        await Promise.resolve()
        RENDER.round()
    }
}

const elementOf = (type: unknown): El => {
    const found = collect(RENDER.tree()).filter(el => el.type === type)
    expect(found.length, '找不到对应子组件').toBeGreaterThan(0)
    return found[found.length - 1]
}

const lastChat = () => elementOf(stubs.chat).props
const lastKline = () => elementOf(stubs.kline).props
const lastDecision = () => elementOf(stubs.decision).props

const chatKeyOf = () => (elementOf(stubs.chat) as El & { key?: string | null }).key

function rerunButton(): El {
    const hits = collect(RENDER.tree()).filter(
        el => el.type === Btn && textOf(el.props.children).includes('重新分析'),
    )
    expect(hits, '找不到「重新分析」按钮').toHaveLength(1)
    return hits[0]
}

beforeEach(() => {
    RENDER.reset()
    refs.slots.length = 0
    refs.cursor = 0
    store.reset()
    router.search = ''
    apiMock.getWatchlist.mockReset()
    apiMock.getWatchlist.mockResolvedValue({ items: [] })
})

describe('V4-18 · 页面侧接线', () => {
    it('① ?symbol=600519 进页面：只把默认输入交给面板，autoSubmit 为假', async () => {
        router.search = 'symbol=600519'
        apiMock.getWatchlist.mockResolvedValue({ items: [{ symbol: '000858.SZ', name: '五粮液' }] })
        mount()
        await settle()

        expect(lastChat()).toMatchObject({
            initialInput: '分析 600519 今日走势',
            autoSubmit: false,
        })
        expect(lastKline().symbol, '深链标的要跟到 K 线/标的来源').toBe('600519')
    })

    it('② 没有深链时标的跟随自选首个，不再固定 000001.SH', async () => {
        apiMock.getWatchlist.mockResolvedValue({ items: [{ symbol: '600519.SH', name: '贵州茅台' }] })
        mount()
        await settle()

        expect(lastKline().symbol).toBe('600519.SH')
        expect(lastChat().initialInput, '没有 rerunSeed 就不该有默认输入').toBeUndefined()
        expect(lastChat().autoSubmit).toBe(false)
    })

    it('③ 点「重新分析」：面板带 autoSubmit=true 与当前标的的 seed 重挂', async () => {
        apiMock.getWatchlist.mockResolvedValue({ items: [{ symbol: '600519.SH', name: '贵州茅台' }] })
        mount()
        await settle()
        expect(lastChat().autoSubmit).toBe(false)

        const keyBefore = chatKeyOf()
        ;(rerunButton().props.onClick as () => void)()
        RENDER.round()
        await settle()

        expect(lastChat()).toMatchObject({
            initialInput: '分析 600519.SH 今日走势',
            autoSubmit: true,
        })
        expect(chatKeyOf(), '「重新分析」要换 key，面板才会重挂并重新计数').not.toBe(keyBefore)
    })

    it('⑤ K 线切换标的：页面标的与 store 同步，三处入口口径一致', async () => {
        apiMock.getWatchlist.mockResolvedValue({ items: [{ symbol: '600519.SH', name: '贵州茅台' }] })
        mount()
        await settle()

        ;(lastKline().onSymbolChange as (symbol: string) => void)('399001.SZ')
        RENDER.round()
        await settle()

        expect(lastKline().symbol).toBe('399001.SZ')
        expect(store.state.currentSymbol).toBe('399001.SZ')
    })

    it('⑥ store 里是真实标的但不在自选里：压过自选首个，不瞬移到无关股票', async () => {
        store.state.currentSymbol = '300750.SZ'
        apiMock.getWatchlist.mockResolvedValue({ items: [{ symbol: '600519.SH', name: '贵州茅台' }] })
        mount()
        await settle()

        expect(lastKline().symbol).toBe('300750.SZ')
    })

    it('④ 分析进行中禁用「重新分析」：点不出第二次静默不发', async () => {
        apiMock.getWatchlist.mockResolvedValue({ items: [{ symbol: '600519.SH', name: '贵州茅台' }] })
        mount()
        await settle()

        store.state.isAnalyzing = true
        RENDER.round()

        expect(rerunButton().props.disabled).toBe(true)
    })
})

type RealCardProps = Record<string, unknown>

/** 用同一个受控 hooks 渲染器把「真」决策卡片挂起来：模块被 mock 过，走 importActual 取原件。 */
async function renderRealCard(props: RealCardProps): Promise<unknown> {
    const { default: RealDecisionCard } = await vi.importActual<{
        default: (cardProps: RealCardProps) => unknown
    }>('@/components/DecisionCard')
    RENDER.reset()
    RENDER.mount(() => RealDecisionCard(props))
    RENDER.round()
    return RENDER.tree()
}

describe('决策卡片股票名', () => {
    it('① 报告带 name：卡片渲染出名字，并同时渲染代码', async () => {
        store.state.report = { symbol: '600519.SH', name: '贵州茅台' }
        mount()
        await settle()

        expect(lastDecision()).toMatchObject({ name: '贵州茅台', symbol: '600519.SH' })

        const text = textOf(await renderRealCard(lastDecision()))
        expect(text).toContain('贵州茅台')
        expect(text).toContain('600519.SH')
    })

    it('② 报告没有 name、自选里有同代码：取自选名', async () => {
        store.state.report = { symbol: '600519.SH' }
        apiMock.getWatchlist.mockResolvedValue({ items: [{ symbol: '600519.SH', name: '贵州茅台' }] })
        mount()
        await settle()

        expect(lastDecision()).toMatchObject({ name: '贵州茅台', symbol: '600519.SH' })
    })

    it('③ 两处都没有：显示代码且文本非空', async () => {
        store.state.report = { symbol: '600519.SH' }
        apiMock.getWatchlist.mockResolvedValue({ items: [] })
        mount()
        await settle()

        expect(lastDecision()).toMatchObject({ name: '600519.SH', symbol: '600519.SH' })

        const text = textOf(await renderRealCard(lastDecision()))
        expect(text).toContain('600519.SH')
        expect(text.trim().length).toBeGreaterThan(0)
    })
})

describe('卡H2b · 智能分析页免责声明只留画布下方一处', () => {
    it('报告正文尾部不再渲染免责声明，画布下方保留一处，页面合计一处', async () => {
        store.state.report = { market_report: '## 市场分析\n\n正文内容' }
        apiMock.getWatchlist.mockResolvedValue({ items: [] })
        mount()
        await settle()

        const tree = collect(RENDER.tree())
        const { default: ReportViewerStub } = await import('@/components/ReportViewer')
        const { default: AgentCollaborationStub } = await import('@/components/AgentCollaboration')
        const { ReportDisclaimer } = await vi.importActual<{ ReportDisclaimer: unknown }>(
            '@/components/ReportViewer',
        )

        const viewers = tree.filter(el => el.type === ReportViewerStub)
        expect(viewers, '智能分析页应调用一次 ReportViewer').toHaveLength(1)
        expect(viewers[0].props.showDisclaimer, '报告正文尾部必须关掉免责声明').toBe(false)

        const disclaimersIn = (node: unknown) => collect(node).filter(el => el.type === ReportDisclaimer)

        // 用页面实际传给 ReportViewer 的 props 挂真组件：正文尾部不再出现免责声明
        const { default: RealReportViewer } = await vi.importActual<{
            default: (props: Record<string, unknown>) => unknown
        }>('@/components/ReportViewer')
        RENDER.reset()
        RENDER.mount(() => RealReportViewer(viewers[0].props))
        RENDER.round()
        expect(disclaimersIn(RENDER.tree()), '报告正文尾部不得再出现免责声明').toHaveLength(0)

        // 反证：同一份 props 把开关改回默认 true，正文尾部确实会多画一份
        RENDER.reset()
        RENDER.mount(() => RealReportViewer({ ...viewers[0].props, showDisclaimer: true }))
        RENDER.round()
        expect(disclaimersIn(RENDER.tree()), '开关关掉前正文尾部确实会渲染免责声明').toHaveLength(1)

        // 画布下方那一处仍在：用页面实际传给画布的 props 挂真组件
        const canvases = tree.filter(el => el.type === AgentCollaborationStub)
        expect(canvases, '智能分析页应挂载 Agent 协作画布').toHaveLength(1)

        const globals = globalThis as unknown as Record<string, unknown>
        globals.window = {
            requestAnimationFrame: () => 1,
            cancelAnimationFrame: () => {},
            addEventListener: () => {},
            removeEventListener: () => {},
            setTimeout: () => 1,
            clearTimeout: () => {},
        }
        const { default: RealAgentCollaboration } = await vi.importActual<{
            default: (props: Record<string, unknown>) => unknown
        }>('@/components/AgentCollaboration')
        RENDER.reset()
        refs.cursor = 0
        RENDER.mount(() => RealAgentCollaboration(canvases[0].props))
        RENDER.round()
        expect(disclaimersIn(RENDER.tree()), '画布下方那一处免责声明必须保留').toHaveLength(1)
    })
})
