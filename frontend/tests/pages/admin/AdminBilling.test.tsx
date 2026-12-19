import { describe, expect, it, vi } from 'vitest'
import { renderToStaticMarkup } from 'react-dom/server'
import { MemoryRouter } from 'react-router-dom'

import type { AdminChannel, AdminOrder, AdminPlan } from '@/services/adminApi'

import { createRenderHarness, withHarnessHooks } from '../../test/renderHarness'
import AdminChannels, { ChannelCard } from '@/pages/admin/Channels'
import AdminOrders, { OrderActions, RedeemOrderDialog, summaryHint } from '@/pages/admin/Orders'
import AdminPlans, { PlanCard, daysToPeriod, priceText, yuanToCents } from '@/pages/admin/Plans'
import AdminSubscriptions from '@/pages/admin/Subscriptions'
import { money } from '@/pages/admin/adminUi'

function render(ui: JSX.Element) {
    return renderToStaticMarkup(<MemoryRouter>{ui}</MemoryRouter>)
}

const plansHtml = render(<AdminPlans />)
const channelsHtml = render(<AdminChannels />)
const subscriptionsHtml = render(<AdminSubscriptions />)
const ordersHtml = render(<AdminOrders />)

const PLAN: AdminPlan = {
    id: 'PLAN-MONTH-30',
    name: '月付套餐',
    period_unit: 'month',
    period_count: 1,
    period_days: 30,
    price_cents: 1999,
    sort_order: 1,
    enabled: true,
    description: null,
    created_at: '2026-10-01T00:00:00+00:00',
    updated_at: '2026-10-01T00:00:00+00:00',
    active_subscriptions: 0,
}

const ORDER: AdminOrder = {
    id: 'ORD-MANUAL-1',
    trade_id: 'PAY-MANUAL-20261122101010-ABC123',
    user_id: 'U-1',
    email: 'user@example.com',
    plan_id: 'PLAN-MONTH-30',
    plan_name: '月付套餐',
    channel_code: 'manual',
    channel_txn_id: null,
    amount_cents: 9900,
    currency: 'CNY',
    status: 'pending',
    status_label: '待支付',
    paid_at: null,
    refunded_at: null,
    created_at: '2026-11-22T10:10:10+00:00',
}

const CHANNEL: AdminChannel = {
    code: 'alipay',
    name: '支付宝（官方直连）',
    note: '支付宝官方直连：统一收单下单/扫码支付，异步通知验签后开通订阅。',
    requires_credentials: true,
    credentials: [{ key: 'app_id', label: '应用 AppID', masked: '••••••••', filled: false }],
    configured: false,
    enabled: false,
    updated_at: null,
}

