import { beforeEach, describe, expect, it, vi } from 'vitest'

import { createRenderHarness, withHarnessHooks } from '../../test/renderHarness'
import { textOf } from '../../support/text'
import { collect, type El } from './tradingTree'

/**
 * 委托与成交卡片：「同步到持仓」按钮。
 *   - 按钮排在四个状态徽标之后；
 *   - 点击 POST /v1/portfolio/sync-from-trading，按返回条数提示；
 *   - 在途期间按钮禁用；失败把后端原因原样提示出来。
 */
const RENDER = createRenderHarness()

vi.mock('react', async (importOriginal) => withHarnessHooks(
    await importOriginal<typeof import('react')>(),
    RENDER,
))

vi.mock('@/hooks/useFusionPrefs', () => ({
    useFusionPrefs: () => ({
        rows: [
            { key: 'FUSION_ENABLE_TRADING', operator_enabled: true, user_enabled: true, effective: true },
            { key: 'FUSION_AUTO_EXECUTE', operator_enabled: true, user_enabled: true, effective: true },
        ],
        loading: false,
        error: '',
        rowOf: (key: string) => ({ key, operator_enabled: true, user_enabled: true, effective: true }),
        reload: async () => {},
        setEnabled: async () => ({}),
    }),
}))

vi.mock('react-router-dom', async (importOriginal) => ({
    ...(await importOriginal<typeof import('react-router-dom')>()),
    useNavigate: () => () => {},
}))

vi.mock('@/stores/authStore', () => ({
    useAuthStore: (selector: (state: { logout: () => void }) => unknown) => selector({ logout: () => {} }),
}))

const API = vi.hoisted(() => ({
    calls: [] as Array<{ endpoint: string; method?: string }>,
    account: null as unknown,
    sync: null as null | (() => Promise<unknown>),
}))

vi.mock('@/services/fusionApi', async (importOriginal) => {
    const actual = await importOriginal<typeof import('@/services/fusionApi')>()
    return {
        ...actual,
        callFusionApi: async (endpoint: string, options?: { method?: string }) => {
            API.calls.push({ endpoint, method: options?.method })
            if (endpoint.startsWith('/v1/fusion/trading/account')) return API.account
            if (endpoint === '/v1/portfolio/sync-from-trading') {
                if (!API.sync) throw new Error('用例没准备同步响应')
                return API.sync()
            }
            throw new Error(`用例没准备这个请求：${endpoint}`)
        },
    }
})

const { default: Trading } = await import('@/pages/fusion/Trading')
const { default: Badge } = await import('@/components/ui/Badge')
const { default: Btn } = await import('@/components/ui/Btn')
const { default: Card } = await import('@/components/ui/Card')
const { default: Toast } = await import('@/components/ui/Toast')

const ACCOUNT = {
    status: 'ok',
    live_enabled: true,
    auto_enabled: true,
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
}

const els = () => collect(RENDER.tree())

function tradeCard(): El {
    const found = els().find(el => el.type === Card && el.props.title === '委托与成交')
    expect(found, '找不到「委托与成交」卡片').toBeTruthy()
    return found!
}

function actionEls(): El[] {
    return collect(tradeCard().props.actions)
}

function syncButton(): El {
    const found = actionEls().find(el => el.type === Btn)
    expect(found, '操作区里找不到「同步到持仓」按钮').toBeTruthy()
    return found!
}

async function flush(): Promise<void> {
    for (let i = 0; i < 12; i += 1) await Promise.resolve()
}

async function mount(): Promise<void> {
    API.calls = []
    API.account = ACCOUNT
    API.sync = null
    RENDER.reset()
    RENDER.mount(() => (Trading as unknown as () => unknown)())
    RENDER.round()
    await flush()
    RENDER.round()
}

async function clickSync(): Promise<void> {
    void syncButton().props.onClick()
    RENDER.round()
    await flush()
    RENDER.round()
}

beforeEach(() => {
    RENDER.reset()
})

describe('委托与成交 · 同步到持仓', () => {
    it('按钮排在四个状态徽标之后', async () => {
        await mount()

        // actions 是一个 Fragment：先摊平，再只看徽标与按钮本身
        const actions = actionEls().filter(el => el.type === Badge || el.type === Btn)
        expect(actions.slice(0, 4).map(el => el.type)).toEqual([Badge, Badge, Badge, Badge])
        expect(textOf(actions[0].props.children)).toContain('待成交')
        expect(textOf(actions[1].props.children)).toContain('部分成交')
        expect(textOf(actions[2].props.children)).toContain('已成交')
        expect(textOf(actions[3].props.children)).toContain('已撤单')
        expect(actions[4].type).toBe(Btn)
        expect(textOf(actions[4].props.children).trim()).toContain('同步到持仓')
    })

    it('点击调用同步端点，成功后按返回条数提示', async () => {
        await mount()
        API.sync = async () => ({ ok: true, synced: 2, source: 'trading' })

        await clickSync()

        expect(API.calls.filter(call => call.endpoint === '/v1/portfolio/sync-from-trading')).toEqual([
            { endpoint: '/v1/portfolio/sync-from-trading', method: 'POST' },
        ])
        const toast = els().find(el => el.type === Toast)
        expect(toast?.props.message).toBe('已同步 2 只标的')
        expect(toast?.props.tone).toBe('success')
    })

    it('在途期间禁用按钮，结束后恢复', async () => {
        await mount()
        let release!: (value: unknown) => void
        API.sync = () => new Promise(resolve => { release = resolve })

        void syncButton().props.onClick()
        RENDER.round()
        expect(syncButton().props.disabled).toBe(true)

        release({ ok: true, synced: 1, source: 'trading' })
        await flush()
        RENDER.round()
        expect(syncButton().props.disabled).toBe(false)
    })

    it('失败时提示后端原因，不静默', async () => {
        await mount()
        API.sync = async () => { throw new Error('券商持仓读取失败') }

        await clickSync()

        const toast = els().find(el => el.type === Toast)
        expect(toast?.props.message).toBe('券商持仓读取失败')
        expect(toast?.props.tone).toBe('error')
    })
})
