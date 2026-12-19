import { describe, expect, it, vi } from 'vitest'

import { createRenderHarness, withHarnessHooks } from '../../test/renderHarness'
import { collect, isEl, type El } from './tradingTree'

/**
 * 交易页没有 jsdom：用受控 hooks 把页面真的挂起来，按输入 → 提交 → 二次确认 → 后端拒绝
 * 这条真实路径驱动。重点看两件事：
 *   1) 业务性拒单的提示在紧随其后的账户刷新成功之后仍在；
 *   2) 刷新账户只清读取错误，不清下单错误。
 */
const RENDER = createRenderHarness()

vi.mock('react', async (importOriginal) => withHarnessHooks(
    await importOriginal<typeof import('react')>(),
    RENDER,
))

const API = vi.hoisted(() => ({
    accountCalls: 0,
    orderError: '',
    account: {
        status: 'ok',
        live_enabled: true,
        auto_enabled: true,
        mode: 'live',
        is_sim: false,
        account: {
            account_id: 'A-1',
            account_type: 'live',
            account_label: '实盘账户',
            broker: 'MiniQMT',
            connected: true,
            cash: 100000,
            available: 100000,
            market_value: 0,
            total_assets: 100000,
            position_count: 0,
        },
        positions: [],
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
        trades: [],
        count: 0,
    },
}))

const PREFS = vi.hoisted(() => {
    const keys = {
        trading: 'FUSION_ENABLE_TRADING',
        autoExecute: 'FUSION_AUTO_EXECUTE',
    }
    const rows = [keys.trading, keys.autoExecute].map(key => ({
        key,
        operator_enabled: true,
        user_enabled: true,
        effective: true,
    }))
    return {
        rows,
        rowOf: (key: string) => rows.find(row => row.key === key) ?? null,
        loading: false,
        error: '',
        reload: async () => {},
        setEnabled: async (key: string) => rows.find(row => row.key === key)!,
    }
})

vi.mock('@/hooks/useFusionPrefs', () => ({
    useFusionPrefs: () => ({
        rowOf: PREFS.rowOf,
        loading: PREFS.loading,
        error: PREFS.error,
        reload: PREFS.reload,
        setEnabled: PREFS.setEnabled,
    }),
}))

vi.mock('react-router-dom', async (importOriginal) => ({
    ...(await importOriginal<typeof import('react-router-dom')>()),
    useNavigate: () => () => {},
}))

vi.mock('@/stores/authStore', () => ({
    useAuthStore: (selector: (state: { logout: () => void }) => unknown) => selector({ logout: () => {} }),
}))

vi.mock('@/services/fusionApi', async (importOriginal) => {
    const actual = await importOriginal<typeof import('@/services/fusionApi')>()
    return {
        ...actual,
        callFusionApi: async (endpoint: string) => {
            if (endpoint.startsWith('/v1/fusion/trading/account')) {
                API.accountCalls += 1
                return API.account
            }
            if (endpoint === '/v1/fusion/trading/order') {
                throw new Error(API.orderError)
            }
            throw new Error(`用例没准备这个请求：${endpoint}`)
        },
    }
})

const { default: Trading } = await import('@/pages/fusion/Trading')
const { default: Btn } = await import('@/components/ui/Btn')
const { default: Field } = await import('@/components/ui/Field')
const { default: CheckRow } = await import('@/components/ui/CheckRow')
const { default: EmptyState } = await import('@/components/ui/EmptyState')
const { default: Toast } = await import('@/components/ui/Toast')
const { QTY_LOT_REQUIRED } = await import('@/pages/fusion/tradingDraft')

function textOf(node: unknown): string {
    if (typeof node === 'string' || typeof node === 'number') return String(node)
    if (Array.isArray(node)) return node.map(textOf).join('')
    if (!isEl(node)) return ''
    return textOf(node.props.children)
}

const els = () => collect(RENDER.tree())

function field(id: string): El {
    const found = els().find(el => el.type === Field && el.props.id === id)
    expect(found, `找不到输入框 ${id}`).toBeTruthy()
    return found!
}

function button(label: string): El {
    const found = els().find(el => el.type === Btn && textOf(el.props.children).includes(label))
    expect(found, `找不到按钮「${label}」`).toBeTruthy()
    return found!
}

