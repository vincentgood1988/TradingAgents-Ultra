import { describe, expect, it, vi } from 'vitest'

import { createRenderHarness, withHarnessHooks } from '../../test/renderHarness'
import { collect, isEl, type El } from './tradingTree'

/**
 * 实盘交易页的开关收窄：页面不再被整页门禁挡住，改为自己区分两层。
 *   - 运营端关闭 → 仍整页拦「运营端未开启该功能」；
 *   - 用户自己关闭 → 页面照常可用，只禁用下单区并就地给出打开闸门的出口。
 * 没有 jsdom：用受控 hooks 真挂页面，断言从渲染出来的元素树上读。
 */
const RENDER = createRenderHarness()

vi.mock('react', async (importOriginal) => withHarnessHooks(
    await importOriginal<typeof import('react')>(),
    RENDER,
))

const PREFS = vi.hoisted(() => {
    type Row = { key: string; operator_enabled: boolean; user_enabled: boolean; effective: boolean }
    const keys = {
        trading: 'FUSION_ENABLE_TRADING',
        autoExecute: 'FUSION_AUTO_EXECUTE',
    }
    const rows: Row[] = []
    const find = (key: string) => rows.find(row => row.key === key) ?? null
    const setTrading = (operatorEnabled: boolean, userEnabled: boolean) => {
        rows.length = 0
        rows.push({
            key: keys.trading,
            operator_enabled: operatorEnabled,
            user_enabled: userEnabled,
            effective: operatorEnabled && userEnabled,
        })
        rows.push({
            key: keys.autoExecute,
            operator_enabled: true,
            user_enabled: true,
            effective: true,
        })
    }
    return {
        keys,
        rows,
        setTrading,
        state: {
            loading: false,
            error: '',
            /** undefined = 用底下那份 rows；null = 模拟开关还没读到 */
            rowsOverride: undefined as undefined | null,
        },
        rowOf: find,
        operatorOn: (key: string) => find(key)?.operator_enabled === true,
        effectiveOn: (key: string) => find(key)?.effective === true,
        reload: async () => {},
        setEnabled: async (key: string) => {
            const row = find(key)
            if (!row) throw new Error(`用例没准备这个开关：${key}`)
            return row
        },
    }
})

vi.mock('@/hooks/useFusionPrefs', () => ({
    useFusionPrefs: () => ({
        rows: PREFS.state.rowsOverride === undefined ? PREFS.rows : PREFS.state.rowsOverride,
        loading: PREFS.state.loading,
        error: PREFS.state.error,
        rowOf: PREFS.rowOf,
        operatorOn: PREFS.operatorOn,
        effectiveOn: PREFS.effectiveOn,
        reload: PREFS.reload,
        setEnabled: PREFS.setEnabled,
    }),
}))

