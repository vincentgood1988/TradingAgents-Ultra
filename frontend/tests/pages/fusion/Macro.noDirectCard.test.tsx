import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { createRenderHarness, withHarnessHooks } from '../../test/renderHarness'

/**
 * V4-16：「统计局数据直连」卡（5 个数据集状态 + 全部重新同步）已迁到运营端总览看板。
 * 这里钉用户端这一侧的结果：那张卡与它自带的同步按钮都不再出现，页面其余部分照常渲染。
 */
const RENDER = createRenderHarness()

vi.mock('react', async (importOriginal) => withHarnessHooks(await importOriginal<typeof import('react')>(), RENDER))

const { default: Macro } = await import('@/pages/fusion/Macro')
const fusion = await import('@/services/fusionApi')

const CYCLE = {
    status: 'ok',
    demo: false,
    snapshot_date: '2026-11-10',
    data_date: '2026-10',
    stale: false,
    message: '',
    cycle: { quadrant: '', subtitle: '', growth: '', inflation: '', asset: '', position: '', phases: [], conclusion: [] },
    kondratiev: {},
    policy: {},
    indicators: [],
    industry_map: [],
}

const STAT = {
    status: 'ok',
    demo: false,
    snapshot_date: '2026-11-10',
    data_date: '2026-10',
    stale: false,
    message: '',
    dataset_periods: { pmi: '2026-10' },
    datasets: [
        { key: 'pmi', name: 'PMI 月度', path: 'stats.gov.cn / 月度数据', status: 'synced', status_label: '已同步', tone: 'emerald', count: 46, period: '2026-10' },
    ],
    total_rows: 46,
    indicators: [],
}

type El = { type: unknown; props: Record<string, unknown> }

const isEl = (value: unknown): value is El =>
    typeof value === 'object' && value !== null && '$$typeof' in value && 'props' in value

function textOf(node: unknown): string {
    if (typeof node === 'string') return node
    if (typeof node === 'number') return String(node)
    if (Array.isArray(node)) return node.map(textOf).join('')
    if (isEl(node)) return textOf(node.props.children)
    return ''
}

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

async function settle() {
    for (let turn = 0; turn < 20; turn += 1) {
        await Promise.resolve()
        if (RENDER.dirty()) RENDER.round()
    }
}

async function mountLoaded() {
    RENDER.mount(Macro as unknown as () => unknown)
    RENDER.round()
    for (const timer of RENDER.timers) timer.fn()
    await settle()
}

describe('宏观周期页不再承载直连清单', () => {
    beforeEach(() => {
        vi.restoreAllMocks()
        vi.spyOn(console, 'error').mockImplementation(() => {})
        vi.stubGlobal('window', {
            location: { search: '' },
            setTimeout: (fn: () => void) => {
                RENDER.timers.push({ fn })
                return RENDER.timers.length
            },
            clearTimeout: () => {},
        })
        vi.spyOn(fusion, 'callFusionApi').mockImplementation(((url: string) =>
            Promise.resolve(structuredClone(url.includes('/macro/cycle') ? CYCLE : STAT))) as never)
    })

    afterEach(() => {
        RENDER.reset()
        vi.unstubAllGlobals()
        vi.restoreAllMocks()
    })

    it('页面上没有「统计局数据直连」卡与「全部重新同步」按钮', async () => {
        await mountLoaded()
        const text = textOf(RENDER.tree())
        expect(text).not.toContain('统计局数据直连')
        expect(text).not.toContain('全部重新同步')
        expect(text).not.toContain('直连清单与同步状态')
        // 卡里的逐数据集期/计数单元也一并不在了。
        expect(collect(RENDER.tree()).filter(el => typeof el.props['data-dataset-period'] === 'string')).toEqual([])
        expect(collect(RENDER.tree()).filter(el => typeof el.props['data-dataset-count'] === 'string')).toEqual([])
    })

    it('页面其余部分照常渲染：页头与手动同步入口都还在', async () => {
        await mountLoaded()
        const headers = collect(RENDER.tree()).filter(el => el.type === 'h1').map(textOf)
        expect(headers).toContain('宏观周期')
        expect(textOf(RENDER.tree())).toContain('手动同步')
    })
})
