import { readFileSync } from 'node:fs'

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { renderToStaticMarkup } from 'react-dom/server'
import { MemoryRouter } from 'react-router-dom'

import AdminFeedback, { feedbackStatus } from '@/pages/admin/Feedback'
import { FilterPanel } from '@/pages/admin/adminFilterBar'
import { CardTitle, Pager } from '@/pages/admin/adminUi'
import { adminApi, type AdminFeedbackItem, type AdminFeedbackList } from '@/services/adminApi'
import { createRenderHarness } from '../../test/renderHarness'

const RENDER = createRenderHarness()

vi.mock('react', async (importOriginal) => {
    const actual = await importOriginal<typeof import('react')>()
    return {
        ...actual,
        useState: (initial: unknown) => RENDER.hooks.useState(initial),
        useMemo: (factory: () => unknown, deps: unknown[]) => RENDER.hooks.useMemo(factory, deps),
        useCallback: (fn: unknown, deps: unknown[]) => RENDER.hooks.useCallback(fn, deps),
        useEffect: (run: () => void | (() => void), deps?: unknown[]) => RENDER.hooks.useEffect(run, deps),
        useRef: (initial: unknown) => RENDER.hooks.useRef(initial),
    }
})

type El = { type: unknown; props: Record<string, unknown> }

const isEl = (value: unknown): value is El =>
    typeof value === 'object' && value !== null && '$$typeof' in value && 'props' in value

function textOf(node: unknown): string {
    if (typeof node === 'string') return node
    if (typeof node === 'number') return String(node)
    if (Array.isArray(node)) return node.map(textOf).join('')
    return isEl(node) ? textOf(node.props.children) : ''
}

function collect(node: unknown, out: El[] = []): El[] {
    if (Array.isArray(node)) {
        node.forEach((item) => collect(item, out))
        return out
    }
    if (!isEl(node)) return out
    out.push(node)
    Object.values(node.props).forEach((value) => collect(value, out))
    return out
}

const nodes = () => collect(RENDER.tree())

async function settle() {
    for (let turn = 0; turn < 40; turn += 1) {
        await Promise.resolve()
        if (RENDER.dirty()) RENDER.round()
    }
}

async function mountPage() {
    RENDER.mount(AdminFeedback as unknown as () => unknown)
    RENDER.round()
    await settle()
}

const ITEM: AdminFeedbackItem = {
    id: 'fb-1',
    user_id: 'user-1',
    user_email: 'user@example.com',
    subject: '导出失败',
    content: '导出 CSV 报错',
    admin_reply: null,
    replied_at: null,
    is_read: false,
    created_at: '2026-11-22T10:00:00',
    updated_at: '2026-11-22T10:00:00',
}

function listPayload(overrides: Partial<AdminFeedbackList> = {}): AdminFeedbackList {
    return {
        items: [ITEM, { ...ITEM, id: 'fb-2', subject: '建议', admin_reply: '已处理', replied_at: '2026-11-22T11:00:00' }],
        total: 5,
        page: 1,
        page_size: 20,
        pages: 2,
        unread: 2,
        viewer: { email: 'ops@example.com' },
        ...overrides,
    }
}

beforeEach(() => {
    RENDER.reset()
    vi.spyOn(console, 'error').mockImplementation(() => {})
})

afterEach(() => {
    RENDER.reset()
    vi.restoreAllMocks()
})

describe('运营端反馈留言页 · 结构', () => {
    it('去掉「新建留言」，保留状态筛选与回复入口', () => {
        const source = readFileSync(new URL('../../../src/pages/admin/Feedback.tsx', import.meta.url), 'utf8')
        expect(source).not.toContain('新建留言')

        const html = renderToStaticMarkup(
            <MemoryRouter>
                <AdminFeedback />
            </MemoryRouter>
        )
        for (const label of ['全部状态', '未回复', '已回复', '状态']) {
            expect(html).toContain(label)
        }
    })

    it('状态口径：有回复就是已回复', () => {
        expect(feedbackStatus(ITEM).label).toBe('未回复')
        expect(feedbackStatus({ ...ITEM, admin_reply: '已处理' }).label).toBe('已回复')
        expect(feedbackStatus({ ...ITEM, admin_reply: '已处理' }).className).toContain('badge-emerald')
    })
})