describe('套餐管理页', () => {
    it('keeps the console shell, page head and the rules card', () => {
        for (const className of [
            'layout-sidebar sidebar-admin',
            'layout-topbar topbar-admin',
            'layout-main main-admin',
            'page-head',
            'page-head-row',
            'grid-3 mt-16',
        ]) {
            expect(plansHtml).toContain(className)
        }
        expect(plansHtml).toContain('新增套餐')
        expect(plansHtml).toContain('套餐规则')
        expect(plansHtml).toContain('不可逆操作需二次确认')
        expect(plansHtml).toContain('已产生订阅的套餐不可删除，只能下架；下架后用户端下单页不再展示该档位。')
        expect(plansHtml).not.toContain('PLAN-MONTH-30')
        expect(plansHtml).not.toContain('999.00')
    })

    it('renders a plan card with the reference classes and the yuan price', () => {
        const html = renderToStaticMarkup(<PlanCard plan={PLAN} busy={false} onEdit={() => undefined} onToggle={() => undefined} />)
        expect(html).toContain('card plan-card')
        expect(html).toContain('badge badge-emerald')
        expect(html).toContain('已上架')
        expect(html).toContain('plan-price-row')
        expect(html).toContain('plan-price num')
        expect(html).toContain('19.99')
        expect(html).toContain('plan-cycle')
        expect(html).toContain('元 / 30 天')
        expect(html).toContain('kv-k')
        expect(html).toContain('有效订阅')
        expect(html).toContain('编辑')
        expect(html).toContain('下架')
    })

    it('marks a disabled plan and flips the toggle copy', () => {
        const html = renderToStaticMarkup(
            <PlanCard plan={{ ...PLAN, enabled: false }} busy={false} onEdit={() => undefined} onToggle={() => undefined} />
        )
        expect(html).toContain('card plan-card plan-off')
        expect(html).toContain('badge badge-slate')
        expect(html).toContain('已下架')
        expect(html).toContain('上架')
    })

    it('keeps cents and yuan apart in both directions', () => {
        expect(money(1999)).toBe('19.99')
        expect(money(399900)).toBe('3,999.00')
        // 回填串不带千分位、固定两位小数；展示口径仍是 money() 的带逗号写法，两者不许互换
        expect(priceText(1599900)).toBe('15999.00')
        expect(priceText(399900)).toBe('3999.00')
        // 回填语义：读不到价格回空串，交给必填校验拦下；既不补 0.00（会把定价静默清零），也不给破折号（填不进 PRICE_PATTERN）
        expect(priceText(null)).toBe('')
        expect(priceText(undefined)).toBe('')
        expect(priceText('')).toBe('')
        expect(priceText('abc')).toBe('')
        expect(priceText(Number.NaN)).toBe('')
        // 边界：真·0 元（免费档）仍是可提交的 '0.00'，不能和「读不到」混成一个值
        expect(priceText(0)).toBe('0.00')
        expect(yuanToCents(priceText(0))).toBe(0)
        expect(yuanToCents(priceText(1599900))).toBe(1599900)
        // 展示口径不动：同一个分值在卡片上是带千分位的，在输入框里不带
        expect(money(1599900)).toBe('15,999.00')
        expect(yuanToCents('19.99')).toBe(1999)
        expect(yuanToCents('19.999')).toBeNull()
        expect(yuanToCents('-1')).toBeNull()
        expect(daysToPeriod(30)).toEqual({ period_unit: 'month', period_count: 1 })
        expect(daysToPeriod(365)).toEqual({ period_unit: 'year', period_count: 1 })
        expect(daysToPeriod(45)).toEqual({ period_unit: 'day', period_count: 45 })
    })
})

describe('支付渠道页', () => {
    it('renders the warning badge and the notice', () => {
        expect(channelsHtml).toContain('badge badge-amber')
        expect(channelsHtml).toContain('个渠道未配置')
        expect(channelsHtml).toContain('admin-alert')
        expect(channelsHtml).not.toContain('渠道安全约定')
        expect(channelsHtml).toContain('grid-3 mt-16')
        expect(channelsHtml).not.toContain('openapi.alipay.com')
    })

    it('masks credentials and maps the three badge states', () => {
        const unconfigured = renderToStaticMarkup(
            <ChannelCard channel={CHANNEL} busy={false} onConfigure={() => undefined} onToggle={() => undefined} />
        )
        expect(unconfigured).toContain('icon-chip chip-slate')
        expect(unconfigured).toContain('badge badge-slate')
        expect(unconfigured).toContain('未配置')
        expect(unconfigured).toContain('••••••••')
        expect(unconfigured).toContain('配置')
        expect(unconfigured).toContain('启用')

        const enabled = renderToStaticMarkup(
            <ChannelCard
                channel={{ ...CHANNEL, configured: true, enabled: true, updated_at: '2026-10-20T09:12:00+00:00' }}
                busy={false}
                onConfigure={() => undefined}
                onToggle={() => undefined}
            />
        )
        expect(enabled).toContain('icon-chip chip-amber')
        expect(enabled).toContain('badge badge-emerald')
        expect(enabled).toContain('已启用')
        expect(enabled).toContain('停用')
        expect(enabled).toContain('2026-10-20 09:12')

        const manual = renderToStaticMarkup(
            <ChannelCard
                channel={{ ...CHANNEL, code: 'manual', name: '人工线下核销', requires_credentials: false, configured: true, enabled: false }}
                busy={false}
                onConfigure={() => undefined}
                onToggle={() => undefined}
            />
        )
        expect(manual).toContain('无需凭据')
        expect(manual).toContain('核销说明')
    })

    it('renders the merchant and app-secret credential rows from the server payload', () => {
        const html = renderToStaticMarkup(
            <ChannelCard
                channel={{
                    ...CHANNEL,
                    credentials: [
                        { key: 'pid', label: '商户号', masked: '••••••••', filled: true },
                        { key: 'app_secret', label: '应用密钥', masked: '••••••••', filled: true },
                    ],
                }}
                busy={false}
                onConfigure={() => undefined}
                onToggle={() => undefined}
            />
        )
        expect(html).toContain('商户号')
        expect(html).toContain('应用密钥')
    })
})

