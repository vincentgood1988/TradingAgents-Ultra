import { beforeEach, describe, expect, it, vi } from 'vitest'

import { createRenderHarness, withHarnessHooks } from '../test/renderHarness'

/**
 * 报告详情页的免责声明位置：Boss 要求从报告全文末尾移到风险雷达上方（三卡片区之前），
 * 页面只出现一次；智能分析页的 Live 模式保持原样。
 *
 * 这是受控 hooks 渲染器：页面函数被直接调用，子组件以元素形式留在树上，
 * 免责声明按组件类型从渲染树上找，不读源码字符串。
 */
const RENDER = createRenderHarness()

vi.mock('react', async (importOriginal) => ({
    ...withHarnessHooks(await importOriginal<typeof import('react')>(), RENDER),
}))

const apiMock = vi.hoisted(() => ({
    getReports: vi.fn(),
    getReport: vi.fn(),
    deleteReport: vi.fn(),
}))

vi.mock('@/services/api', () => ({ api: apiMock }))

const router = vi.hoisted(() => ({ search: 'report=r1' }))
vi.mock('react-router-dom', () => ({
    useNavigate: () => () => {},
    useSearchParams: () => [new URLSearchParams(router.search), () => {}],
}))

const store = vi.hoisted(() => ({
    state: {
        report: null as Record<string, unknown> | null,
        streamingSections: {} as Record<string, { displayed?: string }>,
        isAnalyzing: false,
    },
}))

vi.mock('@/stores/analysisStore', () => ({
    useAnalysisStore: () => store.state,
}))

const globals = globalThis as unknown as Record<string, unknown>
globals.window = {
    setInterval: () => 1,
    clearInterval: () => {},
    setTimeout: () => 1,
    clearTimeout: () => {},
}
globals.alert = () => {}

const { default: Reports } = await import('@/pages/Reports')
const { default: ReportViewer, ReportDisclaimer } = await import('@/components/ReportViewer')

type El = { type: unknown; props: Record<string, unknown> }
type ViewFn = (props: Record<string, unknown>) => unknown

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

const DETAIL = {
    id: 'r1',
    name: '贵州茅台',
    symbol: '600519.SH',
    trade_date: '2026-12-05',
    status: 'completed',
    decision: 'BUY',
    confidence: 80,
    target_price: 1800,
    stop_loss_price: 1500,
    created_at: '2026-12-05T10:00:00Z',
    market_report: '## 市场分析\n\n正文内容',
    risk_items: [],
    key_metrics: [],
}

const settle = async (turns = 40) => {
    for (let turn = 0; turn < turns; turn += 1) {
        await Promise.resolve()
        RENDER.round()
    }
}

const disclaimersIn = (node: unknown) => collect(node).filter(el => el.type === ReportDisclaimer)

async function mountReportDetail() {
    RENDER.mount(() => (Reports as unknown as ViewFn)({}))
    RENDER.round()
    await settle()
}

beforeEach(() => {
    RENDER.reset()
    apiMock.getReports.mockReset()
    apiMock.getReport.mockReset()
    apiMock.deleteReport.mockReset()
    apiMock.getReports.mockResolvedValue({ reports: [DETAIL], total: 1 })
    apiMock.getReport.mockResolvedValue(DETAIL)
    router.search = 'report=r1'
    store.state.report = null
    store.state.streamingSections = {}
    store.state.isAnalyzing = false
})

describe('报告详情页 · 免责声明位置', () => {
    it('免责声明出现在三卡片区（风险雷达所在行）之前', async () => {
        await mountReportDetail()

        const tree = collect(RENDER.tree())
        const disclaimerAt = tree.findIndex(el => el.type === ReportDisclaimer)
        const gridAt = tree.findIndex(
            el => el.type === 'div' && el.props.className === 'grid-3 mt-16',
        )

        expect(disclaimerAt, '页面上找不到免责声明').toBeGreaterThanOrEqual(0)
        expect(gridAt, '页面上找不到三卡片区').toBeGreaterThanOrEqual(0)
        expect(disclaimerAt, '免责声明必须排在三卡片区之前').toBeLessThan(gridAt)
    })

    it('免责声明只出现一次：页面自带的那份之外，ReportViewer 的页尾免责声明被关掉', async () => {
        await mountReportDetail()

        const tree = collect(RENDER.tree())
        expect(disclaimersIn(RENDER.tree())).toHaveLength(1)

        const viewer = tree.find(el => el.type === ReportViewer)
        expect(viewer, '详情页应调用 ReportViewer').toBeTruthy()
        expect(viewer!.props.showDisclaimer, '详情页必须关掉 ReportViewer 自带的免责声明').toBe(false)

        // 用页面实际传的 props 把 ReportViewer 挂起来，确认它不会在页尾再画一份
        RENDER.reset()
        RENDER.mount(() => (ReportViewer as unknown as ViewFn)(viewer!.props))
        RENDER.round()
        expect(disclaimersIn(RENDER.tree()), '关掉后 ReportViewer 不得再渲染免责声明').toHaveLength(0)
    })

    it('智能分析页的 Live 模式仍保留免责声明（不传新 prop 时行为不变）', async () => {
        store.state.report = { market_report: '## 市场分析\n\n正文内容' }
        RENDER.reset()
        RENDER.mount(() => (ReportViewer as unknown as ViewFn)({ activeSection: 'market_report' }))
        RENDER.round()

        expect(disclaimersIn(RENDER.tree())).toHaveLength(1)
    })
})
