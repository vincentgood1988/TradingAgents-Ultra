import { beforeEach, describe, expect, it, vi } from 'vitest'

import { createRenderHarness, withHarnessHooks } from '../../test/renderHarness'
import { textOf } from '../../support/text'
import { collect, type El } from './tradingTree'

/**
 * 委托行「卖出」改为原地弹窗：
 *   - 点卖出不跳转，直接弹出下单面板；
 *   - 弹窗五个输入项与页面面板同构，标的与方向只读；
 *   - 取消只关闭不发请求；确定先校验，校验通过才走原有的二次确认与下单请求。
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

function trade(overrides: Partial<Trade> = {}): Trade {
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

const API = vi.hoisted(() => ({
    calls: [] as Array<{ endpoint: string; body: unknown }>,
    orderBodies: [] as Array<Record<string, unknown>>,
    account: null as unknown,
}))

vi.mock('@/services/fusionApi', async (importOriginal) => {
    const actual = await importOriginal<typeof import('@/services/fusionApi')>()
    return {
        ...actual,
        callFusionApi: async (endpoint: string, options?: { body?: string }) => {
            API.calls.push({ endpoint, body: options?.body })
            if (endpoint.startsWith('/v1/fusion/trading/account')) return API.account
            if (endpoint === '/v1/fusion/trading/order') {
                API.orderBodies.push(JSON.parse(options?.body ?? '{}'))
                return { trade: { order_id: 'O-9', status_label: '已成交' } }
            }
            throw new Error(`用例没准备这个请求：${endpoint}`)
        },
    }
})

const { default: Trading } = await import('@/pages/fusion/Trading')
const { default: Btn } = await import('@/components/ui/Btn')
const { default: Field } = await import('@/components/ui/Field')
const { default: SegGroup } = await import('@/components/ui/SegGroup')
const { default: CheckRow } = await import('@/components/ui/CheckRow')
const { default: Modal } = await import('@/components/ui/Modal')
const { default: Toast } = await import('@/components/ui/Toast')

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

const els = () => collect(RENDER.tree())

function modal(title: string): El | undefined {
    return els().find(el => el.type === Modal && el.props.title === title && el.props.open === true)
}

const bodyEls = (m: El) => collect(m.props.children)
const footerEls = (m: El) => collect(m.props.footer)

function buttonIn(list: El[], label: string): El {
    const found = list.find(el => el.type === Btn && textOf(el.props.children).trim().includes(label))
    expect(found, `找不到按钮「${label}」`).toBeTruthy()
    return found!
}

function fieldIn(list: El[], id: string): El {
    const found = list.find(el => el.type === Field && el.props.id === id)
    expect(found, `找不到输入框 ${id}`).toBeTruthy()
    return found!
}

function segIn(list: El[], label: string): El {
    const found = list.find(el => el.type === SegGroup && el.props.ariaLabel === label)
    expect(found, `找不到分段控件 ${label}`).toBeTruthy()
    return found!
}

function sellButton(): El {
    const rows = els().filter(el => el.type === 'tr').slice(1)
    const buttons = collect(rows[0]).filter(el => el.type === Btn || el.type === 'button')
    const found = buttons.find(el => textOf(el.props.children).trim() === '卖出')
    expect(found, '委托行里找不到卖出按钮').toBeTruthy()
    return found!
}

async function flush(): Promise<void> {
    for (let i = 0; i < 12; i += 1) await Promise.resolve()
}

async function mountWith(trades: Trade[]): Promise<void> {
    API.account = { ...ACCOUNT, trades, count: trades.length }
    API.calls = []
    API.orderBodies = []
    NAV.targets = []
    RENDER.reset()
    RENDER.mount(() => (Trading as unknown as () => unknown)())
    RENDER.round()
    await flush()
    RENDER.round()
}

function openSell(): El {
    sellButton().props.onClick()
    RENDER.round()
    const m = modal('卖出下单')
    expect(m, '点卖出后应弹出下单面板').toBeTruthy()
    return m!
}

beforeEach(() => {
    RENDER.reset()
})

describe('委托行卖出 · 原地弹窗', () => {
    it('点卖出不跳转，弹窗含五个输入项；标的与方向只读并显示该行值', async () => {
        await mountWith([trade({ id: 1, symbol: '600519', status: 'filled' })])

        const m = openSell()
        expect(NAV.targets).toEqual([])

        const form = bodyEls(m)
        expect(fieldIn(form, 'sell-symbol').props.value).toBe('600519')
        expect(fieldIn(form, 'sell-symbol').props.readOnly).toBe(true)
        expect(fieldIn(form, 'sell-qty').props.value).toBe('')
        expect(fieldIn(form, 'sell-price').props.value).toBe('')
        expect(segIn(form, '方向').props.value).toBe('sell')
        expect(segIn(form, '方向').props.options.every((option: { disabled?: boolean }) => option.disabled)).toBe(true)
        expect(segIn(form, '价格类型').props.value).toBe('limit')

        // 只读账户，不发起任何下单请求
        expect(API.calls.map(call => call.endpoint)).toEqual(['/v1/fusion/trading/account?limit=50'])
    })

    it('点取消只关闭弹窗，不发任何请求', async () => {
        await mountWith([trade({ id: 1 })])

        const m = openSell()
        buttonIn(footerEls(m), '取消').props.onClick()
        RENDER.round()

        expect(modal('卖出下单')).toBeUndefined()
        expect(API.calls.map(call => call.endpoint)).toEqual(['/v1/fusion/trading/account?limit=50'])
        expect(API.orderBodies).toHaveLength(0)
    })

    it('点确定先校验：数量与价格为空时标红提示，不弹二次确认、不发请求', async () => {
        await mountWith([trade({ id: 1 })])

        const m = openSell()
        buttonIn(footerEls(m), '确定').props.onClick()
        RENDER.round()

        expect(modal('请确认本次委托')).toBeUndefined()
        expect(API.orderBodies).toHaveLength(0)
        const latest = modal('卖出下单')!
        const form = bodyEls(latest)
        expect(fieldIn(form, 'sell-qty').props['aria-invalid']).toBe('true')
        expect(fieldIn(form, 'sell-price').props['aria-invalid']).toBe('true')
        expect(textOf(latest.props.children)).toContain('有 2 项未填写或填写有误')
    })

    it('校验通过后走同一套二次确认与下单：提交该行标的与卖出方向，成功后关弹窗并刷新账户', async () => {
        await mountWith([trade({ id: 1, symbol: '600519' })])

        let m = openSell()
        fieldIn(bodyEls(m), 'sell-qty').props.onChange({ target: { value: '100' } })
        RENDER.round()
        m = modal('卖出下单')!
        fieldIn(bodyEls(m), 'sell-price').props.onChange({ target: { value: '10' } })
        RENDER.round()
        m = modal('卖出下单')!
        buttonIn(footerEls(m), '确定').props.onClick()
        RENDER.round()

        const confirm = modal('请确认本次委托')
        expect(confirm, '校验通过后应弹出二次确认').toBeTruthy()
        expect(API.orderBodies).toHaveLength(0)

        const check = collect(confirm!.props.children).find(el => el.type === CheckRow && el.props.id === 'trade-confirm')
        expect(check, '二次确认里找不到勾选行').toBeTruthy()
        check!.props.onChange(true)
        RENDER.round()

        const ready = modal('请确认本次委托')!
        buttonIn(footerEls(ready), '确认提交').props.onClick()
        await flush()
        RENDER.round()
        await flush()
        RENDER.round()

        expect(API.orderBodies).toEqual([{
            symbol: '600519',
            side: 'sell',
            qty: 100,
            price: 10,
            price_type: 'limit',
            confirm_token: expect.any(String),
        }])
        // 两条：初次加载 + 提交成功后刷新
        expect(API.calls.filter(call => call.endpoint.startsWith('/v1/fusion/trading/account'))).toHaveLength(2)
        expect(modal('卖出下单')).toBeUndefined()
        expect(modal('请确认本次委托')).toBeUndefined()
        expect(els().find(el => el.type === Toast)?.props.message).toContain('已生成委托 O-9')

        // 面板草稿没有被弹窗这一次提交清掉或改写
        expect(fieldIn(els(), 'trade-symbol').props.value).toBe('')
    })
})
