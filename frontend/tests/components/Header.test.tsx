import { readFileSync } from 'node:fs'

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { renderToStaticMarkup } from 'react-dom/server'

import type { RealnameStatus } from '@/services/adminApi'
import { USER_ROUTE_PATHS } from '@/services/userRoutes'
import { createRenderHarness, withHarnessHooks } from '../test/renderHarness'

/**
 * 实名状态的在飞缓存、以及「进钱包区重取」都发生在挂载期，静态渲染看不见。
 * 这里用受控 hooks 把 Header 真的挂起来：真实请求数、以及菜单上实际渲染出的入口，
 * 全部从元素树上读，不读源码字符串。
 */
const RENDER = createRenderHarness()
const navigate = vi.fn()

const ctx = vi.hoisted(() => ({
    user: null as { id: string; email: string } | null,
    pathname: '/',
}))

const mocks = vi.hoisted(() => ({ wallet: vi.fn() }))

vi.mock('react', async (importOriginal) => ({
    ...withHarnessHooks(await importOriginal<typeof import('react')>(), RENDER),
}))

vi.mock('react-router-dom', () => ({
    useLocation: () => ({ pathname: ctx.pathname }),
    useNavigate: () => navigate,
}))

vi.mock('@/stores/authStore', () => ({
    useAuthStore: () => ({ user: ctx.user, logout: vi.fn() }),
}))

vi.mock('@/services/billingApi', () => ({ billingApi: { wallet: mocks.wallet } }))

/**
 * Header 用动态 import 引入：受控 hooks 的替身必须先由 RENDER 建好，静态 import 会早于它求值。
 */
const { default: Header, USER_MENU_ITEMS, renderUserMenuItems, toRealnameStatus, visibleUserMenuItems } =
    await import('@/components/Header')
/** 铃铛展开的就是它：抽屉自己那套用例在 NotificationCenter.test.tsx，这里只核对「有没有打开」。 */
const {
    default: NotificationCenter,
    pushSiteNotification,
    resetSiteNotifications,
} = await import('@/components/NotificationCenter')

const HEADER_SOURCE = readFileSync(new URL('../../src/components/Header.tsx', import.meta.url), 'utf8')

/** 服务端没有 window / document / localStorage，Header 的其余 effect 用最小替身顶上。 */
const globals = globalThis as unknown as Record<string, unknown>
const themeStore = new Map<string, string>()

globals.localStorage = {
    getItem: (key: string) => themeStore.get(key) ?? null,
    setItem: (key: string, value: string) => void themeStore.set(key, value),
    removeItem: (key: string) => void themeStore.delete(key),
}
/**
 * 文档级监听登记表：测试环境没有 DOM，Header 挂在 document 上的关闭路径（点外部、按 Esc）
 * 只能靠它真的被按下去。登记表按事件类型存句柄，用例自己把事件喂进去。
 */
const docHandlers = new Map<string, Set<(event: unknown) => void>>()

globals.document = {
    documentElement: { classList: { toggle: () => {} }, setAttribute: () => {} },
    addEventListener: (type: string, handler: (event: unknown) => void) => {
        const set = docHandlers.get(type) ?? new Set<(event: unknown) => void>()
        set.add(handler)
        docHandlers.set(type, set)
    },
    removeEventListener: (type: string, handler: (event: unknown) => void) => {
        docHandlers.get(type)?.delete(handler)
    },
}

/** 把一次事件真的派给文档上登记过的句柄；没有句柄就当场报出来（等于这条关闭路径没接上）。 */
function fireDocument(type: string, event: unknown) {
    const handlers = [...(docHandlers.get(type) ?? [])]
    expect(handlers.length, `document 上没有登记 ${type} 监听`).toBeGreaterThan(0)
    handlers.forEach(handler => handler(event))
}

/** 假 DOM 容器：只认自己那一批节点，`contains` 的语义与真实节点一致。 */
function containerOf(...nodes: unknown[]) {
    return { contains: (node: unknown) => nodes.includes(node) }
}
// alert 单独留一个可替换的槽：铃铛以前会在这里弹「去浏览器设置里开权限」，现在一次都不许弹
globals.window = { matchMedia: () => ({ matches: false }), alert: () => undefined }

const wallet = mocks.wallet