describe('订阅列表页', () => {
    it('renders the seven columns in the reference order and the filter bar', () => {
        const head = subscriptionsHtml.slice(subscriptionsHtml.indexOf('<thead>'), subscriptionsHtml.indexOf('</thead>'))
        const columns = ['用户', '套餐', '状态', '开始时间', '到期时间', '来源', '操作']
        let cursor = -1
        for (const column of columns) {
            const at = head.indexOf(`<th>${column}</th>`)
            expect(at).toBeGreaterThan(cursor)
            cursor = at
        }
        for (const className of ['filter-bar', 'input-wrap fw-lg', 'select fw-md', 'select fw-xs', 'input-wrap is-date fw-date', 'filter-bar-actions', 'table-scroll', 'pager-info']) {
            expect(subscriptionsHtml).toContain(className)
        }
        for (const text of ['用户（邮箱）', '套餐', '状态', '到期时间范围', '查询', '重置', '导出 CSV', '手动授予订阅', '全部状态']) {
            expect(subscriptionsHtml).toContain(text)
        }
        expect(subscriptionsHtml).toContain('colSpan="7"')
        expect(subscriptionsHtml).not.toContain('chen***@example.com')
    })
})

describe('支付订单页', () => {
    it('renders the seven columns, the yuan badge and the auto-close notice', () => {
        const head = ordersHtml.slice(ordersHtml.indexOf('<thead>'), ordersHtml.indexOf('</thead>'))
        const columns = ['订单号', '用户', '渠道', '金额（元）', '状态', '创建时间', '操作']
        let cursor = -1
        for (const column of columns) {
            const at = head.indexOf(`<th>${column}</th>`)
            expect(at).toBeGreaterThan(cursor)
            cursor = at
        }
        expect(ordersHtml).toContain('badge badge-slate')
        expect(ordersHtml).toContain('金额单位：元')
        expect(summaryHint({ today_count: 47, today_cents: 5595300 } as never)).toBe('今日 47 笔 · 金额合计 55,953.00 元')
        expect(summaryHint(null)).toBe('正在读取…')
        expect(ordersHtml).toContain('colSpan="7"')
        expect(ordersHtml).not.toContain('PAY-ALIPAY-20261026143012-8F3K2A')
    })

    it('allows manual redeem only for pending orders and asks for a note', () => {
        const actionsFor = (row: AdminOrder) =>
            renderToStaticMarkup(
                <OrderActions row={row} onDetail={() => undefined} onRefund={() => undefined} onRedeem={() => undefined} />
            )
        const pending = actionsFor(ORDER)
        expect(pending).toContain('data-tip="人工核销"')
        expect(pending).not.toMatch(/data-tip="人工核销"[^>]*disabled/)
        const paid = actionsFor({ ...ORDER, status: 'paid', status_label: '已支付' })
        expect(paid).toMatch(/data-tip="人工核销"[^>]*disabled/)

        const dialog = render(
            <RedeemOrderDialog
                target={ORDER}
                note={{ value: '', onChange: () => undefined, error: null }}
                busy={false}
                onClose={() => undefined}
                onConfirm={() => undefined}
            />
        )
        expect(dialog).toContain('核销备注（必填）')
        expect(dialog).toContain('确认核销')
        expect(dialog).toContain(ORDER.trade_id)
        expect(dialog).toContain('99.00')
    })
})


