import { describe, expect, it } from 'vitest'
import { renderToStaticMarkup } from 'react-dom/server'
import { MemoryRouter } from 'react-router-dom'

import ExpiredGate, { ExpiredGuide } from '@/components/fusion/ExpiredGate'
import { USER_MENU_ITEMS } from '@/components/Header'
import { navItems } from '@/components/sidebarNav'
import { makeSubscriptionState as state } from '@/services/subscriptionFixture'

function render(ui: JSX.Element, path = '/picker') {
    return renderToStaticMarkup(<MemoryRouter initialEntries={[path]}>{ui}</MemoryRouter>)
}

describe('ExpiredGate 订阅到期只读引导', () => {
    it('shows the guide instead of the page when the subscription expired', () => {
        const html = render(
            <ExpiredGate subscription={state(true)} capability="picker">
                <div data-testid="page-body">选股中心正文</div>
            </ExpiredGate>,
        )
        expect(html).toContain('订阅已到期')
        expect(html).toContain('选股中心')
        expect(html).toContain('月付套餐')
        expect(html).toContain('一键续费')
        expect(html).toContain('href="/subscription"')
        expect(html).not.toContain('选股中心正文')
    })

    it('renders the page body while the subscription is active', () => {
        const html = render(
            <ExpiredGate subscription={state(false)} capability="picker">
                <div>选股中心正文</div>
            </ExpiredGate>,
        )
        expect(html).toContain('选股中心正文')
        expect(html).not.toContain('订阅已到期')
    })

    it('never gates the four renewal pages even when expired', () => {
        const html = render(
            <ExpiredGate subscription={state(true)} capability="wallet">
                <div>钱包正文</div>
            </ExpiredGate>,
            '/wallet',
        )
        expect(html).toContain('钱包正文')
    })

    it('falls back to the current path when no capability is passed', () => {
        const blocked = render(
            <ExpiredGate subscription={state(true)}>
                <div>板块轮动正文</div>
            </ExpiredGate>,
            '/sector',
        )
        expect(blocked).toContain('订阅已到期')
        const allowed = render(
            <ExpiredGate subscription={state(true)}>
                <div>订阅与续费正文</div>
            </ExpiredGate>,
            '/subscription',
        )
        expect(allowed).toContain('订阅与续费正文')
    })

    it('lists the plan and the expiry date of the guide card', () => {
        const html = renderToStaticMarkup(
            <MemoryRouter>
                <ExpiredGuide subscription={state(true)} capability="trading" />
            </MemoryRouter>,
        )
        expect(html).toContain('当前套餐')
        expect(html).toContain('到期时间')
        expect(html).toContain('订阅状态')
        expect(html).toContain('已到期')
        expect(html).toContain('2026')
    })

    it('keeps the menu entries of the disabled capabilities visible', () => {
        const paths = navItems.map((item) => item.path)
        for (const path of ['/picker', '/news-flow', '/macro', '/trading']) {
            expect(paths).toContain(path)
        }
        // 四个续费页的入口在右上角用户菜单里，不在侧边栏
        const menuPaths = USER_MENU_ITEMS.map((item) => item.path)
        for (const path of ['/invite', '/wallet', '/wallet/realname', '/subscription']) {
            expect(menuPaths).toContain(path)
        }
    })
})