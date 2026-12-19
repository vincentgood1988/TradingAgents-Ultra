import { afterEach, describe, expect, it, vi } from 'vitest'
import { renderToStaticMarkup } from 'react-dom/server'

import { createRenderHarness, withHarnessHooks } from '../../test/renderHarness'

const csvSpy = vi.hoisted(() => ({ downloadCsv: vi.fn() }))

const okJson = (body: unknown) => ({ ok: true, status: 200, url: 'http://test', headers: { get: () => '' }, json: async () => body })

/** 一屏数据：第二行故意没有被推广人邮箱，用来断言「—」兜底而不是回退 ID。 */
const INVITES = {
    items: [
        {
            id: 'INV-ONE',
            inviter_user_id: 'U-PROMOTER-0001',
            inviter_email: 'promoter@example.com',
            invitee_user_id: 'U-20260711-0233',
            invitee_email: 'first-invitee@example.com',
            bound_at: '2026-11-20T10:00:00+00:00',
            first_paid_at: null,
            is_effective: 0,
            state: 'unpaid',
            state_label: '未付费',
        },
        {
            id: 'INV-TWO',
            inviter_user_id: 'U-PROMOTER-0002',
            inviter_email: '',
            invitee_user_id: 'U-20260711-0299',
            invitee_email: '',
            bound_at: '2026-11-21T10:00:00+00:00',
            first_paid_at: null,
            is_effective: 0,
            state: 'unpaid',
            state_label: '未付费',
        },
    ],
    total: 2,
    page: 1,
    page_size: 20,
    pages: 1,
    summary: { effective: 0, trial: 0, unpaid: 2, total: 2 },
    viewer: { email: 'ops@example.com' },
}

type Node = { type: unknown; props: Record<string, unknown> }

const isNode = (value: unknown): value is Node =>
    typeof value === 'object' && value !== null && '$$typeof' in value && 'props' in value

function walk(node: unknown, out: Node[] = []): Node[] {
    if (Array.isArray(node)) {
        node.forEach((item) => walk(item, out))
        return out
    }
    if (!isNode(node)) return out
    out.push(node)
    Object.values(node.props).forEach((value) => walk(value, out))
    return out
}

const named = (harness: ReturnType<typeof createRenderHarness>, name: string) =>
    walk(harness.tree()).filter((el) => typeof el.type === 'function' && (el.type as { name?: string }).name === name)

const cell = (column: { render: (row: unknown) => unknown }, row: unknown) =>
    renderToStaticMarkup(column.render(row) as JSX.Element)

const settle = async (harness: ReturnType<typeof createRenderHarness>) => {
    for (let turn = 0; turn < 40; turn += 1) {
        await Promise.resolve()
        if (harness.dirty()) harness.round()
    }
}

/** 真把页面挂起来：hooks 换成受控渲染器，接口用 fetch 桩喂一屏数据，CSV 下载只记参数不落盘。 */
async function mountInvites() {
    vi.resetModules()
    const harness = createRenderHarness()
    csvSpy.downloadCsv.mockClear()
    vi.doMock('react', async (importOriginal) => ({
        ...withHarnessHooks(await importOriginal<typeof import('react')>(), harness),
    }))
    vi.doMock('react-router-dom', () => ({ Link: () => null, useNavigate: () => vi.fn() }))
    vi.doMock('@/services/adminCsv', () => ({ downloadCsv: csvSpy.downloadCsv }))
    const fetchStub = vi.fn(async () => okJson(INVITES))
    vi.stubGlobal('fetch', fetchStub)

    const { default: AdminInvites } = await import('@/pages/admin/Invites')
    harness.mount(() => (AdminInvites as unknown as () => unknown)())
    harness.round()
    await settle(harness)
    return { harness, fetchStub }
}

afterEach(() => {
    vi.doUnmock('react')
    vi.doUnmock('react-router-dom')
    vi.doUnmock('@/services/adminCsv')
    vi.unstubAllGlobals()
})