/**
 * 上面几组读的是静态 SSR 字符串：跑不了 effect、也点不动按钮。
 * 「打开编辑弹窗、不改任何字段直接点保存」要把页面在 node 里真挂起来，因此这一组只在用例内部
 * 替换 react（doMock + resetModules），不碰前面按 SSR 出字符串的断言。
 */
type HarnessNode = { type: unknown; props: Record<string, unknown> }
type Harness = ReturnType<typeof createRenderHarness>

const isNode = (value: unknown): value is HarnessNode =>
    typeof value === 'object' && value !== null && '$$typeof' in value && 'props' in value

function walk(node: unknown, out: HarnessNode[] = []): HarnessNode[] {
    if (Array.isArray(node)) {
        node.forEach((item) => walk(item, out))
        return out
    }
    if (!isNode(node)) return out
    out.push(node)
    Object.values(node.props).forEach((value) => walk(value, out))
    return out
}

/** 只跟着 children 走：className / 图标名这类 props 不是屏幕上的字。 */
function childText(node: unknown): string {
    if (typeof node === 'string') return node
    if (typeof node === 'number') return String(node)
    if (Array.isArray(node)) return node.map(childText).join('')
    if (isNode(node)) return childText(node.props.children)
    return ''
}

const buttonsNamed = (harness: Harness, text: string) =>
    walk(harness.tree()).filter((el) => el.type === 'button' && childText(el.props.children).trim() === text)

/** 按组件名找 Notice：这里取的是元素树里的组件身份，不是渲染后的字符串。 */
const noticesNamed = (harness: Harness) =>
    walk(harness.tree()).filter((el) => typeof el.type === 'function' && (el.type as { name?: string }).name === 'Notice')

const inputsWithValue = (harness: Harness, value: string) =>
    walk(harness.tree()).filter((el) => el.type === 'input' && el.props.value === value)

/** 按渲染顺序取输入框：先序深度优先，和 JSX 里写的先后一致。 */
const inputsInOrder = (harness: Harness) => walk(harness.tree()).filter((el) => el.type === 'input')

async function settleHarness(harness: Harness) {
    for (let turn = 0; turn < 40; turn += 1) {
        await Promise.resolve()
        if (harness.dirty()) harness.round()
    }
}

const YEAR_PLAN: AdminPlan = {
    id: 'PLAN-YEAR',
    name: '年付套餐',
    period_unit: 'year',
    period_count: 1,
    period_days: 365,
    price_cents: 1599900,
    sort_order: 2,
    enabled: true,
    description: null,
    created_at: '2026-10-01T00:00:00+00:00',
    updated_at: '2026-10-01T00:00:00+00:00',
    active_subscriptions: 3,
}

const PLAN_LIST = { items: [YEAR_PLAN], total: 1, viewer: { email: 'ops@example.com' } }

const okJson = (body: unknown) => ({ ok: true, status: 200, url: 'http://test', headers: { get: () => '' }, json: async () => body })

const nodeNamed = (harness: Harness, name: string) =>
    walk(harness.tree()).filter((el) => typeof el.type === 'function' && (el.type as { name?: string }).name === name)

