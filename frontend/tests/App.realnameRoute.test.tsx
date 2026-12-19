import { Children } from 'react'
import { describe, expect, it, vi } from 'vitest'
import { renderToStaticMarkup } from 'react-dom/server'
import { MemoryRouter, Routes } from 'react-router-dom'

import { createRenderHarness, withHarnessHooks } from './test/renderHarness'

// 模拟浏览器直接打开 /wallet/realname：运营端前缀在模块加载时就从地址栏取，
// 所以窗口必须在 import App 之前铺好，否则测到的永远是兜底值。
const authState = vi.hoisted(() => {
    const stub = { location: { pathname: '/wallet/realname' } }
    Object.defineProperty(globalThis, 'window', { value: stub, configurable: true, writable: true })
    return {
        user: { id: 'u1', email: 'u1@example.com', nickname: 'u1' },
        token: 'ta-access-token',
        loading: false,
        hydrated: true,
        hydrate: () => Promise.resolve(),
        logout: () => {},
        setAuth: () => {},
    }
})

vi.mock('@/stores/authStore', () => ({
    useAuthStore: (selector?: (state: unknown) => unknown) => (selector ? selector(authState) : authState),
}))

import App from '@/App'

function appRoutes() {
    const tree = App() as unknown as { props: { children: unknown } }
    const routes = (Children.toArray(tree.props.children) as Array<{ type?: unknown }>).find(
        (child) => child.type === Routes,
    )
    if (!routes) throw new Error('App 未渲染 Routes')
    return routes
}

/**
 * 页面改成按路由懒加载后，同步的服务端渲染拿不到「第一次挂起」之后的内容，只会印出兜底。
 * 所以先渲染一遍把该路由的 chunk 拉起来，等模块落地后再渲染一次取真内容 —— 下面断言一个字没动。
 */
async function renderAppAfterPageChunk(path: string): Promise<string> {
    const render = () =>
        renderToStaticMarkup(<MemoryRouter initialEntries={[path]}>{appRoutes()}</MemoryRouter>)
    let html = render()
    for (let turn = 0; turn < 50 && html.includes('加载中...'); turn += 1) {
        await new Promise((resolve) => setTimeout(resolve, 10))
        html = render()
    }
    return html
}

describe('用户端实名页直达', () => {
    it('① 直接打开 /wallet/realname 渲染实名页，不是运营端页面', async () => {
        const html = await renderAppAfterPageChunk('/wallet/realname')
        expect(html).toContain('实名认证')
        expect(html).toContain('提交实名资料')
        expect(html).not.toContain('运营管理端')
        expect(html).not.toContain('admin-login-card')
    })

    it('③ 同一份构建里 /ta 前缀的运营端地址仍能反推', async () => {
        const { adminPathFrom } = await import('@/services/adminApi')
        expect(adminPathFrom('/ta/reports-archive', [...(await import('@/services/adminPages')).ADMIN_PAGE_SLUGS, 'reports-archive'])).toBe('ta')
    })
})

type El = { type: unknown; props: Record<string, unknown> }

/** 前端测试环境没有 jsdom：受控 hooks 脚手架把页面真的挂起来，effect 里的接口调用才走得到。 */
const RENDER = createRenderHarness()

interface Body {
    status: string
    status_label: string
    name_masked: string
    id_card_masked: string
    reject_reason: string | null
    submitted_at: string | null
    reviewed_at: string | null
}

