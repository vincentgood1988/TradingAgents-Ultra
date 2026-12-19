import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { createRenderHarness, withHarnessHooks } from '../../test/renderHarness'

/**
 * 盯盘中心没有 jsdom：用受控 hooks 把页面真的挂起来，靠「渲染 → 置脏 → 再渲染」的回合循环驱动状态。
 * 每行的删除按钮、点击后打到哪个端点、失败后上屏的提示，都是从真实渲染出来的元素树上读的。
 */
const RENDER = createRenderHarness()

vi.mock('react', async (importOriginal) => withHarnessHooks(await importOriginal<typeof import('react')>(), RENDER))

const { default: Monitor } = await import('@/pages/fusion/Monitor')
const { default: Btn } = await import('@/components/ui/Btn')
const { default: EmptyState } = await import('@/components/ui/EmptyState')
const { Trash2 } = await import('lucide-react')
const fusion = await import('@/services/fusionApi')
const { planWatchRemoval } = await import('@/pages/fusion/monitorWatch')

const SETTINGS = {
    change_up: 3,
    change_down: 3,
    cross_up: null,
    cross_down: null,
    volume_ratio: 1.5,
    turnover_rate: 2,
    combine: 'and',
    cooldown_minutes: 30,
    switches: {},
}

/** 库里真有一行的标的：可以物理删除。 */
const PERSISTED = {
    id: 11,
    symbol: '600519',
    entry_low: null,
    entry_high: null,
    take_profit: null,
    stop_loss: null,
    enabled: true,
    auto_execute: false,
    position_size_pct: 20,
    conditions: SETTINGS,
    condition_text: '涨跌幅 ≥ 3%',
    persisted: true,
}

/**
 * 底座自选股派生出来的兜底标的：库里没有行，页面上不该有删除入口。
 * 各字段刻意都不取后端默认值（默认 entry/止盈止损为 null、仓位 20、auto_execute false、条件见 DEFAULT_WATCH），
 * 这样「列表照后端返回原样渲染」一旦被改，断言立刻看得见。
 */
const DERIVED_CONDITIONS = {
    change_up: 5,
    change_down: 4.5,
    cross_up: 15.6,
    cross_down: 14.2,
    volume_ratio: 2.5,
    turnover_rate: 3.5,
    combine: 'and',
    cooldown_minutes: 45,
    switches: { entry_range: true, take_profit: false },
}

const DERIVED = {
    symbol: '000001',
    entry_low: 15.2,
    entry_high: 16.8,
    take_profit: 18.5,
    stop_loss: 14.1,
    enabled: true,
    auto_execute: true,
    position_size_pct: 33,
    conditions: DERIVED_CONDITIONS,
    condition_text: '涨跌幅 ≥ 5% ｜ 进场区间',
    persisted: false,
}

const BODY = { events: [], watches: [PERSISTED, DERIVED], auto_execute: false, count: 0 }

type El = { type: unknown; props: Record<string, unknown> }

const isEl = (value: unknown): value is El =>
    typeof value === 'object' && value !== null && '$$typeof' in value && 'props' in value

function textOf(node: unknown): string {
    if (typeof node === 'string') return node
    if (typeof node === 'number') return String(node)
    if (Array.isArray(node)) return node.map(textOf).join('')
    if (isEl(node)) return textOf(node.props.children)
    return ''
}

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

const childrenOf = (el: El): El[] => {
    const raw = el.props.children
    if (Array.isArray(raw)) return raw.filter(isEl)
    return isEl(raw) ? [raw] : []
}

const isDataRow = (el: El) => el.type === 'tr' && childrenOf(el).some(cell => cell.type === 'td')

const rows = () => collect(RENDER.tree()).filter(isDataRow)

const rowOf = (symbol: string): El => {
    const found = rows().filter(row => textOf(childrenOf(row)[0]).trim() === symbol)
    expect(found, `列表里找不到标的 ${symbol} 的行`).toHaveLength(1)
    return found[0]
}