/** 一单一单手动放行的钱包请求：用来把「在飞」这个时刻钉住。 */
function deferWalletCalls() {
    const pending: { resolve: (body: unknown) => void }[] = []
    wallet.mockImplementation(
        () =>
            new Promise(resolve => {
                pending.push({ resolve: resolve as (body: unknown) => void })
            }),
    )
    return pending
}

type El = { type: unknown; props: Record<string, unknown> }

const isEl = (value: unknown): value is El =>
    typeof value === 'object' && value !== null && '$$typeof' in value && 'props' in value

function collect(node: unknown, out: El[] = []): El[] {
    if (Array.isArray(node)) {
        node.forEach(item => collect(item, out))
        return out
    }
    if (!isEl(node)) return out
    out.push(node)
    Object.values(node.props).forEach(value => collect(value, out))
    return out
}

/** 菜单里实际渲染出的入口（菜单要打开才在树上）。 */
const renderedMenuPaths = () =>
    collect(RENDER.tree())
        .map(el => String(el.props['data-menu-path'] ?? ''))
        .filter(path => path !== '')

function avatarButton(): El {
    const found = collect(RENDER.tree()).filter(
        el => el.type === 'button' && el.props['aria-label'] === '用户菜单',
    )
    expect(found, '右上角找不到用户菜单按钮').toHaveLength(1)
    return found[0]
}

/** 打开用户菜单（已经开着就不再点，避免点成关闭），返回菜单里实际渲染的入口路径。 */
function openMenu(): string[] {
    if (renderedMenuPaths().length === 0) {
        ;(avatarButton().props.onClick as () => void)()
        RENDER.round()
    }
    return renderedMenuPaths()
}

/** 跑完在飞的 promise，把置脏的 state 渲染出来。 */
async function settle() {
    for (let turn = 0; turn < 20; turn += 1) {
        await Promise.resolve()
        if (RENDER.dirty()) RENDER.round()
    }
}

function mountHeader() {
    RENDER.mount(() => (Header as unknown as () => unknown)())
    RENDER.round()
}

// 产品定稿顺序：邀请 → 钱包 → 实名 → 订阅 → 反馈 → 设置
const EXPECTED_PATHS = ['/invite', '/wallet', '/wallet/realname', '/subscription', '/feedback', '/settings']
const EXPECTED_LABELS = ['我的邀请', '钱包与提现', '实名认证', '订阅与续费', '反馈留言', '设置']

function renderMenu(realnameStatus: RealnameStatus | null): string {
    return renderToStaticMarkup(<>{renderUserMenuItems({ realnameStatus, onSelect: () => {} })}</>)
}

function menuPaths(html: string): string[] {
    return [...html.matchAll(/data-menu-path="([^"]+)"/g)].map(match => match[1])
}

