import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { apiStatus, callFusionApi } from '@/services/fusionApi'
import { createRenderHarness, withHarnessHooks } from '../../test/renderHarness'

import {
    BATCH_DISABLED_NOTICE,
    BATCH_POLL_INTERVAL_MS,
    batchForbiddenKind,
    batchShouldCloseOnSwitchOff,
    batchTerminalCopy,
    batchTerminalKind,
    isBatchTerminal,
    startBatchPolling,
} from '@/components/fusion/batchProgressPolling'
import type { BatchJobSnapshot, BatchTerminalKind } from '@/components/fusion/batchProgressPolling'

function snapshot(overrides: Partial<BatchJobSnapshot> = {}): BatchJobSnapshot {
    return {
        batch_job_id: 'batch-1',
        status: 'running',
        total: 2,
        done: 0,
        success: 0,
        failed: 0,
        error: null,
        result: null,
        symbols: [],
        ...overrides,
    }
}

afterEach(() => {
    vi.useRealTimers()
    vi.restoreAllMocks()
})

/** 造一次接口失败；``detail`` 是服务端那句拒绝原文，不传就模拟「没有业务原因」。 */
async function batchStatusFailure(status: number, detail?: string): Promise<unknown> {
    vi.stubGlobal(
        'fetch',
        async () =>
            new Response(JSON.stringify(detail === undefined ? {} : { detail }), {
                status,
                headers: { 'Content-Type': 'application/json' },
            }),
    )
    try {
        await callFusionApi('/v1/fusion/batch/batch-1')
        return null
    } catch (exc) {
        return exc
    } finally {
        vi.unstubAllGlobals()
    }
}

describe('批次状态失败的状态码识别', () => {
    it('端点返回 404 时错误带状态码，轮询据此判终态「批次已清掉」', async () => {
        const exc = await batchStatusFailure(404, '批次不存在')
        expect(apiStatus(exc)).toBe(404)
        expect(batchTerminalKind(exc)).toBe('expired')
    })

    it('5xx 与无状态码的失败不判终态', async () => {
        expect(batchTerminalKind(await batchStatusFailure(500))).toBeNull()
        expect(batchTerminalKind(new Error('网络中断'))).toBeNull()
    })
})

/**
 * 403 有三种来源，以前被一锅端成「你在本账号关了该功能」，用户看到的原因是错的。
 * 前两条是后端真实原文（运营层闸 / 用户层闸），第三条是令牌失效那一族。
 */
const FORBIDDEN_SOURCES: Array<[string, BatchTerminalKind]> = [
    ['融合模块未启用（FUSION_ENABLE_BATCH=false）', 'operator-off'],
    ['运营端未开启该功能，用户层无法自行打开', 'operator-off'],
    ['你已在本账号关闭该功能', 'disabled'],
    ['身份验证失败或该接口不支持 API Token 访问', 'auth'],
    ['登录状态已失效，请重新登录', 'auth'],
    ['subscription_expired', 'subscription'],
]

// 拼不出归属的 403：没有任何一方被判成原因，只许走中性口径。
const FORBIDDEN_UNCLEAR = ['当前账号没有权限访问这部分内容', '订阅已到期，续费后可继续使用', undefined]

// 服务端还有几句与功能开关无关的话同样以「未开启」收尾（凭据回显、实采开关）。
// `未开启` 单独就能把 403 判成「运营端没开」，而那是终态 —— 用户会看到一句错的死因。
const NOT_OPERATOR_OFF = [
    '凭据回显未开启（FUSION_CREDENTIAL_ECHO=false），开启后才能查看明文',
    '实采开关未开启，未发起外部请求',
]