/** 操作列：第 7 个单元格（0 基下标 6）。 */
const actionCellOf = (symbol: string) => childrenOf(rowOf(symbol))[6]

const deleteButtonOf = (symbol: string): El => {
    const found = collect(actionCellOf(symbol)).filter(
        el => el.type === Btn && String(el.props['aria-label'] ?? '') === `移除 ${symbol} 监控`,
    )
    expect(found, `标的 ${symbol} 的行里找不到删除按钮`).toHaveLength(1)
    return found[0]
}

const conditionButtonOf = (symbol: string): El => {
    const found = collect(actionCellOf(symbol)).filter(
        el => el.type === Btn && textOf(el.props.children).trim() === '条件',
    )
    expect(found, `标的 ${symbol} 的行里找不到条件按钮`).toHaveLength(1)
    return found[0]
}

const errorNotice = (): El | null =>
    collect(RENDER.tree()).filter(el => el.type === EmptyState && el.props.state === 'error')[0] ?? null

type Call = { url: string; init?: RequestInit }

const isGet = (call: Call) => !call.init?.method || call.init.method === 'GET'
const gets = () => calls.filter(isGet)
const writes = () => calls.filter(call => !isGet(call))

let calls: Call[] = []
let failDelete: Error | null = null
let failPost: Error | null = null
/** 写请求之后后端再返回的清单：模拟删除落库后 effective_watches 不再带这个标的。 */
let watchesAfterWrite: unknown[] | null = null
let writesSeen = 0

async function settle() {
    for (let turn = 0; turn < 20; turn += 1) {
        await Promise.resolve()
        if (RENDER.dirty()) RENDER.round()
    }
}

async function mountLoaded() {
    RENDER.mount(Monitor as unknown as () => unknown)
    RENDER.round()
    await settle()
}

async function clickDelete(symbol: string) {
    ;(deleteButtonOf(symbol).props.onClick as () => void)()
    RENDER.round()
    await settle()
}

