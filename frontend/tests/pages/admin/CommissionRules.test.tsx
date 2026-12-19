import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { readFileSync } from 'node:fs'
import { renderToStaticMarkup } from 'react-dom/server'

import { createRenderHarness, withHarnessHooks } from '../../test/renderHarness'
import { stubAdminStorage } from '../../test/adminStorageStub'

import type { AdminCommissionRules } from '@/services/adminApi'

// 页面级用例要在 node 里真把组件挂起来：hooks 换成受控渲染器的，SSR 断言照旧（静态组件不读 hook 状态）。
const RENDER = createRenderHarness()
vi.mock('react', async (importOriginal) => ({
    ...withHarnessHooks(await importOriginal<typeof import('react')>(), RENDER),
    // 页面用 useRef 存一把同步锁（挡同一帧里的连点）：受控渲染器不接管 useRef，这里给一个只存对象的最小实现
    useRef: (initial: unknown) => ({ current: initial }),
}))
const { navigate } = vi.hoisted(() => ({ navigate: vi.fn() }))
vi.mock('react-router-dom', () => ({ Link: () => null, useNavigate: () => navigate }))

const {
    CommissionRulesContent,
    readTiersSwitch,
    readTrialSwitch,
    SettingsCard,
    SWITCH_GROUP,
    TIERS_SWITCH_KEY,
    TRIAL_SWITCH_KEY,
    tiersSwitchProps,
} = await import('@/pages/admin/CommissionRules')
const { adminApi } = await import('@/services/adminApi')

function render(ui: JSX.Element) {
    return renderToStaticMarkup(ui)
}

const RULES: AdminCommissionRules = {
    tiers: [
        { tier: 1, min_invitee: 0, max_invitee: 0, ratio_bp: 0, ratio_percent: '0' },
        { tier: 2, min_invitee: 1, max_invitee: null, ratio_bp: 2000, ratio_percent: '20' },
    ],
    unlock_days: 7,
    updated_at: null,
    updated_by: null,
    settings: {
        unlock_days: 7,
        trial_counted: false,
        refund_revokes: true,
        settle_batch: '手动触发 · 到期自动可结',
        min_withdraw_cents: 10000,
        max_withdraw_cents: 500000,
        large_threshold_cents: 50000,
    },
    viewer: { email: 'ops@example.com' },
}

/** 逐行取 kv 的「名 / 值」，用来断言 8 项的顺序与取值来源。 */
function rows(html: string) {
    const pairs: Array<[string, string]> = []
    const pattern = /<span class="kv-k">([^<]*)<\/span><span class="kv-v">([\s\S]*?)<\/span><\/div>/g
    let hit = pattern.exec(html)
    while (hit) {
        pairs.push([hit[1], hit[2]])
        hit = pattern.exec(html)
    }
    return pairs
}

const html = render(<SettingsCard rules={RULES} tiersEnabled={false} />)