describe('403 按服务端原文分流', () => {
    it('四类来源各回各自的终态，不再一锅端成「本账号已关闭」', async () => {
        for (const [detail, expected] of FORBIDDEN_SOURCES) {
            const exc = await batchStatusFailure(403, detail)
            expect(apiStatus(exc)).toBe(403)
            expect([detail, batchTerminalKind(exc)]).toEqual([detail, expected])
        }
    })

    it('分不清来源时落 unknown，不许猜成「你自己关了」', async () => {
        for (const detail of FORBIDDEN_UNCLEAR) {
            const exc = await batchStatusFailure(403, detail)
            expect([detail, batchTerminalKind(exc)]).toEqual([detail, 'unknown'])
        }
    })

    it('含「未开启」但不是模块开关的 403 落 unknown：泛词不是运营层关闭的判据', async () => {
        for (const detail of NOT_OPERATOR_OFF) {
            const exc = await batchStatusFailure(403, detail)
            expect(apiStatus(exc)).toBe(403)
            expect([detail, batchTerminalKind(exc)]).toEqual([detail, 'unknown'])
            // 泛词判据一旦回潮，这里会变成 operator-off（终态）—— 死因写成「运营端没给你开」
            expect([detail, batchForbiddenKind(detail)]).not.toEqual([detail, 'operator-off'])
        }
    })

    it('真运营层关闭那句仍判 operator-off：带配置键的完整形态不放松', () => {
        for (const detail of [
            '融合模块未启用（FUSION_ENABLE_BATCH=false）',
            '融合模块未启用(FUSION_ENABLE_SECTOR=false)',
            '运营端未开启该功能，用户层无法自行打开',
        ]) {
            expect([detail, batchForbiddenKind(detail)]).toEqual([detail, 'operator-off'])
        }
    })

    it('令牌失效也可能是 401：同一族终态，落到 auth 而不是「重试中」', async () => {
        const exc = await batchStatusFailure(401)
        expect(apiStatus(exc)).toBe(401)
        expect(batchTerminalKind(exc)).toBe('auth')
    })

    it('四类各自的收尾文案互不串台，中性那句不指向任何一方', () => {
        const operatorOff = batchTerminalCopy('operator-off').notice
        expect(operatorOff).toContain('运营端未开启')
        expect(operatorOff).not.toContain('本账号')

        // 用户层这一支说「本账号关闭」；403 收口页面上显示的是服务端原文「你已在本账号关闭该功能」
        const disabled = batchTerminalCopy('disabled').notice
        expect(disabled).toContain('本账号关闭')
        expect(disabled).not.toContain('运营端')

        const auth = batchTerminalCopy('auth').notice
        expect(auth).toContain('重新登录')
        expect(auth).not.toContain('关闭')

        // 订阅到期闸给的是机器码 subscription_expired：要说「续费」，不许说成任何一方关了功能
        const subscription = batchTerminalCopy('subscription').notice
        expect(subscription).toContain('续费')
        expect(subscription).not.toContain('运营端')
        expect(subscription).not.toContain('本账号')

        for (const text of [batchTerminalCopy('unknown').notice, batchTerminalCopy('unknown').footer]) {
            expect(text.trim()).not.toBe('')
            expect(text).not.toContain('运营端')
            expect(text).not.toContain('本账号')
            expect(text).not.toContain('登录')
        }
    })
})

describe('开关由开变关时的收口判定', () => {
    it('弹窗开着（有批号）而开关已关，要收起', () => {
        expect(batchShouldCloseOnSwitchOff(false, 'batch-1')).toBe(true)
    })

    it('开关仍开着就不收：批号还在飞，进度照常轮询', () => {
        expect(batchShouldCloseOnSwitchOff(true, 'batch-1')).toBe(false)
    })

    it('本来就没有在飞的批次时不动：开关关着只是入口不渲染，不必弹任何提示', () => {
        expect(batchShouldCloseOnSwitchOff(false, null)).toBe(false)
        expect(batchShouldCloseOnSwitchOff(true, null)).toBe(false)
    })
})