describe('邀请关系页 · 被推广人按邮箱显示', () => {
    it('第二列表头是被推广人邮箱，单元格给邮箱；邮箱为空只渲染「—」', async () => {
        const { harness } = await mountInvites()
        const table = named(harness, 'DataTable')[0]
        const columns = table.props.columns as Array<{ title: string; render: (row: unknown) => unknown }>
        const rows = table.props.rows as unknown[]

        expect(columns.map((column) => column.title)).toEqual(['推广人', '被推广人邮箱', '绑定时间', '首付时间', '是否有效'])
        expect(cell(columns[1], rows[0])).toBe('first-invitee@example.com')
        expect(cell(columns[1], rows[1])).toBe('—')
    })

    it('列表与筛选里都不出现被推广人的 user_id（title、placeholder 一并算）', async () => {
        const { harness } = await mountInvites()
        const table = named(harness, 'DataTable')[0]
        const columns = table.props.columns as Array<{ title: string; render: (row: unknown) => unknown }>
        const rows = table.props.rows as unknown[]
        const panel = named(harness, 'FilterPanel')[0]
        const fields = panel.props.fields as Array<{ key: string; label: string; placeholder?: string }>

        const onScreen = columns
            .map((column) => column.title + rows.map((row) => cell(column, row)).join(''))
            .join('') + fields.map((field) => field.label + (field.placeholder || '')).join('')

        expect(onScreen).not.toContain('U-20260711-0233')
        expect(onScreen).not.toContain('U-20260711-0299')
        expect(onScreen).not.toMatch(/U-\d{8}-\d{4}/)
        expect(onScreen).not.toContain('被推广人 ID')
    })

    it('搜索框的 label 与 placeholder 都是邮箱口径，查询按邮箱下发', async () => {
        const { harness, fetchStub } = await mountInvites()
        const field = () =>
            (named(harness, 'FilterPanel')[0].props.fields as Array<{ key: string; label: string; placeholder?: string }>).find(
                (item) => item.key === 'invitee'
            )!

        expect(field().label).toContain('邮箱')
        expect(field().label).not.toContain('ID')
        expect(field().placeholder).toContain('@')
        expect(field().placeholder).not.toMatch(/^U-/)

        named(harness, 'FilterPanel')[0].props.patch('invitee', 'first-invitee@example.com')
        harness.round()
        ;(named(harness, 'FilterPanel')[0].props.onSearch as () => void)()
        harness.round()
        await settle(harness)

        const urls = fetchStub.mock.calls.map(([input]) => String(input))
        expect(urls.some((url) => url.includes('invitee_user_id=first-invitee%40example.com'))).toBe(true)
    })

    it('CSV 第 2 列是邮箱、仍是 5 列；推广人一列逐字保持原口径', async () => {
        const { harness } = await mountInvites()
        const exportButton = named(harness, 'ExportCsvButton')[0]

        ;(exportButton.props.onExport as () => void)()
        harness.round()
        await settle(harness)

        expect(csvSpy.downloadCsv).toHaveBeenCalledTimes(1)
        const [filename, header, rows] = csvSpy.downloadCsv.mock.calls[0] as [string, string[], unknown[][]]
        expect(String(filename)).toMatch(/^invites-\d{4}-\d{2}-\d{2}\.csv$/)
        expect(header).toEqual(['推广人', '被推广人邮箱', '绑定时间', '首付时间', '是否有效'])
        expect(header).toHaveLength(5)
        expect(rows[0]).toHaveLength(5)
        expect(rows[0][1]).toBe('first-invitee@example.com')
        // 邮箱取不到：导出同样只给「—」，不回退 ID。
        expect(rows[1][1]).toBe('—')
        expect(rows[0][0]).toBe('promoter@example.com')
        // 推广人既有回退口径不动：邮箱为空时仍按 user_id 显示与导出。
        expect(rows[1][0]).toBe('U-PROMOTER-0002')
    })

    it('推广人一列显示与改动前一致：有邮箱给邮箱，没邮箱回退 user_id', async () => {
        const { harness } = await mountInvites()
        const table = named(harness, 'DataTable')[0]
        const columns = table.props.columns as Array<{ title: string; render: (row: unknown) => unknown }>
        const rows = table.props.rows as unknown[]

        expect(cell(columns[0], rows[0])).toBe('promoter@example.com')
        expect(cell(columns[0], rows[1])).toBe('U-PROMOTER-0002')
    })
})