describe('佣金规则页 · 结算设置卡', () => {
    it('renders the eight settlement rows in the reference order', () => {
        expect(rows(html).map(([label]) => label)).toEqual([
            '结算周期',
            '免费试用是否计入',
            '退款订单佣金',
            '撤销订单佣金',
            '最低提现金额',
            '单笔提现上限',
            '结算批次',
            '启用分档规则',
        ])
    })

    it('renders every value from the接口 payload, not from a frontend constant', () => {
        const values = Object.fromEntries(rows(html))
        expect(values['结算周期']).toContain('T+7 天（订单支付后 7 天解冻）')
        // 只读徽标已换成真开关：初始态为关闭，值来自配置中心（不再是一段死文案）
        expect(values['免费试用是否计入']).toContain('role="switch"')
        expect(values['免费试用是否计入']).toContain('aria-label="免费试用计入佣金开关"')
        expect(values['免费试用是否计入']).toContain('aria-checked="false"')
        expect(values['退款订单佣金']).toContain('自动撤销并扣回')
        expect(values['撤销订单佣金']).toContain('自动撤销并扣回')
        expect(values['最低提现金额']).toContain('100.00')
        expect(values['单笔提现上限']).toContain('5,000.00')
        expect(values['结算批次']).toContain('手动触发 · 到期自动可结')
    })

    it('follows the backend when a value changes', () => {
        const changed = render(
            <SettingsCard
                rules={{ ...RULES, settings: { ...RULES.settings, min_withdraw_cents: 20000, max_withdraw_cents: 800000, settle_batch: '手动触发 · 到期自动可结（运营改）' } }}
            />
        )
        const values = Object.fromEntries(rows(changed))
        expect(values['最低提现金额']).toContain('200.00')
        expect(values['单笔提现上限']).toContain('8,000.00')
        expect(values['结算批次']).toContain('手动触发 · 到期自动可结（运营改）')
    })

    it('renders the tiers switch from its saved value', () => {
        expect(html).toContain('aria-checked="false"')
        expect(html).toContain('aria-label="启用分档规则开关"')
        const on = render(<SettingsCard rules={RULES} tiersEnabled />)
        expect(on).toContain('class="switch on"')
        expect(on).toContain('aria-checked="true"')
    })

    it('keeps the switch inert while a save is in flight', () => {
        const busy = render(<SettingsCard rules={RULES} tiersEnabled onToggle={() => undefined} busy />)
        expect(busy).toContain('aria-disabled="true"')
    })

    it('renders the trial switch from its saved value', () => {
        const on = render(<SettingsCard rules={RULES} trialCounted />)
        expect(on).toContain('aria-label="免费试用计入佣金开关"')
        expect(on).toContain('aria-checked="true"')
        expect(on).toContain('data-state="on"')
        const busy = render(<SettingsCard rules={RULES} trialCounted onToggleTrial={() => undefined} trialBusy />)
        expect(busy).toContain('aria-disabled="true"')
    })

    it('uses the config-center keys for both switches', () => {
        expect(TIERS_SWITCH_KEY).toBe('COMMISSION_TIERS_ENABLED')
        expect(TRIAL_SWITCH_KEY).toBe('COMMISSION_TRIAL_COUNTED')
        expect(readTrialSwitch({ groups: [{ items: [{ key: TRIAL_SWITCH_KEY, value: 'true' }] }] })).toBe(true)
        expect(readTrialSwitch(null)).toBe(false)
    })

    it('lets the settings card be the grid item itself, with the row height deciding both cards', () => {
        const css = readFileSync(new URL('../../../src/styles/design-system.css', import.meta.url), 'utf8')
        expect(css).toContain('.grid-2 { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 16px; }')
        expect(css).toContain('.card-fill { display: flex; flex-direction: column; }')
        expect(css).toContain('.card-fill > .kv:last-of-type { margin-top: auto; border-bottom: none; }')
        const html = render(<SettingsCard rules={RULES} tiersEnabled />)
        // 卡片本体就是 grid 子项：没有 .stack / 额外包裹层，stretch 直接作用在卡片上
        expect(html.startsWith('<div class="card card-fill">')).toBe(true)
        expect(html).not.toContain('class="stack"')
    })
})

