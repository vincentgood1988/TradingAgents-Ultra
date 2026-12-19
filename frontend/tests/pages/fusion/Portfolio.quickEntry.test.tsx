import { beforeEach, describe, expect, it, vi } from 'vitest'

import { createRenderHarness, withHarnessHooks } from '../../test/renderHarness'
import { textOf } from '../../support/text'

/**
 * 持仓跟踪两处「卖出」：详细版排在「发起分析」之前，简洁版是最后一列「操作」。
 * 两处都只做 `/trading?symbol=…&side=sell` 的带参跳转，不发起下单请求。
 */
const RENDER = createRenderHarness()

vi.mock('react', async (importOriginal) => ({
    ...withHarnessHooks(await importOriginal<typeof import('react')>(), RENDER),
    // 页面用的 useLayoutEffect 在这套无 DOM 的挂载器里按 effect 处理即可。
    useLayoutEffect: RENDER.hooks.useEffect,
}))

vi.mock('react-router-dom', async (importOriginal) => ({
    ...(await importOriginal<typeof import('react-router-dom')>()),
    useNavigate: () => () => {},
}))

const IMPORTS = {
    positions: [
        {
            symbol: '600519',
            name: '贵州茅台',
            source: 'manual',
            current_position: 100,
            available_position: 100,
            average_cost: 1400,
            market_value: 150000,
            current_position_pct: 100,
            last_imported_at: '2026-12-02T07:00:00',
        },
    ],
    last_synced_at: '2026-12-02T07:00:00',
    summary: { positions: 1 },
}

const JOBS = {
    jobs: [],
    count: 0,
    default_cron: '30 15 * * 1-5',
    holdings: { count: 1, market_value: 150000, symbols: ['600519'] },
    positions: [{ symbol: '600519', quantity: 100, cost_price: 1400, status: 'ok' }],
}

const API_CALLS = vi.hoisted(() => [] as string[])

vi.mock('@/services/fusionApi', () => ({
    callFusionApi: async (url: string) => {
        API_CALLS.push(url)
        return url.includes('/portfolio/imports') ? IMPORTS : JOBS
    },
}))

vi.mock('@/services/api', async (importOriginal) => {
    const actual = await importOriginal<typeof import('@/services/api')>()
    return {
        ...actual,
        api: {
            ...actual.api,
            getKline: async () => ({ candles: [] }),
            getDashboardTrackingBoard: async () => ({ items: [] }),
        },
    }
})

const { default: Portfolio } = await import('@/pages/fusion/Portfolio')

type El = { type: unknown; props: Record<string, any> }

const isEl = (value: unknown): value is El =>
    typeof value === 'object' && value !== null && 'props' in value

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

const els = () => collect(RENDER.tree())
const sellLinks = () => els().filter(el => typeof el.props.to === 'string' && el.props.to.startsWith('/trading?'))

async function flush(): Promise<void> {
    for (let i = 0; i < 20; i += 1) await Promise.resolve()
}

async function mount(): Promise<void> {
    vi.stubGlobal('window', {
        setInterval: () => 1,
        clearInterval: () => {},
    })
    RENDER.reset()
    RENDER.mount(() => (Portfolio as unknown as () => unknown)())
    RENDER.round()
    await flush()
    RENDER.round()
}

beforeEach(() => {
    RENDER.reset()
})

describe('持仓跟踪 · 卖出入口', () => {
    it('详细版在「发起分析」之前插入「卖出」，跳到带参交易页', async () => {
        await mount()
        const links = sellLinks()
        expect(links).toHaveLength(1)
        expect(links[0].props.to).toBe('/trading?symbol=600519&side=sell')

        const tos = els().filter(el => typeof el.props.to === 'string').map(el => el.props.to as string)
        const sellIndex = tos.indexOf('/trading?symbol=600519&side=sell')
        const analysisIndex = tos.indexOf('/analysis?symbol=600519')
        const reportIndex = tos.indexOf('/reports?symbol=600519')
        expect(sellIndex).toBeGreaterThan(-1)
        expect(sellIndex).toBeLessThan(analysisIndex)
        expect(analysisIndex).toBeLessThan(reportIndex)
    })

    it('简洁版最后一列是「操作」，行内「卖出」右对齐', async () => {
        await mount()
        const compact = els().find(el => el.type === 'button' && textOf(el.props.children).trim() === '简洁版')
        expect(compact, '找不到简洁版切换').toBeTruthy()
        compact!.props.onClick()
        RENDER.round()

        const headers = els().filter(el => el.type === 'th').map(el => ({ text: textOf(el).trim(), className: el.props.className }))
        expect(headers.at(-1)).toEqual({ text: '操作', className: 'py-2 text-right' })

        const sellCell = els().find(
            el => el.type === 'td'
                && el.props.className === 'py-2 text-right'
                && collect(el).some(child => child.props.to === '/trading?symbol=600519&side=sell'),
        )
        expect(sellCell).toBeTruthy()
    })
})
