import { readFileSync } from 'node:fs'

import { describe, expect, it, vi } from 'vitest'
import { renderToStaticMarkup } from 'react-dom/server'
import { MemoryRouter } from 'react-router-dom'

import AdminDashboard, {
    MetricGrid,
    STAT_PATHS,
    StatCard,
    type StatCardProps,
    axisValues,
    cardPath,
    countText,
    metricText,
    niceTop,
    openCard,
    ratioText,
    seriesPoints,
    signedCount,
    xOf,
    yOf,
} from '@/pages/admin/Dashboard'
import AdminProfile, { initialOf, loginRows } from '@/pages/admin/Profile'
import { money, pendingText, readStateOf, readText } from '@/pages/admin/adminUi'
import { adminPath, type AdminDashboard as AdminDashboardData, type AdminTrendPoint } from '@/services/adminApi'
import { ADMIN_PAGE_SLUGS } from '@/services/adminPages'

function render(ui: JSX.Element) {
    return renderToStaticMarkup(<MemoryRouter>{ui}</MemoryRouter>)
}

const TREND: AdminTrendPoint[] = Array.from({ length: 7 }, (_, index) => ({
    date: `2026-10-${20 + index}`,
    label: `10-${20 + index}`,
    users: 10 * (index + 1),
    subscriptions: index,
}))


const STYLE_TEXT = [
    readFileSync(new URL('../../../src/styles/admin.css', import.meta.url), 'utf8'),
    readFileSync(new URL('../../../src/styles/design-system.css', import.meta.url), 'utf8'),
].join('\n')

/** 类名在样式表里是否有对应规则：只看选择器出现与否，不判优先级。 */
function hasRule(className: string): boolean {
    return new RegExp(`[.\\s,]${className.replace(/[-]/g, '\\-')}\\s*(?=[,{:\\s])`).test(STYLE_TEXT)
}

