import { Children } from 'react'
import { describe, expect, it, vi } from 'vitest'

import { createRenderHarness, withHarnessHooks } from './test/renderHarness'

// 未登录落到根路径：RequireAuth 要把当前 query 透传给 /login。
// 运营端前缀在模块加载时从地址栏取，所以窗口必须在 import App 之前铺好。
const probe = vi.hoisted(() => {
    const stub = { location: { pathname: '/', search: '' } }
    Object.defineProperty(globalThis, 'window', { value: stub, configurable: true, writable: true })
    return { search: '' }
})

vi.mock('@/stores/authStore', () => ({
    useAuthStore: () => ({ user: null, hydrated: true, hydrate: () => Promise.resolve() }),
}))

type El = { type: unknown; props: Record<string, any> }

/** 展平元素树（只看 props.children），用来从 App 树里取出那条 `path="*"` 路由。 */
function flatten(node: unknown, out: El[] = []): El[] {
    const el = node as El
    if (!el || typeof el !== 'object') return out
    out.push(el)
    for (const kid of Children.toArray(el.props?.children as any)) flatten(kid, out)
    return out
}

const RENDER = createRenderHarness()

/** 挂起未登录的 RequireAuth，返回页面级跳转元素（type 是 react-router 的 Navigate）的 props。 */
async function redirectPropsOf(search: string): Promise<Record<string, any>> {
    probe.search = search
    vi.resetModules()
    vi.doMock('react', async (importOriginal) =>
        withHarnessHooks(await importOriginal<typeof import('react')>(), RENDER),
    )
    vi.doMock('react-router-dom', async (importOriginal) => {
        const actual = await importOriginal<typeof import('react-router-dom')>()
        return {
            ...actual,
            useLocation: () => ({ search: probe.search, pathname: '/', hash: '', state: null, key: 'probe' }),
            // 没有 jsdom：把 Navigate 换成记录 props 的组件，读到的是生产代码算出来的目标地址。
            Navigate: (props: Record<string, any>) => ({ type: 'NavigateProbe', props }),
        }
    })
    const { default: App } = await import('@/App')
    const appTree = (App as unknown as () => El)()
    const route = flatten(appTree).find((el) => el.props?.path === '*' && el.props?.element)
    if (!route) throw new Error('App 未渲染 path="*" 路由')
    const requireAuth = route.props.element as El
    RENDER.reset()
    RENDER.mount(() => (requireAuth.type as (props: unknown) => unknown)(requireAuth.props))
    RENDER.round()
    return (RENDER.tree() as El).props
}

describe('未登录重定向保留 query', () => {
    it('根路径带 invite query：跳到 /login 并把 query 一起带上', async () => {
        const props = await redirectPropsOf('?invite=AB12CD34')
        expect(props).toMatchObject({ to: '/login?invite=AB12CD34', replace: true })
    })

    it('根路径带别的 query：同样透传，不只认邀请码', async () => {
        const props = await redirectPropsOf('?from=wechat&x=1')
        expect(props).toMatchObject({ to: '/login?from=wechat&x=1', replace: true })
    })

    it('根路径不带 query：仍然只跳 /login', async () => {
        const props = await redirectPropsOf('')
        expect(props).toMatchObject({ to: '/login', replace: true })
    })
})