describe('套餐管理页 · 编辑弹窗回填', () => {
    it('不改任何字段直接点保存：发出 PATCH /admin/api/plans/{id}，不出现「价格请填非负数字」', async () => {
        vi.resetModules()
        const harness = createRenderHarness()
        const navigate = vi.fn()
        vi.doMock('react', async (importOriginal) => ({
            ...withHarnessHooks(await importOriginal<typeof import('react')>(), harness),
            useRef: (initial: unknown) => harness.hooks.useRef(initial),
        }))
        vi.doMock('react-router-dom', () => ({ useNavigate: () => navigate, Link: () => null }))

        const fetchStub = vi.fn((input: unknown) =>
            Promise.resolve(String(input).includes('/plans/PLAN-YEAR') ? okJson({ ok: true, message: '套餐已更新', plan: YEAR_PLAN }) : okJson(PLAN_LIST))
        )
        vi.stubGlobal('fetch', fetchStub)
        const patches = () =>
            fetchStub.mock.calls.filter((call) => (call[1] as { method?: string } | undefined)?.method === 'PATCH')

        try {
            // 页面已拆成「无壳内容 + 整页外壳」：表单与卡片读数挂内容组件
            const { PlansContent } = await import('@/pages/admin/Plans')
            harness.mount(PlansContent as unknown as () => unknown)
            harness.round()
            await settleHarness(harness)

            // 卡片上的「编辑」按的就是这一条回调（PlanCard 的 onEdit），同一条路径、同一个入参
            const card = nodeNamed(harness, 'PlanCard')
            expect(card, '页面上没有套餐卡片').toHaveLength(1)
            ;(card[0].props.onEdit as (plan: AdminPlan) => void)(card[0].props.plan as AdminPlan)
            harness.round()

            const modal = nodeNamed(harness, 'AdminModal').filter((el) => el.props.show === true)
            expect(modal, '编辑弹窗没有打开').toHaveLength(1)

            // 回填串就是输入框里的字：无千分位、固定两位小数
            expect(inputsWithValue(harness, '15999.00')).toHaveLength(1)
            expect(inputsWithValue(harness, '15,999.00')).toHaveLength(0)

            expect(patches()).toHaveLength(0)
            expect(buttonsNamed(harness, '保存')).toHaveLength(1)
            ;(buttonsNamed(harness, '保存')[0].props.onClick as () => void)()
            harness.round()
            await settleHarness(harness)

            expect(patches()).toHaveLength(1)
            expect(String(patches()[0][0])).toContain('/admin/api/plans/PLAN-YEAR')
            const text = childText(harness.tree())
            expect(text).not.toContain('价格请填非负数字')
            expect(text).toContain('套餐已更新')
        } finally {
            vi.doUnmock('react')
            vi.doUnmock('react-router-dom')
            vi.unstubAllGlobals()
            harness.reset()
        }
    })

    it('读不到价格（price_cents 为 null）：输入框留空，直接点保存被必填校验拦下，不发 PATCH', async () => {
        vi.resetModules()
        const harness = createRenderHarness()
        const navigate = vi.fn()
        vi.doMock('react', async (importOriginal) => ({
            ...withHarnessHooks(await importOriginal<typeof import('react')>(), harness),
            useRef: (initial: unknown) => harness.hooks.useRef(initial),
        }))
        vi.doMock('react-router-dom', () => ({ useNavigate: () => navigate, Link: () => null }))

        // 接口把 price_cents 声明成 number，但缺列 / 历史脏行读出来就是 null：这里按运行期真实形态构造
        const NO_PRICE_PLAN = { ...YEAR_PLAN, id: 'PLAN-NO-PRICE', price_cents: null as unknown as number }
        const fetchStub = vi.fn((input: unknown) =>
            Promise.resolve(String(input).includes('/plans/PLAN-NO-PRICE') ? okJson({ ok: true, message: '套餐已更新', plan: NO_PRICE_PLAN }) : okJson({ items: [NO_PRICE_PLAN], total: 1, viewer: { email: 'ops@example.com' } }))
        )
        vi.stubGlobal('fetch', fetchStub)
        const patches = () =>
            fetchStub.mock.calls.filter((call) => (call[1] as { method?: string } | undefined)?.method === 'PATCH')

        try {
            // 页面已拆成「无壳内容 + 整页外壳」：表单与卡片读数挂内容组件
            const { PlansContent } = await import('@/pages/admin/Plans')
            harness.mount(PlansContent as unknown as () => unknown)
            harness.round()
            await settleHarness(harness)

            const card = nodeNamed(harness, 'PlanCard')
            expect(card, '页面上没有套餐卡片').toHaveLength(1)
            ;(card[0].props.onEdit as (plan: AdminPlan) => void)(card[0].props.plan as AdminPlan)
            harness.round()

            expect(nodeNamed(harness, 'AdminModal').filter((el) => el.props.show === true), '编辑弹窗没有打开').toHaveLength(1)

            // 表单四个输入框的 JSX 顺序固定：名称 / 价格 / 周期 / 排序
            const inputs = inputsInOrder(harness)
            expect(inputs).toHaveLength(4)
            expect(inputs[1].props.value).toBe('')
            expect(inputsWithValue(harness, '0.00')).toHaveLength(0)

            expect(patches()).toHaveLength(0)
            expect(buttonsNamed(harness, '保存')).toHaveLength(1)
            ;(buttonsNamed(harness, '保存')[0].props.onClick as () => void)()
            harness.round()
            await settleHarness(harness)

            expect(patches(), '读不到价格时不许把 0 元写进库').toHaveLength(0)
            expect(childText(harness.tree())).toContain('价格请填非负数字，最多两位小数')
            expect(nodeNamed(harness, 'AdminModal').filter((el) => el.props.show === true), '校验失败时弹窗不应关闭').toHaveLength(1)
        } finally {
            vi.doUnmock('react')
            vi.doUnmock('react-router-dom')
            vi.unstubAllGlobals()
            harness.reset()
        }
    })
})


