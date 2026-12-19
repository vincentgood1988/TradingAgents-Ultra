import { readFileSync } from 'node:fs'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { createRenderHarness, withHarnessHooks } from '../../test/renderHarness'

/**
 * 板块热力矩阵的缩放口径：只缩放、不加条数上限。
 * 55 条（> 54）走紧凑类，54 条仍走默认类；紧凑类的尺寸从真的 design-system.css 里读，
 * 不读源码字符串，也不夹带条数截断。
 */
const RENDER = createRenderHarness()

vi.mock('react', async (importOriginal) => withHarnessHooks(await importOriginal<typeof import('react')>(), RENDER))

const { default: Sector } = await import('@/pages/fusion/Sector')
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

const CSS_SOURCE = readFileSync(new URL('../../../src/styles/design-system.css', import.meta.url), 'utf8')

/** 从真样式表里取某个选择器的声明块；找不到就返回 null，不造假值。 */
function declarations(selector: string): Record<string, string> | null {
    const css: string = CSS_SOURCE.replace(/\/\*[\s\S]*?\*\//g, '')
    for (const match of css.matchAll(/([^{}]+)\{([^{}]*)\}/g)) {
        const selectors = match[1].split(',').map((part: string) => part.trim())
        if (!selectors.includes(selector)) continue
        const decls: Record<string, string> = {}
        match[2].split(';').forEach((pair: string) => {
            const at = pair.indexOf(':')
            if (at < 0) return
            decls[pair.slice(0, at).trim()] = pair.slice(at + 1).trim()
        })
        return decls
    }
    return null
}

function cell(index: number) {
    return {
        sector_code: `BK${index}`,
        sector_name: `板块${index}`,
        change_pct: 1.5,
        net_inflow: 1.0e8,
        net_inflow_5d: 2.0e8,
        turnover: 2.0,
        breadth: 60.0,
        heat: 50.0,
        heat_level: '温和',
        direction: 'up',
        rotation_score: 10.0,
        rotation_state: '转强',
        rank: index,
        prev_rank: index,
        theme: '',
        leader: '示例股',
    }
}

function payload(count: number) {
    return {
        status: 'ok',
        demo: false,
        trade_date: '2026-11-10',
        data_date: '2026-11-10',
        updated_at: '2026-11-10 15:30:00',
        degraded: false,
        message: '',
        weights: {},
        levels: [],
        sectors: Array.from({ length: count }, (_, index) => cell(index + 1)),
        rotation_trend: [],
        flow_ranking: [],
        signals: [],
        summary: {
            total: count,
            up: count,
            down: 0,
            bull: 0,
            bear: 0,
            neutral: count,
            average_heat: 50.0,
            levels: {},
        },
    }
}

async function mountWith(count: number) {
    vi.spyOn(fusion, 'callFusionApi').mockImplementation((() => Promise.resolve(payload(count))) as never)
    RENDER.mount(Sector as unknown as () => unknown)
    RENDER.round()
    for (let turn = 0; turn < 20; turn += 1) {
        await Promise.resolve()
        if (RENDER.dirty()) RENDER.round()
    }
}

function gridClasses(): string {
    const grid = collect(RENDER.tree()).find(
        el => typeof el.props.className === 'string' && (el.props.className as string).split(' ').includes('heat-grid')
    )
    return String(grid?.props.className ?? '')
}

describe('板块热力矩阵缩放', () => {
    beforeEach(() => {
        vi.restoreAllMocks()
        vi.stubGlobal('window', { location: { search: '' } })
    })

    afterEach(() => {
        RENDER.reset()
        vi.unstubAllGlobals()
        vi.restoreAllMocks()
    })

    it('55 条走紧凑类：列数 12、字号与内边距减半，且一条都不截断', async () => {
        await mountWith(55)

        expect(gridClasses()).toBe('heat-grid heat-grid-compact')

        const base = declarations('.heat-cell')
        const compact = declarations('.heat-grid-compact .heat-cell')
        expect(base, '.heat-cell 基础样式必须在样式表里').not.toBeNull()
        expect(compact, '紧凑态的内边距与字号必须在样式表里').not.toBeNull()
        expect(compact?.padding).toBe('5px 4px')
        expect(compact?.['font-size']).toBe('10px')
        // 正好是现值一半，不是另发明的尺寸
        expect(base?.padding).toBe('10px 8px')
        expect(base?.['font-size']).toBe('12px')

        expect(declarations('.heat-grid-compact')?.['grid-template-columns']).toBe('repeat(12, minmax(0, 1fr))')
        expect(declarations('.heat-grid')?.['grid-template-columns']).toBe('repeat(6, minmax(0, 1fr))')

        // 不加条数上限：55 条照旧全部渲染
        const names = collect(RENDER.tree()).filter(el => typeof el.props.className === 'string' && el.props.className === 'heat-name')
        expect(names).toHaveLength(55)
    })

    it('54 条不带紧凑类：边界以下维持默认尺寸', async () => {
        await mountWith(54)

        expect(gridClasses()).toBe('heat-grid')
        const names = collect(RENDER.tree()).filter(el => typeof el.props.className === 'string' && el.props.className === 'heat-name')
        expect(names).toHaveLength(54)
    })
})