describe('startBatchPolling', () => {
    it('每 3 秒取一次状态，done 推到 total 之后停止', async () => {
        vi.useFakeTimers()
        const frames = [
            snapshot({ done: 1, success: 1, symbols: [{ symbol: '600519', status: 'completed' }] }),
            snapshot({ done: 2, success: 2, status: 'completed' }),
        ]
        const fetchSnapshot = vi.fn(async () => frames.shift() ?? snapshot({ status: 'completed', done: 2 }))
        const seen: BatchJobSnapshot[] = []
        startBatchPolling({ fetchSnapshot, onSnapshot: item => seen.push(item), onError: () => {} })

        expect(fetchSnapshot).not.toHaveBeenCalled()
        await vi.advanceTimersByTimeAsync(BATCH_POLL_INTERVAL_MS)
        expect(seen.map(item => item.done)).toEqual([1])
        await vi.advanceTimersByTimeAsync(BATCH_POLL_INTERVAL_MS)
        expect(seen.map(item => item.done)).toEqual([1, 2])
        expect(isBatchTerminal(seen[1].status)).toBe(true)

        const callsAfterTerminal = fetchSnapshot.mock.calls.length
        await vi.advanceTimersByTimeAsync(BATCH_POLL_INTERVAL_MS * 3)
        expect(fetchSnapshot).toHaveBeenCalledTimes(callsAfterTerminal)
        expect(vi.getTimerCount()).toBe(0)
    })

    it('stop 之后定时器被清掉，不再有后台请求', async () => {
        vi.useFakeTimers()
        const fetchSnapshot = vi.fn(async () => snapshot())
        const polling = startBatchPolling({ fetchSnapshot, onSnapshot: () => {}, onError: () => {} })
        expect(vi.getTimerCount()).toBe(1)

        polling.stop()
        expect(vi.getTimerCount()).toBe(0)
        expect(polling.running()).toBe(false)

        await vi.advanceTimersByTimeAsync(BATCH_POLL_INTERVAL_MS * 4)
        expect(fetchSnapshot).not.toHaveBeenCalled()
    })

    it('404 是终态：不再排下一轮，改走 onTerminal(expired)', async () => {
        vi.useFakeTimers()
        const notFound = Object.assign(new Error('批次不存在'), { status: 404 })
        const fetchSnapshot = vi.fn(async (): Promise<BatchJobSnapshot> => {
            throw notFound
        })
        const errors: unknown[] = []
        const terminal: BatchTerminalKind[] = []
        const seen: BatchJobSnapshot[] = []
        startBatchPolling({
            fetchSnapshot,
            onSnapshot: item => seen.push(item),
            onError: error => errors.push(error),
            onTerminal: kind => terminal.push(kind),
        })

        await vi.advanceTimersByTimeAsync(BATCH_POLL_INTERVAL_MS)
        expect(terminal).toEqual(['expired'])
        expect(errors).toHaveLength(0)
        expect(seen).toHaveLength(0)
        expect(vi.getTimerCount()).toBe(0)

        await vi.advanceTimersByTimeAsync(BATCH_POLL_INTERVAL_MS * 4)
        expect(fetchSnapshot).toHaveBeenCalledTimes(1)
    })

    it('403 是终态：本账号关掉批量分析后不再排下一轮，改走 onTerminal(disabled)', async () => {
        vi.useFakeTimers()
        const forbidden = Object.assign(new Error('该功能已在本账号关闭'), { status: 403 })
        const fetchSnapshot = vi.fn(async (): Promise<BatchJobSnapshot> => {
            throw forbidden
        })
        const errors: unknown[] = []
        const terminal: BatchTerminalKind[] = []
        const seen: BatchJobSnapshot[] = []
        const polling = startBatchPolling({
            fetchSnapshot,
            onSnapshot: item => seen.push(item),
            onError: error => errors.push(error),
            onTerminal: kind => terminal.push(kind),
        })

        await vi.advanceTimersByTimeAsync(BATCH_POLL_INTERVAL_MS)
        // 权限被收回不是「重试中」：既不报错也不留定时器
        expect(terminal).toEqual(['disabled'])
        expect(errors).toHaveLength(0)
        expect(seen).toHaveLength(0)
        expect(vi.getTimerCount()).toBe(0)
        expect(polling.running()).toBe(false)

        await vi.advanceTimersByTimeAsync(BATCH_POLL_INTERVAL_MS * 4)
        expect(fetchSnapshot).toHaveBeenCalledTimes(1)
    })

    it('403 四种真终态都会停轮询，且原样把分流后的 kind 交给 onTerminal', async () => {
        vi.useFakeTimers()
        const cases: Array<[string, BatchTerminalKind]> = [
            ['融合模块未启用（FUSION_ENABLE_BATCH=false）', 'operator-off'],
            ['你已在本账号关闭该功能', 'disabled'],
            ['登录状态已失效，请重新登录', 'auth'],
            ['subscription_expired', 'subscription'],
        ]
        for (const [detail, expected] of cases) {
            const failure = Object.assign(new Error(detail), { status: 403 })
            const fetchSnapshot = vi.fn(async (): Promise<BatchJobSnapshot> => {
                throw failure
            })
            const errors: unknown[] = []
            const terminal: BatchTerminalKind[] = []
            const polling = startBatchPolling({
                fetchSnapshot,
                onSnapshot: () => {},
                onError: error => errors.push(error),
                onTerminal: kind => terminal.push(kind),
            })

            await vi.advanceTimersByTimeAsync(BATCH_POLL_INTERVAL_MS)
            expect([detail, terminal]).toEqual([detail, [expected]])
            // 拒收的来源不是「重试中」：既不报错、也不留定时器、不再发下一次请求
            expect(errors).toHaveLength(0)
            expect(polling.running()).toBe(false)
            expect(vi.getTimerCount()).toBe(0)
            await vi.advanceTimersByTimeAsync(BATCH_POLL_INTERVAL_MS * 3)
            expect(fetchSnapshot).toHaveBeenCalledTimes(1)
        }
    })

    it('分不清归属的 403 落 unknown 但不算终态：中性 kind 交出后仍按间隔重查', async () => {
        vi.useFakeTimers()
        const unclear = Object.assign(new Error('当前账号没有权限访问这部分内容'), { status: 403 })
        const fetchSnapshot = vi.fn(async (): Promise<BatchJobSnapshot> => {
            throw unclear
        })
        const errors: unknown[] = []
        const terminal: BatchTerminalKind[] = []
        const polling = startBatchPolling({
            fetchSnapshot,
            onSnapshot: () => {},
            onError: error => errors.push(error),
            onTerminal: kind => terminal.push(kind),
        })

        await vi.advanceTimersByTimeAsync(BATCH_POLL_INTERVAL_MS)
        // 中性 kind 照常交出（弹窗据此写「暂不可查」），但轮询没停：还没说清原因，就还得接着问
        expect(terminal).toEqual(['unknown'])
        expect(errors).toHaveLength(0)
        expect(polling.running()).toBe(true)
        expect(vi.getTimerCount()).toBe(1)

        await vi.advanceTimersByTimeAsync(BATCH_POLL_INTERVAL_MS)
        await vi.advanceTimersByTimeAsync(BATCH_POLL_INTERVAL_MS)
        expect(fetchSnapshot).toHaveBeenCalledTimes(3)
        expect(terminal).toEqual(['unknown', 'unknown', 'unknown'])

        // 用户关掉弹窗就停：重查不是后台无限循环
        polling.stop()
        expect(vi.getTimerCount()).toBe(0)
    })

    it('网络错误与 5xx 不算终态：继续按间隔重试', async () => {
        vi.useFakeTimers()
        const serverError = Object.assign(new Error('服务端错误'), { status: 500 })
        const fetchSnapshot = vi
            .fn<() => Promise<BatchJobSnapshot>>()
            .mockRejectedValueOnce(serverError)
            .mockRejectedValueOnce(new Error('网络抖动'))
            .mockResolvedValueOnce(snapshot({ done: 2, success: 2, status: 'completed' }))
        const errors: unknown[] = []
        const terminal: BatchTerminalKind[] = []
        startBatchPolling({
            fetchSnapshot,
            onSnapshot: () => {},
            onError: error => errors.push(error),
            onTerminal: kind => terminal.push(kind),
        })

        await vi.advanceTimersByTimeAsync(BATCH_POLL_INTERVAL_MS)
        expect(errors).toEqual([serverError])
        await vi.advanceTimersByTimeAsync(BATCH_POLL_INTERVAL_MS)
        expect(errors).toHaveLength(2)
        expect(terminal).toHaveLength(0)
        await vi.advanceTimersByTimeAsync(BATCH_POLL_INTERVAL_MS)
        expect(fetchSnapshot).toHaveBeenCalledTimes(3)
        expect(vi.getTimerCount()).toBe(0)
    })

    it('单次取状态失败只报错，任务不被判失败且继续重试', async () => {
        vi.useFakeTimers()
        const fetchSnapshot = vi
            .fn<() => Promise<BatchJobSnapshot>>()
            .mockRejectedValueOnce(new Error('网络抖动'))
            .mockResolvedValueOnce(snapshot({ done: 2, success: 2, status: 'completed' }))
        const errors: unknown[] = []
        const seen: BatchJobSnapshot[] = []
        startBatchPolling({
            fetchSnapshot,
            onSnapshot: item => seen.push(item),
            onError: error => errors.push(error),
        })

        await vi.advanceTimersByTimeAsync(BATCH_POLL_INTERVAL_MS)
        expect(errors).toHaveLength(1)
        expect(seen).toHaveLength(0)

        await vi.advanceTimersByTimeAsync(BATCH_POLL_INTERVAL_MS)
        expect(fetchSnapshot).toHaveBeenCalledTimes(2)
        expect(seen.map(item => item.status)).toEqual(['completed'])
        expect(vi.getTimerCount()).toBe(0)
    })
})

