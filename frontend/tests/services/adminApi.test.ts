import { readFileSync } from 'node:fs'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { Children } from 'react'
import { Route, Routes } from 'react-router-dom'

import App from '@/App'
import { ADMIN_PAGE_SLUGS } from '@/services/adminPages'
import { adminPath, adminPathFrom } from '@/services/adminApi'
import { USER_ROUTE_PATHS } from '@/services/userRoutes'

afterEach(() => {
    vi.unstubAllGlobals()
})

/** 把 App 的路由树摊平成 Route 元素列表：嵌套数组与嵌套 Routes 都展开。 */
function collectRoutes(node: unknown, found: Array<{ path?: string }> = []): Array<{ path?: string }> {
    if (Array.isArray(node)) {
        node.forEach((item) => collectRoutes(item, found))
        return found
    }
    if (!node || typeof node !== 'object') return found
    const element = node as { type?: unknown; props?: { path?: string; children?: unknown } }
    if (element.type === Route) found.push({ path: element.props?.path })
    collectRoutes(element.props?.children, found)
    return found
}

function appRoutes() {
    const tree = App() as unknown as { props: { children: unknown } }
    const routes = (Children.toArray(tree.props.children) as Array<{ type?: unknown }>).find(
        (child) => child.type === Routes,
    )
    if (!routes) throw new Error('App 未渲染 Routes')
    return routes
}

/** App 实际注册的运营端页面后缀：前缀取自 adminPath()，不写死。 */
function registeredAdminPages(): string[] {
    const base = `/${adminPath()}`
    return collectRoutes(appRoutes())
        .map((route) => String(route.path || ''))
        .filter((path) => path.startsWith(`${base}/`) && !path.slice(base.length + 1).includes('/'))
        .map((path) => path.slice(base.length + 1))
}

describe('运营端前缀反推', () => {
    it('⑤ 路由表里登记的页面与页面清单一致', () => {
        expect(new Set(registeredAdminPages())).toEqual(new Set(ADMIN_PAGE_SLUGS))
    })

    it('⑤ 新增一个页面后仍能从地址栏反推前缀', () => {
        const withNewPage = [...ADMIN_PAGE_SLUGS, 'reports-archive']
        vi.stubGlobal('window', { location: { pathname: '/ta/reports-archive' } })
        expect(adminPath(withNewPage)).toBe('ta')
        expect(adminPathFrom('/ta/reports-archive', withNewPage)).toBe('ta')

        vi.stubGlobal('window', { location: { pathname: '/ta/reports-archive/' } })
        expect(adminPath(withNewPage)).toBe('ta')
    })

    it('⑤ 未登记的路径不冒充运营端前缀', () => {
        for (const pathname of ['/ta/reports-archive', '/wallet/ledger', '/admin', '/login', '/ta/login/x']) {
            vi.stubGlobal('window', { location: { pathname } })
            expect(adminPath()).toBe('admin')
        }
    })

    it('⑤ 已登记页面在任意前缀下都按同一段反推', () => {
        vi.stubGlobal('window', { location: { pathname: '/backoffice/withdrawals' } })
        expect(adminPath()).toBe('backoffice')
        expect(adminPathFrom('/backoffice/withdrawals/')).toBe('backoffice')
    })

    it('页面名单只有一份：adminApi 从 adminPages 取，不自己维护字面量', () => {
        const source = readFileSync(new URL('../../src/services/adminApi.ts', import.meta.url), 'utf8')
        expect(source).toContain("from './adminPages'")
        expect(source).not.toMatch(/\|(?:login|onboarding|dashboard|profile|users|operators|plans)\b/)
        expect(source).not.toMatch(/\|(?:realname|config|maintenance|withdrawals)\b/)
    })
})

/** App 用户端壳内实际注册的路径：壳内那层 Routes 挂在 element 属性上，要一并往下走。 */
function collectUserPaths(node: unknown, found: string[] = []): string[] {
    if (Array.isArray(node)) {
        node.forEach((item) => collectUserPaths(item, found))
        return found
    }
    if (!node || typeof node !== 'object') return found
    const element = node as { type?: unknown; props?: { path?: string; children?: unknown; element?: unknown } }
    if (element.type === Route) {
        const path = String(element.props?.path || '')
        if (path && path !== '*' && path !== '/login' && !path.startsWith('/admin')) found.push(path)
    }
    collectUserPaths(element.props?.children, found)
    collectUserPaths(element.props?.element, found)
    return found
}

/** 用户端两张清单里与运营端页面名重名的路径：第二段是运营端页面名、整条又是用户端已注册路由。 */
function collidingUserPaths(userRoutes: readonly string[] = USER_ROUTE_PATHS): string[] {
    return userRoutes.filter((path) => {
        const segments = path.split('/').filter((part) => part !== '')
        return segments.length === 2 && (ADMIN_PAGE_SLUGS as readonly string[]).includes(segments[1])
    })
}

describe('用户端路由优先于运营端前缀推断', () => {
    it('① 刷新 /wallet/realname 不被判成运营端前缀', () => {
        vi.stubGlobal('window', { location: { pathname: '/wallet/realname' } })
        expect(adminPath()).toBe('admin')
        expect(adminPathFrom('/wallet/realname')).toBeNull()
        // 尾斜杠是同一个地址，判定也必须一致
        expect(adminPathFrom('/wallet/realname/')).toBeNull()
    })

    it('⑥ 重名类别整类挡住：清单里每一条重名路由都不冒充运营端前缀', () => {
        const collisions = collidingUserPaths()
        // 这一类现在至少有一条（/wallet/realname）；一条都没有说明断言已空转，必须先补用例
        expect(collisions).toContain('/wallet/realname')
        for (const pathname of collisions) {
            vi.stubGlobal('window', { location: { pathname } })
            expect(adminPath()).toBe('admin')
            expect(adminPathFrom(pathname)).toBeNull()
        }
    })

    it('⑥ 重名类别对任意前缀同样挡住，非重名路径照旧反推', () => {
        const userRoutes = ['/abc/realname', '/wallet/logs']
        for (const pathname of userRoutes) {
            vi.stubGlobal('window', { location: { pathname } })
            expect(adminPath(ADMIN_PAGE_SLUGS, userRoutes)).toBe('admin')
            expect(adminPathFrom(pathname, ADMIN_PAGE_SLUGS, userRoutes)).toBeNull()
        }
        // 换一个前缀就是运营端地址，推断能力不受影响
        vi.stubGlobal('window', { location: { pathname: '/ta/realname' } })
        expect(adminPath(ADMIN_PAGE_SLUGS, userRoutes)).toBe('ta')
        expect(adminPathFrom('/backoffice/withdrawals', ADMIN_PAGE_SLUGS, userRoutes)).toBe('backoffice')
    })

    it('用户端路由清单与 App 路由树一致：两份清单不会漂', () => {
        const userPaths = collectUserPaths(appRoutes())
        expect(new Set(userPaths)).toEqual(new Set(USER_ROUTE_PATHS))
    })
})
