import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { createRenderHarness, withHarnessHooks } from '../../test/renderHarness'

/**
 * 宏观周期页没有 jsdom：用受控 hooks 把页面真的挂起来，靠「渲染 → 置脏 → 再渲染」的回合循环驱动状态。
 * 这样按钮的转圈态、disabled 态都是从真实渲染出来的元素树上读的，不是读源码字符串。
 *
 * 「统计局数据直连」卡已迁到运营端（V4-16），用户端只剩页头这一个「手动同步」入口。
 */
const RENDER = createRenderHarness()

vi.mock('react', async (importOriginal) => withHarnessHooks(await importOriginal<typeof import('react')>(), RENDER))

const { default: Macro } = await import('@/pages/fusion/Macro')
const { default: Btn } = await import('@/components/ui/Btn')
const { RefreshCw } = await import('lucide-react')
const fusion = await import('@/services/fusionApi')

const CYCLE = {
    data_date: '2026-10-31',
    cycle: { quadrant: '', subtitle: '', growth: '', inflation: '', asset: '', position: '', phases: [], conclusion: [] },
    kondratiev: {},
    policy: {},
    indicators: [],
    industry_map: [],
    message: '',
}

const STAT = { data_date: '2026-10-31', indicators: [], message: '' }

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

function button(label: string): El {
    const found = collect(RENDER.tree()).filter(el => el.type === Btn && textOf(el.props.children).includes(label))
    expect(found, `渲染结果里找不到按钮：${label}`).toHaveLength(1)
    return found[0]
}

function icon(label: string): El {
    const found = collect(button(label).props.children).filter(el => el.type === RefreshCw)
    expect(found, `按钮「${label}」的图标不是单个 RefreshCw`).toHaveLength(1)
    return found[0]
}

const spinning = (label: string) => icon(label).props.className === 'animate-spin'
const disabledOf = (label: string) => button(label).props.disabled

const TOP_BUTTON = '手动同步'

function deferred() {
    let resolve!: (value: unknown) => void
    let reject!: (reason: unknown) => void
    const promise = new Promise<unknown>((res, rej) => {
        resolve = res
        reject = rej
    })
    return { promise, resolve, reject }
}

let pending: ReturnType<typeof deferred>

async function settle() {
    for (let turn = 0; turn < 20; turn += 1) {
        await Promise.resolve()
        if (RENDER.dirty()) RENDER.round()
    }
}

async function mountLoaded() {
    RENDER.mount(Macro as unknown as () => unknown)
    RENDER.round()
    for (const timer of RENDER.timers) timer.fn()
    await settle()
}

describe('宏观周期页「手动同步」的 loading 表现', () => {
    beforeEach(async () => {
        vi.restoreAllMocks()
        vi.spyOn(console, 'error').mockImplementation(() => {})
        pending = deferred()
        vi.stubGlobal('window', {
            location: { search: '' },
            setTimeout: (fn: () => void) => {
                RENDER.timers.push({ fn })
                return RENDER.timers.length
            },
            clearTimeout: () => {},
        })
        vi.spyOn(fusion, 'callFusionApi').mockImplementation(((url: string) => {
            if (url.includes('sync=true')) return pending.promise
            return Promise.resolve(url.includes('/macro/cycle') ? structuredClone(CYCLE) : structuredClone(STAT))
        }) as never)
    })

    afterEach(() => {
        RENDER.reset()
        vi.unstubAllGlobals()
        vi.restoreAllMocks()
    })

    it('空闲时是静态图标，且可点', async () => {
        await mountLoaded()
        expect(spinning(TOP_BUTTON)).toBe(false)
        expect(disabledOf(TOP_BUTTON)).toBe(false)
    })

    it('点「手动同步」立即转圈并禁止重复点击', async () => {
        await mountLoaded()
        expect(spinning(TOP_BUTTON)).toBe(false)

        ;(button(TOP_BUTTON).props.onClick as () => void)()
        RENDER.round()

        expect(spinning(TOP_BUTTON)).toBe(true)
        expect(disabledOf(TOP_BUTTON)).toBe(true)
    })

    it('请求成功后停止转圈、按钮恢复可点', async () => {
        await mountLoaded()

        ;(button(TOP_BUTTON).props.onClick as () => void)()
        RENDER.round()
        expect(spinning(TOP_BUTTON)).toBe(true)

        pending.resolve(structuredClone(STAT))
        await settle()

        expect(spinning(TOP_BUTTON)).toBe(false)
        expect(disabledOf(TOP_BUTTON)).toBe(false)
    })

    it('请求失败后同样停止转圈、按钮恢复可点', async () => {
        await mountLoaded()

        ;(button(TOP_BUTTON).props.onClick as () => void)()
        RENDER.round()
        expect(spinning(TOP_BUTTON)).toBe(true)

        pending.reject(new Error('同步失败：上游超时'))
        await settle()

        expect(spinning(TOP_BUTTON)).toBe(false)
        expect(disabledOf(TOP_BUTTON)).toBe(false)
    })

    it('按钮外观与文案没被牵连', async () => {
        await mountLoaded()
        const top = button(TOP_BUTTON)
        expect(top.props.variant).toBe('secondary')
        expect(top.props.size).toBe('sm')
        expect(textOf(top.props.children).trim()).toBe(TOP_BUTTON)
    })
})