/**
 * 选股页在开关由开变关时的收口。
 *
 * 前端测试环境没有 jsdom，页面级用例靠受控 hooks 渲染器把选股页真的挂起来跑（与
 * tests/pages/fusion/Picker.*.test.tsx 同一套机制）：读的是元素树上的弹窗 props 与页面文案，
 * 不读源码字符串。
 */
const RENDER = createRenderHarness()

vi.mock('react', async (importOriginal) => {
    const actual = await importOriginal<typeof import('react')>()
    return withHarnessHooks(actual, RENDER)
})

const { default: Picker } = await import('@/pages/fusion/Picker')
const { default: BatchProgressDialog, BatchProgressBody } = await import('@/components/fusion/BatchProgressDialog')
const fusionApiModule = await import('@/services/fusionApi')
const prefsModule = await import('@/hooks/useFusionPrefs')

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

const POOL_ITEM = { symbol: '600519', name: '贵州茅台', score: 8.6, match_reason: '主力净流入', source: 'wencai' }

function prefsRows(batchEffective: boolean) {
    return [
        { key: 'FUSION_ENABLE_PICKER', operator_enabled: true, user_enabled: true, effective: true },
        { key: 'FUSION_ENABLE_BATCH', operator_enabled: true, user_enabled: batchEffective, effective: batchEffective },
    ]
}