describe('右上角用户菜单', () => {
    it('① 渲染六项，顺序与产品定稿一致，且不再有「我的报告」「模型设置」', () => {
        expect(USER_MENU_ITEMS.map(item => item.path)).toEqual(EXPECTED_PATHS)
        expect(USER_MENU_ITEMS.map(item => item.label)).toEqual(EXPECTED_LABELS)

        const html = renderMenu(null)
        expect(menuPaths(html)).toEqual(EXPECTED_PATHS)
        for (const label of EXPECTED_LABELS) {
            expect(html).toContain(label)
        }
        expect(html).not.toContain('我的报告')
        expect(html).not.toContain('模型设置')
        expect(HEADER_SOURCE).not.toContain('我的报告')
        expect(HEADER_SOURCE).not.toContain('模型设置')
    })

    it('② 已认证（approved）时整条「实名认证」不渲染', () => {
        expect(menuPaths(renderMenu('approved'))).toEqual([
            '/invite',
            '/wallet',
            '/subscription',
            '/feedback',
            '/settings',
        ])
        expect(renderMenu('approved')).not.toContain('实名认证')
        expect(visibleUserMenuItems('approved')).toHaveLength(5)
    })

    it('③ 未认证时「实名认证」照常可见（待审核 / 驳回 / 从未提交都一样）', () => {
        for (const status of ['pending', 'rejected', null] as (RealnameStatus | null)[]) {
            expect(menuPaths(renderMenu(status))).toEqual(EXPECTED_PATHS)
            expect(renderMenu(status)).toContain('实名认证')
        }
    })

    it('④ 六条路由逐个取自 USER_ROUTE_PATHS，Header 里不再另抄一份地址', () => {
        const menuPaths = USER_MENU_ITEMS.map(item => item.path)
        for (const path of EXPECTED_PATHS) {
            // 每一条都向真源要地址：真源里没有它，tsc 编译不过、运行期日志点名缺哪条
            expect(HEADER_SOURCE, `${path} 必须从真源取`).toContain(`userRoute('${path}')`)
            // 不再是 `path: '/invite'` 这种各写一遍的字面量
            expect(HEADER_SOURCE, `${path} 不许在 Header 里另写一份`).not.toContain(`path: '${path}'`)
            expect(USER_ROUTE_PATHS as readonly string[]).toContain(path)
        }
        // 菜单路径就是真源里的成员本身（集合相等，不是各写一遍比对）
        expect(new Set(menuPaths)).toEqual(new Set(EXPECTED_PATHS))
        for (const path of menuPaths) expect(USER_ROUTE_PATHS as readonly string[]).toContain(path)
    })

    it('⑤ 退出登录保留，菜单项统一走同一个跳转出口', () => {
        expect(HEADER_SOURCE).toContain('退出登录')
        expect(HEADER_SOURCE).toContain('renderUserMenuItems({')
        expect(HEADER_SOURCE).toContain('navigate(path)')
        expect(HEADER_SOURCE).not.toContain("navigate('/reports')")
        expect(HEADER_SOURCE).not.toContain("navigate('/settings')")
    })

    it('⑥ 实名状态取自钱包接口，只取一次，失败时不隐藏实名入口', () => {
        expect(HEADER_SOURCE).toContain('billingApi')
        expect(HEADER_SOURCE).toContain('wallet()')
        expect(HEADER_SOURCE).toContain('realname')
        // 同一时刻只有一次请求在飞：重挂与菜单开合共用它，请求落地即释放
        expect(HEADER_SOURCE).toContain('inflightRealname')
        // 换账号先清旧状态，进钱包区重新取一次
        expect(HEADER_SOURCE).toContain('setRealnameStatus(null)')
        expect(visibleUserMenuItems(null)).toHaveLength(6)
    })
})

