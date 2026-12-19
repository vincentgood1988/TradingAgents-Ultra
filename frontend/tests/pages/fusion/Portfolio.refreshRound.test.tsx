import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { api } from '@/services/api'
import type { TrackingBoardItem } from '@/types'

/** 这块是「迷你 React」：没有 jsdom，用受控的 useState/useEffect 把页面真的挂起来跑一轮取数。 */
const FAKE = vi.hoisted(() => {
    type Slot = { value: unknown; deps?: unknown[] }
    type EffectSlot = { deps?: unknown[]; ranDeps?: unknown[]; cleanup?: () => void; run: () => (() => void) | void }

    const slots: Slot[] = []
    const effects: EffectSlot[] = []
    const timers: { fn: () => void; ms: number }[] = []
    let hookIndex = 0
    let dirty = false
    let component: () => unknown = () => null

    const sameDeps = (a?: unknown[], b?: unknown[]) => {
        if (!a || !b) return a === b
        if (a.length !== b.length) return false
        return a.every((value, index) => Object.is(value, b[index]))
    }

    const slotAt = (index: number, create: () => Slot): Slot => {
        if (!slots[index]) slots[index] = create()
        return slots[index]
    }

    const remember = (index: number, value: unknown, deps?: unknown[]) => {
        slots[index] = { value, deps }
        return value
    }

    const hooks = {
        useState(init: unknown) {
            const index = hookIndex++
            const slot = slotAt(index, () => ({
                value: typeof init === 'function' ? (init as () => unknown)() : init,
            }))
            const set = (next: unknown) => {
                slot.value = typeof next === 'function' ? (next as (prev: unknown) => unknown)(slot.value) : next
                dirty = true
            }
            return [slot.value, set]
        },
        useRef(init: unknown) {
            const index = hookIndex++
            return slotAt(index, () => ({ value: { current: init } })).value
        },
        useMemo(factory: () => unknown, deps: unknown[]) {
            const index = hookIndex++
            const slot = slotAt(index, () => ({ value: undefined, deps: undefined }))
            if (!sameDeps(slot.deps, deps)) {
                slot.value = factory()
                slot.deps = deps
            }
            return slot.value
        },
        useCallback(fn: unknown, deps: unknown[]) {
            const index = hookIndex++
            const slot = slotAt(index, () => ({ value: fn, deps }))
            if (!sameDeps(slot.deps, deps)) remember(index, fn, deps)
            return slot.value
        },
        useEffect(run: () => (() => void) | void, deps?: unknown[]) {
            const index = hookIndex++
            const existing = effects[index]
            effects[index] = { ...existing, deps, run }
        },
    }

    /** 一轮渲染 + 跑变化了的 effect；渲染中同步 set 出来的更新会在下一轮 pass 里落到 effect。 */
    const pass = () => {
        dirty = false
        hookIndex = 0
        component()
        effects.forEach((effect) => {
            if (!effect) return
            if (sameDeps(effect.deps, effect.ranDeps)) return
            effect.cleanup?.()
            effect.cleanup = undefined
            effect.ranDeps = effect.deps
            const cleanup = effect.run()
            effect.cleanup = typeof cleanup === 'function' ? cleanup : undefined
        })
    }

    const renderCycle = () => {
        for (let round = 0; round < 10; round += 1) {
            pass()
            if (!dirty) return
        }
    }

    return {
        hooks,
        slots,
        effects,
        timers,
        renderCycle,
        setComponent(next: () => unknown) {
            component = next
        },
        isDirty: () => dirty,
        unmount() {
            effects.forEach((effect) => effect?.cleanup?.())
            effects.length = 0
            slots.length = 0
            hookIndex = 0
            dirty = false
        },
    }
})

vi.mock('react', async (importOriginal) => {
    const actual = await importOriginal<typeof import('react')>()
    return {
        ...actual,
        useState: FAKE.hooks.useState,
        useRef: FAKE.hooks.useRef,
        useMemo: FAKE.hooks.useMemo,
        useCallback: FAKE.hooks.useCallback,
        useEffect: FAKE.hooks.useEffect,
    }
})

const { default: Portfolio } = await import('@/pages/fusion/Portfolio')

const PORTFOLIO_IMPORTS = {
    positions: [
        {
            symbol: '600519',
            name: '贵州茅台',
            source: 'manual',
            current_position: 100,
            available_position: 100,
            average_cost: 1400,
            market_value: 150000,
            current_position_pct: 100,
            last_imported_at: '2026-10-30T07:00:00',
        },
    ],
    last_synced_at: '2026-10-30T07:00:00',
    summary: { positions: 1 },
}

