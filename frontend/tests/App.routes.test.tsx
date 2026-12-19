import { describe, expect, it, vi } from 'vitest'

// 运营端前缀在模块加载时从地址栏反推：窗口必须在 import App 之前铺好，否则取不到也会走兜底，
// 但这里要断言的是用户端路由结构本身，铺一个稳定地址避免依赖运行环境。
vi.hoisted(() => {
    const stub = { location: { pathname: '/', search: '' } }
    Object.defineProperty(globalThis, 'window', { value: stub, configurable: true, writable: true })
})

vi.mock('@/stores/authStore', () => ({
    useAuthStore: (selector?: (state: unknown) => unknown) => {
        const state = { user: null, hydrated: true, hydrate: () => Promise.resolve(), logout: () => {} }
        return selector ? selector(state) : state
    },
}))

import App from '@/App'
import FeatureGate from '@/components/FeatureGate'
import { FUSION_PREF_KEYS } from '@/services/fusionPrefs'

type El = { type: any; props: Record<string, any> }

const isEl = (value: unknown): value is El =>
    typeof value === 'object' && value !== null && 'props' in (value as Record<string, unknown>)

/** 展平整棵元素树：路由元素挂在 <Route element> 上，不只走 children。 */
function walk(node: unknown, out: El[] = []): El[] {
    if (Array.isArray(node)) {
        node.forEach((item) => walk(item, out))
        return out
    }
    if (!isEl(node)) return out
    out.push(node)
    Object.values(node.props).forEach((value) => walk(value, out))
    return out
}

const appTree = (App as unknown as () => El)()
const elements = walk(appTree)
const routeOf = (path: string): El => {
    const found = elements.find((el) => el.props?.path === path && el.props?.element)
    if (!found) throw new Error(`App 里找不到路由 ${path}`)
    return found
}

const GATED: ReadonlyArray<readonly [string, string]> = [
    ['/picker', FUSION_PREF_KEYS.picker],
    ['/longhubang', FUSION_PREF_KEYS.longhubang],
    ['/macro', FUSION_PREF_KEYS.macro],
    ['/news-flow', FUSION_PREF_KEYS.newsflow],
    ['/sector', FUSION_PREF_KEYS.sector],
    ['/monitor', FUSION_PREF_KEYS.monitor],
]

describe('/trading 不再被整页门禁包裹', () => {
    it('路由元素直接是懒加载的 Trading 页，不是 FeatureGate', () => {
        const element = routeOf('/trading').props.element as El
        expect(element.type).not.toBe(FeatureGate)
        expect(element.type.$$typeof).toBe(Symbol.for('react.lazy'))
        expect(element.props.children).toBeUndefined()
    })

    it('Trading 路由没有把实盘交易键再交给任何 FeatureGate', () => {
        const gatedRoutes = elements.filter((el) => el.props?.element?.type === FeatureGate)
        expect(gatedRoutes.some((el) => el.props.element.props.switchKey === FUSION_PREF_KEYS.trading)).toBe(false)
    })
})

describe('其余六个功能开关的整页拦截保持原样', () => {
    it.each(GATED)('%s 仍由 switchKey=%s 的 FeatureGate 整页包裹', (path, key) => {
        const element = routeOf(path).props.element as El
        expect(element.type).toBe(FeatureGate)
        expect(element.props.switchKey).toBe(key)
    })

    it('被门禁包裹的用户端路由恰好是这六条，一条不多一条不少', () => {
        const gatedRoutes = elements.filter((el) => el.props?.element?.type === FeatureGate)
        expect(gatedRoutes.map((el) => el.props.path).sort()).toEqual(GATED.map(([path]) => path).sort())
        expect(gatedRoutes.map((el) => el.props.element.props.switchKey).sort())
            .toEqual(GATED.map(([, key]) => key).sort())
    })
})