describe('实名状态在飞缓存按账号区分', () => {
    const ACCOUNT_A = { id: 'user-a', email: 'a@example.com' }
    const ACCOUNT_B = { id: 'user-b', email: 'b@example.com' }

    beforeEach(() => {
        RENDER.reset()
        wallet.mockReset()
        navigate.mockReset()
        vi.spyOn(console, 'error').mockImplementation(() => {})
        ctx.user = ACCOUNT_A
        ctx.pathname = '/'
    })

    afterEach(() => {
        RENDER.reset()
        vi.restoreAllMocks()
    })

    it('⑦ 换账号不复用上一账号的在飞请求：B 登录会另发一单，A 晚到的结果不翻到 B 的界面上', async () => {
        const pending = deferWalletCalls()
        mountHeader()
        expect(wallet, 'A 登录只该发一单').toHaveBeenCalledTimes(1)

        // A 那一单还没落地就换账号：不允许把 A 的 promise 端给 B
        ctx.user = ACCOUNT_B
        RENDER.round()
        expect(wallet, 'B 必须自己发一单，不能复用 A 的在飞请求').toHaveBeenCalledTimes(2)

        pending[1].resolve({ realname: { status: 'pending' } })
        await settle()
        expect(openMenu(), 'B 未认证，实名入口照常可见').toContain('/wallet/realname')

        // A 的结果晚到：B 的入口状态不许跟着变
        pending[0].resolve({ realname: { status: 'approved' } })
        await settle()
        expect(openMenu(), 'A 的 approved 不许把 B 的实名入口藏掉').toContain('/wallet/realname')
    })

    it('⑧ 回到钱包区真的新发一次请求，跳转前那一单晚到也不改状态', async () => {
        const pending = deferWalletCalls()
        mountHeader()
        expect(wallet).toHaveBeenCalledTimes(1)

        // 刚提交完实名就跳回钱包区：跳转前那一单还在飞
        ctx.pathname = '/wallet'
        RENDER.round()
        expect(wallet, '进钱包区要重新取一次，不复用跳转前的在飞请求').toHaveBeenCalledTimes(2)

        pending[1].resolve({ realname: { status: 'approved' } })
        await settle()
        expect(openMenu(), '刚审核通过，实名入口应当消失').not.toContain('/wallet/realname')

        // 跳转前那一单晚到（旧值 pending）：被取消的回调不许把状态写回去
        pending[0].resolve({ realname: { status: 'pending' } })
        await settle()
        expect(openMenu(), '旧值不许回写').not.toContain('/wallet/realname')
    })

    it('⑨ 退出登录后同一账号再登录要重发一单，不清缓存就会复用上一会话的在飞请求', async () => {
        const pending = deferWalletCalls()
        mountHeader()
        expect(wallet).toHaveBeenCalledTimes(1)

        ctx.user = null
        RENDER.round()
        // 上一账号的那一单还在飞时再登录回来
        ctx.user = ACCOUNT_A
        RENDER.round()
        expect(wallet, '重新登录要重发一单，不能拿到上一会话的在飞请求').toHaveBeenCalledTimes(2)

        pending[1].resolve({ realname: { status: 'approved' } })
        await settle()
        expect(openMenu()).not.toContain('/wallet/realname')
    })

    it('⑩ 同一账号同时只飞一单：重挂与菜单开合复用同一单，不重复打接口', async () => {
        const pending = deferWalletCalls()
        mountHeader()
        openMenu()
        expect(wallet, '开合菜单不该再发请求').toHaveBeenCalledTimes(1)

        RENDER.round()
        expect(wallet).toHaveBeenCalledTimes(1)

        pending[0].resolve({ realname: { status: 'pending' } })
        await settle()
        expect(openMenu()).toContain('/wallet/realname')
    })

    it('⑪ 实名入口的路径是具名常量且取自路由真源，判定按稳定 id 不按文案', () => {
        expect(HEADER_SOURCE).toContain("const REALNAME_PATH = userRoute('/wallet/realname')")
        // 真源里那条 /realname 就是实名入口的地址：结构定位，不再各写一份字面量比对
        expect(USER_MENU_ITEMS.find(item => item.id === 'realname')?.path).toBe(
            USER_ROUTE_PATHS.find(path => path.endsWith('/realname')),
        )
        expect(HEADER_SOURCE, '不许再按 label 过滤路由').not.toContain("item.label === '实名认证'")
        expect(HEADER_SOURCE, '不许再按 label 过滤路由').not.toContain("label === '实名认证'")
        // 换文案不影响过滤：approved 时整条入口都摘掉
        expect(visibleUserMenuItems('approved')).toHaveLength(5)
    })

    it('⑫ 钱包区内每换一个路径都重取，非钱包区之间跳转不新增请求', async () => {
        const pending = deferWalletCalls()
        ctx.pathname = '/wallet'
        mountHeader()
        expect(wallet, '进钱包区先取一单').toHaveBeenCalledTimes(1)

        // 提交完实名从 /wallet 进 /wallet/realname：同一账号、同一钱包区，但路径变了
        ctx.pathname = '/wallet/realname'
        RENDER.round()
        expect(wallet, '/wallet → /wallet/realname 要再取一单').toHaveBeenCalledTimes(2)

        pending[1].resolve({ realname: { status: 'approved' } })
        await settle()
        expect(openMenu()).not.toContain('/wallet/realname')

        // 再回 /wallet：路径又变了，必须再取一单，刚审核通过的状态才不会停在旧值上
        ctx.pathname = '/wallet'
        RENDER.round()
        expect(wallet, '/wallet/realname → /wallet 要再取一单').toHaveBeenCalledTimes(3)

        pending[2].resolve({ realname: { status: 'approved' } })
        await settle()
        expect(openMenu(), '回钱包区后入口照旧消失').not.toContain('/wallet/realname')

        // 离开钱包区算一次取数（与改前一致），随后在非钱包区之间来回走都不再发请求
        ctx.pathname = '/invite'
        RENDER.round()
        expect(wallet, '离开钱包区取一单').toHaveBeenCalledTimes(4)

        ctx.pathname = '/feedback'
        RENDER.round()
        expect(wallet, '/invite ↔ /feedback 之间跳转不新增请求').toHaveBeenCalledTimes(4)

        ctx.pathname = '/invite'
        RENDER.round()
        expect(wallet, '非钱包区第二次来回也不新增请求').toHaveBeenCalledTimes(4)
    })
})