const BODIES: Record<string, Body> = {
    none: {
        status: 'none',
        status_label: '未提交',
        name_masked: '',
        id_card_masked: '',
        reject_reason: null,
        submitted_at: null,
        reviewed_at: null,
    },
    rejected: {
        status: 'rejected',
        status_label: '已驳回',
        name_masked: '张*',
        id_card_masked: '1101**********1234',
        reject_reason: '证件照模糊，请重新上传',
        submitted_at: '2026-11-01T02:00:00+00:00',
        reviewed_at: '2026-11-02T02:00:00+00:00',
    },
    approved: {
        status: 'approved',
        status_label: '已通过',
        name_masked: '张*',
        id_card_masked: '1101**********1234',
        reject_reason: null,
        submitted_at: '2026-11-01T02:00:00+00:00',
        reviewed_at: '2026-11-02T02:00:00+00:00',
    },
    // 后端 /v1/billing/realname 审核中回的就是这一份（`REALNAME_LABELS['pending']`）。
    pending: {
        status: 'pending',
        status_label: '审核中',
        name_masked: '张*',
        id_card_masked: '1101**********1234',
        reject_reason: null,
        submitted_at: '2026-11-01T02:00:00+00:00',
        reviewed_at: null,
    },
    // 故意换一个跟兜底文案「审核中」不同的值：提示行印的是后端给的 status_label，不是写死的字。
    pendingCustomLabel: {
        status: 'pending',
        status_label: '待审核：资料已收到',
        name_masked: '张*',
        id_card_masked: '1101**********1234',
        reject_reason: null,
        submitted_at: '2026-11-01T02:00:00+00:00',
        reviewed_at: null,
    },
    // 兜底探针：字段齐全但 status_label 为空，页面只该印出回落的「审核中」。
    pendingNoLabel: {
        status: 'pending',
        status_label: '',
        name_masked: '张*',
        id_card_masked: '1101**********1234',
        reject_reason: null,
        submitted_at: '2026-11-01T02:00:00+00:00',
        reviewed_at: null,
    },
    // 基线探针：四种已知状态之外的值 —— 没有表单、没有驳回原因，页头下面什么都不印。
    headOnly: {
        status: 'probe-unknown',
        status_label: '探针',
        name_masked: '',
        id_card_masked: '',
        reject_reason: null,
        submitted_at: null,
        reviewed_at: null,
    },
}

/** 挂一次实名页，等 effect 里的 /v1/billing/realname 回包落地，返回这次渲染出来的元素树。 */
async function mountRealname(status: keyof typeof BODIES): Promise<{ tree: El; Navigate: unknown }> {
    vi.resetModules()
    vi.doMock('react', async (importOriginal) =>
        withHarnessHooks(await importOriginal<typeof import('react')>(), RENDER),
    )
    vi.doMock('@/services/billingApi', () => ({
        billingApi: {
            realname: () => Promise.resolve(BODIES[status]),
            submitRealname: () => Promise.resolve({ ok: true, message: '实名资料已提交' }),
        },
    }))
    const { default: Realname } = await import('@/pages/fusion/Realname')
    // 模块图重建后 react-router-dom 也是新的一份：Navigate 要按同一份实例比对
    const { Navigate: FreshNavigate } = await import('react-router-dom')
    RENDER.reset()
    RENDER.mount(Realname as unknown as () => unknown)
    RENDER.round()
    for (let turn = 0; turn < 20; turn += 1) {
        await Promise.resolve()
        if (RENDER.dirty()) RENDER.round()
    }
    return { tree: RENDER.tree() as El, Navigate: FreshNavigate }
}

/** 页面实际印出来的 HTML：外层套 MemoryRouter，页面里的 Link 才有上下文。 */
function htmlOf(tree: El): string {
    return renderToStaticMarkup(<MemoryRouter initialEntries={['/wallet/realname']}>{tree as unknown as JSX.Element}</MemoryRouter>)
}

const count = (text: string, needle: string): number => text.split(needle).length - 1

/** 页面上那几行次要说明（`small mt-16`）的正文，按出现顺序。 */
const hintLines = (html: string): string[] =>
    [...html.matchAll(/<p class="small mt-16">([^<]*)<\/p>/g)].map((match) => match[1])