describe('佣金规则页 · 开关只有 true / false 两个值', () => {
    it('renders off, not a third state, when the value has not been read', () => {
        const html = render(<SettingsCard rules={RULES} tiersEnabled={false} onToggle={() => undefined} />)
        expect(html).toContain('aria-checked="false"')
        expect(html).toContain('data-state="off"')
        expect(html).not.toContain('aria-checked="true"')
        expect(html).not.toContain('data-state="unknown"')
        expect(html).not.toContain('值未读到')
        expect(html).not.toContain('class="switch on"')
    })

    it('reads a missing key or a failed read as false, never as null', () => {
        expect(readTiersSwitch(null)).toBe(false)
        expect(readTiersSwitch({ groups: [] })).toBe(false)
        expect(readTiersSwitch({ groups: [{ items: [{ key: 'OTHER_KEY', value: 'true' }] }] })).toBe(false)
        expect(readTiersSwitch({ groups: [{ items: [{ key: TIERS_SWITCH_KEY, value: 'false' }] }] })).toBe(false)
    })

    it('stays clickable when the value could not be read: off is a real value', () => {
        const onToggle = vi.fn()
        const off = tiersSwitchProps({ tiersEnabled: readTiersSwitch(null), onToggle })
        expect(off.props['aria-checked']).toBe(false)
        expect(off.props['aria-disabled']).toBeUndefined()
        expect(off.props.onClick).toBe(onToggle)
        expect(off.props.tabIndex).toBe(0)
    })

    it('opens the switch only on the stored true value', () => {
        const center = { groups: [{ items: [{ key: TIERS_SWITCH_KEY, value: true }] }] }
        expect(readTiersSwitch(center)).toBe(true)

        const onToggle = () => undefined
        const opened = tiersSwitchProps({ tiersEnabled: true, onToggle })
        expect(opened.props['aria-checked']).toBe(true)
        expect(opened.props['aria-disabled']).toBeUndefined()
        expect(opened.props.onClick).toBe(onToggle)
        expect(opened.props.className).toBe('switch on')
    })

    it('does not initialise the page state to 「已开启」: the default is false', () => {
        const source = readFileSync(new URL('../../../src/pages/admin/CommissionRules.tsx', import.meta.url), 'utf8')
        expect(source).toContain('useState(false)')
        expect(source).not.toContain('useState(true)')
        expect(source).not.toContain('boolean | null')
        expect(source).not.toContain("'unknown'")
    })
})

// ── 页面级：分档保存只重读开关那一个键，busy 覆盖到重读完成 ──────────

type El = { type: unknown; props: Record<string, any> }

const isEl = (value: unknown): value is El =>
    typeof value === 'object' && value !== null && '$$typeof' in value && 'props' in value

function collect(node: unknown, out: El[] = []): El[] {
    if (Array.isArray(node)) {
        node.forEach((item) => collect(item, out))
        return out
    }
    if (!isEl(node)) return out
    out.push(node)
    Object.values(node.props).forEach((value) => collect(value, out))
    return out
}

function textOf(node: unknown): string {
    if (typeof node === 'string') return node
    if (typeof node === 'number') return String(node)
    if (Array.isArray(node)) return node.map(textOf).join('')
    return isEl(node) ? textOf(node.props.children) : ''
}

const nodes = () => collect(RENDER.tree())
/** 页面上挂的是 SettingsCard 元素：页面不渲染子组件，开关状态从它收到的 props 上读。 */
const settingsCardProps = () => {
    const found = nodes().filter((el) => el.type === SettingsCard)
    expect(found, '页面上找不到结算设置卡').toHaveLength(1)
    return found[0].props
}

function buttonByText(label: string) {
    const found = nodes().filter((el) => el.type === 'button' && textOf(el.props.children).trim() === label)
    expect(found, `页面上找不到「${label}」按钮`).toHaveLength(1)
    return found[0]
}

async function settle() {
    for (let turn = 0; turn < 40; turn += 1) {
        await Promise.resolve()
        if (RENDER.dirty()) RENDER.round()
    }
}

const SWITCH_ITEM = {
    key: TIERS_SWITCH_KEY,
    label: '启用分档规则',
    type: 'switch',
    secret: false,
    value: 'true',
    configured: null,
    description: '',
    options: [],
    min: null,
    max: null,
    pending: false,
    readonly: false,
    unavailable: false,
    unavailable_reason: null,
    aliases: [TIERS_SWITCH_KEY],
    default: 'false',
}

const SWITCH_GROUP_BODY = { key: SWITCH_GROUP, label: '功能开关', hint: '', kind: 'switches', items: [SWITCH_ITEM] }

async function mountPage() {
    // 页面已拆成「无壳内容 + 整页外壳」：内容级读数挂内容组件，外壳不参与这些断言
    RENDER.mount(CommissionRulesContent as unknown as () => unknown)
    RENDER.round()
    await settle()
}