describe('实名状态在取数出口收窄', () => {
    /** 源码里所有含 `string | null` 的行：只允许窄化出口那一条。 */
    function stringNullLines(): { no: number; line: string }[] {
        return HEADER_SOURCE.split('\n')
            .map((line, idx) => ({ no: idx + 1, line: line.trim() }))
            .filter(item => item.line.includes('string | null'))
    }

    beforeEach(() => {
        vi.spyOn(console, 'warn').mockImplementation(() => {})
    })

    afterEach(() => {
        vi.restoreAllMocks()
    })

    it('⑬ 三种已知状态原样返回，认不出来的值按未认证处理并留一行日志', () => {
        for (const status of ['pending', 'approved', 'rejected'] as RealnameStatus[]) {
            expect(toRealnameStatus(status)).toBe(status)
        }
        expect(toRealnameStatus(null)).toBeNull()
        expect(toRealnameStatus(undefined)).toBeNull()
        expect(toRealnameStatus('')).toBeNull()
        expect(console.warn).not.toHaveBeenCalled()

        // 接口多出状态值 / 别处拼错状态串：不抛错、不冒充已认证，落成 null 并留日志
        expect(toRealnameStatus('frozen')).toBeNull()
        expect(console.warn, '未知状态要留一行日志').toHaveBeenCalledTimes(1)
        // null 走的是「未认证」分支：实名入口照常可见，绝不隐藏
        expect(visibleUserMenuItems(toRealnameStatus('frozen'))).toHaveLength(6)
    })

    it('⑭ 裸 string 只在窄化出口出现一次：渲染层签名全是 RealnameStatus | null', () => {
        const hits = stringNullLines()
        expect(hits, '`string | null` 只允许出现在窄化出口').toHaveLength(1)
        expect(hits[0].line).toContain('toRealnameStatus(')

        expect(HEADER_SOURCE).toContain('visibleUserMenuItems(realnameStatus: RealnameStatus | null)')
        expect(HEADER_SOURCE).toContain('realnameStatus: RealnameStatus | null')
        expect(HEADER_SOURCE).toContain('useState<RealnameStatus | null>(null)')
        expect(HEADER_SOURCE).toContain('Promise<RealnameStatus | null>')
        // 渲染层不许出现就地强转
        expect(HEADER_SOURCE).not.toContain('as RealnameStatus')
    })
})

describe('菜单路由取自路由真源', () => {
    afterEach(() => {
        vi.doUnmock('@/services/userRoutes')
        vi.resetModules()
        vi.restoreAllMocks()
    })

    it('⑮ 菜单地址确实向真源取：真源里没有这条，当场点名缺哪条', async () => {
        // 真源改名（'/invite' → '/invite-v2'）：Header 里若另写一份字面量，这里不会有任何反应
        const spy = vi.spyOn(console, 'error').mockImplementation(() => {})
        const renamed = USER_ROUTE_PATHS.map(path => (path === '/invite' ? '/invite-v2' : path))
        vi.resetModules()
        vi.doMock('@/services/userRoutes', () => ({ USER_ROUTE_PATHS: renamed }))
        const swapped = await import('@/components/Header')
        expect(spy).toHaveBeenCalledWith('[header] 路由 /invite 不在 USER_ROUTE_PATHS 中')
        // 其余五项照旧取到真源成员本身
        expect(swapped.USER_MENU_ITEMS.find(item => item.id === 'wallet')?.path).toBe('/wallet')
    })
})

describe('钱包区判定只留一处来源', () => {
    it('⑯ 前缀取自路由真源，「进钱包区要重取」直接用同一个 walletArea，不再按取数键反推', () => {
        // 前缀不再写第二份字面量：真源里改了 /wallet，这条判定跟着真源一起走，不会静默失配
        expect(HEADER_SOURCE, '钱包区前缀必须从真源取').toContain(
            "location.pathname.startsWith(userRoute('/wallet'))",
        )
        expect(HEADER_SOURCE, '不许再写裸字面量前缀').not.toContain("startsWith('/wallet')")
        // 「是不是在钱包区」只有一处算法：前缀判定算出的那个 walletArea
        expect(HEADER_SOURCE).toContain('const realnameKey = walletArea ? location.pathname : NON_WALLET_KEY')
        expect(HEADER_SOURCE).toContain('const enteringWallet = walletArea')
        expect(HEADER_SOURCE, '不许再按取数键反推钱包区').not.toContain('realnameKey !== NON_WALLET_KEY')
        expect(HEADER_SOURCE).toContain('force: enteringWallet')
        // 真源里那一条成员本身，没为这条判定新增成员
        expect(USER_ROUTE_PATHS.filter(path => path === '/wallet')).toHaveLength(1)
    })
})