const dialogElement = (): El => {
    const found = collect(RENDER.tree()).filter(el => el.type === BatchProgressDialog)
    expect(found, '选股页里找不到批次进度弹窗元素').toHaveLength(1)
    return found[0]
}

const batchButton = (): El => {
    const found = collect(RENDER.tree()).filter(
        el => typeof el.props.children !== 'undefined' && textOf(el.props.children).trim() === '批量分析',
    )
    expect(found, '候选池卡片里找不到「批量分析」按钮').toHaveLength(1)
    return found[0]
}

async function settle() {
    for (let turn = 0; turn < 20; turn += 1) {
        await Promise.resolve()
        if (RENDER.dirty()) RENDER.round()
    }
}

/** 勾一只 → 提交批量分析，把进度弹窗开起来（页面须已挂载、批量入口可见）。 */
async function openBatch() {
    const checkbox = collect(RENDER.tree()).find(
        el => el.type === 'input' && String(el.props['aria-label'] ?? '').startsWith('选择'),
    )
    expect(checkbox, '候选列表里找不到标的勾选框').toBeTruthy()
    ;(checkbox?.props.onChange as () => void)()
    RENDER.round()
    await settle()

    ;(batchButton().props.onClick as () => void)()
    RENDER.round()
    await settle()

    expect(dialogElement().props.open).toBe(true)
    expect(dialogElement().props.batchJobId).toBe('batch-1')
}