describe('用户端实名页四态', () => {
    it('未提交：只印提交卡，状态卡与页头徽标都不在了，也没有审核中提示', async () => {
        const { tree } = await mountRealname('none')
        const html = htmlOf(tree)

        expect(count(html, '我的实名状态')).toBe(0)
        expect(count(html, '提交实名资料')).toBe(1)
        expect(count(html, '—')).toBe(0)
        expect(count(html, '未提交')).toBe(0)
        // 只有 pending 才补提示行：未提交时一行次要说明都不该有
        expect(hintLines(html)).toEqual([])
        expect(count(html, '审核中')).toBe(0)
    })

    it('已驳回：印驳回原因原文，提交卡换成「重新提交实名资料」', async () => {
        const { tree } = await mountRealname('rejected')
        const html = htmlOf(tree)

        expect(html).toContain('证件照模糊，请重新上传')
        expect(count(html, '重新提交实名资料')).toBe(1)
        expect(count(html, '我的实名状态')).toBe(0)
        expect(count(html, '已驳回')).toBe(0)
        // 驳回走驳回原因那一行，不叠审核中提示
        expect(hintLines(html)).toEqual(['驳回原因：证件照模糊，请重新上传'])
        expect(count(html, '审核中')).toBe(0)
    })

    it('已通过：页面返回 Navigate 跳 /wallet（replace），自己一个字都不印', async () => {
        const { tree, Navigate } = await mountRealname('approved')

        // 没有 jsdom，取生产代码给出的跳转目标来断言路由去向（同 tests/pages/admin/AdminEntry.test.tsx 的写法）
        expect(tree.type).toBe(Navigate)
        expect(tree.props).toMatchObject({ to: '/wallet', replace: true })
        const html = htmlOf(tree)
        expect(html).toBe('')
        expect(count(html, '—')).toBe(0)
        expect(count(html, '审核中')).toBe(0)
    })

    it('审核中：页头下面补一行提示（文案取后端 status_label），且不印提交表单', async () => {
        const { tree } = await mountRealname('pending')
        const html = htmlOf(tree)

        // 提示行正文就是后端给的 status_label，一字不差
        expect(hintLines(html)).toEqual([BODIES.pending.status_label])
        expect(html).toContain('<p class="small mt-16">审核中</p>')
        // 审核中不可再提交：表单与提交按钮都不出现
        expect(count(html, '提交实名资料')).toBe(0)
        expect(count(html, '重新提交实名资料')).toBe(0)
        expect(count(html, '提交审核')).toBe(0)
        expect(count(html, '身份证号')).toBe(0)
        // 整页不能是空壳：页头 + 提示行都真渲染出来了
        expect(html).toContain('实名认证')
        expect(html.length).toBeGreaterThan(200)
    })

    it('审核中：提示文案跟着后端走，不是写死的「审核中」', async () => {
        const { tree } = await mountRealname('pendingCustomLabel')
        const html = htmlOf(tree)
        const label = BODIES.pendingCustomLabel.status_label

        expect(hintLines(html)).toEqual([label])
        expect(label).not.toBe('审核中')
        expect(count(html, '审核中')).toBe(0)
    })

    it('审核中：后端没给 status_label 时回落成「审核中」', async () => {
        const { tree } = await mountRealname('pendingNoLabel')
        const html = htmlOf(tree)

        expect(hintLines(html)).toEqual(['审核中'])
    })

    it('审核中的整页 HTML 明显长于只有页头的情形（防止加了没渲染）', async () => {
        const pendingHtml = htmlOf((await mountRealname('pending')).tree)
        const headOnlyHtml = htmlOf((await mountRealname('headOnly')).tree)

        // 基线：四种已知状态之外的值，页头下面什么都不印
        expect(hintLines(headOnlyHtml)).toEqual([])
        expect(headOnlyHtml).toContain('实名认证')
        expect(count(headOnlyHtml, '提交审核')).toBe(0)
        // 两次渲染只差那一行提示：差值必须至少覆盖提示行本身的长度
        const delta = pendingHtml.length - headOnlyHtml.length
        expect(delta).toBeGreaterThanOrEqual('<p class="small mt-16">审核中</p>'.length)
        expect(delta).toBeLessThan(pendingHtml.length)
    })

})
