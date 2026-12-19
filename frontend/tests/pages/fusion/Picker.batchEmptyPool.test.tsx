import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { createRenderHarness, withHarnessHooks } from '../../test/renderHarness'

/**
 * 候选池空着的时候，页面上不许同时出现两条互斥的文案。
 *
 * 前端测试环境没有 jsdom：用受控 hooks 把选股页真的挂起来跑，按钮的 disabled、点下去上屏的提示、
 * 空态文案都是从渲染出来的元素树上读的，不读源码字符串。
 */
const RENDER = createRenderHarness()

vi.mock('react', async (importOriginal) => {
    const actual = await importOriginal<typeof import('react')>()
    return {
        ...withHarnessHooks(actual, RENDER),
        // 受控 harness 不接管 useRef：这里按 useMemo 的稳定身份补齐，语义与真 React 的 ref 一致
        useRef: (initial: unknown) => RENDER.hooks.useMemo(() => ({ current: initial }), []) as { current: unknown },
    }
})

const { default: Picker } = await import('@/pages/fusion/Picker')
const { default: Btn } = await import('@/components/ui/Btn')
const { default: EmptyState } = await import('@/components/ui/EmptyState')
const fusion = await import('@/services/fusionApi')
const prefsCache = await import('@/hooks/useFusionPrefs')

/** 空池时空态自己承担引导：这句话与「先勾选候选标的」是两条互相打脸的文案。 */
const EMPTY_STATE_TEXT = '今日尚未选股'
/** 批量分析在没勾选时给的提示。 */
const NO_SELECTION_TEXT = '先勾选候选标的再发起批量分析'
/** 429 那条路径的原文由后端下发，这里只验证它还在同一个提示位出现。 */
const QUOTA_TEXT = '今日分析次数已用完（5/5），明日 00:00 重置；配置自己的模型 Key 可解除限制'

const STRATEGIES = [
    { strategy_id: 'main_force', name: '主力选股', query_template: '', query_preview: '', default_top_n: 100 },
]

const ITEM = { symbol: '600519', name: '贵州茅台', score: 8.6, match_reason: '主力净流入', source: 'wencai' }

const PREFS = [
    { key: 'FUSION_ENABLE_PICKER', operator_enabled: true, user_enabled: true, effective: true },
    { key: 'FUSION_ENABLE_BATCH', operator_enabled: true, user_enabled: true, effective: true },
]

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

/** 整棵元素树的可见文本：空态的标题/说明是 props 不是 children，也要算进「屏幕上有什么」。 */
function pageText(): string {
    const parts = [textOf(RENDER.tree())]
    collect(RENDER.tree()).forEach(el => {
        for (const prop of ['title', 'description'] as const) {
            const value = el.props[prop]
            if (typeof value === 'string') parts.push(value)
        }
    })
    return parts.join(' ')
}

const batchButton = (): El => {
    const found = collect(RENDER.tree()).filter(
        el => el.type === Btn && textOf(el.props.children).trim() === '批量分析',
    )
    expect(found, '候选池卡片里找不到「批量分析」按钮').toHaveLength(1)
    return found[0]
}

/** 候选池那张卡的空态：按标题认（`今日尚未选股`），不按类型认。 */
const poolEmptyState = (): El | null =>
    collect(RENDER.tree()).filter(
        el => el.type === EmptyState && String(el.props.title ?? '').includes(EMPTY_STATE_TEXT),
    )[0] ?? null

type Call = { url: string; init?: RequestInit }

let calls: Call[] = []
let poolItems: unknown[] = []
let batchFailure: Error | null = null

async function settle() {
    for (let turn = 0; turn < 20; turn += 1) {
        await Promise.resolve()
        if (RENDER.dirty()) RENDER.round()
    }
}

async function mountPicker() {
    RENDER.mount(Picker as unknown as () => unknown)
    RENDER.round()
    await settle()
}

async function click(el: El) {
    ;(el.props.onClick as () => void)()
    RENDER.round()
    await settle()
}

/** 按真浏览器的口径点一次：disabled 的元素收不到 click，事件根本不会派发。 */
async function press(el: El) {
    if (el.props.disabled === true) return
    await click(el)
}

describe('选股中心在候选池为空时的批量分析入口', () => {
    beforeEach(() => {
        vi.restoreAllMocks()
        vi.spyOn(console, 'error').mockImplementation(() => {})
        calls = []
        poolItems = []
        batchFailure = null
        prefsCache.resetFusionPrefs()
        RENDER.reset()
        vi.spyOn(fusion, 'callFusionApi').mockImplementation(((url: string, init?: RequestInit) => {
            calls.push({ url, init })
            if (url.startsWith('/v1/fusion/prefs')) return Promise.resolve(PREFS)
            if (url.startsWith('/v1/fusion/picker/strategies')) return Promise.resolve({ strategies: STRATEGIES })
            if (url.startsWith('/v1/fusion/picker/pool')) return Promise.resolve({ items: poolItems, latest_run: null })
            if (url.startsWith('/v1/fusion/batch/analyze')) {
                if (batchFailure) return Promise.reject(batchFailure)
                return Promise.resolve({ batch_job_id: 'batch-1', total: poolItems.length })
            }
            return Promise.reject(new Error(`用例没有为 ${url} 准备桩数据`))
        }) as never)
    })

    afterEach(() => {
        RENDER.reset()
        prefsCache.resetFusionPrefs()
    })

    it('空池时「批量分析」不可点，页面上只有空态那条引导', async () => {
        await mountPicker()

        expect(poolEmptyState(), '空池时应当渲染候选池空态').not.toBeNull()
        expect(batchButton().props.disabled).toBe(true)
        expect(pageText()).toContain(EMPTY_STATE_TEXT)
        expect(pageText()).not.toContain(NO_SELECTION_TEXT)
    })

    it('空池时点「批量分析」，两条互斥文案不会同屏', async () => {
        await mountPicker()
        await press(batchButton())

        const text = pageText()
        expect(text, `同屏文案：${text}`).toContain(EMPTY_STATE_TEXT)
        expect(text, `同屏文案：${text}`).not.toContain(NO_SELECTION_TEXT)
        // 没勾选就不许真的发批量分析请求
        expect(calls.filter(call => call.url.startsWith('/v1/fusion/batch/analyze'))).toHaveLength(0)
    })

    it('有候选但没勾选时按钮可点，提示只出现在候选列表这张卡里', async () => {
        poolItems = [ITEM]
        await mountPicker()

        expect(poolEmptyState()).toBeNull()
        expect(batchButton().props.disabled).toBe(false)
        await click(batchButton())

        expect(pageText()).toContain(NO_SELECTION_TEXT)
        expect(pageText()).not.toContain(EMPTY_STATE_TEXT)
        // 没勾选就不许真的发批量分析请求
        expect(calls.filter(call => call.url.startsWith('/v1/fusion/batch/analyze'))).toHaveLength(0)
    })

    it('429 那条路径不变：提交失败原文照旧贴在这张卡里', async () => {
        poolItems = [ITEM]
        await mountPicker()
        batchFailure = new Error(QUOTA_TEXT)

        const checkbox = collect(RENDER.tree()).filter(
            el => el.type === 'input' && String(el.props['aria-label'] ?? '').includes('全选'),
        )[0]
        expect(checkbox, '候选列表里找不到全选框').toBeTruthy()
        ;(checkbox.props.onChange as () => void)()
        RENDER.round()
        await settle()

        await click(batchButton())

        expect(pageText()).toContain(QUOTA_TEXT)
        expect(poolEmptyState()).toBeNull()
    })
})
