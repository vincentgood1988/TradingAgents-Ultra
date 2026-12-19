import { beforeEach, describe, expect, it, vi } from 'vitest'

import { createRenderHarness, withHarnessHooks } from '../../test/renderHarness'
import { collect, type El } from './tradingTree'

/**
 * 决策卡「买入/卖出」跳进 /trading?symbol=… 时的标的预填。
 *   - 六位代码（裸代码或带 .SH/.SZ 后缀）归一成 6 位裸代码后填进「标的」；
 *   - 非法、空、缺省一律忽略：不填、不报错、不弹提示。
 * 没有 jsdom：受控 hooks 真挂页面，输入框的值从渲染树的 props 上读。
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

const API = vi.hoisted(() => ({
    accountCalls: 0,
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

vi.mock('@/services/fusionApi', async (importOriginal) => {
    const actual = await importOriginal<typeof import('@/services/fusionApi')>()
    return {
        ...actual,
        callFusionApi: async (endpoint: string) => {
            if (endpoint.startsWith('/v1/fusion/trading/account')) {
                API.accountCalls += 1
                return API.account
            }
            throw new Error(`用例没准备这个请求：${endpoint}`)
        },
    }
})

vi.mock('react-router-dom', async (importOriginal) => ({
    ...(await importOriginal<typeof import('react-router-dom')>()),
    useNavigate: () => () => {},
}))

vi.mock('@/stores/authStore', () => ({
    useAuthStore: (selector: (state: { logout: () => void }) => unknown) => selector({ logout: () => {} }),
}))

const { default: Trading } = await import('@/pages/fusion/Trading')
const { default: Field } = await import('@/components/ui/Field')
const { default: SegGroup } = await import('@/components/ui/SegGroup')
const { default: Toast } = await import('@/components/ui/Toast')

const els = () => collect(RENDER.tree())

function symbolField(): El {
    const found = els().find(el => el.type === Field && el.props.id === 'trade-symbol')
    expect(found, '找不到标的输入框').toBeTruthy()
    return found!
}

function sideGroup(): El {
    const found = els().find(el => el.type === SegGroup && el.props.ariaLabel === '方向')
    expect(found, '找不到方向选择').toBeTruthy()
    return found!
}

const globals = globalThis as unknown as Record<string, unknown>
function setQuery(search: string): void {
    globals.window = { location: { search } }
}

async function flush(): Promise<void> {
    for (let i = 0; i < 10; i += 1) await Promise.resolve()
}

async function mountWith(search: string): Promise<void> {
    setQuery(search)
    RENDER.reset()
    API.accountCalls = 0
    RENDER.mount(() => (Trading as unknown as () => unknown)())
    RENDER.round()
    await flush()
    RENDER.round()
    expect(API.accountCalls, '账户本应加载一次').toBe(1)
}

beforeEach(() => {
    RENDER.reset()
})

describe('/trading?symbol= 标的预填', () => {
    it.each([
        ['?symbol=000031', '000031'],
        ['?symbol=000031.SZ', '000031'],
        ['?symbol=600519.sh', '600519'],
        ['?symbol=000031.BJ', '000031'],
    ])('%s → 标的填成 %s', async (search, expected) => {
        await mountWith(search)
        expect(symbolField().props.value).toBe(expected)
    })

    it.each([
        ['?symbol=000031&side=sell', 'sell'],
        ['?symbol=000031&side=buy', 'buy'],
        ['?symbol=000031', 'buy'],
        ['?symbol=000031&side=SELL', 'buy'],
        ['?symbol=000031&side=hold', 'buy'],
    ])('%s → 方向选中 %s', async (search, expected) => {
        await mountWith(search)
        expect(symbolField().props.value).toBe('000031')
        expect(sideGroup().props.value).toBe(expected)
    })

    it('方向预填只在首次挂载生效：进入后手动切换不被 URL 拉回', async () => {
        await mountWith('?symbol=000031&side=sell')
        sideGroup().props.onChange('buy')
        RENDER.round()
        expect(sideGroup().props.value).toBe('buy')
    })

    it.each(['', '?symbol=', '?symbol=ABC123', '?symbol=12345', '?symbol=000031.SZ.X'])(
        '%s → 非法或空值一律忽略：不填、不报错、不弹提示',
        async (search) => {
            await mountWith(search)
            expect(symbolField().props.value).toBe('')
            const toast = els().find(el => el.type === Toast)
            expect(toast?.props.message ?? '').toBe('')
            expect(String(toast?.props.tone ?? '')).not.toBe('error')
        },
    )

    it('用户进入后仍可手改标的：预填不是只读值', async () => {
        await mountWith('?symbol=000031')
        symbolField().props.onChange({ target: { value: '600519' } })
        RENDER.round()
        expect(symbolField().props.value).toBe('600519')
    })
})
