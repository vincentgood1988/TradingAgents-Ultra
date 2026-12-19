import { readFileSync } from 'node:fs'

import { describe, expect, it, vi } from 'vitest'
import { renderToStaticMarkup } from 'react-dom/server'
import { MemoryRouter } from 'react-router-dom'

import { createRenderHarness, withHarnessHooks } from '../../test/renderHarness'
import type { InviteRow, OrderBody, PlanItem } from '@/services/billingApi'
import type { SubscriptionState } from '@/services/subscription'

import Invite, { inviteLinkOf } from '@/pages/fusion/Invite'
import { INVITE_STORAGE_KEY } from '@/pages/Login'
import { api } from '@/services/api'
import Realname from '@/pages/fusion/Realname'
import Subscription, { periodText } from '@/pages/fusion/Subscription'
import Wallet from '@/pages/fusion/Wallet'
import { USER_ROUTE_PATHS } from '@/services/userRoutes'
import { centsToYuan } from '@/utils/money'
import { stampText } from '@/utils/stamp'

// 用户端路由清单就是 App 渲染的那张表；'/login' 与通配兜底不在这张表里。
const APP_PATHS: readonly string[] = [...USER_ROUTE_PATHS, '/login', '*']

/** 四页 + 引导卡用到的设计系统类名：逐个核对样式表里确有规则，避免「用了不存在的类」。 */
const STYLE_SOURCE = [
    readFileSync(new URL('../../../src/styles/design-system.css', import.meta.url), 'utf8'),
    readFileSync(new URL('../../../src/styles.css', import.meta.url), 'utf8'),
].join('\n')

function hasRule(className: string): boolean {
    return new RegExp(`[.\\s,]${className.replace(/[-]/g, '\\-')}\\s*(?=[,{:\\s])`).test(STYLE_SOURCE)
}

function render(ui: JSX.Element, path = '/') {
    return renderToStaticMarkup(<MemoryRouter initialEntries={[path]}>{ui}</MemoryRouter>)
}

const INVITE_HTML = render(<Invite />, '/invite')
const WALLET_HTML = render(<Wallet />, '/wallet')
const REALNAME_HTML = render(<Realname />, '/wallet/realname')
const SUBSCRIPTION_HTML = render(<Subscription />, '/subscription')

