import { beforeEach, describe, expect, it, vi } from 'vitest'

import { createRenderHarness, withHarnessHooks } from '../../test/renderHarness'
import { textOf } from '../../support/text'
import { collect, type El } from './tradingTree'

/**
 * 委托与成交表的两个入口：标的列显示「名称 + 代码」，已成交 / 部分成交行显示「卖出」。
 * 卖出原地弹出下单面板，不跳转、不发起任何下单请求；名称取不到时只显示代码。
 */
const RENDER = createRenderHarness()

vi.mock('react', async (importOriginal) => withHarnessHooks(
    await importOriginal<typeof import('react')>(),
    RENDER,
))

const PREFS = vi.hoisted(() => {
    const rows = [
        { key: 'FUSION_ENABLE_TRADING', operator_enabled: true, user_enabled: true, effective: true },
        { key: 'FUSION_AUTO_EXECUTE', operator_enabled: true, user_enabled: true, effective: true },
    ]
    const find = (key: string) => rows.find(row => row.key === key) ?? null
    return {
        rows,
        rowOf: find,
        operatorOn: (key: string) => find(key)?.operator_enabled === true,
        effectiveOn: (key: string) => find(key)?.effective === true,
    }
})

vi.mock('@/hooks/useFusionPrefs', () => ({
    useFusionPrefs: () => ({
        rows: PREFS.rows,
        loading: false,
        error: '',
        rowOf: PREFS.rowOf,
        operatorOn: PREFS.operatorOn,
        effectiveOn: PREFS.effectiveOn,
        reload: async () => {},
        setEnabled: async () => PREFS.rows[0],
    }),
}))

const NAV = vi.hoisted(() => ({ targets: [] as string[] }))

vi.mock('react-router-dom', async (importOriginal) => ({
    ...(await importOriginal<typeof import('react-router-dom')>()),
    useNavigate: () => (target: string) => { NAV.targets.push(target) },
}))

vi.mock('@/stores/authStore', () => ({
    useAuthStore: (selector: (state: { logout: () => void }) => unknown) => selector({ logout: () => {} }),
}))

type Trade = {
    id: number
    symbol: string
    name: string | null
    side: 'buy' | 'sell'
    side_label: string
    source: 'manual' | 'auto'
    source_label: string
    qty: number
    price: number | null
    price_type: string
    price_type_label: string
    amount: number | null
    status: string
    status_label: string
    order_id: string | null
    is_sim: boolean
    created_at: string
    error_msg: string | null
    gates: never[]
}

function trade(overrides: Partial<Trade>): Trade {
    return {
        id: 1,
        symbol: '600519',
        name: '贵州茅台',
        side: 'buy',
        side_label: '买入',
        source: 'manual',
        source_label: '手动',
        qty: 100,
        price: 10,
        price_type: 'limit',
        price_type_label: '限价',
        amount: 1000,
        status: 'filled',
        status_label: '已成交',
        order_id: 'O-1',
        is_sim: true,
        created_at: '2026-12-02T01:00:00Z',
        error_msg: null,
        gates: [],
        ...overrides,
    }
}

const ACCOUNT = {
    status: 'ok',
    live_enabled: true,
    auto_enabled: false,
    mode: 'sim',
    is_sim: true,
    account: {
        account_id: 'A-1',
        account_type: 'sim',
        account_label: '模拟盘',
        broker: 'MiniQMT',
        connected: true,
        cash: 100000,
        available: 100000,
        market_value: 0,
        total_assets: 100000,
        position_count: 0,
    },
    positions: [{ symbol: '600519', quantity: 100, can_sell: 100, cost_price: 10, market_value: 1000 }],
    limits: {
        max_order: 50000,
        max_daily: 200000,
        position_pct_max: 20,
        daily_order_limit: 10,
        auto_orders_used: 0,
        auto_orders_left: 10,
        today_amount: 0,
        today_orders: 0,
    },
    gates: [],
    notice: { degraded: false, code: '', message: '' },
    order_validity: '当日有效',
    sessions: '09:30-11:30 / 13:00-15:00',
    trades: [] as Trade[],
    count: 0,
}

const API = vi.hoisted(() => ({ calls: [] as string[], account: null as unknown }))

vi.mock('@/services/fusionApi', async (importOriginal) => {
    const actual = await importOriginal<typeof import('@/services/fusionApi')>()
    return {
        ...actual,
        callFusionApi: async (endpoint: string) => {
            API.calls.push(endpoint)
            if (endpoint.startsWith('/v1/fusion/trading/account')) return API.account
            throw new Error(`用例没准备这个请求：${endpoint}`)
        },
    }
})

const { default: Trading } = await import('@/pages/fusion/Trading')
const { default: Btn } = await import('@/components/ui/Btn')
const { default: Field } = await import('@/components/ui/Field')
const { default: SegGroup } = await import('@/components/ui/SegGroup')
const { default: Modal } = await import('@/components/ui/Modal')