const API = vi.hoisted(() => ({
    accountCalls: 0,
    accountError: '',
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
                if (API.accountError) throw new Error(API.accountError)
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
const { default: SegGroup } = await import('@/components/ui/SegGroup')
const { default: CheckRow } = await import('@/components/ui/CheckRow')
const { default: EmptyState } = await import('@/components/ui/EmptyState')
const { default: FeatureGate } = await import('@/components/FeatureGate')

function textOf(node: unknown): string {
    if (typeof node === 'string' || typeof node === 'number') return String(node)
    if (Array.isArray(node)) return node.map(textOf).join('')
    if (!isEl(node)) return ''
    return textOf(node.props.children)
}

const els = () => collect(RENDER.tree())
const pageText = () => textOf(RENDER.tree())

function field(id: string): El {
    const found = els().find(el => el.type === Field && el.props.id === id)
    expect(found, `找不到输入框 ${id}`).toBeTruthy()
    return found!
}

function seg(label: string): El {
    const found = els().find(el => el.type === SegGroup && el.props.ariaLabel === label)
    expect(found, `找不到分段控件 ${label}`).toBeTruthy()
    return found!
}

function button(label: string): El {
    const found = els().find(el => el.type === Btn && textOf(el.props.children).includes(label))
    expect(found, `找不到按钮「${label}」`).toBeTruthy()
    return found!
}

function cardTitles(state: 'empty' | 'error'): string[] {
    return els()
        .filter(el => el.type === EmptyState && el.props.state === state)
        .map(el => String(el.props.title))
}

async function flush(): Promise<void> {
    for (let i = 0; i < 10; i += 1) await Promise.resolve()
}

async function mountLoaded(): Promise<void> {
    RENDER.reset()
    PREFS.state.loading = false
    PREFS.state.rowsOverride = undefined
    PREFS.state.error = ''
    API.accountCalls = 0
    API.accountError = ''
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

/** 点一次并推进一轮渲染：提交与确认都走这里，不把同一串步骤铺成两份。 */
function press(label: string): void {
    button(label).props.onClick()
    RENDER.round()
}

/** 走完整条下单路径，让后端拒单与随后的账户刷新都真实发生。 */
async function submitAndFail(): Promise<void> {
    const values: Array<[string, string]> = [
        ['trade-symbol', '600000'],
        ['trade-qty', '100'],
        ['trade-price', '10'],
    ]
    values.forEach(([id, value]) => typeInto(id, value))

    press('提交订单')
    const confirm = els().filter(el => el.type === CheckRow)
        .find(el => el.props.id === 'trade-confirm')
    if (!confirm) throw new Error('二次确认弹窗里找不到勾选行')
    confirm.props.onChange(true)
    RENDER.round()

    press('确认提交')
    await flush()
    RENDER.round()
}

describe('用户自己关闭实盘交易：页面可用，只禁用下单区', () => {
    it('开关还没读到时页面照常渲染，但下单区先锁住，不当成「已关闭」', async () => {
        PREFS.setTrading(true, true)
        PREFS.state.loading = true
        PREFS.state.rowsOverride = null

        RENDER.reset()
        API.accountCalls = 0
        API.accountError = ''
        RENDER.mount(() => Trading())
        RENDER.round()
        await flush()
        RENDER.round()

        expect(pageText()).toContain('下单面板')
        expect(pageText()).toContain('正在读取实盘交易开关…')
        expect(field('trade-symbol').props.disabled).toBe(true)
        expect(button('提交订单').props.disabled).toBe(true)
        expect(pageText()).not.toContain('实盘交易通道已关闭')

        PREFS.state.loading = false
        PREFS.state.rowsOverride = undefined
    })

    it('页面照常渲染，输入项与提交按钮置为不可用，并就地给出闸门入口', async () => {
        PREFS.setTrading(true, false)
        await mountLoaded()

        // 页面本体还在：行情、持仓摘要与下单面板都能看到
        expect(pageText()).toContain('实盘交易')
        expect(pageText()).toContain('可用资金')
        expect(pageText()).toContain('下单面板')
        expect(pageText()).not.toContain('运营端未开启该功能')

        // 输入项整块禁用（标的 / 数量 / 价格），方向与价格类型两个分段组也逐项禁用
        expect(field('trade-symbol').props.disabled).toBe(true)
        expect(field('trade-qty').props.disabled).toBe(true)
        expect(field('trade-price').props.disabled).toBe(true)
        expect(seg('方向').props.options.every((option: { disabled?: boolean }) => option.disabled === true)).toBe(true)
        expect(seg('价格类型').props.options.every((option: { disabled?: boolean }) => option.disabled === true)).toBe(true)

        // 提交按钮不可提交；提示与出口就在下单面板里
        expect(button('提交订单').props.disabled).toBe(true)
        expect(pageText()).toContain('实盘交易通道已关闭，去「实盘交易 › 闸门」打开后即可下单')
        expect(button('去闸门打开')).toBeTruthy()
    })

    it('开关重新打开后，下单区恢复为可提交，提示消失', async () => {
        PREFS.setTrading(true, false)
        await mountLoaded()
        expect(button('提交订单').props.disabled).toBe(true)

        PREFS.setTrading(true, true)
        RENDER.round()

        expect(field('trade-symbol').props.disabled).toBe(false)
        expect(field('trade-qty').props.disabled).toBe(false)
        expect(field('trade-price').props.disabled).toBe(false)
        expect(seg('方向').props.options.every((option: { disabled?: boolean }) => !option.disabled)).toBe(true)
        expect(button('提交订单').props.disabled).toBe(false)
        expect(pageText()).not.toContain('实盘交易通道已关闭')
    })
})

describe('开关数据不完整', () => {
    it('缺 effective 字段：下单区锁住，但不误说成「通道已关闭」', async () => {
        PREFS.setTrading(true, true)
        PREFS.rows[0].effective = undefined as unknown as boolean
        await mountLoaded()

        expect(field('trade-symbol').props.disabled).toBe(true)
        expect(button('提交订单').props.disabled).toBe(true)
        expect(pageText()).toContain('实盘交易开关状态暂不可确认')
        expect(pageText()).not.toContain('实盘交易通道已关闭')

        PREFS.setTrading(true, true)
    })

    it('读完仍没有行集合、也没有错误：中性不可用，不归给运营端', () => {
        PREFS.state.loading = false
        PREFS.state.error = ''
        PREFS.state.rowsOverride = null

        const tree = FeatureGate({ switchKey: PREFS.keys.trading }) as unknown
        const empty = collect(tree).find(el => el.type === EmptyState)
        expect(empty?.props.title).toBe('该功能不可用')
        expect(String(empty?.props.description)).toContain('状态暂不可用')
        expect(String(empty?.props.title)).not.toContain('运营端未开启')

        PREFS.state.rowsOverride = undefined
    })

    it('合并值为假、用户层却没关：门禁给中性不可用卡，不归到用户头上', () => {
        PREFS.setTrading(true, true)
        PREFS.rows[0].effective = false

        const tree = FeatureGate({ switchKey: PREFS.keys.trading }) as unknown
        const empty = collect(tree).find(el => el.type === EmptyState)
        expect(empty?.props.title).toBe('该功能不可用')
        expect(String(empty?.props.description)).toContain('状态暂不一致')

        PREFS.setTrading(true, true)
    })
})

describe('运营端关闭实盘交易：仍整页拦', () => {
    /** 页面返回的整页门禁元素；再接一层 FeatureGate 本体的读数，确认它印的是运营端口径。 */
    async function mountOperatorOff(): Promise<El> {
        PREFS.setTrading(false, true)
        await mountLoaded()

        const gate = els().find(el => el.type === FeatureGate)
        expect(gate, '运营端关闭时页面应返回 FeatureGate').toBeTruthy()
        expect(gate!.props.switchKey).toBe(PREFS.keys.trading)
        expect(gate!.props.mode).toBe('operator')
        return gate!
    }

    function gateCardTitle(): string {
        const card = FeatureGate({ switchKey: PREFS.keys.trading, mode: 'operator' } as any) as unknown
        const empty = collect(card).find(el => el.type === EmptyState)
        expect(empty, '整页门禁里找不到 EmptyState').toBeTruthy()
        return String(empty!.props.title)
    }

    it('渲染「运营端未开启该功能」卡片，不进入只禁用下单区的分支', async () => {
        await mountOperatorOff()

        expect(gateCardTitle()).toBe('运营端未开启该功能')
        // Trading 只返回门禁，页面本体（下单面板、输入项、就地提示）一个都没挂载
        expect(pageText()).not.toContain('下单面板')
        expect(pageText()).not.toContain('实盘交易通道已关闭')
        expect(els().some(el => el.type === Field)).toBe(false)
    })

    it('运营端关闭时即使用户层是开的，也按整页拦', async () => {
        await mountOperatorOff()

        // operator 为假时无论用户层开不开，都只印整页卡片
        expect(gateCardTitle()).toBe('运营端未开启该功能')
        expect(els().some(el => el.type === SegGroup)).toBe(false)
    })
})

describe('偏好读取失败', () => {
    it('页面把已有的读取错误交给门禁，不靠第二个实例重新拉一遍', async () => {
        PREFS.setTrading(true, true)
        PREFS.state.loading = false
        PREFS.state.rowsOverride = null
        PREFS.state.error = '功能开关读取失败：网络不可达'

        RENDER.reset()
        API.accountCalls = 0
        API.accountError = ''
        RENDER.mount(() => Trading())
        RENDER.round()
        await flush()
        RENDER.round()

        const gate = els().find(el => el.type === FeatureGate)
        expect(gate, '读取失败时应返回整页门禁').toBeTruthy()
        expect(gate!.props.error).toBe('功能开关读取失败：网络不可达')

        const card = FeatureGate(gate!.props) as unknown
        const empty = collect(card).find(el => el.type === EmptyState)
        expect(empty?.props.state).toBe('error')
        expect(String(empty?.props.description)).toContain('网络不可达')
        expect(empty?.props.actionLabel).toBe('重试')

        PREFS.state.error = ''
        PREFS.state.rowsOverride = undefined
    })
})

describe('错误提示优先级', () => {
    it('账户刷新失败时展示新错误，旧拒单让位；刷新成功后旧拒单仍在（刷新不清它）', async () => {
        PREFS.setTrading(true, true)
        API.orderError = '闸门① 实盘交易通道：实盘交易通道当前已关闭，无法下单'
        await mountLoaded()

        API.accountError = '交易账户读取失败：网络不可达'
        await submitAndFail()

        // 拒单错误写进 submitError 后紧接着刷新账户；刷新失败必须让新错误可见
        expect(API.accountCalls).toBe(2)
        expect(cardTitles('error')).toEqual(['交易账户读取失败：网络不可达'])

        // 刷新成功后 error 清空，旧拒单又回到顶部：刷新没有顺手清掉 submitError
        API.accountError = ''
        button('刷新账户').props.onClick()
        await flush()
        RENDER.round()
        expect(API.accountCalls).toBe(3)
        expect(cardTitles('error')).toEqual(['闸门① 实盘交易通道：实盘交易通道当前已关闭，无法下单'])

        // 只有用户手动关闭才清掉这条拒单
        const card = els().find(el => el.type === EmptyState && el.props.state === 'error')
        expect(card?.props.actionLabel).toBe('关闭提示')
        card!.props.onAction()
        RENDER.round()
        expect(cardTitles('error')).toEqual([])
    })
})
