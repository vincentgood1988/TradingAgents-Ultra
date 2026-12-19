import { readFileSync } from 'node:fs'

import { afterEach, describe, expect, it, vi } from 'vitest'
import { Children } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { MemoryRouter, Routes } from 'react-router-dom'

import { stubAdminStorage } from '../../test/adminStorageStub'

import App from '@/App'
import AdminConsole, { FeedbackBell } from '@/pages/admin/AdminConsole'
import { adminPath } from '@/services/adminApi'

afterEach(() => {
    vi.unstubAllGlobals()
})

const SOURCE = readFileSync(new URL('../../../src/pages/admin/AdminConsole.tsx', import.meta.url), 'utf8')

function render(): string {
    return renderToStaticMarkup(
        <MemoryRouter>
            <AdminConsole active="dashboard" title="总览看板" subtitle="今日运营读数" crumb="总览 / 看板">
                <div>页面正文</div>
            </AdminConsole>
        </MemoryRouter>,
    )
}

/** 取左侧导航那一块：菜单入口与侧栏都可能印同一串文案，按容器切开才能分清是谁。 */
const count = (text: string, needle: string): number => text.split(needle).length - 1

function asideOf(html: string): string {
    const start = html.indexOf('<aside')
    const end = html.indexOf('</aside>')
    return start >= 0 && end > start ? html.slice(start, end) : ''
}

/** 取顶栏那一块（含右上角用户菜单）。 */
function topbarOf(html: string): string {
    return html.slice(html.indexOf('layout-topbar'))
}

function appRoutes(): JSX.Element {
    const tree = App() as unknown as { props: { children: unknown } }
    const routes = (Children.toArray(tree.props.children) as Array<{ type?: unknown }>).find(
        (child) => child.type === Routes,
    )
    if (!routes) throw new Error('App 未渲染 Routes')
    return routes as JSX.Element
}

describe('运营端顶栏动作', () => {
    it('反馈铃铛夹在主题按钮与账号菜单之间，未回复数从接口读', () => {
        const html = render()
        const themeAt = html.indexOf('切换深色/浅色主题')
        const bellAt = html.indexOf('aria-label="反馈留言"')
        const accountAt = html.indexOf('admin-user')
        expect(themeAt).toBeGreaterThan(-1)
        expect(bellAt).toBeGreaterThan(themeAt)
        expect(accountAt).toBeGreaterThan(bellAt)
        expect(SOURCE).toContain('FeedbackBell')
        expect(SOURCE).toContain('name="bell"')
        expect(SOURCE).toContain('.feedbackUnread()')
        expect(SOURCE).toContain('setUnreadFeedback(Number(res.unread) || 0)')
    })

    it('角标是小圆点：未读 > 0 渲染 .dot-badge 且不含数字，为 0 时不渲染', () => {
        const withDot = renderToStaticMarkup(<FeedbackBell unread={3} onClick={() => undefined} />)
        expect(withDot).toContain('dot-badge')
        expect(withDot).not.toContain('badge badge-rose')
        expect(withDot).not.toContain('>3<')
        expect(withDot).not.toMatch(/>\s*3\s*</)
        // 数字只进读屏/悬浮提示，不进角标
        expect(withDot).toContain('3 条未回复')

        const withoutDot = renderToStaticMarkup(<FeedbackBell unread={0} onClick={() => undefined} />)
        expect(withoutDot).toContain('反馈留言')
        expect(withoutDot).not.toContain('dot-badge')
    })

    it('顶栏不再出现账号邮箱文本，头像与账号菜单入口仍在', () => {
        const topbar = topbarOf(render())
        expect(topbar).toContain('class="avatar"')
        expect(topbar).toContain('个人中心')
        expect(topbar).toContain('登出')
        expect(topbar).not.toContain('admin-user-name')
        expect(SOURCE).not.toContain('admin-user-name')
        expect(SOURCE).not.toContain('{viewer}</span>')
    })

    it('顶栏其余动作照旧：主题切换、账号菜单、页面正文', () => {
        const html = render()
        expect(html).toContain('title="切换深色/浅色主题"')
        expect(html).toContain('个人中心')
        expect(html).toContain('登出')
        expect(html).toContain('页面正文')
        expect(html).toContain('layout-topbar topbar-admin')
    })

    it('铃铛图标本身保留：系统配置与运行状态两页还在用它', () => {
        const icons = readFileSync(new URL('../../../src/pages/admin/AdminNavIcons.tsx', import.meta.url), 'utf8')
        expect(icons).toContain('bell:')
    })
})