describe('用户端四页', () => {
    it('renders the invite page with its own headings', () => {
        expect(INVITE_HTML).toContain('我的邀请与佣金')
        expect(INVITE_HTML).toContain('有效推广')
        // 条6：左卡是新的「邀请链接」，右卡标题是「佣金统计」；「钱包」「佣金构成」都不再作为标题出现。
        expect(INVITE_HTML).toContain('邀请链接')
        expect(INVITE_HTML).toContain('佣金统计</h2>')
        expect(INVITE_HTML).not.toContain('佣金构成')
        expect(INVITE_HTML).toContain('我的邀请')
    })

    it('renders the wallet page with the three money cards', () => {
        expect(WALLET_HTML).toContain('钱包与提现')
        expect(WALLET_HTML).toContain('可用余额（元）')
        expect(WALLET_HTML).toContain('冻结中（元）')
        expect(WALLET_HTML).toContain('合计（元）')
        expect(WALLET_HTML).toContain('申请提现')
        expect(WALLET_HTML).toContain('提现记录')
        expect(WALLET_HTML).toContain('钱包流水')
    })

    it('renders the realname page with the desensitised fields', () => {
        expect(REALNAME_HTML).toContain('实名认证')
        expect(REALNAME_HTML).not.toContain('我的实名状态')
        expect(REALNAME_HTML).toContain('身份证号')
        expect(REALNAME_HTML).not.toContain('身份证号</span><div class="num"></div>')
    })

    it('renders the subscription page with the plan area', () => {
        expect(SUBSCRIPTION_HTML).toContain('订阅与续费')
        expect(SUBSCRIPTION_HTML).toContain('我的订阅')
        expect(SUBSCRIPTION_HTML).toContain('>套餐</h2>')
        // 反向断言：标题已改名，旧的标题文案不得再出现（强度不低于旧的 toContain）。
        // 空态那句是另一句业务文案（表示「没有可购买的套餐」），不属于标题断言。
        expect(SUBSCRIPTION_HTML).not.toContain('>可购套餐</h2>')
    })

    it('formats plan periods for the plan cards', () => {
        expect(periodText({ id: 'P', name: '月付', period_unit: 'month', period_count: 1, period_days: 30, price_cents: 99900, enabled: true, description: null })).toBe('1 个月')
        expect(periodText({ id: 'P', name: '年付', period_unit: 'year', period_count: 2, period_days: 730, price_cents: 998000, enabled: true, description: null })).toBe('2 年')
    })

    it('shows cents as yuan in the pages (99900 → 999.00)', () => {
        expect(centsToYuan(99900)).toBe('999.00')
        expect(centsToYuan(0)).toBe('0.00')
        // 加载态不编造 0.00，也不把「分」直接印到页面上
        expect(INVITE_HTML).not.toContain('0.00')
        expect(WALLET_HTML).not.toContain('99900')
    })

    it('renders times in Beijing time', () => {
        expect(stampText('2026-10-31T14:28:05.000000+00:00')).toBe('2026/10/31 22:28')
        expect(stampText(null)).toBe('—')
    })

    it('only uses classes that exist in the design system', () => {
        const html = INVITE_HTML + WALLET_HTML + REALNAME_HTML + SUBSCRIPTION_HTML
        const used = new Set([...html.matchAll(/class="([^"]+)"/g)].flatMap((match) => match[1].split(/\s+/)))
        const tailwindLike = [...used].filter((name) => name && /^(m[trblxy]?-|p[trblxy]?-|text-|flex|w-full|gap-|grid|items-|justify-)/.test(name))
        const missing = [...used]
            .filter((name) => name && !name.startsWith('data-') && !name.startsWith('lucide'))
            .filter((name) => !tailwindLike.includes(name))
            .filter((name) => !hasRule(name))
        expect(missing).toEqual([])
    })
})

describe('用户端路由表', () => {
    const EXISTING = ['/', '/login', '/analysis', '/reports', '/portfolio', '/settings',
        '/picker', '/longhubang', '/macro', '/news-flow', '/sector', '/monitor', '/trading',
        '/portfolio-jobs', '/review', '/backtest', '/feedback']
    const ADDED = ['/invite', '/wallet', '/wallet/realname', '/subscription']

    it('keeps every existing route and adds the four new pages', () => {
        for (const path of [...EXISTING, ...ADDED]) {
            expect(APP_PATHS).toContain(path)
        }
    })

    it('adds exactly four routes (no accidental deletion of the wildcard)', () => {
        expect(APP_PATHS).toContain('*')
        expect(APP_PATHS.filter((path) => ADDED.includes(path))).toHaveLength(4)
        expect(new Set(APP_PATHS).size).toBe(APP_PATHS.length)
    })
})

/**
 * 续费弹窗的两件事只有把页面真挂起来才分得出来：
 * 1) 下单在飞期间点刷新，不得改写「下单瞬间」的比对基准（M1）；
 * 2) 支付文案跟着渠道名走（M3）。
 */
type SubNode = { type: unknown; props: Record<string, unknown> }
const isSubNode = (value: unknown): value is SubNode =>
    typeof value === 'object' && value !== null && '$$typeof' in value && 'props' in value

function subWalk(node: unknown, out: SubNode[] = []): SubNode[] {
    if (Array.isArray(node)) {
        node.forEach((item) => subWalk(item, out))
        return out
    }
    if (!isSubNode(node)) return out
    out.push(node)
    Object.values(node.props).forEach((value) => subWalk(value, out))
    return out
}

function subText(node: unknown): string {
    if (typeof node === 'string') return node
    if (typeof node === 'number') return String(node)
    if (Array.isArray(node)) return node.map(subText).join('')
    if (isSubNode(node)) return subText(node.props.children)
    return ''
}

const subNodeNamed = (harness: ReturnType<typeof createRenderHarness>, name: string) =>
    subWalk(harness.tree()).filter((el) => typeof el.type === 'function' && (el.type as { name?: string }).name === name)

async function settleSubscription(harness: ReturnType<typeof createRenderHarness>) {
    for (let turn = 0; turn < 40; turn += 1) {
        await Promise.resolve()
        if (harness.dirty()) harness.round()
    }
}

const subscriptionState = (planId: string, expires: string): SubscriptionState => ({
    status: 'active',
    status_label: '生效中',
    expired: false,
    subscribed: true,
    days_left: 30,
    plan_id: planId,
    plan_name: '月付套餐',
    started_at: null,
    expires_at: expires,
    source: 'paid',
    source_label: '支付',
    locked: false,
    capabilities: { disabled: [], disabled_pages: [], enabled: [], labels: {}, always_available: [], locked: false },
})

const SUB_PLAN: PlanItem = {
    id: 'PLAN-NEW',
    name: '月付套餐',
    period_unit: 'month',
    period_count: 1,
    period_days: 30,
    price_cents: 9900,
    enabled: true,
    description: null,
}

const SUB_ORDER: OrderBody = {
    ok: true,
    message: '下单成功',
    order: {
        id: 'ORD-1',
        trade_id: 'PAY-1',
        plan_id: 'PLAN-NEW',
        plan_name: '月付套餐',
        amount_cents: 9900,
        currency: 'CNY',
        status: 'pending',
        status_label: '待支付',
        created_at: '',
    },
    payment: {
        trade_id: 'PAY-1',
        channel_code: 'alipay',
        channel_name: '支付宝（官方直连）',
        amount_cents: 9900,
        currency: 'CNY',
        pay_url: 'https://pay.test/qr',
        manual: false,
        hint: '支付后自动开通',
    },
}

/**
 * 条6：邀请链接卡与钱包卡。接口数据要等 useEffect 落地，静态渲染只有加载态，
 * 所以把页面真的挂起来，从渲染出的元素树上读，不读源码字符串。
 */
describe('邀请页 · 邀请链接卡与钱包卡', () => {
    const INVITE_BODY = {
        items: [],
        total: 0,
        page: 1,
        page_size: 20,
        pages: 0,
        summary: { effective: 2, trial: 1, unpaid: 0, total: 3 },
        commission: {
            tier: 2,
            ratio_bp: 2000,
            ratio_percent: '20',
            tiers: [
                { tier: 1, min_invitee: 0, max_invitee: 0, ratio_percent: '0' },
                { tier: 2, min_invitee: 1, max_invitee: 9, ratio_percent: '20' },
                { tier: 3, min_invitee: 10, max_invitee: 29, ratio_percent: '30' },
                { tier: 4, min_invitee: 30, max_invitee: 49, ratio_percent: '40' },
                { tier: 5, min_invitee: 50, max_invitee: null, ratio_percent: '50' },
            ],
            effective_invitee: 2,
            locked_tier: 2,
            settled_cents: 12300,
            frozen_cents: 4500,
            pending_cents: 600,
            revoked_cents: 0,
            total_cents: 17400,
            records: 3,
        },
        invite_code: 'AB12CD34',
        invite_url: 'https://ta.example.com/r?invite=AB12CD34',
    }

    async function mountInvite(
        inviteUrl: string | null,
        options: { fail?: boolean; commission?: typeof INVITE_BODY.commission; items?: InviteRow[] } = {},
    ) {
        vi.resetModules()
        const harness = createRenderHarness()
        vi.doMock('react', async (importOriginal) => ({
            ...withHarnessHooks(await importOriginal<typeof import('react')>(), harness),
            useRef: (initial: unknown) => harness.hooks.useRef(initial),
        }))
        const invite = () => options.fail
            ? Promise.reject(new Error('邀请接口 502'))
            : Promise.resolve({
                ...INVITE_BODY,
                items: options.items ?? INVITE_BODY.items,
                invite_url: inviteUrl,
                commission: options.commission ?? INVITE_BODY.commission,
            })
        vi.doMock('@/services/billingApi', () => ({ billingApi: { invite } }))
        const { default: InvitePage } = await import('@/pages/fusion/Invite')
        harness.mount(InvitePage as unknown as () => unknown)
        harness.round()
        await settleSubscription(harness)
        return harness
    }

    function unmount(harness: ReturnType<typeof createRenderHarness>) {
        harness.reset()
        vi.doUnmock('react')
        vi.doUnmock('@/services/billingApi')
        vi.unstubAllGlobals()
    }

    it('左卡渲染邀请码与完整链接，右卡标题「佣金统计」且三行数值在，两卡同处一个 grid-2', async () => {
        const harness = await mountInvite(INVITE_BODY.invite_url)
        try {
            const text = subText(harness.tree())
            expect(text).toContain('AB12CD34')
            expect(text).toContain('https://ta.example.com/r?invite=AB12CD34')
            expect(text).toContain('复制链接')

            const grid = subWalk(harness.tree()).filter((el) => String(el.props.className || '').includes('grid-2'))
            expect(grid, '邀请链接卡与钱包卡要包进同一个 grid-2').toHaveLength(1)
            const cards = grid[0].props.children as SubNode[]
            expect(cards.map((card) => card.props.title)).toEqual(['邀请链接', '佣金统计'])

            for (const label of ['已结算', '冻结中', '待解冻']) expect(text).toContain(label)
            expect(text).toContain('123.00 元')
            expect(text).toContain('45.00 元')
            expect(text).toContain('6.00 元')
        } finally {
            unmount(harness)
        }
    })

    it('邀请记录表新增「被邀请人邮箱」列：有邮箱显示邮箱，空邮箱显示「—」', async () => {
        const harness = await mountInvite(INVITE_BODY.invite_url, {
            items: [
                {
                    id: 'INV-1',
                    invitee_user_id: 'U-20261203-0001',
                    invitee_email: 'invitee-one@example.com',
                    bound_at: '2026-12-01T10:00:00+00:00',
                    first_paid_at: null,
                    is_effective: 0,
                    state: 'unpaid',
                    state_label: '未付费',
                },
                {
                    id: 'INV-2',
                    invitee_user_id: 'U-20261203-0002',
                    invitee_email: '',
                    bound_at: '2026-12-02T10:00:00+00:00',
                    first_paid_at: null,
                    is_effective: 0,
                    state: 'unpaid',
                    state_label: '未付费',
                },
            ],
        })
        try {
            const table = subWalk(harness.tree()).find(
                (el) => el.type === 'table' && subText(el.props.children).includes('被邀请人邮箱'),
            )
            expect(table, '邀请记录表要新增邮箱表头').toBeDefined()
            const rows = subWalk(table!.props.children).filter((el) => el.type === 'tr')
            const cells = (row: SubNode) =>
                (row.props.children as SubNode[]).map((cell) => subText(cell.props.children).trim())
            expect(cells(rows[0])).toEqual(['被推广人', '被邀请人邮箱', '绑定时间', '首付时间', '状态'])
            expect(cells(rows[1])).toEqual(['U-202612', 'invitee-one@example.com', '2026/12/01 18:00', '—', '未付费'])
            // 邮箱为空只给占位符，不回退显示 UUID
            expect(cells(rows[2])[1]).toBe('—')
        } finally {
            unmount(harness)
        }
    })

    it('invite_url 为 null 时用当前站点兜底拼 /login?invite=<code>', async () => {
        vi.stubGlobal('window', { location: { origin: 'https://ta.example.com' } })
        expect(inviteLinkOf(null, 'AB12CD34')).toBe('https://ta.example.com/login?invite=AB12CD34')
        // 反向：后端给了链接就原样用，不再拼接
        expect(inviteLinkOf('https://site.test/r?i=1', 'AB12CD34')).toBe('https://site.test/r?i=1')

        const harness = await mountInvite(null)
        try {
            expect(subText(harness.tree())).toContain('https://ta.example.com/login?invite=AB12CD34')
        } finally {
            unmount(harness)
        }
    })

    it('复制按钮把完整链接写进剪贴板，提示 2 秒后消失', async () => {
        const writeText = vi.fn(() => Promise.resolve())
        const timeouts: Array<() => void> = []
        vi.stubGlobal('navigator', { clipboard: { writeText } })
        vi.stubGlobal('window', {
            location: { origin: 'https://ta.example.com' },
            setTimeout: (fn: () => void) => { timeouts.push(fn); return timeouts.length },
            clearTimeout: () => undefined,
        })

        const harness = await mountInvite(INVITE_BODY.invite_url)
        try {
            // 树是页面返回的 React 元素树，按钮还是 <Btn> 组件本身，按文案找它再点
            const buttons = subWalk(harness.tree()).filter(
                (el) => subText(el.props.children).trim() === '复制链接',
            )
            expect(buttons, '找不到复制按钮').toHaveLength(1)
            ;(buttons[0].props.onClick as () => void)()
            // 复制是 async：先等 writeText 落地，再看按钮文案
            await settleSubscription(harness)

            expect(writeText).toHaveBeenCalledWith('https://ta.example.com/r?invite=AB12CD34')
            expect(subText(harness.tree())).toContain('已复制')
            expect(timeouts, '提示要靠一个 2 秒定时器收起').toHaveLength(1)

            timeouts[0]()
            harness.round()
            expect(subText(harness.tree())).not.toContain('已复制')
            expect(subText(harness.tree())).toContain('复制链接')
        } finally {
            unmount(harness)
        }
    })

    it('剪贴板被拒时不谎报「已复制」，改为提示手动复制', async () => {
        const writeText = vi.fn(() => Promise.reject(new Error('denied')))
        const timeouts: Array<() => void> = []
        vi.stubGlobal('navigator', { clipboard: { writeText } })
        vi.stubGlobal('window', {
            location: { origin: 'https://ta.example.com' },
            setTimeout: (fn: () => void) => { timeouts.push(fn); return timeouts.length },
            clearTimeout: () => undefined,
        })

        const harness = await mountInvite(INVITE_BODY.invite_url)
        try {
            const buttons = subWalk(harness.tree()).filter(
                (el) => subText(el.props.children).trim() === '复制链接',
            )
            expect(buttons).toHaveLength(1)
            ;(buttons[0].props.onClick as () => void)()
            await settleSubscription(harness)

            const text = subText(harness.tree())
            expect(text, '写入失败却显示已复制就是谎报').not.toContain('已复制')
            expect(text).toContain('当前环境不支持一键复制，请手动选中链接复制。')
            expect(timeouts, '失败时不挂 2 秒提示').toHaveLength(0)
        } finally {
            unmount(harness)
        }
    })

    it('复制在飞期间按钮变「复制中…」并禁用，落地后才给「已复制」', async () => {
        let finishCopy: () => void = () => undefined
        const writeText = vi.fn(() => new Promise<void>((resolve) => { finishCopy = resolve }))
        const timeouts: Array<() => void> = []
        vi.stubGlobal('navigator', { clipboard: { writeText } })
        vi.stubGlobal('window', {
            location: { origin: 'https://ta.example.com' },
            setTimeout: (fn: () => void) => { timeouts.push(fn); return timeouts.length },
            clearTimeout: () => undefined,
        })

        const harness = await mountInvite(INVITE_BODY.invite_url)
        try {
            const copyButton = () => subWalk(harness.tree()).find(
                (el) => ['复制链接', '复制中…', '已复制'].includes(subText(el.props.children).trim()),
            )
            const idle = copyButton()
            expect(idle).toBeDefined()
            ;(idle!.props.onClick as () => void)()
            await settleSubscription(harness)

            const pending = copyButton()
            expect(subText(pending!.props.children).trim()).toBe('复制中…')
            expect(pending!.props.disabled).toBe(true)

            finishCopy()
            await settleSubscription(harness)
            expect(subText(copyButton()!.props.children).trim()).toBe('已复制')
            expect(timeouts).toHaveLength(1)
        } finally {
            unmount(harness)
        }
    })

    it('浏览器没有剪贴板 API 时直接给失败提示，不抛错', async () => {
        vi.stubGlobal('navigator', {})
        const harness = await mountInvite(INVITE_BODY.invite_url)
        try {
            const button = subWalk(harness.tree()).find((el) => subText(el.props.children).trim() === '复制链接')
            expect(button).toBeDefined()
            ;(button!.props.onClick as () => void)()
            await settleSubscription(harness)
            const text = subText(harness.tree())
            expect(text).toContain('当前环境不支持一键复制，请手动选中链接复制。')
            expect(text).not.toContain('已复制')
        } finally {
            unmount(harness)
        }
    })

    it('读取失败时邀请链接卡不再停在加载态，给出失败态', async () => {
        const harness = await mountInvite(null, { fail: true })
        try {
            // EmptyState 的标题/说明是 props，不在 children 里，按组件元素读
            const states = subNodeNamed(harness, 'EmptyState').map(
                (el) => `${String(el.props.title)}|${String(el.props.description ?? '')}`,
            )
            expect(states.some((line) => line.includes('邀请码读取失败'))).toBe(true)
            expect(states.some((line) => line.includes('正在读取邀请码')), '失败后不许再显示加载态').toBe(false)
            expect(states.some((line) => line.includes('邀请接口 502')), '页头仍要给出失败原因').toBe(true)
        } finally {
            unmount(harness)
        }
    })

    it('点档位徽标弹出档位表：5 行人数区间与比例，且当前档不高亮', async () => {
        const harness = await mountInvite(INVITE_BODY.invite_url)
        try {
            // Modal 是子组件，渲染器不展开它：按元素读 open / onClose 两个 prop
            const modalOf = () => subNodeNamed(harness, 'Modal')[0]
            expect(modalOf(), '站内 Modal 要挂在页面上').toBeDefined()
            expect(modalOf()!.props.open, '未点徽标时弹窗是收起态').toBe(false)

            // 徽标必须真的是可点元素：type=button 且带点击回调
            const trigger = subWalk(harness.tree()).find(
                (el) => el.type === 'button' && subText(el.props.children).includes('当前第 2 档'),
            )
            expect(trigger, '「当前第 N 档」徽标要改成 button').toBeDefined()
            expect(String(trigger!.props.className)).toContain('badge-violet')
            ;(trigger!.props.onClick as () => void)()
            harness.round()

            expect(modalOf()!.props.open, '点徽标后弹窗打开').toBe(true)

            const rowCells = subWalk(harness.tree())
                .filter((el) => el.type === 'tr')
                .map((row) => (row.props.children as SubNode[]).map((cell) => subText(cell.props.children).trim()))
            expect(rowCells).toContainEqual(['有效推广人数', '佣金比例'])
            expect(rowCells).toEqual(expect.arrayContaining([
                ['0', '0%'],
                ['1-9', '20%'],
                ['10-29', '30%'],
                ['30-49', '40%'],
                ['50 以上', '50%'],
            ]))

            // Boss 裁定「不高亮」：数据行一律不带类名，也没有「当前」字样
            const dataRows = subWalk(harness.tree())
                .filter((el) => el.type === 'tr')
                .filter((row) => (row.props.children as SubNode[]).some((cell) => cell.type === 'td'))
            expect(dataRows).toHaveLength(5)
            for (const row of dataRows) expect(String(row.props.className || '')).toBe('')
            const table = subWalk(harness.tree()).find(
                (el) => el.type === 'table' && subText(el.props.children).includes('有效推广人数'),
            )
            expect(subText(table!.props.children)).not.toContain('当前')

            // 关闭：走 Modal 的 onClose，收起后不再显示
            ;(modalOf()!.props.onClose as () => void)()
            harness.round()
            expect(modalOf()!.props.open).toBe(false)
        } finally {
            unmount(harness)
        }
    })

    it('整档上下限都不设时，人数列写「不限」', async () => {
        const harness = await mountInvite(INVITE_BODY.invite_url, {
            commission: {
                ...INVITE_BODY.commission,
                tiers: [{ tier: 1, min_invitee: 0, max_invitee: null, ratio_percent: '10' }],
            },
        })
        try {
            const trigger = subWalk(harness.tree()).find(
                (el) => el.type === 'button' && subText(el.props.children).includes('当前第 2 档'),
            )
            expect(trigger, '徽标要可点').toBeDefined()
            ;(trigger!.props.onClick as () => void)()
            harness.round()

            const rowCells = subWalk(harness.tree())
                .filter((el) => el.type === 'tr')
                .map((row) => (row.props.children as SubNode[]).map((cell) => subText(cell.props.children).trim()))
            expect(rowCells).toContainEqual(['不限', '10%'])
        } finally {
            unmount(harness)
        }
    })
})

describe('订阅页 · 下单基准与渠道文案（M1 / M3）', () => {
    it('下单在飞期间刷新不改写基准：刷新后到账仍按「点击下单那一刻」比对并关闭弹窗', async () => {
        vi.resetModules()
        const harness = createRenderHarness()
        vi.doMock('react', async (importOriginal) => ({
            ...withHarnessHooks(await importOriginal<typeof import('react')>(), harness),
            useRef: (initial: unknown) => harness.hooks.useRef(initial),
        }))

        const before = subscriptionState('PLAN-OLD', '2026-12-01T00:00:00+00:00')
        // 刷新返回的状态已经变了（模拟另一个标签页刚付过）：拿它当基准会让到账比对永远不成立
        const refreshed = subscriptionState('PLAN-NEW', '2027-01-01T00:00:00+00:00')
        let subscriptionCalls = 0
        const subscription = vi.fn(() => {
            subscriptionCalls += 1
            return Promise.resolve(subscriptionCalls === 1 ? before : refreshed)
        })
        const plans = vi.fn(() => Promise.resolve({ items: [SUB_PLAN], total: 1 }))
        let resolveOrder: (body: OrderBody) => void = () => undefined
        const order = vi.fn(() => new Promise<OrderBody>((resolve) => { resolveOrder = resolve }))
        vi.doMock('@/services/billingApi', () => ({ billingApi: { subscription, plans, order } }))

        const intervals: Array<() => void> = []
        const cleared: number[] = []
        vi.stubGlobal('window', {
            setInterval: (fn: () => void) => { intervals.push(fn); return intervals.length },
            clearInterval: (id: number) => { cleared.push(id) },
            setTimeout: () => 0,
            clearTimeout: () => undefined,
        })

        try {
            const { default: SubscriptionPage } = await import('@/pages/fusion/Subscription')
            harness.mount(SubscriptionPage as unknown as () => unknown)
            harness.round()
            await settleSubscription(harness)
            expect(subscription).toHaveBeenCalledTimes(1)

            // ① 点「立即续费」：下单请求进入在飞状态
            const renew = subWalk(harness.tree()).filter((el) => subText(el.props.children).trim() === '立即续费')
            expect(renew, '找不到「立即续费」按钮').toHaveLength(1)
            ;(renew[0].props.onClick as () => void)()
            harness.round()
            expect(order).toHaveBeenCalledTimes(1)
            expect(subscriptionCalls, '此时还没有刷新').toBe(1)

            // ② 下单还在飞：点页头刷新，state 变成 refreshed
            const head = subNodeNamed(harness, 'UserPageHead')
            expect(head).toHaveLength(1)
            ;(head[0].props.onRefresh as () => void)()
            harness.round()
            await settleSubscription(harness)
            expect(subscriptionCalls).toBe(2)

            // ③ 下单响应现在落地，弹窗打开；文案必须用渠道名，不写死支付宝
            resolveOrder(SUB_ORDER)
            harness.round()
            await settleSubscription(harness)
            expect(subText(harness.tree())).toContain('支付宝（官方直连）扫码支付')
            expect(subText(harness.tree())).not.toContain('请用支付宝扫码支付')

            // ④ 一次轮询：返回的正是刷新后的状态。基准若被刷新污染，这里会被判成「没变化」而不关弹窗
            expect(intervals).toHaveLength(1)
            intervals[0]()
            harness.round()
            await settleSubscription(harness)
            const modal = subNodeNamed(harness, 'Modal')
            expect(modal, '订阅页应有弹窗组件').toHaveLength(1)
            expect(modal[0].props.open, '到账后弹窗必须关闭').toBe(false)
        } finally {
            // 先让受控 hooks 跑完 effect cleanup（轮询 cleanup 会调 window.clearInterval），再摘 window
            harness.reset()
            vi.doUnmock('react')
            vi.doUnmock('@/services/billingApi')
            vi.unstubAllGlobals()
        }
    })
})

/**
 * 持仓页刷新：按钮的忙碌态与 15s 超时只有把页面真挂起来才看得见。
 * 这里 mock 掉 callFusionApi 的返回，超时由页面自己创建的 AbortController 触发，
 * 定时器经 window.setTimeout 收进本地数组，测试手动点火，不真等 15 秒。
 */
describe('持仓跟踪页 · 刷新忙碌态与超时', () => {
    const PORTFOLIO_IMPORTS = {
        positions: [],
        last_synced_at: '2026-11-22T10:00:00+00:00',
        summary: { positions: 0 },
    }
    const PORTFOLIO_JOBS = {
        jobs: [],
        count: 0,
        default_cron: '30 15 * * 1-5',
        holdings: { count: 0, market_value: 0, symbols: [] },
    }

    const buttonText = (harness: ReturnType<typeof createRenderHarness>, text: string) =>
        subWalk(harness.tree()).filter(
            (el) => el.type === 'button' && subText(el.props.children).trim() === text,
        )

    async function mountPortfolio(
        callFusionApi: (path: string, init?: RequestInit) => Promise<unknown>,
    ) {
        vi.resetModules()
        const harness = createRenderHarness()
        vi.doMock('react', async (importOriginal) => ({
            ...withHarnessHooks(await importOriginal<typeof import('react')>(), harness),
            useRef: (initial: unknown) => harness.hooks.useRef(initial),
        }))
        vi.doMock('@/services/api', () => ({
            api: {
                getDashboardTrackingBoard: vi.fn(() => Promise.resolve({ items: [] })),
                getKline: vi.fn(() => Promise.resolve({ candles: [] })),
                parsePositionImage: vi.fn(),
            },
        }))
        vi.stubGlobal('window', {
            setInterval: () => 1,
            clearInterval: () => undefined,
        })
        vi.doMock('@/services/fusionApi', () => ({ callFusionApi: vi.fn(callFusionApi) }))
        const { default: PortfolioPage } = await import('@/pages/fusion/Portfolio')
        harness.mount(PortfolioPage as unknown as () => unknown)
        harness.round()
        await settleSubscription(harness)
        return harness
    }

    function unmountPortfolio(harness: ReturnType<typeof createRenderHarness>) {
        harness.reset()
        vi.doUnmock('react')
        vi.doUnmock('@/services/api')
        vi.doUnmock('@/services/fusionApi')
        vi.unstubAllGlobals()
    }

    it('点刷新立即禁用并转圈「刷新中…」；15 秒超时后放开按钮并提示可重试', async () => {
        vi.useFakeTimers()
        const harness = await mountPortfolio(
            (_path, init) => new Promise((_resolve, reject) => {
                init?.signal?.addEventListener('abort', () => {
                    reject(Object.assign(new Error('aborted'), { name: 'AbortError' }))
                })
            }),
        )

        try {
            expect(buttonText(harness, '刷新中…')).toHaveLength(0)
            const idle = buttonText(harness, '刷新')
            expect(idle, '页面上找不到刷新按钮').toHaveLength(1)
            ;(idle[0].props.onClick as () => void)()
            harness.round()

            const busy = buttonText(harness, '刷新中…')
            expect(busy).toHaveLength(1)
            expect(busy[0].props.disabled).toBe(true)
            expect(
                subWalk(busy[0].props.children).filter((el) => String(el.props.className || '').includes('animate-spin')),
                '忙碌态要转圈',
            ).toHaveLength(1)

            // 14999ms 仍在飞：按钮保持禁用；跨过 15000ms 才放开并给超时提示
            vi.advanceTimersByTime(14999)
            await settleSubscription(harness)
            expect(buttonText(harness, '刷新中…'), '未到 15s 不许提前恢复').toHaveLength(1)

            vi.advanceTimersByTime(1)
            await settleSubscription(harness)

            expect(buttonText(harness, '刷新中…')).toHaveLength(0)
            const restored = buttonText(harness, '刷新')
            expect(restored).toHaveLength(1)
            expect(restored[0].props.disabled).toBe(false)
            expect(subText(harness.tree())).toContain('刷新超时，可重试')
        } finally {
            unmountPortfolio(harness)
            vi.useRealTimers()
        }
    })

    it('刷新成功后记录「上次刷新」时刻，不写会覆盖业务提示的成功文案', async () => {
        const harness = await mountPortfolio(
            (path) => Promise.resolve(path.includes('/portfolio/imports') ? PORTFOLIO_IMPORTS : PORTFOLIO_JOBS),
        )

        try {
            expect(subText(harness.tree())).not.toContain('上次刷新')
            const idle = buttonText(harness, '刷新')
            expect(idle).toHaveLength(1)
            ;(idle[0].props.onClick as () => void)()
            await settleSubscription(harness)

            expect(subText(harness.tree())).toContain('上次刷新')
            // 刷新很频繁：成功文案会冲掉保存/导入提示，所以只用时刻标记，不写「已刷新」
            expect(subText(harness.tree())).not.toContain('已刷新')
            expect(buttonText(harness, '刷新')).toHaveLength(1)
        } finally {
            unmountPortfolio(harness)
        }
    })
})

/**
 * 邀请链的前端最后一公里：链接落到真实存在的 /login，登录页读出 ?invite= 并在验证登录时透传。
 * 请求体形状由 api 自己决定，所以这里既验页面把码递给 api，也验 api 只在非空时才写进 body。
 */
describe('验证登录请求体里的邀请码', () => {
    const VERIFY_RESPONSE = { access_token: 'tok', user: { id: 'u1' } }

    function stubVerifyFetch(): Array<Record<string, unknown>> {
        const bodies: Array<Record<string, unknown>> = []
        vi.stubGlobal('fetch', vi.fn(async (_url: string, init?: RequestInit) => {
            bodies.push(JSON.parse(String(init?.body)) as Record<string, unknown>)
            return {
                ok: true,
                status: 200,
                headers: { get: () => 'application/json' },
                text: async () => JSON.stringify(VERIFY_RESPONSE),
            }
        }))
        return bodies
    }

    it('带 invite 时请求体里有该字段', async () => {
        const bodies = stubVerifyFetch()
        try {
            await api.verifyLoginCode('a@b.c', '123456', 'ABC')
            expect(bodies).toEqual([{ email: 'a@b.c', code: '123456', invite: 'ABC' }])
        } finally {
            vi.unstubAllGlobals()
        }
    })

    it('无 invite 时请求体不含该字段（保持旧请求形状）', async () => {
        const bodies = stubVerifyFetch()
        try {
            await api.verifyLoginCode('a@b.c', '123456')
            expect(bodies).toHaveLength(1)
            expect('invite' in bodies[0]).toBe(false)
        } finally {
            vi.unstubAllGlobals()
        }
    })
})

describe('登录页 · 邀请码读入、透传与清理', () => {
    type StorageMap = Map<string, string>

    function storageOf(store: StorageMap, failWrite = false) {
        return {
            getItem: (key: string) => store.get(key) ?? null,
            setItem: (key: string, value: string) => {
                if (failWrite) throw new Error('storage denied')
                store.set(key, value)
            },
            removeItem: (key: string) => { store.delete(key) },
        }
    }

    async function mountLogin(store: StorageMap, search: string, options: { failStorage?: boolean } = {}) {
        vi.resetModules()
        // 页面在真栈里只换 search 时不会重建实例；这里用可变对象模拟同一实例上的地址栏变化。
        const location = { pathname: '/login', search, hash: '' }
        const harness = createRenderHarness()
        vi.doMock('react', async (importOriginal) => ({
            ...withHarnessHooks(await importOriginal<typeof import('react')>(), harness),
            useRef: (initial: unknown) => harness.hooks.useRef(initial),
        }))
        const navigate = vi.fn()
        const setAuth = vi.fn()
        const verifyLoginCode = vi.fn(async () => ({ access_token: 'tok', user: { id: 'u1' } }))
        const requestLoginCode = vi.fn(async () => ({}))
        // 页面在真栈里由 BrowserRouter 提供路由上下文；这里只给 useLocation / useNavigate 两个读数。
        vi.doMock('react-router-dom', async (importOriginal) => ({
            ...(await importOriginal<typeof import('react-router-dom')>()),
            useNavigate: () => navigate,
            useLocation: () => ({ ...location }),
        }))
        vi.doMock('@/stores/authStore', () => ({ useAuthStore: () => ({ setAuth }) }))
        vi.doMock('@/services/api', () => ({ api: { requestLoginCode, verifyLoginCode } }))
        vi.stubGlobal('window', { sessionStorage: storageOf(store, options.failStorage) })
        // 登录页会往 body 上挂背景类；本包没有 jsdom，给个最小 document 即可。
        vi.stubGlobal('document', { body: { classList: { add: () => undefined, remove: () => undefined } } })

        const mod = await import('@/pages/Login')
        harness.mount(mod.default as unknown as () => unknown)
        harness.round()
        await settleSubscription(harness)
        return { harness, mod, location, navigate, setAuth, verifyLoginCode, requestLoginCode }
    }

    function unmountLogin(harness: ReturnType<typeof createRenderHarness>) {
        harness.reset()
        vi.doUnmock('react')
        vi.doUnmock('react-router-dom')
        vi.doUnmock('@/stores/authStore')
        vi.doUnmock('@/services/api')
        vi.unstubAllGlobals()
    }

    const fieldNode = (harness: ReturnType<typeof createRenderHarness>, label: string) =>
        subWalk(harness.tree()).find(
            (el) => el.props.label === label && typeof el.props.onChange === 'function',
        )

    const submitForm = async (harness: ReturnType<typeof createRenderHarness>) => {
        const form = subWalk(harness.tree()).find((el) => el.type === 'form')
        expect(form, '找不到登录表单').toBeDefined()
        ;(form!.props.onSubmit as (e: { preventDefault: () => void }) => void)({ preventDefault: () => undefined })
        await settleSubscription(harness)
    }

    /** 走一遍验证码登录：填邮箱 → 发码 → 填码 → 提交。 */
    async function loginThrough(ctx: Awaited<ReturnType<typeof mountLogin>>) {
        const emailField = fieldNode(ctx.harness, '邮箱地址')
        expect(emailField, '找不到邮箱输入框').toBeDefined()
        ;(emailField!.props.onChange as (e: { target: { value: string } }) => void)({ target: { value: 'a@b.c' } })
        ctx.harness.round()

        await submitForm(ctx.harness)
        expect(ctx.requestLoginCode).toHaveBeenCalledWith('a@b.c')

        const codeField = fieldNode(ctx.harness, '验证码')
        expect(codeField, '验证码输入框没出现').toBeDefined()
        ;(codeField!.props.onChange as (e: { target: { value: string } }) => void)({ target: { value: '123456' } })
        ctx.harness.round()

        await submitForm(ctx.harness)
    }

    it('地址栏带 ?invite=ABC：写进 sessionStorage，并从地址栏清掉该参数', async () => {
        const store: StorageMap = new Map()
        const ctx = await mountLogin(store, '?invite=ABC')
        try {
            expect(store.get(ctx.mod.INVITE_STORAGE_KEY)).toBe('ABC')
            // 清参数走 replace：不新增历史，刷新也不会重复消费
            expect(ctx.navigate).toHaveBeenCalledWith('/login', { replace: true })
        } finally {
            unmountLogin(ctx.harness)
        }
    })

    it('地址栏没有 invite 时沿用暂存值；验证登录透传它，成功后清掉暂存', async () => {
        const store: StorageMap = new Map([[INVITE_STORAGE_KEY, 'XYZ']])
        const ctx = await mountLogin(store, '')
        try {
            await loginThrough(ctx)
            expect(ctx.verifyLoginCode).toHaveBeenCalledWith('a@b.c', '123456', 'XYZ')
            expect(ctx.setAuth).toHaveBeenCalledWith('tok', { id: 'u1' })
            // 绑不绑定由后端判定；登录成功后前端不再留着旧码
            expect(store.has(ctx.mod.INVITE_STORAGE_KEY)).toBe(false)
        } finally {
            unmountLogin(ctx.harness)
        }
    })

    it('已在 /login 时地址栏追加 ?invite=（组件不重建）也能读到并透传', async () => {
        const store: StorageMap = new Map()
        const ctx = await mountLogin(store, '')
        try {
            ctx.location.search = '?invite=ABC'
            ctx.harness.round()
            await settleSubscription(ctx.harness)

            expect(store.get(ctx.mod.INVITE_STORAGE_KEY)).toBe('ABC')
            expect(ctx.navigate).toHaveBeenCalledWith('/login', { replace: true })

            await loginThrough(ctx)
            expect(ctx.verifyLoginCode).toHaveBeenCalledWith('a@b.c', '123456', 'ABC')
        } finally {
            unmountLogin(ctx.harness)
        }
    })

    it('sessionStorage 写不进去时保留地址栏参数，邀请码仍能透传', async () => {
        const store: StorageMap = new Map()
        const ctx = await mountLogin(store, '?invite=ABC', { failStorage: true })
        try {
            // 存不住就不能清地址栏：清了下一轮渲染读不到码，邀请关系会静默丢掉
            expect(ctx.navigate).not.toHaveBeenCalled()
            await loginThrough(ctx)
            expect(ctx.verifyLoginCode).toHaveBeenCalledWith('a@b.c', '123456', 'ABC')
        } finally {
            unmountLogin(ctx.harness)
        }
    })
})
