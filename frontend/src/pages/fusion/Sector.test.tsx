import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { createRenderHarness, withHarnessHooks } from '../../../tests/test/renderHarness'
import { textOf } from '../../../tests/support/text'

/**
 * 板块轮动页 U3 骨架屏（§11.5.2 / §11.6）：没有 jsdom，用受控 hooks 把页面挂起来，
 * 从渲染出来的元素树上读断言。加载中看骨架 + a11y，加载完成后骨架消失、空态仍走 EmptyState。
 */
const RENDER = createRenderHarness()

vi.mock('react', async (importOriginal) => withHarnessHooks(await importOriginal<typeof import('react')>(), RENDER))

const { default: Sector } = await import('@/pages/fusion/Sector')
const { default: SectorSkeleton } = await import('@/components/fusion/SectorSkeleton')
const { default: EmptyState } = await import('@/components/ui/EmptyState')
const fusion = await import('@/services/fusionApi')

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

/** 用 Set 兜住组件函数身份比较，避开 unknown 的 `===` 限制。 */
const SKELETON_TYPES = new Set<unknown>([SectorSkeleton])
const EMPTY_TYPES = new Set<unknown>([EmptyState])

const byType = (members: Set<unknown>) => collect(RENDER.tree()).filter(el => members.has(el.type))

const classNameOf = (el: El): string => (typeof el.props.className === 'string' ? el.props.className : '')

/** 推进微任务，直到所有 setState 生效后的渲染都跑完（Sector 无 setTimeout）。 */
async function settle() {
    for (let turn = 0; turn < 40; turn += 1) {
        await Promise.resolve()
        if (RENDER.dirty()) RENDER.round()
    }
}

function deferred<T>() {
    let resolve!: (value: T) => void
    const promise = new Promise<T>(res => {
        resolve = res
    })
    return { promise, resolve }
}

async function mountSector() {
    RENDER.mount(Sector as unknown as () => unknown)
    RENDER.round()
}

const EMPTY_PAYLOAD = {
    status: 'ok',
    demo: false,
    trade_date: '',
    data_date: '',
    updated_at: '',
    degraded: false,
    message: '',
    weights: {},
    levels: [],
    sectors: [],
    rotation_trend: [],
    flow_ranking: [],
    signals: [],
    summary: { total: 0, up: 0, down: 0, bull: 0, bear: 0, neutral: 0, average_heat: 0, levels: {} },
}

const LOADED_PAYLOAD = {
    ...EMPTY_PAYLOAD,
    trade_date: '2026-11-10',
    sectors: [{ sector_code: 'BK1', sector_name: '半导体', change_pct: 2.6 }],
    rotation_trend: [{ sector_name: '半导体', net_inflow_5d: 5.86e9, side: 'up', width: 44, direction: 'up', rotation_state: '转强' }],
    flow_ranking: [{ sector_name: '半导体', net_inflow_5d: 5.86e9, change_pct: 2.6, direction: 'up', rotation_state: '转强', driver: '政策催化' }],
    signals: [{ key: 'k1', title: '半导体 · 强势轮动', direction: '净流入', amount: 5.86e9, tone: 'rose', summary: '资金连续 3 日净流入。', members: [] }],
}

describe('板块轮动页 U3 骨架屏', () => {
    beforeEach(() => {
        vi.restoreAllMocks()
        vi.stubGlobal('window', { location: { search: '' } })
    })

    afterEach(() => {
        RENDER.reset()
        vi.unstubAllGlobals()
        vi.restoreAllMocks()
    })

    it('加载中：4 处卡体渲染骨架，且骨架带 aria-busy / aria-hidden / sr-only 文案', async () => {
        const pending = deferred<unknown>()
        vi.spyOn(fusion, 'callFusionApi').mockImplementation((() => pending.promise) as never)
        await mountSector()

        // 页面级：4 处 loading 分支都换成了骨架，且不再出现 loading 态的 EmptyState
        const skeletons = byType(SKELETON_TYPES)
        expect(skeletons).toHaveLength(4)
        expect(skeletons.map(el => String(el.props.variant)).sort()).toEqual(['flow', 'heat', 'signal', 'trend'])
        expect(byType(EMPTY_TYPES)).toHaveLength(0)

        // 骨架自身 a11y：容器 aria-busy、视觉块 aria-hidden、sr-only 文案含「加载中」
        RENDER.reset()
        RENDER.mount(() => SectorSkeleton({ variant: 'heat' }))
        RENDER.round()
        const nodes = collect(RENDER.tree())
        expect(nodes.filter(el => el.props['aria-busy'] === 'true')).toHaveLength(1)
        expect(nodes.some(el => el.props['aria-hidden'] === 'true')).toBe(true)
        const srOnly = nodes.filter(el => classNameOf(el).split(' ').includes('sr-only'))
        expect(srOnly).toHaveLength(1)
        expect(textOf(srOnly[0].props.children)).toContain('加载中')
    })

    it('空态：加载完成后不出现骨架，卡体仍走 EmptyState(empty)（role=status）', async () => {
        vi.spyOn(fusion, 'callFusionApi').mockImplementation((() => Promise.resolve(EMPTY_PAYLOAD)) as never)
        await mountSector()
        await settle()

        expect(byType(SKELETON_TYPES)).toHaveLength(0)
        const empties = byType(EMPTY_TYPES)
        expect(empties.length).toBeGreaterThan(0)
        expect(empties.every(el => el.props.state === 'empty')).toBe(true)

        // EmptyState(empty) 的语义映射是 role="status"
        RENDER.reset()
        RENDER.mount(() => EmptyState({ state: 'empty', title: '暂无板块信号' }))
        RENDER.round()
        expect((RENDER.tree() as El).props.role).toBe('status')
    })

    it('首次加载完成后不再出现骨架（刷新不重挂）', async () => {
        vi.spyOn(fusion, 'callFusionApi').mockImplementation((() => Promise.resolve(LOADED_PAYLOAD)) as never)
        await mountSector()
        await settle()

        expect(byType(SKELETON_TYPES)).toHaveLength(0)
        const grids = collect(RENDER.tree()).filter(el => classNameOf(el).split(' ').includes('heat-grid'))
        expect(grids).toHaveLength(1)
    })
})