function missingStyles(html: string): string[] {
    const used = new Set([...html.matchAll(/class="([^"]+)"/g)].flatMap((match) => match[1].split(/\s+/)))
    return [...used].filter((name) => name && !hasRule(name))
}

const dashboardHtml = render(<AdminDashboard />)

const profileHtml = render(<AdminProfile />)

describe('总览看板页', () => {
    it('keeps the four metric cards of the reference page', () => {
        for (const label of ['注册用户数', '当前有效订阅', '今日收入', '待审批事项']) {
            expect(dashboardHtml).toContain(label)
        }
        expect(dashboardHtml).toContain('grid-4 mt-16')
        expect(dashboardHtml).toContain('stat-label')
        expect(dashboardHtml).toContain('stat-value num')
        expect(dashboardHtml).toContain('stat-foot')
        expect(dashboardHtml).toContain('icon-chip chip-amber')
        expect(dashboardHtml).toContain('<span class="unit">人</span>')
        expect(dashboardHtml).toContain('<span class="unit">份</span>')
        expect(dashboardHtml).toContain('<span class="unit">元</span>')
        expect(dashboardHtml).toContain('<span class="unit">件</span>')
    })

    it('renders the trend card legend and axis frame', () => {
        expect(dashboardHtml).toContain('注册与订阅趋势')
        expect(dashboardHtml).toContain('最近 7 天')
        expect(dashboardHtml).toContain('chart-legend')
        expect(dashboardHtml).toContain('sw-a')
        expect(dashboardHtml).toContain('sw-b')
        expect(dashboardHtml).toContain('新增注册')
        expect(dashboardHtml).toContain('新增订阅')
        expect(dashboardHtml).toContain('单位：人 / 份')
    })

    it('shows no demonstration numbers before the interface answers', () => {
        expect(dashboardHtml).not.toContain('4,286')
        expect(dashboardHtml).not.toContain('55,953.00')
        expect(dashboardHtml).not.toContain('+8.2%')
        expect(dashboardHtml).toContain('正在读取…')
    })

    it('formats counts in thousands and deltas with one decimal', () => {
        expect(countText(4286)).toBe('4,286')
        expect(countText(0)).toBe('0')
        expect(signedCount(38)).toBe('+38')
        expect(signedCount(-6)).toBe('-6')
        expect(ratioText(0.082)).toBe('+8.2%')
        expect(ratioText(-0.031)).toBe('-3.1%')
        expect(ratioText(null)).toBe('')
    })

    it('turns the reference amounts back into yuan', () => {
        expect(money(5595300)).toBe('55,953.00')
        expect(money(0)).toBe('0.00')
        expect(money(99900)).toBe('999.00')
    })

    it('draws the axis inside the reference frame', () => {
        expect(niceTop(180)).toBe(200)
        expect(niceTop(70)).toBe(80)
        expect(niceTop(0)).toBe(4)
        expect(axisValues(200)).toEqual([0, 50, 100, 150, 200])
        expect(xOf(0, 7)).toBe(36)
        expect(xOf(6, 7)).toBe(628)
        expect(yOf(200, 200)).toBe(12)
        expect(yOf(0, 200)).toBe(186)
        const points = seriesPoints(TREND, (item) => item.users, niceTop(70))
        expect(points.split(' ')).toHaveLength(7)
        expect(points.startsWith('36.0,')).toBe(true)
        expect(points.endsWith(',33.8')).toBe(true)
    })
})

describe('个人中心页', () => {
    it('renders the account card of the reference page', () => {
        expect(profileHtml).toContain('admin-profile-grid mt-16')
        expect(profileHtml).toContain('admin-profile-avatar')
        expect(profileHtml).toContain('我的账号')
        expect(profileHtml).toContain('账号 ID')
        expect(profileHtml).toContain('权限点')
        expect(profileHtml).toContain('最后登录')
        expect(profileHtml).toContain('登录 IP')
        expect(profileHtml).toContain('动态验证器')
        expect(profileHtml).toContain('登出')
    })

    it('renders the password form with the three reference fields', () => {
        expect(profileHtml).toContain('修改密码')
        expect(profileHtml).toContain('当前密码')
        expect(profileHtml).toContain('新密码')
        expect(profileHtml).toContain('确认新密码')
        expect(profileHtml).toContain('至少 12 位')
        expect(profileHtml).toContain('需包含大小写字母、数字与符号。')
        expect(profileHtml).toContain('更新密码')
        expect(profileHtml).toContain('修改后会强制其他设备重新登录。')
    })

    it('renders the login record columns of the reference page', () => {
        const head = profileHtml.slice(profileHtml.indexOf('<thead>'), profileHtml.indexOf('</thead>'))
        let cursor = -1
        for (const column of ['时间', 'IP', '设备', '结果']) {
            const at = head.indexOf(`<th>${column}</th>`)
            expect(at).toBeGreaterThan(cursor)
            cursor = at
        }
        expect(profileHtml).toContain('登录记录')
        expect(profileHtml).toContain('最近 5 条')
        expect(profileHtml).toContain('table-scroll')
        expect(profileHtml).toContain('colSpan="4"')
        expect(profileHtml).toContain('还没有登录记录')
    })

    it('formats the login rows and the avatar letter', () => {
        expect(initialOf('ops@example.com')).toBe('O')
        expect(initialOf('')).toBe('运')
        const rows = loginRows([
            { id: 1, created_at: '2026-10-26T10:12:44.123456', ip: '116.24.**.*', device: 'Chrome / Linux', result: 'success', result_label: '成功' },
            { id: 2, created_at: '2026-10-25T20:41:00', ip: '183.6.**.*', device: 'Edge / Windows', result: 'fail', result_label: '失败' },
        ])
        expect(rows[0].created_at).toBe('2026-10-26 10:12')
        expect(rows[0].result_class).toBe('badge badge-emerald')
        expect(rows[1].result_class).toBe('badge badge-rose')
    })

    it('never renders demonstration account data', () => {
        expect(profileHtml).not.toContain('admin***@example.com')
        expect(profileHtml).not.toContain('OP-20260101-0001')
        expect(profileHtml).not.toContain('116.24.**.**')
        expect(profileHtml).toContain('正在读取…')
    })
})

describe('读数三态', () => {
    it('keeps loading, failed and ready apart', () => {
        expect(readStateOf(null, null)).toBe('loading')
        expect(readStateOf(null, '总览看板读取失败')).toBe('failed')
        expect(readStateOf({ metrics: {} }, null)).toBe('ready')
        expect(readText(null, '总览看板读取失败', '数据截至 10:12')).toBe('读取失败')
        expect(readText(null, null, '数据截至 10:12')).toBe('正在读取…')
        expect(readText({ metrics: {} }, null, '数据截至 10:12')).toBe('数据截至 10:12')
        expect(pendingText('接口读取失败')).toBe('读取失败')
        expect(pendingText(null)).toBe('正在读取…')
        expect(pendingText(null, '读取中', '读取失败')).toBe('读取中')
    })
})

describe('两页的样式落地', () => {
    it('every class the two pages use has a rule in the admin styles', () => {
        expect(missingStyles(dashboardHtml)).toEqual([])
        expect(missingStyles(profileHtml)).toEqual([])
    })

    it('reports a class that has no rule, so the check cannot pass by accident', () => {
        expect(missingStyles('<div class="admin-no-such-class"></div>')).toEqual(['admin-no-such-class'])
    })

    it('keeps the metric card and trend chart rules of the reference page', () => {
        for (const selector of ['.stat-label', '.stat-value', '.stat-value .unit', '.stat-foot', '.chart-line-a', '.chart-line-b', '.chart-area', '.chart-grid-line', '.chart-axis-text', '.chart-legend', '.sw-a', '.sw-b', '.admin-profile-grid', '.admin-profile-avatar']) {
            expect(STYLE_TEXT).toContain(selector)
        }
    })
})

type El = { type: unknown; props: Record<string, unknown> }

/** 遍历 JSX 元素树（不渲染到 DOM），用来取回调与可聚焦属性。 */
function collect(node: unknown, out: El[] = []): El[] {
    if (!node || typeof node !== 'object') return out
    if (Array.isArray(node)) {
        for (const child of node) collect(child, out)
        return out
    }
    const el = node as El
    if (!('props' in el)) return out
    out.push(el)
    collect(el.props.children, out)
    return out
}

/** 四项读数都是 0 的接口回包：0 与破折号的判据样本。 */
const METRICS_ZERO: AdminDashboardData['metrics'] = {
    users: { total: 0, today: 0, week: 0 },
    subscriptions: { active: 0, paid: 0, granted: 0, week_new: 0, week_net: 0 },
    revenue: { today_cents: 0, yesterday_cents: 0, orders: 0, delta_ratio: 0 },
    pending: { total: 0, withdraw: 0, realname: 0 },
}

/** 四张卡的 props：MetricGrid 不含 hooks，直接调用就能拿到真实元素树。 */
function cards(
    metrics: AdminDashboardData['metrics'] | null,
    failed = false,
    onRetry: () => void = () => {},
    onOpen: (page: string) => void = () => {}
): StatCardProps[] {
    return collect(MetricGrid({ metrics, failed, onRetry, onOpen }))
        .filter((el) => el.type === StatCard)
        .map((el) => el.props as unknown as StatCardProps)
}

function cardHtml(card: StatCardProps): string {
    return renderToStaticMarkup(<StatCard {...card} />)
}

/** 卡片本体（可点可聚焦的那个 div）的元素。 */
function cardBox(card: StatCardProps): El {
    const box = collect(StatCard(card)).find((el) => el.props.role === 'button')
    expect(box, '卡片没有渲染成可点区域').toBeTruthy()
    return box as El
}

const APP_SOURCE = readFileSync(new URL('../../../src/App.tsx', import.meta.url), 'utf8')

describe('指标卡：接口给 0 就写 0，读不到才是破折号', () => {
    it('四项读数全为 0：四张卡从主值到脚注都是 0，一处破折号都没有', () => {
        const four = cards(METRICS_ZERO)

        expect(four.map((card) => card.label)).toEqual(['注册用户数', '当前有效订阅', '今日收入', '待审批事项'])
        for (const card of four) {
            expect(cardHtml(card), `${card.label} 把 0 写成了破折号`).not.toContain('—')
        }
        expect(cardHtml(four[0])).toContain('>0<span class="unit">人</span>')
        expect(cardHtml(four[1])).toContain('>0<span class="unit">份</span>')
        expect(cardHtml(four[2])).toContain('>0.00<span class="unit">元</span>')
        expect(cardHtml(four[3])).toContain('>0<span class="unit">件</span>')
        expect(cardHtml(four[0])).toContain('今日新增 <span class="num quote-up">+0</span>')
    })

    it('接口读不到：四张卡的主值是破折号，脚注也不印 0', () => {
        expect(cards(null).map((card) => card.value)).toEqual(['—', '—', '—', '—'])
        for (const card of cards(null)) {
            const html = cardHtml(card)
            expect(html, `${card.label} 读不到时还在印数字`).not.toContain('>0')
            expect(html).toContain('—')
        }
    })

    it('只认 null / undefined：0 不走破折号分支', () => {
        expect(metricText(0)).toBe('0')
        expect(metricText(0, money)).toBe('0.00')
        expect(metricText(null)).toBe('—')
        expect(metricText(undefined)).toBe('—')
    })
})

describe('四张卡片的点击落点', () => {
    it('依次是 用户管理 / 订阅列表 / 支付订单 / 提现审批', () => {
        expect(STAT_PATHS).toEqual({ users: 'users', subscriptions: 'subscriptions', revenue: 'orders', pending: 'withdrawals' })

        const opened: string[] = []
        for (const card of cards(METRICS_ZERO, false, () => {}, (page) => opened.push(page))) {
            expect(card.onClick).toBeTypeOf('function')
            card.onClick?.()
        }
        expect(opened).toEqual(['users', 'subscriptions', 'orders', 'withdrawals'])
    })

    it('四个后缀都是已注册的运营端页面，跳转地址带同一个入口前缀', () => {
        for (const page of ['users', 'subscriptions', 'orders', 'withdrawals']) {
            expect(ADMIN_PAGE_SLUGS, `${page} 不在运营端页面清单里`).toContain(page)
            expect(APP_SOURCE, `App 没有给 ${page} 挂页面`).toContain(`${page}: <Admin`)
            expect(cardPath(page)).toBe(`/${adminPath()}/${page}`)
        }
        const go = vi.fn()
        openCard(go, 'users')
        expect(go).toHaveBeenCalledWith(`/${adminPath()}/users`)
    })

    it('读失败时点卡片是重读，不是跳转', () => {
        const retry = vi.fn()
        const open = vi.fn()
        for (const card of cards(null, true, retry, open)) card.onClick?.()
        expect(retry).toHaveBeenCalledTimes(4)
        expect(open).not.toHaveBeenCalled()
    })
})

describe('指标卡的键盘可达', () => {
    it('四张卡都是 role=button + tabIndex=0 的可聚焦区域', () => {
        for (const card of cards(METRICS_ZERO)) {
            const box = cardBox(card)
            expect(box.props.role, `${card.label} 不是可点区域`).toBe('button')
            // div 默认不进 Tab 序列：显式 tabIndex=0 才可聚焦，这是「Tab 能聚焦」的落地判据
            expect(box.props.tabIndex, `${card.label} 聚焦不到`).toBe(0)
        }
    })

    it('回车与空格都能触发，其它键不触发', () => {
        const opened: string[] = []
        const card = cards(METRICS_ZERO, false, () => {}, (page) => opened.push(page))[0]
        const box = cardBox(card)

        const press = (key: string) => {
            const event = { key, preventDefault: vi.fn() }
            ;(box.props.onKeyDown as (event: unknown) => void)(event)
            return event
        }

        const enter = press('Enter')
        expect(enter.preventDefault).toHaveBeenCalledTimes(1)
        expect(opened).toEqual(['users'])

        press(' ')
        expect(opened).toEqual(['users', 'users'])

        press('Tab')
        press('a')
        expect(opened).toEqual(['users', 'users'])
    })
})
