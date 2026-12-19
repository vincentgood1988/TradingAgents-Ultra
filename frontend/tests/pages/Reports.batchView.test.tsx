import { readFileSync } from 'node:fs'

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { createRenderHarness, withHarnessHooks } from '../test/renderHarness'

const REPORTS_SOURCE = readFileSync(new URL('../../src/pages/Reports.tsx', import.meta.url), 'utf8')

describe('分析报告的批量视图', () => {
    it('不再摆一排恒为 -- 的指标卡', () => {
        for (const label of ['总记录数', '分析股票总数', '成功分析', '成功率', '平均耗时']) {
            expect(REPORTS_SOURCE).not.toContain(label)
        }
        expect(REPORTS_SOURCE).not.toContain('const records: BatchRecord[] = []')
    })

    it('改成明确的空态，并指向提交后的进度窗口', () => {
        expect(REPORTS_SOURCE).toContain('批量分析结果可在提交后弹出的进度窗口查看')
        expect(REPORTS_SOURCE).toContain('暂无批量分析记录')
    })

    it('没有数据支撑的查看结果按钮一起删掉', () => {
        expect(REPORTS_SOURCE).not.toContain('查看结果')
        expect(REPORTS_SOURCE).not.toContain('records.map')
    })

    it('入口暂时隐藏，但 BatchView 组件与分支原样保留', () => {
        expect(REPORTS_SOURCE).toContain('const SHOW_BATCH_ENTRY = false')
        expect(REPORTS_SOURCE).toContain('SHOW_BATCH_ENTRY &&')
        expect(REPORTS_SOURCE).toContain('function BatchView')
        expect(REPORTS_SOURCE).toContain('<BatchView')
        expect(REPORTS_SOURCE).toContain('暂无批量分析记录')
    })
})


/**
 * 删除确认弹窗：取消只关弹窗、不发请求；确定后才调 deleteReport；连点只发一次。
 * 这不是字符串断言——真的把 Reports 挂起来，点的是渲染树上的按钮。
 */
const RENDER = createRenderHarness()

vi.mock('react', async (importOriginal) => ({
    ...withHarnessHooks(await importOriginal<typeof import('react')>(), RENDER),
}))

const apiMock = vi.hoisted(() => ({
    getReports: vi.fn(),
    getReport: vi.fn(),
    deleteReport: vi.fn(),
}))

vi.mock('@/services/api', () => ({ api: apiMock }))

vi.mock('react-router-dom', () => ({
    useNavigate: () => () => {},
    useSearchParams: () => [new URLSearchParams(), () => {}],
}))

const globals = globalThis as unknown as Record<string, unknown>
globals.window = {
    setInterval: () => 1,
    clearInterval: () => {},
    setTimeout: () => 1,
    clearTimeout: () => {},
}
globals.alert = () => {}

const { default: Reports } = await import('@/pages/Reports')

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

function textOf(node: unknown): string {
    if (typeof node === 'string') return node
    if (typeof node === 'number') return String(node)
    if (Array.isArray(node)) return node.map(textOf).join('')
    if (isEl(node)) return textOf(node.props.children)
    return ''
}

const REPORT = {
    id: 'r1',
    name: '贵州茅台',
    symbol: '600519.SH',
    trade_date: '2026-11-21',
    status: 'completed',
    decision: 'BUY',
    confidence: 80,
    target_price: 1800,
    stop_loss_price: 1500,
    created_at: '2026-11-21T10:00:00Z',
}

const settle = async (turns = 40) => {
    for (let turn = 0; turn < turns; turn += 1) {
        await Promise.resolve()
        RENDER.round()
    }
}

const deleteButton = () => {
    const found = collect(RENDER.tree()).filter(
        el => el.type === 'button' && el.props['aria-label'] === '删除',
    )
    expect(found, '找不到报告行上的删除按钮').toHaveLength(1)
    return found[0]
}

const openDeleteModal = () => collect(RENDER.tree()).find(
    el => el.props.open === true && el.props.title === '删除报告',
)

const footerButton = (modal: El, label: string) => {
    const found = collect(modal.props.footer).filter(
        el => el.type === 'button' && textOf(el.props.children).trim() === label,
    )
    expect(found, `弹窗里找不到「${label}」`).toHaveLength(1)
    return found[0]
}

describe('分析报告 · 删除确认弹窗', () => {
    beforeEach(() => {
        RENDER.reset()
        apiMock.getReports.mockReset()
        apiMock.getReport.mockReset()
        apiMock.deleteReport.mockReset()
        apiMock.getReports.mockResolvedValue({ reports: [REPORT], total: 1 })
        apiMock.deleteReport.mockResolvedValue({ message: 'ok' })
    })

    afterEach(() => {
        RENDER.reset()
    })

    it('点取消只关闭弹窗，不发删除请求；点确定才发，且连点只发一次', async () => {
        RENDER.mount(() => (Reports as unknown as (props: Record<string, unknown>) => unknown)({}))
        RENDER.round()
        await settle()

        ;(deleteButton().props.onClick as (e: unknown) => void)({ stopPropagation: () => {} })
        RENDER.round()

        const first = openDeleteModal()
        expect(first, '点了删除后应打开站内弹窗').toBeTruthy()
        expect(textOf(first!.props.children)).toBe('确定要删除这份报告吗？')

        ;(footerButton(first!, '取消').props.onClick as () => void)()
        RENDER.round()

        expect(openDeleteModal(), '取消后弹窗应关闭').toBeUndefined()
        expect(apiMock.deleteReport, '取消不得发删除请求').not.toHaveBeenCalled()

        ;(deleteButton().props.onClick as (e: unknown) => void)({ stopPropagation: () => {} })
        RENDER.round()

        const second = openDeleteModal()
        expect(second).toBeTruthy()
        const confirm = footerButton(second!, '确定').props.onClick as () => void
        confirm()
        confirm()
        await settle()

        expect(apiMock.deleteReport).toHaveBeenCalledTimes(1)
        expect(apiMock.deleteReport).toHaveBeenCalledWith('r1')
        expect(openDeleteModal(), '请求结束后弹窗应关闭').toBeUndefined()
    })
})