describe('盯盘中心监控标的列表的删除按钮', () => {
    beforeEach(() => {
        vi.restoreAllMocks()
        vi.spyOn(console, 'error').mockImplementation(() => {})
        calls = []
        failDelete = null
        failPost = null
        watchesAfterWrite = null
        writesSeen = 0
        vi.spyOn(fusion, 'callFusionApi').mockImplementation(((url: string, init?: RequestInit) => {
            calls.push({ url, init })
            if (init?.method === 'DELETE') {
                if (failDelete) return Promise.reject(failDelete)
                writesSeen += 1
                return Promise.resolve({ status: 'success' })
            }
            if (init?.method === 'POST') {
                if (failPost) return Promise.reject(failPost)
                writesSeen += 1
                return Promise.resolve({ status: 'success' })
            }
            const watches = writesSeen > 0 && watchesAfterWrite ? watchesAfterWrite : BODY.watches
            return Promise.resolve(structuredClone({ ...BODY, watches }))
        }) as never)
    })

    afterEach(() => {
        RENDER.reset()
        vi.restoreAllMocks()
    })

    it('持久化行渲染删除按钮：图标在按钮里、aria-label 带本行 symbol', async () => {
        await mountLoaded()

        expect(rows()).toHaveLength(2)
        const button = deleteButtonOf(PERSISTED.symbol)
        expect(button.props['aria-label']).toBe(`移除 ${PERSISTED.symbol} 监控`)
        expect(collect(button.props.children).filter(el => el.type === Trash2)).toHaveLength(1)
    })

    it('派生行不渲染删除按钮：它的操作列只剩「条件」一个入口', async () => {
        await mountLoaded()

        const deleteButtons = collect(RENDER.tree()).filter(
            el => el.type === Btn && String(el.props['aria-label'] ?? '').includes('监控'),
        )
        expect(deleteButtons, '整页只该有持久化行那一个删除按钮').toHaveLength(1)
        expect(deleteButtons[0].props['aria-label']).toBe(`移除 ${PERSISTED.symbol} 监控`)

        const inside = collect(actionCellOf(DERIVED.symbol)).filter(el => el.type === Btn)
        expect(inside).toHaveLength(1)
        expect(inside[0]).toBe(conditionButtonOf(DERIVED.symbol))
        expect(writes(), '派生行点不出写请求').toHaveLength(0)
    })

    it('条件与删除两个按钮在同一容器里水平排列，不换行', async () => {
        await mountLoaded()

        for (const symbol of [PERSISTED.symbol, DERIVED.symbol]) {
            const wrappers = childrenOf(actionCellOf(symbol))
            expect(wrappers, `标的 ${symbol} 的操作列应当只有一个容器`).toHaveLength(1)
            const wrapper = wrappers[0]
            expect(wrapper.type).toBe('div')

            const style = wrapper.props.style as Record<string, unknown>
            expect(style.display).toBe('inline-flex')
            expect(style.alignItems).toBe('center')
            expect(style.flexWrap).toBe('nowrap')
            expect(style.gap).toBe(8)

            const inside = childrenOf(wrapper).filter(el => el.type === Btn)
            expect(inside[0]).toBe(conditionButtonOf(symbol))
            if (symbol === PERSISTED.symbol) {
                expect(inside).toHaveLength(2)
                expect(inside[1]).toBe(deleteButtonOf(symbol))
            } else {
                expect(inside, '派生行没有删除按钮').toHaveLength(1)
            }
        }
    })

    it('持久化标的点删除：DELETE /v1/fusion/monitor/watch/{id}，成功后重新拉列表', async () => {
        await mountLoaded()
        expect(gets()).toHaveLength(1)

        await clickDelete(PERSISTED.symbol)

        const sent = writes()
        expect(sent).toHaveLength(1)
        expect(sent[0].url).toBe(`/v1/fusion/monitor/watch/${PERSISTED.id}`)
        expect(sent[0].init?.method).toBe('DELETE')
        expect(gets()).toHaveLength(2)
        expect(errorNotice()).toBeNull()
    })

    it('派生行的删除路径直接拒绝：不发任何写请求，理由写明库里没有配置可删', async () => {
        await mountLoaded()

        const plan = planWatchRemoval(DERIVED)
        expect(plan.kind).toBe('refuse')
        if (plan.kind === 'refuse') {
            expect(plan.message).toContain(DERIVED.symbol)
            expect(plan.message).toContain('库里没有配置可删')
        }
        expect(writes()).toHaveLength(0)
    })

    it('行里没有 id 的同样拒绝：不拿 symbol 拼一条停止监控的写请求', async () => {
        await mountLoaded()

        const plan = planWatchRemoval({ ...PERSISTED, id: undefined })
        expect(plan.kind).toBe('refuse')

        const kept = planWatchRemoval(PERSISTED)
        expect(kept).toEqual({ kind: 'delete', id: PERSISTED.id })
        expect(writes()).toHaveLength(0)
    })

    it('持久化标的删除失败：error 文案指明是移除失败，该行留在列表里', async () => {
        await mountLoaded()
        failDelete = new Error('接口 500')

        await clickDelete(PERSISTED.symbol)

        const notice = errorNotice()
        expect(notice, '删除失败后没有可见的错误提示').not.toBeNull()
        expect(String(notice?.props.description)).toContain(`移除 ${PERSISTED.symbol} 监控失败`)
        expect(String(notice?.props.description)).not.toContain('停止监控')
        expect(rows()).toHaveLength(2)
        expect(gets()).toHaveLength(1)
    })

    it('删除持久化标的成功后按后端返回重绘：该行从列表消失', async () => {
        watchesAfterWrite = [DERIVED]
        await mountLoaded()
        expect(rows()).toHaveLength(2)

        await clickDelete(PERSISTED.symbol)

        expect(rows()).toHaveLength(1)
        expect(textOf(childrenOf(rows()[0])[0]).trim()).toBe(DERIVED.symbol)
        expect(textOf(RENDER.tree())).toContain('监控标的 1')
        expect(gets()).toHaveLength(2)
        expect(errorNotice()).toBeNull()
    })
})
