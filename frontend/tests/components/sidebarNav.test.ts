import { describe, expect, it } from 'vitest'

import { navItems } from '@/components/sidebarNav'
import { USER_ROUTE_PATHS } from '@/services/userRoutes'

// 用户端路由清单就是 App 渲染的那张表（App 与运营端前缀推断同源），菜单项必须落在表里。
const APP_PATHS: readonly string[] = [...USER_ROUTE_PATHS, '/login']

// 已搬到右上角用户菜单的六项：侧边栏不再有它们
const HEADER_ONLY_PATHS = ['/feedback', '/invite', '/wallet', '/wallet/realname', '/subscription', '/settings']

describe('sidebarNav', () => {
    it('keeps the console entry first', () => {
        expect(navItems[0]).toMatchObject({ path: '/', label: '控制台' })
    })

    it('lists every workspace page once', () => {
        expect(navItems).toHaveLength(14)
        const paths = navItems.map(item => item.path)
        expect(new Set(paths).size).toBe(paths.length)
        expect(paths).toContain('/portfolio-jobs')
        expect(paths).toContain('/backtest')
        expect(paths).toContain('/review')
        expect(paths[paths.length - 1]).toBe('/review')
    })

    it('never hides the subscription-gated ones', () => {
        const paths = navItems.map(item => item.path)
        // 禁用清单里的功能照旧出现在菜单里：用户要能看到功能存在（点进去是引导页）
        expect(paths).toEqual(expect.arrayContaining(['/picker', '/longhubang', '/sector', '/macro',
            '/news-flow', '/monitor', '/trading', '/analysis', '/backtest', '/review', '/portfolio']))
    })

    it('drops the six entries that moved into the header menu', () => {
        const paths = navItems.map(item => item.path)
        expect(paths.filter(path => HEADER_ONLY_PATHS.includes(path))).toEqual([])
    })

    it('puts the picker screen right after the console', () => {
        expect(navItems[1]).toMatchObject({ path: '/picker', label: '选股中心' })
    })

    it('puts analysis right behind the picker', () => {
        expect(navItems[2]).toMatchObject({ path: '/analysis', label: '智能分析' })
    })

    it('puts holdings tracking right behind live trading', () => {
        expect(navItems).toHaveLength(14)
        const tradingAt = navItems.findIndex(item => item.path === '/trading')
        expect(tradingAt).toBeGreaterThanOrEqual(0)
        expect(navItems[tradingAt + 1]).toMatchObject({ path: '/portfolio-jobs', label: '持仓跟踪' })
    })

    it('points every entry at a route declared in App', () => {
        const missing = navItems.map(item => item.path).filter(path => !APP_PATHS.includes(path))
        expect(missing).toEqual([])
    })
})
