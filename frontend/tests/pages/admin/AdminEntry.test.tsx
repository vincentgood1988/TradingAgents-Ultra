import { afterEach, describe, expect, it, vi } from 'vitest'
import { Children } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { MemoryRouter, Routes } from 'react-router-dom'

import { stubAdminStorage } from '../../test/adminStorageStub'

import App from '@/App'
import AdminEntry from '@/pages/admin/AdminEntry'

afterEach(() => {
    vi.unstubAllGlobals()
})

/** 取 App 自己的路由树：只建元素、不挂载 BrowserRouter，再挂到 MemoryRouter 下按生产路由表匹配。 */
function appRoutes(): JSX.Element {
    const tree = App() as JSX.Element
    const found = (Children.toArray(tree.props.children) as JSX.Element[]).find((child) => child.type === Routes)
    if (!found) throw new Error('App 未渲染 Routes')
    return found
}

function renderApp(path: string, token: string | null): string {
    stubAdminStorage(token)
    return renderToStaticMarkup(<MemoryRouter initialEntries={[path]}>{appRoutes()}</MemoryRouter>)
}

/** AdminEntry 无状态，直接取它返回的 Navigate，读到的就是生产代码给出的跳转目标。 */
function entryRedirect(token: string | null): { to: string; replace: boolean } {
    stubAdminStorage(token)
    const element = AdminEntry({ basePath: '/admin' }) as JSX.Element & { props: { to: string; replace: boolean } }
    return element.props
}

/** 入口路由只渲染 Navigate（静态渲染为空串）时，落地页取入口给出的目标，否则就是原路径。 */
function landing(path: string, token: string | null): string {
    return renderApp(path, token) === '' ? entryRedirect(token).to : path
}

describe('运营端根路由', () => {
    it('① 无令牌访问 /admin 落到 /admin/login', () => {
        expect(renderApp('/admin', null)).toBe('')
        expect(landing('/admin', null)).toBe('/admin/login')
        expect(renderApp('/admin/login', null)).toContain('admin-login-card')
    })

    it('② 有令牌访问 /admin 落到 /admin/dashboard', () => {
        expect(renderApp('/admin', 'admin-token')).toBe('')
        expect(landing('/admin', 'admin-token')).toBe('/admin/dashboard')
        const dashboard = renderApp('/admin/dashboard', 'admin-token')
        expect(dashboard).not.toBe('')
        expect(dashboard).not.toContain('admin-login-card')
    })

    it('③ 已有子路由不受影响：/admin/login 仍渲染 AdminLogin', () => {
        expect(renderApp('/admin/login', null)).toContain('admin-login-card')
        expect(renderApp('/admin/login', 'admin-token')).toContain('admin-login-card')
        expect(entryRedirect(null).to).not.toBe('/admin/login/')
    })

    it('尾斜杠 /admin/ 同样命中入口，不落用户端壳子', () => {
        expect(renderApp('/admin/', null)).toBe('')
        expect(landing('/admin/', null)).toBe('/admin/login')
        expect(landing('/admin/', 'admin-token')).toBe('/admin/dashboard')
    })
})