describe('佣金规则页 · 保存分档只重读开关那一个键', () => {
    beforeEach(() => {
        RENDER.reset()
        stubAdminStorage('admin-token')
        vi.spyOn(adminApi, 'commissionRules').mockResolvedValue(RULES as never)
        vi.spyOn(adminApi, 'me').mockResolvedValue({
            email: 'ops@example.com',
            role: 'super_admin',
            permissions: ['*'],
            must_change_password: false,
            totp_enabled: true,
            admin_path: 'admin',
            session_hours: 12,
            lock_seconds_left: 0,
        } as never)
        vi.spyOn(adminApi, 'configCenter').mockResolvedValue({ groups: [SWITCH_GROUP_BODY] } as never)
        vi.spyOn(adminApi, 'configGroup').mockResolvedValue({ group: SWITCH_GROUP_BODY } as never)
        vi.spyOn(adminApi, 'saveCommissionRules').mockResolvedValue({ message: '规则已保存' } as never)
        vi.spyOn(adminApi, 'saveConfigGroup').mockResolvedValue({ message: '已保存 1 项' } as never)
    })

    afterEach(() => {
        RENDER.reset()
        vi.restoreAllMocks()
        vi.unstubAllGlobals()
    })

    it('issues exactly one config read after saving, and never re-pulls the whole config center', async () => {
        const groupSpy = vi.mocked(adminApi.configGroup)
        const centerSpy = vi.mocked(adminApi.configCenter)
        const rulesSpy = vi.mocked(adminApi.commissionRules)
        await mountPage()

        expect(settingsCardProps().tiersEnabled).toBe(true)
        groupSpy.mockClear()
        centerSpy.mockClear()
        rulesSpy.mockClear()

        ;(buttonByText('保存').props.onClick as () => void)()
        await settle()

        expect(groupSpy).toHaveBeenCalledTimes(1)
        expect(groupSpy.mock.calls[0][0]).toBe(SWITCH_GROUP)
        expect(centerSpy).not.toHaveBeenCalled()
        expect(rulesSpy).not.toHaveBeenCalled()
    })


    it('flips the switch through its handler: one save, then one re-read', async () => {
        await mountPage()
        const groupSpy = vi.mocked(adminApi.configGroup)
        const saveSpy = vi.mocked(adminApi.saveConfigGroup)
        groupSpy.mockClear()

        const onToggle = settingsCardProps().onToggle as () => void
        expect(typeof onToggle, '读到值后开关必须能切换').toBe('function')
        onToggle()
        await settle()

        expect(saveSpy).toHaveBeenCalledWith(SWITCH_GROUP, { [TIERS_SWITCH_KEY]: 'false' })
        expect(groupSpy).toHaveBeenCalledTimes(1)
    })

    it('saves the trial switch through the same config group and reports it on screen', async () => {
        await mountPage()
        const saveSpy = vi.mocked(adminApi.saveConfigGroup)
        saveSpy.mockClear()

        const onToggleTrial = settingsCardProps().onToggleTrial as () => void
        expect(typeof onToggleTrial, '试用开关也要有可用的保存入口').toBe('function')
        onToggleTrial()
        await settle()

        expect(saveSpy).toHaveBeenCalledWith(SWITCH_GROUP, { [TRIAL_SWITCH_KEY]: 'true' })
        expect(textOf(RENDER.tree())).toContain('已保存：免费试用期内的订单计入佣金档位')
    })

    it('puts the settings card directly under grid-2, so both cards share one row height', async () => {
        await mountPage()
        const grid = nodes().find((el) => el.props.className === 'grid-2 mt-16')
        expect(grid, '页面上找不到分档/结算两栏网格').toBeTruthy()
        const children = grid!.props.children as unknown[]
        expect(children).toHaveLength(2)
        expect((children[1] as El).type).toBe(SettingsCard)
    })

    it('defaults to off and stays operable after a failed switch read', async () => {
        vi.mocked(adminApi.configGroup).mockRejectedValueOnce(new Error('配置中心读取失败'))
        await mountPage()

        const props = settingsCardProps()
        expect(props.tiersEnabled, '读失败也必须落到 false，不设第三态').toBe(false)
        const aria = tiersSwitchProps({ tiersEnabled: props.tiersEnabled, onToggle: props.onToggle })
        expect(aria.props['aria-checked']).toBe(false)
        expect(aria.props['aria-disabled']).toBeUndefined()
        expect(aria.props.onClick).toBe(props.onToggle)

        const saveSpy = vi.mocked(adminApi.saveConfigGroup)
        saveSpy.mockClear()
        ;(props.onToggle as () => void)()
        await settle()
        expect(saveSpy).toHaveBeenCalledWith(SWITCH_GROUP, { [TIERS_SWITCH_KEY]: 'true' })
    })

    it('sends exactly one save when the switch is clicked twice in a row', async () => {
        await mountPage()
        const saveSpy = vi.mocked(adminApi.saveConfigGroup)
        saveSpy.mockClear()

        const onToggle = settingsCardProps().onToggle as () => void
        onToggle()
        onToggle()
        await settle()

        expect(saveSpy).toHaveBeenCalledTimes(1)
    })

    it('keeps the save button busy until the switch has been read back', async () => {
        // 第二次读开关故意挂在半空：保存按钮必须仍是忙态
        let release: (() => void) | null = null
        const groupSpy = vi.mocked(adminApi.configGroup)
        groupSpy.mockImplementationOnce(async () => ({ group: SWITCH_GROUP_BODY } as never))
        groupSpy.mockImplementationOnce(
            () =>
                new Promise((resolve) => {
                    release = () => resolve({ group: SWITCH_GROUP_BODY } as never)
                }) as never
        )
        await mountPage()

        ;(buttonByText('保存').props.onClick as () => void)()
        await settle()
        expect(buttonByText('保存').props.disabled, '重读还没回来，保存按钮不该恢复可点').toBe(true)

        release?.()
        await settle()
        expect(buttonByText('保存').props.disabled).toBe(false)
    })
})