describe('运营端反馈留言页 · 列表读取', () => {
    it('首屏按第一页读取，分页读数来自接口', async () => {
        const spy = vi.spyOn(adminApi, 'feedbacks').mockResolvedValue(listPayload())

        await mountPage()

        expect(spy).toHaveBeenCalledTimes(1)
        expect(spy).toHaveBeenCalledWith({ page: 1, page_size: 20 })
        const pager = nodes().find((el) => el.type === Pager)
        expect(pager, '页面上没有分页件').toBeTruthy()
        expect(pager?.props).toMatchObject({ total: 5, pages: 2, page: 1, pageSize: 20 })
        const cardTitle = nodes().find((el) => el.type === CardTitle)
        expect(cardTitle?.props.hint).toBe('共 5 条 · 未回复 2 条')
    })

    it('状态筛选把 unread 带进下一次读取', async () => {
        const spy = vi.spyOn(adminApi, 'feedbacks').mockResolvedValue(listPayload())
        await mountPage()

        const filter = nodes().find((el) => el.type === FilterPanel)
        expect(filter, '页面上没有筛选件').toBeTruthy()
        ;(filter?.props.patch as (key: string, value: string) => void)('status', 'unread')
        RENDER.round()
        // 重渲染后要取新的 onSearch：旧元素闭包里的 draft 还是空的那一版
        const refreshed = nodes().find((el) => el.type === FilterPanel)
        ;(refreshed?.props.onSearch as () => void)()
        RENDER.round()
        await settle()

        expect(spy).toHaveBeenLastCalledWith({ status: 'unread', page: 1, page_size: 20 })
    })
})

describe('运营端反馈留言页 · 回复', () => {
    it('发送回复后调回复接口并当场重读列表', async () => {
        const listSpy = vi.spyOn(adminApi, 'feedbacks').mockResolvedValue(listPayload())
        const detailSpy = vi
            .spyOn(adminApi, 'feedbackDetail')
            .mockResolvedValue({ feedback: ITEM, viewer: { email: 'ops@example.com' } })
        const replySpy = vi.spyOn(adminApi, 'replyFeedback').mockResolvedValue({
            ok: true,
            message: '回复已发送',
            feedback: { ...ITEM, admin_reply: '已收到' },
            viewer: { email: 'ops@example.com' },
        })

        await mountPage()

        const open = nodes().filter((el) => el.type === 'button' && textOf(el.props.children).trim() === '回复')
        expect(open.length, '列表里没有回复入口').toBeGreaterThan(0)
        ;(open[0].props.onClick as () => void)()
        RENDER.round()
        await settle()
        expect(detailSpy).toHaveBeenCalledWith(ITEM.id)

        const area = nodes().find((el) => el.type === 'textarea')
        expect(area, '详情里没有回复输入框').toBeTruthy()
        ;(area?.props.onChange as (event: unknown) => void)({ target: { value: '已收到' } })
        RENDER.round()

        const submit = nodes().filter((el) => el.type === 'button' && textOf(el.props.children).trim() === '发送回复')
        expect(submit).toHaveLength(1)
        ;(submit[0].props.onClick as () => void)()
        RENDER.round()
        await settle()

        expect(replySpy).toHaveBeenCalledWith(ITEM.id, '已收到')
        expect(listSpy.mock.calls.length, '回复后没有重读列表').toBeGreaterThanOrEqual(2)
        expect(textOf(RENDER.tree())).toContain('回复已发送')
    })
})
