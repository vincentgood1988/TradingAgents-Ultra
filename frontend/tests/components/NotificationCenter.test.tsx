import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { renderToStaticMarkup } from 'react-dom/server'

import { createRenderHarness, withHarnessHooks } from '../test/renderHarness'

/**
 * 站内通知中心：抽屉真的挂起来跑，条目数与文案都从渲染结果上读。
 *
 * 两条来源分开验：已落库事件走桩端点（条数与桩返回一致），本地通知走队列
 * （分析完成那条路写进来的就是它）。整份用例里没有一处碰浏览器通知权限。
 */
const RENDER = createRenderHarness()

vi.mock('react', async (importOriginal) => ({
    ...withHarnessHooks(await importOriginal<typeof import('react')>(), RENDER),
}))

const mocks = vi.hoisted(() => ({ api: vi.fn() }))

vi.mock('@/services/fusionApi', () => ({ callFusionApi: mocks.api }))

/**
 * 换账号那条用例必须走**真的** authStore（清队列就落在 `logout` 里，换成桩就测不到它）：
 * 它写 localStorage 存 token，测试环境没有浏览器，这里铺一个最小替身。
 */
const storage = new Map<string, string>()
;(globalThis as unknown as Record<string, unknown>).localStorage = {
    getItem: (key: string) => storage.get(key) ?? null,
    setItem: (key: string, value: string) => void storage.set(key, value),
    removeItem: (key: string) => void storage.delete(key),
}

const { useAuthStore } = await import('@/stores/authStore')
/** 真的 api 单例：`hydrate` 的失败分支靠它抛错，不另铺一层替身。 */
const { api } = await import('@/services/api')

const {
    default: NotificationCenter,
    NotificationDrawer,
    pushSiteNotification,
    resetSiteNotifications,
    siteNotifications,
    toNotification,
    toRecentList,
    RECENT_LIMIT,
} = await import('@/components/NotificationCenter')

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

/** 抽屉元素：组件树上挂着的那个 NotificationDrawer（未展开时它是 null，不在树上）。 */
function drawer(): El | null {
    const found = collect(RENDER.tree()).filter(el => el.type === NotificationDrawer)
    return found.length > 0 ? found[0] : null
}

/** 抽屉真正渲染出来的 HTML：纯组件，直接静态渲染即可核对条目。 */
function drawerHtml(): string {
    const el = drawer()
    return el ? renderToStaticMarkup(el as never) : ''
}

const items = () => [...drawerHtml().matchAll(/data-testid="notif-item"/g)].length

const onClose = vi.fn()

function mount(open: boolean) {
    RENDER.mount(() => (NotificationCenter as unknown as (props: Record<string, unknown>) => unknown)({ open, onClose }))
    RENDER.round()
}

/** 跑完在飞的 promise，把置脏的 state 渲染出来。 */
async function settle(turns = 20) {
    for (let turn = 0; turn < turns; turn += 1) {
        await Promise.resolve()
        RENDER.round()
    }
}

/** 桩端点回包：三条已落库事件。 */
const REMOTE = {
    count: 3,
    events: [
        { id: 3, title: '止损触发 · 600519', body: '跌破止损位 1860', level: 'danger', at: '2026-11-16T09:31:00+00:00' },
        { id: 2, title: '进入区间 · 600519', body: '现价进入进场区间', level: 'info', at: '2026-11-16T09:30:00+00:00' },
        { id: 1, title: '量比异动 · 000001', body: '量比 2.1', level: 'warning', at: '2026-11-16T09:29:00+00:00' },
    ],
}

beforeEach(() => {
    RENDER.reset()
    mocks.api.mockReset()
    onClose.mockReset()
    resetSiteNotifications()
})

afterEach(() => {
    RENDER.reset()
    vi.restoreAllMocks()
})