describe('顶栏铃铛 · 站内通知中心', () => {
    const win = globals.window as Record<string, unknown>

    beforeEach(() => {
        RENDER.reset()
        docHandlers.forEach(set => set.clear())
        resetSiteNotifications()
        wallet.mockReset()
        navigate.mockReset()
        ctx.user = { id: 'user-a', email: 'a@example.com' }
        ctx.pathname = '/'
        wallet.mockResolvedValue({ realname: { status: 'pending' } })
        win.alert = vi.fn()
        win.isSecureContext = true
    })

    afterEach(() => {
        resetSiteNotifications()
        RENDER.reset()
        vi.restoreAllMocks()
    })

    /** 铃铛按钮：文案随开合变，按两个中的一个找。 */
    function bell(): El {
        const found = collect(RENDER.tree()).filter(
            el =>
                el.type === 'button' &&
                ['站内通知', '收起站内通知'].includes(String(el.props['aria-label'] ?? '')),
        )
        expect(found, '顶栏找不到铃铛按钮').toHaveLength(1)
        return found[0]
    }

    /** 铃铛上的小红点：只在有未读本地通知时出现，按钮上不出现任何数字。 */
    function dotBadge(): El[] {
        return collect(RENDER.tree()).filter(el => el.type === 'span' && el.props.className === 'dot-badge')
    }

    /** 站内通知中心组件在树上挂着的那一个（未展开时它的 open 是 false）。 */
    function center(): El | null {
        const found = collect(RENDER.tree()).filter(el => el.type === NotificationCenter)
        return found.length > 0 ? found[0] : null
    }

    function clickBell() {
        ;(bell().props.onClick as () => void)()
        RENDER.round()
    }

    /**
     * 通知抽屉外层容器挂着的那个 ref。
     *
     * 不按 hook 顺序猜下标：直接从元素树上找「children 里含 NotificationCenter、且自己带了 ref」
     * 的那个节点，拿它身上的 ref —— 组件改了 ref 的写法这里跟着走，不会静默测错对象。
     * 测试环境没有 DOM，真 React 挂载时会写进去的节点由用例自己填。
     */
    function notifRoot(): { current: unknown } {
        const centerEl = center()
        expect(centerEl, '通知中心没挂在树上').not.toBeNull()
        const host = collect(RENDER.tree()).find(
            el =>
                (el as unknown as { ref?: unknown }).ref != null &&
                collect(el.props.children).includes(centerEl as El),
        )
        expect(host, '通知抽屉外层容器没挂 ref，外部点击判据无从谈起').toBeTruthy()
        return (host as unknown as { ref: { current: unknown } }).ref
    }

    it('① 点铃铛展开站内通知中心，全程不弹浏览器设置提示（alert 次数 0）', () => {
        mountHeader()
        expect(center()?.props.open, '默认收起').toBe(false)

        clickBell()
        expect(center()?.props.open, '点一下就该展开抽屉').toBe(true)
        expect(win.alert, '不再有「去浏览器设置里开」这类弹窗').not.toHaveBeenCalled()
        expect(vi.mocked(win.alert as () => void).mock.calls).toHaveLength(0)
        expect(bell().props['aria-expanded']).toBe(true)
    })

    it('② 再点一次收起，随时可以再打开', () => {
        mountHeader()
        clickBell()
        expect(center()?.props.open).toBe(true)
        clickBell()
        expect(center()?.props.open).toBe(false)
        expect(bell().props['aria-expanded']).toBe(false)
        clickBell()
        expect(center()?.props.open).toBe(true)
    })

    it('③ 页面不是安全上下文（isSecureContext=false）时照样能打开：抽屉不依赖浏览器授权', () => {
        win.isSecureContext = false
        mountHeader()
        clickBell()
        expect(center()?.props.open, 'isSecureContext 不参与判断').toBe(true)
        expect(win.alert).not.toHaveBeenCalled()
    })

    it('④ 源码里不再有问权限的代码：铃铛只切一个布尔', () => {
        expect(HEADER_SOURCE).not.toContain('requestPermission')
        expect(HEADER_SOURCE).not.toContain('Notification.permission')
        // 原来那句弹窗文案（「通知权限已被浏览器拒绝…」）不许再出现在源码里
        expect(HEADER_SOURCE).not.toContain('通知权限已被浏览器拒绝')
        expect(HEADER_SOURCE).toContain('setNotifOpen(open => !open)')
        expect(HEADER_SOURCE).toContain('<NotificationCenter open={notifOpen}')
    })

    it('⑤ 抽屉开着时点页面别处就收起，不必非得点「收起」', () => {
        mountHeader()
        clickBell()
        expect(center()?.props.open).toBe(true)

        // 抽屉自己的容器只认抽屉里那批节点；点的是页面别处，属于外部点击
        const insideDrawer = { tag: 'notif-item' }
        const elsewhere = { tag: 'main-body' }
        notifRoot().current = containerOf(insideDrawer)

        fireDocument('mousedown', { target: elsewhere })
        RENDER.round()
        expect(center()?.props.open, '点抽屉外部应当收起').toBe(false)
        expect(bell().props['aria-expanded']).toBe(false)
    })

    it('⑥ 抽屉开着时按 Esc 就收起；其余按键不动它', () => {
        mountHeader()
        clickBell()
        expect(center()?.props.open).toBe(true)

        fireDocument('keydown', { key: 'a' })
        RENDER.round()
        expect(center()?.props.open, '普通按键不该关抽屉').toBe(true)

        fireDocument('keydown', { key: 'Escape' })
        RENDER.round()
        expect(center()?.props.open, '按 Esc 应当收起').toBe(false)
        expect(bell().props['aria-expanded']).toBe(false)
    })

    it('⑦ 点抽屉内部（收起按钮、条目）不算外部点击，抽屉不关', () => {
        mountHeader()
        clickBell()

        const insideDrawer = { tag: 'notif-item' }
        notifRoot().current = containerOf(insideDrawer)

        fireDocument('mousedown', { target: insideDrawer })
        RENDER.round()
        expect(center()?.props.open, '点抽屉内部不该关').toBe(true)

        // 再点一次铃铛自己：同样在同一个容器里，走的仍是开合那条路，不会被外部点击抢先关掉
        clickBell()
        expect(center()?.props.open, '铃铛点一下照旧能收起').toBe(false)
    })

    it('⑰ 有未读本地通知时铃铛显示小圆点，打开面板后圆点消失且按钮上没有数字', () => {
        pushSiteNotification({ title: 'TradingAgents 分析完成' })
        mountHeader()
        expect(dotBadge(), '有未读本地通知就该亮圆点').toHaveLength(1)
        expect(String(bell().props['aria-label'])).not.toMatch(/\d/)
        expect(collect(bell()).some(el => typeof el.props.children === 'number')).toBe(false)

        clickBell()
        expect(dotBadge(), '打开通知面板即视为已读').toHaveLength(0)
    })

    it('⑱ 没有本地通知时不渲染圆点，收起后新到的通知再亮起', () => {
        mountHeader()
        expect(dotBadge()).toHaveLength(0)

        pushSiteNotification({ title: 'TradingAgents 分析完成' })
        RENDER.round()
        expect(dotBadge(), '新通知到达就亮圆点').toHaveLength(1)
    })
})

describe('分析完成只写站内通知', () => {
    it('⑤ ChatCopilotPanel 不再新建浏览器通知，改为写一条站内通知', () => {
        const panel = readFileSync(new URL('../../src/components/ChatCopilotPanel.tsx', import.meta.url), 'utf8')
        expect(panel, '不再构造浏览器通知').not.toContain('new Notification(')
        expect(panel, '不再读浏览器授权状态').not.toContain('Notification.permission')
        expect(panel).toContain('pushSiteNotification({')
        expect(panel).toContain('TradingAgents 分析完成')
    })
})