describe('运营端左侧导航不再有「个人中心」', () => {
    it('侧栏里「个人中心」节点数为 0，连那个空的「个人」分组也一起去掉', () => {
        const sidebar = asideOf(render())

        expect(sidebar).toContain('sidebar-nav') // 切到的确实是侧栏
        expect(count(sidebar, '个人中心')).toBe(0)
        expect(count(sidebar, 'sidebar-group-label">个人<')).toBe(0)
    })

    it('右上角用户菜单里的「个人中心」入口还在，仍指向运营端个人中心页', () => {
        const topbar = topbarOf(render())

        expect(topbar).toContain('个人中心')
        expect(topbar).toContain(`href="/${adminPath()}/profile"`)
    })

    it('直接访问 /admin/profile 仍能渲染：路由没跟着侧栏一起删', () => {
        stubAdminStorage('admin-token')
        const html = renderToStaticMarkup(
            <MemoryRouter initialEntries={[`/${adminPath()}/profile`]}>{appRoutes()}</MemoryRouter>,
        )

        expect(html).toContain('运营管理端')
        expect(html).toContain('我的账号')
        expect(html).not.toContain('admin-login-card')
    })
})

describe('运营端左侧导航 · 走查 V4 条7/8/9', () => {
    it('「反馈留言」TAB 已从侧栏删除，顶栏铃铛与反馈页路由照旧', () => {
        const html = render()
        const sidebar = asideOf(html)

        expect(sidebar).toContain('sidebar-nav') // 切到的确实是侧栏
        expect(sidebar).not.toContain('反馈留言')
        expect(sidebar).toContain('用户管理')
        expect(sidebar).toContain('邀请关系')

        // 删的只是侧栏项：顶栏铃铛还在，反馈页路由与页面组件都还在
        expect(topbarOf(html)).toContain('aria-label="反馈留言"')
        expect(SOURCE).not.toContain("label: '反馈留言'")
        const app = readFileSync(new URL('../../../src/App.tsx', import.meta.url), 'utf8')
        expect(app).toContain('feedback: <AdminFeedback />')
    })

    it('「账号管理」不再出现在侧栏：它已改名运营账号并搬进系统配置', () => {
        const sidebar = asideOf(render())

        expect(sidebar).not.toContain('账号管理')
        expect(SOURCE).not.toContain("label: '账号管理'")
    })

    it('提现审批在「审核」组、排在实名审核之前，财务组不再有它', () => {
        const sidebar = asideOf(render())
        const groups = sidebar.split('sidebar-group-label')
        const finance = groups.find((part) => part.startsWith('">财务<')) ?? ''

        expect(finance).toContain('订阅列表')
        expect(finance).toContain('支付订单')
        expect(finance).toContain('佣金流水')
        // 佣金规则与套餐管理并入「系统配置 → 财务参数」：侧栏不再出这两项
        expect(finance).not.toContain('套餐管理')
        expect(finance).not.toContain('佣金规则')
        expect(finance).not.toContain('提现审批')

        const withdrawalsAt = sidebar.indexOf('提现审批')
        const realnameAt = sidebar.indexOf('实名审核')
        expect(withdrawalsAt).toBeGreaterThan(-1)
        expect(realnameAt).toBeGreaterThan(withdrawalsAt)
        // 两者同属一组：中间没有再切分组标题
        expect(sidebar.slice(withdrawalsAt, realnameAt)).not.toContain('sidebar-group-label')
    })

    it('佣金规则与套餐管理从侧栏撤下，两条深链路由与页面组件照旧保留', () => {
        const sidebar = asideOf(render())

        expect(sidebar).not.toContain('佣金规则')
        expect(sidebar).not.toContain('套餐管理')
        expect(SOURCE).not.toContain("path: 'commission-rules'")
        expect(SOURCE).not.toContain("path: 'plans'")

        const app = readFileSync(new URL('../../../src/App.tsx', import.meta.url), 'utf8')
        expect(app).toContain("'commission-rules': <AdminCommissionRules />")
        expect(app).toContain('plans: <AdminPlans />')
    })
})