describe('站内通知中心 · 抽屉', () => {
    it('① 收起时不渲染抽屉，也不取数（顶栏每页都挂着，预取等于每次翻页都多打一单）', () => {
        mount(false)
        expect(drawerHtml(), '收起时抽屉一行 DOM 都不该产出').toBe('')
        expect(drawer()?.props.open).toBe(false)
        expect(mocks.api).not.toHaveBeenCalled()
    })

    it('② 展开后条目数就等于桩端点返回的事件条数', async () => {
        mocks.api.mockResolvedValue(REMOTE)
        mount(true)
        await settle()

        expect(mocks.api).toHaveBeenCalledTimes(1)
        expect(String(mocks.api.mock.calls[0][0])).toContain('/v1/fusion/notifications/recent')
        expect(items(), '抽屉条目数要与桩返回一致').toBe(REMOTE.events.length)
        const page = drawerHtml()
        for (const event of REMOTE.events) expect(page).toContain(event.title)
    })

    it('③ 抽屉带可访问性标记：role=dialog 且能按标签找到', async () => {
        mocks.api.mockResolvedValue(REMOTE)
        mount(true)
        await settle()
        const page = drawerHtml()
        expect(page).toContain('role="dialog"')
        expect(page).toContain('aria-label="站内通知"')
    })

    it('④ 本地通知（分析完成）写在最前面，条目数比桩多一条', async () => {
        mocks.api.mockResolvedValue(REMOTE)
        mount(true)
        await settle()
        expect(items()).toBe(3)

        pushSiteNotification({ title: 'TradingAgents 分析完成', body: '方向：看多' })
        RENDER.round()
        expect(items(), '本地那条要立刻出现在抽屉里').toBe(4)
        const page = drawerHtml()
        expect(page).toContain('TradingAgents 分析完成')
        expect(page.indexOf('TradingAgents 分析完成'), '本地那条排在最前').toBeLessThan(
            page.indexOf('止损触发 · 600519'),
        )
        expect(siteNotifications()).toHaveLength(1)
    })

    it('⑤ 端点读失败：给一句原因、条目清零，不拿上一轮结果冒充这一轮', async () => {
        mocks.api.mockRejectedValueOnce(new Error('登录状态已失效，请重新登录'))
        mount(true)
        await settle()
        const page = drawerHtml()
        expect(page).toContain('登录状态已失效，请重新登录')
        expect(items()).toBe(0)
    })

    it('⑥ 空清单有说法，不是一片空白', async () => {
        mocks.api.mockResolvedValue({ count: 0, events: [] })
        mount(true)
        await settle()
        expect(items()).toBe(0)
        expect(drawerHtml()).toContain('还没有通知')
    })

    it('⑩ 换账号不串号：user-a 的通知在登出 → user-b 登录之后一条都不留', async () => {
        mocks.api.mockResolvedValue({ count: 0, events: [] })
        useAuthStore.getState().setAuth('token-a', { id: 'user-a', email: 'a@example.com' })
        pushSiteNotification({ title: 'TradingAgents 分析完成', body: '方向：看多' })

        mount(true)
        await settle()
        expect(items(), 'A 登录时看得到自己那条').toBe(1)

        // 同一个 SPA 会话里退出，再换另一个账号登录：模块级队列不清就会原样串过去
        useAuthStore.getState().logout()
        await settle()
        expect(items(), '登出即清，开着的抽屉当场变空').toBe(0)

        useAuthStore.getState().setAuth('token-b', { id: 'user-b', email: 'b@example.com' })
        await settle()
        expect(items(), 'B 登录后抽屉里不许出现 A 的条目').toBe(0)
        expect(siteNotifications()).toHaveLength(0)
        expect(drawerHtml()).toContain('还没有通知')
    })

    it('⑪ 重新拉取失败：保留上一次成功拿到的列表，同时给一句原因', async () => {
        mocks.api.mockResolvedValueOnce(REMOTE)
        mount(true)
        await settle()
        expect(items()).toBe(3)

        // 收起再展开 = 重新取一次；这一次失败，最后一次成功的三条不许凭空消失
        mocks.api.mockRejectedValueOnce(new Error('服务暂时不可用，请稍后重试'))
        mount(false)
        mount(true)
        await settle()

        const page = drawerHtml()
        expect(items(), '重取失败不该把已有列表清空').toBe(3)
        expect(page, '错误提示照常显示').toContain('服务暂时不可用，请稍后重试')
        expect(page).toContain('止损触发 · 600519')
    })

    it('⑫ 错误状态与空状态互斥：出错时只出现错误，不并列「还没有通知」', async () => {
        mocks.api.mockRejectedValueOnce(new Error('登录状态已失效，请重新登录'))
        mount(true)
        await settle()

        const page = drawerHtml()
        expect(page).toContain('登录状态已失效，请重新登录')
        expect(page, '出错时不许再渲染空态文案').not.toContain('还没有通知')
        expect(page, '取回之后不该还停在加载中').not.toContain('正在读取通知')
    })

    it('⑬ 远端清单同样不串号：A 取回的三条，登出 → 取数未回 → B 登录之后一条都不留', async () => {
        mocks.api.mockResolvedValueOnce(REMOTE)
        useAuthStore.getState().setAuth('token-a', { id: 'user-a', email: 'a@example.com' })
        pushSiteNotification({ title: 'TradingAgents 分析完成', body: '方向：看多' })

        mount(true)
        await settle()
        expect(items(), 'A 看得到自己的 3 条落库事件 + 1 条本地通知').toBe(4)
        expect(drawerHtml()).toContain('止损触发 · 600519')

        // 登出后的这一单故意挂着不回：抽屉不许「等新数据来冲掉」才不显示 A 的条目，
        // 真实网络里这一单可能慢、可能失败，那段时间正是最容易把别人的告警画给下一个人的窗口
        let release: (value: unknown) => void = () => {}
        mocks.api.mockImplementation(
            () =>
                new Promise(resolve => {
                    release = resolve
                }),
        )
        useAuthStore.getState().logout()
        await settle()
        expect(items(), '登出后取数还没回来，A 的条目也不许留在抽屉里').toBe(0)
        expect(drawerHtml(), 'A 的落库事件不许上屏').not.toContain('止损触发 · 600519')

        useAuthStore.getState().setAuth('token-b', { id: 'user-b', email: 'b@example.com' })
        await settle()
        let page = drawerHtml()
        expect(items(), 'B 登录后属于 A 的条目必须是 0 条').toBe(0)
        for (const event of REMOTE.events) expect(page, 'A 的每一条都不许出现').not.toContain(event.title)

        // 这一单终于回了（空清单）：空态成立，A 的条目自始至终没出现过
        release({ count: 0, events: [] })
        await settle()
        page = drawerHtml()
        expect(items()).toBe(0)
        expect(page).toContain('还没有通知')
    })

    it('⑭ 换了人又取数失败：不许把上一个身份的清单顶上，只报原因', async () => {
        mocks.api.mockResolvedValueOnce(REMOTE)
        useAuthStore.getState().setAuth('token-a', { id: 'user-a', email: 'a@example.com' })
        mount(true)
        await settle()
        expect(items()).toBe(3)

        // 重取失败这条路上，清单停在旧值：它停的必须是「同一个身份」的旧值
        mocks.api.mockRejectedValueOnce(new Error('登录状态已失效，请重新登录'))
        useAuthStore.getState().logout()
        await settle()

        const page = drawerHtml()
        expect(items(), 'A 的三条不许留在登出后的抽屉里').toBe(0)
        expect(page, 'A 的落库事件一条都不许上屏').not.toContain('止损触发 · 600519')
        expect(page, '失败原因照常上屏').toContain('登录状态已失效，请重新登录')
    })

    it('⑮ 本地队列有上限：连推超过上限之后停在上限，最旧的被丢掉', async () => {
        mocks.api.mockResolvedValue({ count: 0, events: [] })
        mount(true)
        await settle()

        for (let index = 0; index < RECENT_LIMIT + 5; index += 1) {
            pushSiteNotification({ title: `本地第 ${index + 1} 条`, body: '超上限这一轮' })
        }
        RENDER.round()

        expect(siteNotifications(), '队列长度停在与远端同一个上限').toHaveLength(RECENT_LIMIT)
        expect(items(), '抽屉里的本地条目也停在上限').toBe(RECENT_LIMIT)
        const page = drawerHtml()
        expect(page, '最新那条还在').toContain(`本地第 ${RECENT_LIMIT + 5} 条`)
        expect(page, '最旧的那 5 条被丢掉').not.toContain('本地第 5 条')
        expect(page, '上限边上的那条还在').toContain('本地第 6 条')
    })

    it('⑯ 不经过登出入口直接换号：setAuth(B) 就把 A 的本地通知清干净', async () => {
        mocks.api.mockResolvedValue({ count: 0, events: [] })
        useAuthStore.getState().setAuth('token-a', { id: 'user-a', email: 'a@example.com' })
        pushSiteNotification({ title: 'TradingAgents 分析完成', body: '方向：看多' })

        mount(true)
        await settle()
        expect(items(), 'A 登录时看得到自己那条').toBe(1)

        // 会话还没过期，不调 logout，直接换另一个账号登录：这条路上没人清过队列
        useAuthStore.getState().setAuth('token-b', { id: 'user-b', email: 'b@example.com' })
        await settle()

        expect(siteNotifications(), '换号即清，队列里不留给下一个人').toHaveLength(0)
        expect(items(), 'B 的抽屉里属于 A 的条目必须是 0 条').toBe(0)
        expect(drawerHtml()).toContain('还没有通知')
    })

    it('⑰ 令牌无效丢会话这条出口也清队列：hydrate 失败之后一条都不留', async () => {
        mocks.api.mockResolvedValue({ count: 0, events: [] })
        useAuthStore.getState().setAuth('token-a', { id: 'user-a', email: 'a@example.com' })
        pushSiteNotification({ title: 'TradingAgents 分析完成', body: '方向：看多' })

        mount(true)
        await settle()
        expect(items(), 'A 登录时看得到自己那条').toBe(1)

        // 刷新页面：localStorage 里还留着上一轮的 token，服务端已经不认它了
        vi.spyOn(api, 'getMe').mockRejectedValueOnce(new Error('登录状态已失效，请重新登录'))
        await useAuthStore.getState().hydrate()
        await settle()

        expect(useAuthStore.getState().token, '令牌无效即丢会话').toBeNull()
        expect(siteNotifications(), '丢会话也是一次身份变更，队列跟着清').toHaveLength(0)
        expect(items(), '抽屉里不许留下一个已经丢掉的会话的通知').toBe(0)
    })

})

describe('站内通知中心 · 回包与条目的收窄', () => {
    it('⑦ 形状不对的回包落成空清单，不猜', () => {
        expect(toRecentList(null)).toEqual([])
        expect(toRecentList({})).toEqual([])
        expect(toRecentList({ events: 'nope' })).toEqual([])
        expect(toRecentList([{ title: '外层不是对象' }])).toEqual([])
    })

    it('⑧ 没有标题的条目被丢掉（不补一句编出来的标题），认不出的 level 落成 info', () => {
        expect(toNotification({ body: '只有正文' })).toBeNull()
        expect(toNotification('字符串')).toBeNull()
        const item = toNotification({ id: 7, title: '进入区间 · 600519', level: 'unknown' })
        expect(item).toEqual({
            id: '7',
            title: '进入区间 · 600519',
            body: '',
            at: '',
            level: 'info',
        })
    })

    it('⑨ 取数上限与后端默认值同一口径', () => {
        expect(RECENT_LIMIT).toBe(20)
    })
})
