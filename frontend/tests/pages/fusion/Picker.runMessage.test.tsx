import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { createRenderHarness, withHarnessHooks } from '../../test/renderHarness'

/**
 * 选股结果提示：成功时只给命中数与取数通道，失败时直接展示后端错误原文。
 * 受控 hooks 把页面真的挂起来跑，文案从渲染出来的元素树上读，不读源码字符串。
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
const fusion = await import('@/services/fusionApi')
const prefsCache = await import('@/hooks/useFusionPrefs')

const STRATEGIES = [
    { strategy_id: 'main_force', name: '主力选股', query_template: '', query_preview: '', default_top_n: 100 },
]

const PREFS = [
    { key: 'FUSION_ENABLE_PICKER', operator_enabled: true, user_enabled: true, effective: true },
    { key: 'FUSION_ENABLE_BATCH', operator_enabled: true, user_enabled: true, effective: true },
]

const ITEM = { symbol: '600519', name: '贵州茅台', score: 8.6, match_reason: '主力净流入', source: 'akshare' }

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

async function settle() {
    for (let turn = 0; turn < 20; turn += 1) {
        await Promise.resolve()
        if (RENDER.dirty()) RENDER.round()
    }
}

const runButton = (): El => {
    const found = collect(RENDER.tree()).filter(
        el => el.type === Btn && textOf(el.props.children).trim() === '开始选股',
    )
    expect(found, '选股条件卡片里找不到「开始选股」按钮').toHaveLength(1)
    return found[0]
}

async function mountAndRun(runResult: () => Promise<unknown>) {
    vi.spyOn(fusion, 'callFusionApi').mockImplementation(((url: string) => {
        if (url.startsWith('/v1/fusion/prefs')) return Promise.resolve(PREFS)
        if (url.startsWith('/v1/fusion/picker/strategies')) return Promise.resolve({ strategies: STRATEGIES })
        if (url.startsWith('/v1/fusion/picker/pool')) return Promise.resolve({ items: [], latest_run: null })
        if (url.startsWith('/v1/fusion/picker/run')) return runResult()
        return Promise.reject(new Error(`用例没有为 ${url} 准备桩数据`))
    }) as never)
    RENDER.mount(Picker as unknown as () => unknown)
    RENDER.round()
    await settle()
    const button = runButton()
    ;(button.props.onClick as () => void)()
    RENDER.round()
    await settle()
}

describe('选股中心的结果提示', () => {
    beforeEach(() => {
        vi.restoreAllMocks()
        vi.spyOn(console, 'error').mockImplementation(() => {})
        prefsCache.resetFusionPrefs()
        RENDER.reset()
    })

    afterEach(() => {
        RENDER.reset()
        prefsCache.resetFusionPrefs()
        vi.restoreAllMocks()
    })

    it('命中时只显示命中数与取数通道，不出现降级字样', async () => {
        await mountAndRun(() => Promise.resolve({ count: 1, source: 'akshare', items: [ITEM], parsed: { badges: [] } }))

        const text = pageText()
        expect(text).toContain('命中 1 只 · 取数通道 akshare')
        expect(text).not.toContain('降级')
    })

    it('失败时展示后端错误原文，不出现降级字样', async () => {
        const detail = '取数失败：所有取数源均失败，本次没有可用的数据'
        await mountAndRun(() => Promise.reject(new Error(detail)))

        const text = pageText()
        expect(text).toContain(detail)
        expect(text).not.toContain('降级')
    })
})