const PORTFOLIO_JOBS = {
    jobs: [],
    count: 0,
    default_cron: '30 15 * * 1-5',
    holdings: { count: 1, market_value: 150000, symbols: ['600519'] },
    positions: [{ symbol: '600519', quantity: 100, cost_price: 1400, status: 'ok' }],
}

function boardItem(livePrice: number): TrackingBoardItem {
    return {
        symbol: '600519',
        name: '贵州茅台',
        live_price: livePrice,
        day_low: 1480,
        day_high: 1520,
        analysis: {
            report_id: 'report-1',
            trade_date: '2026-10-30',
            is_previous_trade_day: false,
            low_price: 1400,
            high_price: 1600,
        },
    }
}

function deferred<T>() {
    let resolve!: (value: T) => void
    let reject!: (reason: unknown) => void
    const promise = new Promise<T>((res, rej) => {
        resolve = res
        reject = rej
    })
    return { promise, resolve, reject }
}

type Harness = {
    flush: () => Promise<void>
    tick: () => Promise<void>
    state: () => { items: TrackingBoardItem[]; error: string }
}

function mount(): Harness {
    FAKE.setComponent(Portfolio as unknown as () => unknown)
    FAKE.renderCycle()

    const flush = async () => {
        for (let turn = 0; turn < 20; turn += 1) {
            await Promise.resolve()
            if (FAKE.isDirty()) FAKE.renderCycle()
        }
    }

    return {
        flush,
        async tick() {
            for (const timer of FAKE.timers) timer.fn()
            await flush()
        },
        state() {
            const found = FAKE.slots
                .map(slot => slot.value)
                .find(value => Boolean(value) && typeof value === 'object' && 'items' in (value as object) && 'error' in (value as object))
            return found as { items: TrackingBoardItem[]; error: string }
        },
    }
}

const boardCalls = () => (api.getDashboardTrackingBoard as unknown as { mock: { calls: unknown[] } }).mock.calls.length
const klineCalls = () => (api.getKline as unknown as { mock: { calls: unknown[] } }).mock.calls.length