/** 挂起选股页 → 勾一只 → 提交批量分析，把进度弹窗开起来。 */
async function mountAndOpenBatch() {
    RENDER.mount(Picker as unknown as () => unknown)
    RENDER.round()
    await settle()
    await openBatch()
}

describe('选股页收起批次弹窗', () => {
    /** 桩数据：`batchOn` 是本账号打开页面时批量分析的生效值。 */
    function stubApi(batchOn: boolean) {
        vi.mocked(fusionApiModule.callFusionApi).mockImplementation(((url: string, init?: RequestInit) => {
            if (url.startsWith('/v1/fusion/prefs')) {
                const enabled = init?.method === 'POST' ? JSON.parse(String(init.body)).enabled === true : batchOn
                if (init?.method === 'POST') {
                    return Promise.resolve(prefsRows(enabled)[1])
                }
                return Promise.resolve(prefsRows(enabled))
            }
            if (url.startsWith('/v1/fusion/picker/strategies')) {
                return Promise.resolve({ strategies: [{ strategy_id: 'main_force', name: '主力选股', query_template: '', query_preview: '', default_top_n: 100 }] })
            }
            if (url.startsWith('/v1/fusion/picker/pool')) return Promise.resolve({ items: [POOL_ITEM], latest_run: null })
            if (url.startsWith('/v1/fusion/batch/analyze')) return Promise.resolve({ batch_job_id: 'batch-1', total: 1 })
            return Promise.reject(new Error(`用例没有为 ${url} 准备桩数据`))
        }) as never)
    }

    beforeEach(() => {
        prefsModule.resetFusionPrefs()
        RENDER.reset()
        vi.spyOn(fusionApiModule, 'callFusionApi')
        stubApi(true)
    })

    afterEach(() => {
        RENDER.reset()
        prefsModule.resetFusionPrefs()
    })

    it('开关由开变关：弹窗收起、批号清空，页面上写明「该功能已在本账号关闭」', async () => {
        await mountAndOpenBatch()

        // 用户去设置页把开关关掉：prefs 广播回本页，选股页重渲染
        await prefsModule.writeFusionPref('FUSION_ENABLE_BATCH', false)
        RENDER.round()
        await settle()

        expect(dialogElement().props.open).toBe(false)
        expect(dialogElement().props.batchJobId).toBeNull()
        expect(textOf(RENDER.tree())).toContain(BATCH_DISABLED_NOTICE)
    })

    it('首屏本来就关着不提示：只有真正「由开变关」那一次才提示', async () => {
        // 挂载时本账号已经把批量分析关掉：入口不渲染，也不该出现「已关闭」提示
        stubApi(false)
        RENDER.mount(Picker as unknown as () => unknown)
        RENDER.round()
        await settle()
        expect(textOf(RENDER.tree())).not.toContain(BATCH_DISABLED_NOTICE)
        expect(dialogElement().props.open).toBe(false)

        // 用户去设置页打开、回来提交一批：关→开这一步不是一次关闭动作，不许提前写提示
        await prefsModule.writeFusionPref('FUSION_ENABLE_BATCH', true)
        RENDER.round()
        await settle()
        expect(textOf(RENDER.tree())).not.toContain(BATCH_DISABLED_NOTICE)
        await openBatch()

        // 再关掉：这一回才带着「刚才还开着」的事实，收口与提示都落在这一下
        await prefsModule.writeFusionPref('FUSION_ENABLE_BATCH', false)
        RENDER.round()
        await settle()
        expect(dialogElement().props.open).toBe(false)
        expect(dialogElement().props.batchJobId).toBeNull()
        expect(textOf(RENDER.tree())).toContain(BATCH_DISABLED_NOTICE)
    })

    it('弹窗把 403 报成「本账号已关闭」时，页面同样收起弹窗并照原样写明服务端原因', async () => {
        await mountAndOpenBatch()

        // 弹窗轮询判到 403 后回调页面传进去的那个 onDisabled，入参是服务端拒绝原文
        ;(dialogElement().props.onDisabled as (reason: string) => void)('你已在本账号关闭该功能')
        RENDER.round()
        await settle()

        expect(dialogElement().props.open).toBe(false)
        expect(dialogElement().props.batchJobId).toBeNull()
        const page = textOf(RENDER.tree())
        expect(page).toContain('你已在本账号关闭该功能')
        // 前端不另写一份：本地那句只作没有服务端原文时的兜底
        expect(page).not.toContain(BATCH_DISABLED_NOTICE)
    })
})