/**
 * 支付渠道页的保存前置与弹窗内提示：H1 / M4 / M6 只有把页面真挂起来、
 * 走一次「打开配置弹窗 → 点按钮」才分得出来，静态 SSR 字符串读不到这些分支。
 */
describe('支付渠道页 · 保存前置、弹窗内提示与开关语义', () => {
    const LIST = { items: [CHANNEL], unconfigured: 1 }

    async function mountChannels(api: {
        updateChannel: ReturnType<typeof vi.fn>
        testChannel?: ReturnType<typeof vi.fn>
        toggleChannel?: ReturnType<typeof vi.fn>
    }) {
        vi.resetModules()
        const harness = createRenderHarness()
        const listChannels = vi.fn(() => Promise.resolve(LIST))
        vi.doMock('react', async (importOriginal) => ({
            ...withHarnessHooks(await importOriginal<typeof import('react')>(), harness),
            useRef: (initial: unknown) => harness.hooks.useRef(initial),
        }))
        vi.doMock('@/services/adminApi', () => ({
            adminApi: {
                listChannels,
                updateChannel: api.updateChannel,
                testChannel: api.testChannel ?? vi.fn(() => Promise.resolve({ ok: true, message: '连通', result: {}, channel: CHANNEL })),
                toggleChannel: api.toggleChannel ?? vi.fn(() => Promise.resolve({ ok: true, message: '已切换', channel: CHANNEL })),
            },
        }))
        const { default: Page } = await import('@/pages/admin/Channels')
        harness.mount(Page as unknown as () => unknown)
        harness.round()
        await settleHarness(harness)
        return { harness, listChannels }
    }

    const openChannelDialog = (harness: Harness) => {
        const card = nodeNamed(harness, 'ChannelCard')
        expect(card, '页面上没有渠道卡片').toHaveLength(1)
        ;(card[0].props.onConfigure as (channel: AdminChannel) => void)(card[0].props.channel as AdminChannel)
        harness.round()
        const modal = nodeNamed(harness, 'AdminModal').filter((el) => el.props.show === true)
        expect(modal, '配置弹窗没有打开').toHaveLength(1)
        return modal[0]
    }

    it('M4：凭据全空点保存 —— 不发 PUT、不关弹窗，提示留在弹窗里', async () => {
        const updateChannel = vi.fn(() => Promise.resolve({ ok: true, message: '已保存', channel: CHANNEL }))
        const { harness } = await mountChannels({ updateChannel })
        try {
            openChannelDialog(harness)
            expect(buttonsNamed(harness, '保存')).toHaveLength(1)
            ;(buttonsNamed(harness, '保存')[0].props.onClick as () => void)()
            harness.round()
            await settleHarness(harness)

            expect(updateChannel, '空凭据不许发请求').not.toHaveBeenCalled()
            const stillOpen = nodeNamed(harness, 'AdminModal').filter((el) => el.props.show === true)
            expect(stillOpen, '失败时弹窗必须留着').toHaveLength(1)
            const notices = walk(stillOpen[0].props.children).filter(
                (el) => typeof el.type === 'function' && (el.type as { name?: string }).name === 'Notice'
            )
            expect(notices, '错误提示必须渲染在弹窗内部').toHaveLength(1)
            expect(childText(notices[0].props.children)).toContain('没有可保存的凭据')
            // 弹窗内这一份是唯一的：页面级那一份不该同时出现
            expect(noticesNamed(harness)).toHaveLength(1)
        } finally {
            vi.doUnmock('react')
            vi.doUnmock('@/services/adminApi')
            harness.reset()
        }
    })

    it('H1：保存请求失败时弹窗不关，失败原因在弹窗内可见', async () => {
        const updateChannel = vi.fn(() => Promise.reject(new Error('凭据保存失败')))
        const { harness } = await mountChannels({ updateChannel })
        try {
            openChannelDialog(harness)
            const modify = buttonsNamed(harness, '修改')
            expect(modify, '弹窗里应有「修改」按钮').toHaveLength(1)
            ;(modify[0].props.onClick as () => void)()
            harness.round()

            const modalBefore = nodeNamed(harness, 'AdminModal').filter((el) => el.props.show === true)[0]
            const inputs = walk(modalBefore.props.children).filter((el) => el.type === 'input')
            expect(inputs.length).toBeGreaterThan(0)
            ;(inputs[0].props.onChange as (event: { target: { value: string } }) => void)({ target: { value: 'app-id-2026' } })
            harness.round()

            ;(buttonsNamed(harness, '保存')[0].props.onClick as () => void)()
            harness.round()
            await settleHarness(harness)

            expect(updateChannel).toHaveBeenCalledTimes(1)
            const stillOpen = nodeNamed(harness, 'AdminModal').filter((el) => el.props.show === true)
            expect(stillOpen, '失败时弹窗必须留着').toHaveLength(1)
            const notices = walk(stillOpen[0].props.children).filter(
                (el) => typeof el.type === 'function' && (el.type as { name?: string }).name === 'Notice'
            )
            expect(notices.length).toBeGreaterThan(0)
            expect(childText(notices[0].props.children)).toContain('凭据保存失败')
            // 弹窗内这一份是唯一的：页面级那一份不许同时出现
            expect(noticesNamed(harness)).toHaveLength(1)
        } finally {
            vi.doUnmock('react')
            vi.doUnmock('@/services/adminApi')
            harness.reset()
        }
    })

    it('M6：弹窗里的开关是真按钮，点击走同一条启停路径', async () => {
        const updateChannel = vi.fn()
        const toggleChannel = vi.fn(() => Promise.resolve({ ok: true, message: '已启用', channel: { ...CHANNEL, enabled: true } }))
        const { harness } = await mountChannels({ updateChannel, toggleChannel })
        try {
            openChannelDialog(harness)
            const switchNode = walk(harness.tree()).filter((el) => el.props.role === 'switch')[0]
            expect(switchNode, '弹窗里应有渠道启用开关').toBeTruthy()
            expect(switchNode.type, '开关必须是真按钮，才有原生键盘响应').toBe('button')
            expect(switchNode.props['aria-checked']).toBe(false)
            expect(typeof switchNode.props.onClick).toBe('function')

            ;(switchNode.props.onClick as () => void)()
            harness.round()
            await settleHarness(harness)

            expect(toggleChannel).toHaveBeenCalledWith('alipay', true)
            const nextSwitch = walk(harness.tree()).filter((el) => el.props.role === 'switch')[0]
            expect(nextSwitch.props['aria-checked']).toBe(true)
        } finally {
            vi.doUnmock('react')
            vi.doUnmock('@/services/adminApi')
            harness.reset()
        }
    })
})
