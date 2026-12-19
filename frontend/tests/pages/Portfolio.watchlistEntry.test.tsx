import { beforeEach, describe, expect, it, vi } from 'vitest'

import { createRenderHarness, withHarnessHooks } from '../test/renderHarness'
import { textOf } from '../support/text'

/**
 * 自选列表每行新增「买入」：排在「分析」之后、「删除」之前，
 * 只做 /trading?symbol=…&side=buy 的带参跳转，不发起下单请求。
 */
const RENDER = createRenderHarness()

vi.mock('react', async (importOriginal) => ({
    ...withHarnessHooks(await importOriginal<typeof import('react')>(), RENDER),
    useLayoutEffect: RENDER.hooks.useEffect,
}))

const NAV = vi.hoisted(() => ({ targets: [] as string[] }))

vi.mock('react-router-dom', async (importOriginal) => ({
    ...(await importOriginal<typeof import('react-router-dom')>()),
    useNavigate: () => (target: string) => { NAV.targets.push(target) },
}))

const OVERVIEW = {
    watchlist: [{ id: 'w1', symbol: '600519', name: '贵州茅台', sort_order: 0, created_at: '2026-12-01', has_scheduled: false }],
    scheduled: [],
    latest_reports: [],
}

const CALLS = vi.hoisted(() => ({ overview: 0 }))

vi.mock('@/services/api', async (importOriginal) => {
    const actual = await importOriginal<typeof import('@/services/api')>()
    return {
        ...actual,
        api: {
            ...actual.api,
            getPortfolioOverview: async () => {
                CALLS.overview += 1
                return OVERVIEW
            },
        },
    }
})

const { default: Portfolio } = await import('@/pages/Portfolio')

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

async function flush(): Promise<void> {
    for (let i = 0; i < 20; i += 1) await Promise.resolve()
}

async function mount(): Promise<void> {
    RENDER.reset()
    RENDER.mount(() => (Portfolio as unknown as () => unknown)())
    RENDER.round()
    await flush()
    RENDER.round()
}

beforeEach(() => {
    RENDER.reset()
    NAV.targets = []
    CALLS.overview = 0
    vi.stubGlobal('document', { addEventListener: () => {}, removeEventListener: () => {} })
})

describe('自选列表 · 买入入口与页头选股入口', () => {
    it('「买入」夹在「分析」与「删除」之间；选股入口在页头徽标之后，底部不再有深入分析卡', async () => {
        await mount()
        expect(CALLS.overview).toBe(1)

        const childrenText = (el: El) => textOf(el.props.children).trim()

        const pageHeadRow = els().find(
            el => el.type === 'div'
                && el.props.className === 'row'
                && textOf(el).includes('定时任务 0 / 10'),
        )
        expect(pageHeadRow, '找不到页头徽标行').toBeTruthy()
        const headEls = collect(pageHeadRow)
        const scheduledBadge = headEls.find(el => childrenText(el) === '定时任务 0 / 10')
        const pickerBtn = headEls.find(el => childrenText(el) === '打开选股中心 →')
        expect(scheduledBadge, '找不到「定时任务」徽标').toBeTruthy()
        expect(pickerBtn, '找不到「打开选股中心」按钮').toBeTruthy()
        expect(headEls.indexOf(pickerBtn!)).toBeGreaterThan(headEls.indexOf(scheduledBadge!))

        pickerBtn!.props.onClick()
        expect(NAV.targets).toEqual(['/picker'])
        NAV.targets = []

        expect(els().some(el => typeof el.props.title === 'string' && el.props.title.includes('深入分析'))).toBe(false)
        expect(textOf(RENDER.tree())).not.toContain('深入分析')

        const buy = els().find(el => el.type === 'button' && childrenText(el) === '买入')
        expect(buy, '找不到「买入」按钮').toBeTruthy()

        const row = els().find(
            el => el.type === 'div'
                && el.props.className === 'row-between'
                && collect(el).some(child => child === buy),
        )
        expect(row).toBeTruthy()
        const buttons = collect(row).filter(el => el.type === 'button')
        const analyze = buttons.find(el => textOf(el.props.children).trim() === '分析')
        const remove = buttons.find(el => el.props.title === '移除自选')
        expect(analyze).toBeTruthy()
        expect(remove).toBeTruthy()
        expect(buttons.indexOf(analyze!)).toBeLessThan(buttons.indexOf(buy!))
        expect(buttons.indexOf(buy!)).toBeLessThan(buttons.indexOf(remove!))

        buy!.props.onClick()
        expect(NAV.targets).toEqual(['/trading?symbol=600519&side=buy'])
        expect(CALLS.overview).toBe(1)
    })
})