describe('批次进度弹窗轮询拿到 403', () => {
    beforeEach(() => {
        RENDER.reset()
        vi.useFakeTimers()
    })

    afterEach(() => {
        RENDER.reset()
    })

    it('停轮询、通知页面收起弹窗，并就地写「该功能已在本账号关闭」', async () => {
        const requests: string[] = []
        vi.spyOn(fusionApiModule, 'callFusionApi').mockImplementation(((url: string) => {
            requests.push(url)
            return Promise.reject(Object.assign(new Error('该功能已在本账号关闭'), { status: 403 }))
        }) as never)

        const onDisabled = vi.fn()
        const onClose = vi.fn()
        RENDER.mount(
            () =>
                BatchProgressDialog({
                    open: true,
                    batchJobId: 'batch-1',
                    total: 1,
                    onClose,
                    onDisabled,
                }) as unknown,
        )
        RENDER.round()
        expect(requests).toHaveLength(0)

        await vi.advanceTimersByTimeAsync(BATCH_POLL_INTERVAL_MS)
        RENDER.round()

        expect(requests).toEqual(['/v1/fusion/batch/batch-1'])
        // 服务端那句拒绝原文照原样交出去，前端不改写
        expect(onDisabled).toHaveBeenCalledTimes(1)
        expect(onDisabled).toHaveBeenCalledWith('该功能已在本账号关闭')
        expect(onClose).not.toHaveBeenCalled()
        // 弹窗把终态交给页面的同时，自己那一屏也切到「已关闭」，不再走「重试中」
        const body = collect(RENDER.tree()).filter(el => el.type === BatchProgressBody)
        expect(body).toHaveLength(1)
        expect(body[0].props.pollTerminal).toBe('disabled')
        expect(body[0].props.pollError).toBeNull()

        // 终态之后不许再发起下一次请求
        await vi.advanceTimersByTimeAsync(BATCH_POLL_INTERVAL_MS * 4)
        expect(requests).toHaveLength(1)
    })

    it('这一批还在跑的时候回 403：上一轮的收口照旧生效，页面仍收起弹窗', async () => {
        const requests: string[] = []
        vi.spyOn(fusionApiModule, 'callFusionApi').mockImplementation(((url: string) => {
            requests.push(url)
            // 第一次拿到「还在跑」的快照，第二次就被拒：这正是开关中途被关掉的样子
            if (requests.length === 1) return Promise.resolve(snapshot({ done: 1, success: 1 }))
            return Promise.reject(Object.assign(new Error('你已在本账号关闭该功能'), { status: 403 }))
        }) as never)

        const onDisabled = vi.fn()
        RENDER.mount(
            () =>
                BatchProgressDialog({ open: true, batchJobId: 'batch-1', total: 2, onClose: () => {}, onDisabled }) as unknown,
        )
        RENDER.round()
        await vi.advanceTimersByTimeAsync(BATCH_POLL_INTERVAL_MS)
        RENDER.round()
        expect(onDisabled).not.toHaveBeenCalled()

        await vi.advanceTimersByTimeAsync(BATCH_POLL_INTERVAL_MS)
        RENDER.round()

        expect(requests).toHaveLength(2)
        expect(onDisabled).toHaveBeenCalledTimes(1)
        expect(onDisabled).toHaveBeenCalledWith('你已在本账号关闭该功能')
        const body = collect(RENDER.tree()).filter(el => el.type === BatchProgressBody)
        // 快照还在跑 → 终态照常兜底：这一屏切到「已关闭」（文案与渲染见 BatchProgressDialog 用例）
        expect(body[0].props.pollTerminal).toBe('disabled')
        expect(body[0].props.pollError).toBeNull()
    })

    it('快照已经跑完后再来一条 disabled 终态：不收弹窗、不回调页面，页脚仍是真实结果', async () => {
        // 关掉再打开同一个批号：读数还在，而这一轮的查询被 403 拒了。
        // 收口与渲染必须同源 —— 真实结果已经在手上，就不许被「已关闭」盖掉、更不许收起弹窗。
        const requests: string[] = []
        vi.spyOn(fusionApiModule, 'callFusionApi').mockImplementation(((url: string) => {
            requests.push(url)
            if (requests.length === 1) return Promise.resolve(snapshot({ status: 'completed', done: 2, success: 2 }))
            return Promise.reject(Object.assign(new Error('你已在本账号关闭该功能'), { status: 403 }))
        }) as never)

        const onDisabled = vi.fn()
        let open = true
        RENDER.mount(
            () =>
                BatchProgressDialog({ open, batchJobId: 'batch-1', total: 2, onClose: () => {}, onDisabled }) as unknown,
        )
        RENDER.round()
        await vi.advanceTimersByTimeAsync(BATCH_POLL_INTERVAL_MS)
        RENDER.round()
        expect(requests).toHaveLength(1)

        open = false
        RENDER.round()
        open = true
        RENDER.round()
        await vi.advanceTimersByTimeAsync(BATCH_POLL_INTERVAL_MS)
        RENDER.round()

        expect(requests).toHaveLength(2)
        // 快照已是完成态：终态既不参与渲染，也不许把弹窗收起
        expect(onDisabled).not.toHaveBeenCalled()
        const body = collect(RENDER.tree()).filter(el => el.type === BatchProgressBody)
        expect(body).toHaveLength(1)
        expect(body[0].props.pollTerminal).toBeNull()
        // 页脚仍是这一批的真实结果：`成功 N 只` 来自快照，不是「已关闭」
        expect(textOf(BatchProgressBody(body[0].props as never))).toContain('成功 2 只')
    })

    it('运营层没开放的 403 不通知页面收口：只在弹窗里写明「运营端未开启」', async () => {
        const requests: string[] = []
        vi.spyOn(fusionApiModule, 'callFusionApi').mockImplementation(((url: string) => {
            requests.push(url)
            return Promise.reject(Object.assign(new Error('融合模块未启用（FUSION_ENABLE_BATCH=false）'), { status: 403 }))
        }) as never)

        const onDisabled = vi.fn()
        RENDER.mount(
            () => BatchProgressDialog({ open: true, batchJobId: 'batch-1', total: 2, onClose: () => {}, onDisabled }) as unknown,
        )
        RENDER.round()
        await vi.advanceTimersByTimeAsync(BATCH_POLL_INTERVAL_MS)
        RENDER.round()

        // 不是用户自己关的，就不许走「收起弹窗 + 写本账号已关闭」那条收口
        expect(onDisabled).not.toHaveBeenCalled()
        // 弹窗自己那一屏是「运营端未开启」那支（文案与渲染见 BatchProgressDialog 用例）
        const body = collect(RENDER.tree()).filter(el => el.type === BatchProgressBody)
        expect(body[0].props.pollTerminal).toBe('operator-off')
        // 终态：仍然只发一次请求
        await vi.advanceTimersByTimeAsync(BATCH_POLL_INTERVAL_MS * 4)
        expect(requests).toHaveLength(1)
    })
})
