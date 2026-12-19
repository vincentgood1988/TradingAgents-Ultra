import { beforeEach, describe, expect, it, vi } from 'vitest'

import { createRenderHarness, withHarnessHooks } from '../test/renderHarness'

/**
 * 卡H2：画布高度不再写死 720，改为按内容宽高比（1642 / 790）跟随容器宽度；
 * 卡H2c：免责声明复用报告页的 ReportDisclaimer，放在工作流卡片之外、卡片正下方。
 *
 * 这是受控 hooks 渲染器：组件函数被直接调用，子树以元素形式留在树上，
 * 样式与子组件顺序都从元素树读，不读源码字符串。
 */
const RENDER = createRenderHarness()

vi.mock('react', async (importOriginal) => ({
    ...withHarnessHooks(await importOriginal<typeof import('react')>(), RENDER),
}))

// 画布组件只把 ReactFlow 当成元素放进树里，不挂载真正的图形库
vi.mock('@xyflow/react', () => ({
    ReactFlow: () => null,
    Handle: () => null,
    Position: { Left: 'left', Right: 'right', Top: 'top', Bottom: 'bottom' },
    MarkerType: { ArrowClosed: 'arrowClosed' },
}))

const store = vi.hoisted(() => ({
    state: {
        agents: [] as Array<{ name: string; status: string }>,
        isAnalyzing: false,
        streamingSections: {} as Record<string, unknown>,
        report: null as Record<string, unknown> | null,
        currentHorizon: null as string | null,
    },
}))

vi.mock('@/stores/analysisStore', () => ({
    useAnalysisStore: () => store.state,
}))

const globals = globalThis as unknown as Record<string, unknown>
globals.window = {
    requestAnimationFrame: () => 1,
    cancelAnimationFrame: () => {},
    addEventListener: () => {},
    removeEventListener: () => {},
    setTimeout: () => 1,
    clearTimeout: () => {},
}

const { default: AgentCollaboration } = await import('@/components/AgentCollaboration')
const { ReportDisclaimer } = await import('@/components/ReportViewer')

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

function textOf(node: unknown): string {
    if (typeof node === 'string') return node
    if (typeof node === 'number') return String(node)
    if (Array.isArray(node)) return node.map(textOf).join('')
    if (isEl(node)) return textOf(node.props.children)
    return ''
}

const childrenOf = (value: unknown): unknown[] => (Array.isArray(value) ? value : [value])

function mount() {
    RENDER.mount(() => (AgentCollaboration as unknown as ViewFn)({
        onSelectSection: () => {},
        onOpenDebate: () => {},
    }))
    RENDER.round()
}

beforeEach(() => {
    RENDER.reset()
    store.state.agents = []
    store.state.isAnalyzing = false
    store.state.streamingSections = {}
    store.state.report = null
    store.state.currentHorizon = null
})

describe('Agent 协作画布 · 底部空白收拢与免责声明', () => {
    it('画布容器不再写死 720 高度，改按内容宽高比自适应', () => {
        mount()

        const tree = collect(RENDER.tree())
        const canvas = tree.find(el => el.props.className === 'agent-canvas')
        expect(canvas, '找不到画布容器').toBeTruthy()

        const style = canvas!.props.style as Record<string, unknown>
        expect(style.height, '画布不得再带固定行内高度').toBeUndefined()
        expect(style.aspectRatio, '画布高度应由内容宽高比 1642 / 790 决定').toBe('1642 / 790')
        expect(style.width, '画布宽度跟随容器').toBe('100%')
        // 窄屏下 fitView 有 minZoom 0.72 下限：790 × 0.72 = 568.8，向上取整 569。
        // 不设这个下限，按比例压到 569 以下就会把图上下裁掉。
        expect(style.minHeight, '高度下限保证最小缩放时整张图仍在画布内').toBe(569)

        const fixed720 = tree.filter(
            el => (el.props.style as Record<string, unknown> | undefined)?.height === 720,
        )
        expect(fixed720, '元素树里不得再出现写死的 720 高度').toHaveLength(0)
    })

    it('免责声明在画布之后渲染，且不再位于 .agent-canvas-wrap 内部', () => {
        mount()

        const tree = collect(RENDER.tree())
        const wrap = tree.find(el => el.props.className === 'agent-canvas-wrap')
        expect(wrap, '找不到画布包裹层').toBeTruthy()

        const wrapChildren = childrenOf(wrap!.props.children)
        const fitAt = wrapChildren.findIndex(
            child => isEl(child) && child.props.className === 'agent-canvas-fit',
        )
        expect(fitAt, '找不到画布块').toBeGreaterThanOrEqual(0)
        expect(
            wrapChildren.some(child => collect(child).some(el => el.type === ReportDisclaimer)),
            '.agent-canvas-wrap 只保留画布，不得再含免责声明',
        ).toBe(false)

        const canvasAt = tree.findIndex(el => el.props.className === 'agent-canvas')
        const discAt = tree.findIndex(el => el.type === ReportDisclaimer)
        expect(discAt, '免责声明必须排在画布之后').toBeGreaterThan(canvasAt)
    })

    it('免责声明在工作流卡片的 DOM 子树之外，且排在整张卡片之后', () => {
        mount()

        const tree = collect(RENDER.tree())
        const card = tree.find(
            el => el.type === 'section'
                && typeof el.props.className === 'string'
                && (el.props.className as string).split(/\s+/).includes('card'),
        )
        expect(card, '找不到工作流卡片').toBeTruthy()
        expect(
            collect(card).some(el => el.type === ReportDisclaimer),
            '免责声明不得落在 section.card 的 DOM 子树内',
        ).toBe(false)

        const discAt = tree.findIndex(el => el.type === ReportDisclaimer)
        expect(discAt, '免责声明应排在整张卡片之后').toBeGreaterThan(tree.lastIndexOf(card!))

        const discBox = tree.find(el => el.props.className === 'mt-3')
        expect(discBox, '找不到免责声明外层容器').toBeTruthy()
        expect(
            collect(discBox).some(el => el.type === ReportDisclaimer),
            '免责声明外层容器应直接包住免责声明',
        ).toBe(true)
    })

    it('免责声明文案与报告页共用同一个组件与同一份文案', () => {
        mount()

        const collabDisclaimer = collect(RENDER.tree()).find(el => el.type === ReportDisclaimer)
        expect(collabDisclaimer, '智能分析页画布下应有免责声明').toBeTruthy()

        // 画布下留的是 ReportDisclaimer 元素本身（同一组件、同一份文案），
        // 按它实际的 type/props 渲染一次，和报告页那一份逐字比对。
        const rendered = (collabDisclaimer!.type as ViewFn)(collabDisclaimer!.props)
        const reportPageDisclaimer = (ReportDisclaimer as unknown as ViewFn)({})
        const collabText = textOf(rendered)
        expect(collabText).toBe(textOf(reportPageDisclaimer))
        expect(collabText).toContain('免责声明')
        expect(collabText).toContain('不构成任何投资建议')
    })
})