describe('行情与模型区间同一轮取数', () => {
    beforeEach(async () => {
        vi.restoreAllMocks()
        vi.spyOn(console, 'error').mockImplementation(() => {})
        vi.stubGlobal('window', {
            setInterval: (fn: () => void, ms: number) => {
                FAKE.timers.push({ fn, ms })
                return FAKE.timers.length
            },
            clearInterval: () => {},
        })
        vi.spyOn(api, 'getKline').mockResolvedValue({ candles: [] } as never)
        vi.spyOn(api, 'getDashboardTrackingBoard').mockResolvedValue({ items: [boardItem(1500)] } as never)
        const fusion = await import('@/services/fusionApi')
        // 真实接口每次返回的都是新对象：这里也逐次深拷贝，避免同一份引用掩盖轮询是否真的重跑
        vi.spyOn(fusion, 'callFusionApi').mockImplementation((async (url: string) =>
            structuredClone(url.includes('/portfolio/imports') ? PORTFOLIO_IMPORTS : PORTFOLIO_JOBS)) as never)
    })

    afterEach(() => {
        FAKE.unmount()
        FAKE.timers.length = 0
        vi.unstubAllGlobals()
        vi.restoreAllMocks()
    })

    it('11. 60 秒轮询一轮只发一次 tracking-board 请求，挂载期也不双发', async () => {
        const harness = mount()
        await harness.flush()

        // 挂载期：一份持仓 → 一次行情、一次看板，没有第二个 effect 再发一遍
        expect(boardCalls()).toBe(1)
        expect(klineCalls()).toBe(1)

        await harness.tick()
        expect(boardCalls()).toBe(2)
        expect(klineCalls()).toBe(2)

        await harness.tick()
        expect(boardCalls()).toBe(3)
        expect(harness.state().items).toHaveLength(1)
    })

    it('12. 只有一处 60 秒定时器，挂载首帧也不会先发一次空请求', async () => {
        const harness = mount()
        // 首帧 holdings 还是空：不发请求，等持仓到了再一次性取行情 + 区间
        expect(boardCalls()).toBe(0)
        expect(FAKE.timers).toHaveLength(1)
        await harness.flush()
        expect(FAKE.timers).toHaveLength(1)
        expect(FAKE.timers[0].ms).toBe(60000)
        expect(boardCalls()).toBe(1)
    })

    it('13. 上一轮请求晚到也覆盖不了新一轮的数据', async () => {
        const first = deferred<{ items: TrackingBoardItem[] }>()
        const spy = api.getDashboardTrackingBoard as unknown as { mockResolvedValueOnce: (value: unknown) => void; mockReturnValueOnce: (value: unknown) => void }
        spy.mockReset()
        spy.mockReturnValueOnce(first.promise as never)
        spy.mockResolvedValueOnce({ items: [boardItem(1234)] } as never)

        const harness = mount()
        await harness.flush()
        await harness.tick()
        await harness.flush()

        // 新一轮（1234）先到，上一轮（1500）后到：晚到的旧结果必须被丢弃
        first.resolve({ items: [boardItem(1500)] })
        await harness.flush()

        expect(harness.state().items[0].live_price).toBe(1234)
        expect(harness.state().error).toBe('')
    })

    it('14. 某轮取数失败时保留上一次成功的数据，错误提示同时可见', async () => {
        const spy = api.getDashboardTrackingBoard as unknown as { mockRejectedValueOnce: (value: unknown) => void }
        const harness = mount()
        await harness.flush()
        expect(harness.state().items[0].live_price).toBe(1500)

        spy.mockRejectedValueOnce(new Error('503 服务不可用'))
        await harness.tick()

        // 表格数据留在原地，只多一条错误文案
        expect(harness.state().items[0].live_price).toBe(1500)
        expect(harness.state().error).toBe('503 服务不可用')
    })

    it('15. 下一次轮询成功即恢复：错误提示清空、数据替换成新值', async () => {
        const spy = api.getDashboardTrackingBoard as unknown as { mockRejectedValueOnce: (value: unknown) => void; mockResolvedValueOnce: (value: unknown) => void }
        const harness = mount()
        await harness.flush()

        spy.mockRejectedValueOnce(new Error('503 服务不可用'))
        await harness.tick()
        expect(harness.state().error).toBe('503 服务不可用')

        spy.mockResolvedValueOnce({ items: [boardItem(1600)] } as never)
        await harness.tick()

        expect(harness.state().error).toBe('')
        expect(harness.state().items[0].live_price).toBe(1600)
    })

    /** 把持仓接口换成给定标的，其余字段沿用同一份载荷。 */
    async function holdingsReply(symbols: string[]): Promise<void> {
        const fusion = await import('@/services/fusionApi')
        const spy = fusion.callFusionApi as unknown as { mockImplementation: (fn: (url: string) => Promise<unknown>) => void }
        spy.mockImplementation((async (url: string) => structuredClone(
            url.includes('/portfolio/imports')
                ? {
                    ...PORTFOLIO_IMPORTS,
                    positions: symbols.map(symbol => ({ ...PORTFOLIO_IMPORTS.positions[0], symbol })),
                    summary: { positions: symbols.length },
                }
                : PORTFOLIO_JOBS,
        )) as never)
    }

    it('19d. 持仓变空时清掉表格，陈旧错误提示一并清空', async () => {
        const board = api.getDashboardTrackingBoard as unknown as { mockRejectedValueOnce: (value: unknown) => void }
        const harness = mount()
        await harness.flush()
        expect(harness.state().items).toHaveLength(1)

        board.mockRejectedValueOnce(new Error('503 服务不可用'))
        await harness.tick()
        expect(harness.state().error).toBe('503 服务不可用')

        // 下一轮持仓清空：列表落空态，那条已经无从重试的错误文案也一起清掉
        await holdingsReply([])
        await harness.tick()
        expect(harness.state().items).toHaveLength(0)
        expect(harness.state().error).toBe('')
    })

    it('19e. 空标的这一轮不发行情与看板请求', async () => {
        const harness = mount()
        await harness.flush()
        const board = boardCalls()
        const kline = klineCalls()

        await holdingsReply([])
        await harness.tick()
        expect(boardCalls()).toBe(board)
        expect(klineCalls()).toBe(kline)
    })

    it('20f. 大小写与空白重复的标的只发一次行情请求', async () => {
        await holdingsReply(['600519', ' 600519 '])
        const harness = mount()
        await harness.flush()
        expect(klineCalls()).toBe(1)
        expect(boardCalls()).toBe(1)
    })

    it('20g. 标的集合真的变了，新的一轮照常发请求', async () => {
        const harness = mount()
        await harness.flush()
        expect(klineCalls()).toBe(1)
        expect(boardCalls()).toBe(1)

        await holdingsReply(['600519', '000001'])
        await harness.tick()
        // 两只标的各一次行情，加一次看板
        expect(klineCalls()).toBe(3)
        expect(boardCalls()).toBe(2)
    })
})