function errorCard(): El | undefined {
    return els().find(el => el.type === EmptyState && el.props.state === 'error')
}

async function flush(): Promise<void> {
    for (let i = 0; i < 10; i += 1) await Promise.resolve()
}

async function mountLoaded(): Promise<void> {
    RENDER.reset()
    API.accountCalls = 0
    RENDER.mount(() => Trading())
    RENDER.round()
    await flush()
    RENDER.round()
    expect(API.accountCalls).toBe(1)
}

function typeInto(id: string, value: string): void {
    field(id).props.onChange({ target: { value } })
    RENDER.round()
}

/** 走完整条下单路径：填单 → 提交订单 → 勾选 → 确认提交；返回时失败收尾已经跑完。 */
async function submitAndFail(): Promise<void> {
    await mountLoaded()
    typeInto('trade-symbol', '600000')
    typeInto('trade-qty', '100')
    typeInto('trade-price', '10')

    button('提交订单').props.onClick()
    RENDER.round()

    const check = els().find(el => el.type === CheckRow && el.props.id === 'trade-confirm')
    expect(check, '二次确认弹窗里找不到勾选行').toBeTruthy()
    check!.props.onChange(true)
    RENDER.round()

    button('确认提交').props.onClick()
    await flush()
    RENDER.round()
    await flush()
    RENDER.round()
}

describe('下单业务的拒单提示不被随后的刷新清掉', () => {
    it('闸门①关闭：刷新成功之后「实盘交易通道当前已关闭」仍在顶部', async () => {
        API.orderError = '闸门① 实盘交易通道：实盘交易通道当前已关闭，无法下单'
        await submitAndFail()

        // 失败收尾里 reloadAccount() 已成功跑过一次：账户请求从 1 次变成 2 次
        expect(API.accountCalls).toBe(2)
        const card = errorCard()
        expect(card?.props.title).toContain('实盘交易通道当前已关闭')

        // 用户再点一次「刷新账户」也仍然保留：刷新只清读取错误
        button('刷新账户').props.onClick()
        await flush()
        RENDER.round()
        expect(API.accountCalls).toBe(3)
        expect(errorCard()?.props.title).toContain('实盘交易通道当前已关闭')
    })

    it('金额超限的业务性拒单同样留存，而不是只在网络也断时才有提示', async () => {
        API.orderError = '闸门③ 金额上限：单笔金额 ¥60,000.00 超出上限 ¥50,000.00'
        await submitAndFail()

        expect(API.accountCalls).toBe(2)
        expect(errorCard()?.props.title).toContain('单笔金额 ¥60,000.00 超出上限 ¥50,000.00')
    })

    it('用户手动关闭提示时清空，不必等下一笔下单', async () => {
        API.orderError = '闸门① 实盘交易通道：实盘交易通道当前已关闭，无法下单'
        await submitAndFail()
        const card = errorCard()
        expect(card?.props.actionLabel).toBe('关闭提示')
        card!.props.onAction()
        RENDER.round()
        expect(errorCard()).toBeUndefined()
    })

    it('已有下单错误时再触发字段校验：校验只走字段标红与 toast，不覆盖页面错误卡', async () => {
        API.orderError = '闸门① 实盘交易通道：实盘交易通道当前已关闭，无法下单'
        await submitAndFail()

        typeInto('trade-qty', '50')
        button('提交订单').props.onClick()
        RENDER.round()

        // 页面错误卡仍是上一笔后端拒单，不被客户端校验文案顶掉
        expect(errorCard()?.props.title).toContain('实盘交易通道当前已关闭')
        // 校验反馈在 toast 与字段标红上，两处都在
        const toast = els().find(el => el.type === Toast)
        expect(toast?.props.message).toBe(QTY_LOT_REQUIRED)
        expect(field('trade-qty').props['aria-invalid']).toBe('true')
    })

    it('同一位置只有一张错误卡：提交错误与读取错误共用一个渲染位', async () => {
        API.orderError = '闸门① 实盘交易通道：实盘交易通道当前已关闭，无法下单'
        await submitAndFail()
        const errorCards = els().filter(el => el.type === EmptyState && el.props.state === 'error')
        expect(errorCards).toHaveLength(1)
    })
})
