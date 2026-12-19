import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { createRenderHarness, withHarnessHooks } from '../../test/renderHarness'

/**
 * 板块热力矩阵的展示排序：格子按涨跌幅降序、空值与非数值排最后，
 * 并且只排展示用的副本，接口返回的 data.sectors 原数组不动。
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

type Cell = { sector_code: string; sector_name: string; change_pct: unknown }

/** 只需排序用得到的字段：板块名与涨跌幅。 */
function cell(name: string, change: unknown): Cell {
    return { sector_code: name, sector_name: name, change_pct: change }
}

/** 页面只读这几个字段，趋势、资金榜与信号留空即可走到热力矩阵。 */
function body(sectors: Cell[]) {
    return {
        status: 'ok', demo: false, trade_date: '2026-11-28', message: '',
        sectors,
        summary: { up: 0, down: 0, average_heat: 50 },
    }
}

async function renderSector(payload: unknown) {
    vi.spyOn(fusion, 'callFusionApi').mockImplementation((() => Promise.resolve(payload)) as never)
    RENDER.mount(Sector as unknown as () => unknown)
    RENDER.round()
    for (let tick = 0; tick < 40; tick += 1) {
        await Promise.resolve()
        if (RENDER.dirty()) RENDER.round()
    }
}

/** 渲染树里热力格子的板块名，按格子出现顺序读。 */
function renderedNames(): string[] {
    return collect(RENDER.tree())
        .filter(el => el.props.className === 'heat-name')
        .map(el => String(el.props.children))
}

describe('板块热力矩阵排序', () => {
    beforeEach(() => {
        vi.restoreAllMocks()
        vi.stubGlobal('window', { location: { search: '' } })
    })

    afterEach(() => {
        RENDER.reset()
        vi.unstubAllGlobals()
        vi.restoreAllMocks()
    })

    it('格子按涨跌幅降序、空值与非数值排最后，且不改动原始数组', async () => {
        const sectors = [
            cell('Z空1', null),
            cell('A14.97', 14.97),
            cell('B11.46', 11.46),
            cell('Z非数', '暂无'),
            cell('C11.22', 11.22),
            cell('Z空2', undefined),
            cell('D6.15', 6.15),
            cell('E5.5', '5.5'),
            cell('F9.31', 9.31),
            cell('G-3.2', -3.2),
        ]
        const payload = body(sectors)
        const originalNames = sectors.map(item => item.sector_name)

        await renderSector(payload)

        expect(renderedNames()).toEqual([
            'A14.97',
            'B11.46',
            'C11.22',
            'F9.31',
            'D6.15',
            'E5.5',
            'G-3.2',
            'Z空1',
            'Z非数',
            'Z空2',
        ])

        expect(payload.sectors).toHaveLength(sectors.length)
        expect(payload.sectors.map(item => item.sector_name)).toEqual(originalNames)
    })
})