const els = () => collect(RENDER.tree())
const rows = () => els().filter(el => el.type === 'tr').slice(1)
const childrenText = (el: El) => textOf(el.props.children).trim()
const buttonsOf = (row: El) =>
    collect(row).filter(el => el.type === 'button' || el.type === Btn)
const buttonByText = (row: El, label: string) =>
    buttonsOf(row).find(button => childrenText(button) === label)

async function flush(): Promise<void> {
    for (let i = 0; i < 10; i += 1) await Promise.resolve()
}

async function mountWith(trades: Trade[], positions: typeof ACCOUNT.positions = ACCOUNT.positions): Promise<void> {
    API.account = { ...ACCOUNT, positions, trades, count: trades.length }
    API.calls = []
    NAV.targets = []
    RENDER.reset()
    RENDER.mount(() => (Trading as unknown as () => unknown)())
    RENDER.round()
    await flush()
    RENDER.round()
}

beforeEach(() => {
    RENDER.reset()
})

describe('委托与成交表 · 标的名称', () => {
    it('有名称时显示「名称 + 代码」', async () => {
        await mountWith([trade({ id: 1, name: '贵州茅台', symbol: '600519' })])
        expect(textOf(rows()[0])).toContain('贵州茅台')
        expect(textOf(rows()[0])).toContain('600519')
    })

    it('名称为空时只显示代码，不留空占位', async () => {
        await mountWith([trade({ id: 2, name: null, symbol: '000001', status: 'cancelled', status_label: '已撤单' })])
        const text = textOf(rows()[0])
        expect(text).toContain('000001')
        expect(text).not.toContain('null')
        expect(text).not.toContain('undefined')
    })
})

describe('委托与成交表 · 卖出按钮', () => {
    it('已成交与部分成交才有「卖出」；待成交只有撤单，已撤单两者都没有', async () => {
        await mountWith([
            trade({ id: 1, status: 'filled', status_label: '已成交', order_id: 'O-1' }),
            trade({ id: 2, status: 'partially_filled', status_label: '部分成交', order_id: 'O-2' }),
            trade({ id: 3, status: 'submitted', status_label: '待成交', order_id: 'O-3' }),
            trade({ id: 4, status: 'cancelled', status_label: '已撤单', order_id: 'O-4' }),
        ])
        const tableRows = rows()
        expect(buttonByText(tableRows[0], '卖出')).toBeTruthy()
        expect(buttonByText(tableRows[0], '监控')).toBeTruthy()
        expect(buttonByText(tableRows[1], '卖出')).toBeTruthy()
        expect(buttonByText(tableRows[1], '监控')).toBeTruthy()
        expect(buttonByText(tableRows[2], '卖出')).toBeUndefined()
        expect(buttonByText(tableRows[2], '监控')).toBeUndefined()
        expect(buttonByText(tableRows[2], '撤单')).toBeTruthy()
        expect(buttonByText(tableRows[3], '卖出')).toBeUndefined()
        expect(buttonByText(tableRows[3], '监控')).toBeUndefined()
        expect(buttonByText(tableRows[3], '撤单')).toBeUndefined()
    })

    it('持仓为 0 的已成交行不显示卖出与监控，操作列回到 —', async () => {
        await mountWith([trade({ id: 1, symbol: '000001', status: 'filled' })], [])
        const row = rows()[0]
        expect(buttonByText(row, '卖出')).toBeUndefined()
        expect(buttonByText(row, '监控')).toBeUndefined()
        expect(childrenText(row)).toContain('—')
    })

    it('持仓为 0 的待成交行仍可撤单', async () => {
        await mountWith([trade({ id: 1, symbol: '000001', status: 'submitted' })], [])
        const row = rows()[0]
        expect(buttonByText(row, '撤单')).toBeTruthy()
        expect(buttonByText(row, '卖出')).toBeUndefined()
        expect(buttonByText(row, '监控')).toBeUndefined()
    })

    it('点「卖出」原地弹出下单面板：不跳转，弹窗里的标的与方向已固定', async () => {
        await mountWith([trade({ id: 1, symbol: '600519', status: 'filled' })])
        buttonByText(rows()[0], '卖出')!.props.onClick()
        RENDER.round()

        expect(NAV.targets).toEqual([])
        const modal = els().find(el => el.type === Modal && el.props.title === '卖出下单')
        expect(modal?.props.open).toBe(true)
        const formEls = collect(modal!.props.children)
        const symbolField = formEls.find(el => el.type === Field && el.props.id === 'sell-symbol')
        const sideGroup = formEls.find(el => el.type === SegGroup && el.props.ariaLabel === '方向')
        expect(symbolField?.props.value).toBe('600519')
        expect(symbolField?.props.readOnly).toBe(true)
        expect(sideGroup?.props.value).toBe('sell')
        // 打开弹窗只读账户，不发起任何下单请求
        expect(API.calls).toEqual(['/v1/fusion/trading/account?limit=50'])
    })
})