describe('佣金规则页 · 开关能聚焦、能键盘切换', () => {
    it('puts an operable switch into the tab order and leaves the one without a handler out', () => {
        const html = render(<SettingsCard rules={RULES} tiersEnabled onToggle={() => undefined} />)
        expect(html).toContain('role="switch"')
        // 分档开关有 handler：进 Tab 序列
        expect(html).toMatch(/aria-label="启用分档规则开关"[^>]*tabindex="0"/)
        expect(html).not.toMatch(/aria-label="启用分档规则开关"[^>]*tabindex="-1"/)
        // 试用开关没给 handler：aria 与实际一致，退出 Tab 序列
        expect(html).toMatch(/aria-label="免费试用计入佣金开关"[^>]*tabindex="-1"/)
    })

    it('toggles on Enter and on Space, and ignores other keys', () => {
        const onToggle = vi.fn()
        const { props } = tiersSwitchProps({ tiersEnabled: false, onToggle })
        const preventDefault = vi.fn()

        props.onKeyDown({ key: 'Enter', preventDefault })
        props.onKeyDown({ key: ' ', preventDefault })
        props.onKeyDown({ key: 'Tab', preventDefault })

        expect(onToggle).toHaveBeenCalledTimes(2)
        // 空格必须被拦住，否则页面会跟着滚动
        expect(preventDefault).toHaveBeenCalledTimes(2)
    })

    it('keeps aria and the real handlers in step: no handler means truly dead', () => {
        const dead = tiersSwitchProps({ tiersEnabled: true })
        expect(dead.props['aria-disabled']).toBe(true)
        expect(dead.props['aria-checked']).toBe(true)
        expect(dead.props.onClick).toBeUndefined()
        expect(dead.props.onKeyDown).toBeUndefined()
        expect(dead.props.tabIndex).toBe(-1)

        const busy = tiersSwitchProps({ tiersEnabled: true, onToggle: () => undefined, busy: true })
        expect(busy.props['aria-disabled']).toBe(true)
        expect(busy.props.onClick).toBeUndefined()
        expect(busy.props.onKeyDown).toBeUndefined()

        const live = tiersSwitchProps({ tiersEnabled: true, onToggle: () => undefined })
        expect(live.props['aria-disabled']).toBeUndefined()
        expect(typeof live.props.onKeyDown).toBe('function')
        expect(live.props.tabIndex).toBe(0)
    })

    it('is a switch element with keyboard wiring, not a bare span', () => {
        const html = render(<SettingsCard rules={RULES} tiersEnabled={false} onToggle={() => undefined} busy />)
        // 禁用态：既不可点也不在 Tab 序列里
        expect(html).toContain('aria-disabled="true"')
        expect(html).toContain('tabindex="-1"')
    })
})
