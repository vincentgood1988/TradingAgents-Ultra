import { readFileSync } from 'node:fs'

import { describe, expect, it } from 'vitest'
import { renderToStaticMarkup } from 'react-dom/server'

import { BatchProgressBody, default as BatchProgressDialog, resolveBatchReadings } from '@/components/fusion/BatchProgressDialog'
import type { BatchReading, BatchReadings } from '@/components/fusion/BatchProgressDialog'
import {
    BATCH_DISABLED_NOTICE,
    BATCH_UNKNOWN_NOTICE,
    batchShouldCloseOnSwitchOff,
    batchSnapshotFinished,
    batchTerminalCopy,
} from '@/components/fusion/batchProgressPolling'
import type { BatchJobSnapshot, BatchTerminalKind } from '@/components/fusion/batchProgressPolling'

function snapshot(overrides: Partial<BatchJobSnapshot> = {}): BatchJobSnapshot {
    return {
        batch_job_id: 'batch-1',
        status: 'running',
        total: 5,
        done: 0,
        success: 0,
        failed: 0,
        error: null,
        result: null,
        symbols: [],
        ...overrides,
    }
}

const PICKER_SOURCE = readFileSync(new URL('../../../src/pages/fusion/Picker.tsx', import.meta.url), 'utf8')

// —— 渲染期写状态的静态扫描 ——
// 行为面（开关变关后弹窗收起、首挂不提示）由 tests/components/fusion/batchProgressPolling.test.ts
// 用受控 hooks 渲染器真挂页面来钉；但那个渲染器只重放 hooks，没有 React 的协调器，
// 严格模式下「渲染期写 state」那条告警在它上面根本不会出现。所以这条口径改成静态判定：
// 渲染期代码 = 组件体里每次渲染都会跑一遍的部分 —— 抹掉注释与字符串后，
// 挖掉 hooks 的实参（回调体延后执行）与组件顶层 return 出去的 JSX（属性里的箭头函数同样延后执行），
// 剩下的地方出现 set 函数调用，就是渲染期写 state。
function maskNonCode(source: string): string {
    const chars = source.split('')
    const blank = (from: number, to: number) => {
        for (let k = from; k < to && k < chars.length; k += 1) {
            if (chars[k] !== '\n') chars[k] = ' '
        }
    }
    let i = 0
    while (i < source.length) {
        const ch = source[i]
        const next = source[i + 1]
        if (ch === '/' && next === '/') {
            const end = source.indexOf('\n', i)
            const stop = end < 0 ? source.length : end
            blank(i, stop)
            i = stop
            continue
        }
        if (ch === '/' && next === '*') {
            const end = source.indexOf('*/', i + 2)
            const stop = end < 0 ? source.length : end + 2
            blank(i, stop)
            i = stop
            continue
        }
        if (ch === '"' || ch === "'" || ch === '`') {
            let k = i + 1
            while (k < source.length && source[k] !== ch) {
                if (source[k] === '\\') k += 1
                k += 1
            }
            blank(i, k + 1)
            i = k + 1
            continue
        }
        i += 1
    }
    return chars.join('')
}

function matchParen(text: string, open: number): number {
    let depth = 0
    for (let k = open; k < text.length; k += 1) {
        if (text[k] === '(') depth += 1
        else if (text[k] === ')') {
            depth -= 1
            if (depth === 0) return k
        }
    }
    return -1
}

/** 组件体的起止：函数体左花括号，与顶层 return 的位置（顶层 = 花括号深度 1，回调里的 return 不算）。 */
function componentLimits(masked: string): { open: number; ret: number } {
    const open = masked.indexOf('{', masked.indexOf('export default function Picker()'))
    let depth = 0
    let ret = -1
    for (let k = open; k < masked.length; k += 1) {
        const ch = masked[k]
        if (ch === '{' || ch === '(' || ch === '[') depth += 1
        else if (ch === '}' || ch === ')' || ch === ']') {
            depth -= 1
            if (depth === 0) break
        } else if (depth === 1 && masked.startsWith('return (', k)) {
            ret = k
            break
        }
    }
    return { open, ret }
}

/** 每个 hook 调用「括号内」的区间：回调体与初值都在这里面，不属于渲染期代码。 */
function hookCallRanges(masked: string, from: number, to: number): Array<[number, number]> {
    const re = /\buse(?:Effect|Callback|Memo|Ref|State)(?:<[^>]*>)?\(/g
    const ranges: Array<[number, number]> = []
    let match = re.exec(masked)
    while (match !== null) {
        if (match.index >= from && match.index < to) {
            const close = matchParen(masked, match.index + match[0].length - 1)
            if (close > match.index) ranges.push([match.index, close])
        }
        match = re.exec(masked)
    }
    return ranges
}

/** 渲染期代码里出现的 state 写入（空数组 = 渲染期没有任何写入）。 */
function renderPhaseWrites(source: string): string[] {
    const masked = maskNonCode(source)
    const { open, ret } = componentLimits(masked)
    const region = masked.slice(open, ret).split('')
    hookCallRanges(masked, open, ret).forEach(([start, end]) => {
        for (let k = start - open; k <= end - open; k += 1) region[k] = ' '
    })
    const code = region.join('')
    const re = /\b(set[A-Z]\w*|closeBatchDisabled)\(/g
    const writes: string[] = []
    let match = re.exec(code)
    while (match !== null) {
        writes.push(match[1])
        match = re.exec(code)
    }
    return writes
}

/** 含 closeBatchDisabled() 的那段 useEffect 实参；找不到返回空串。 */
function closeEffectSource(source: string): string {
    const masked = maskNonCode(source)
    const { open, ret } = componentLimits(masked)
    for (const [start, end] of hookCallRanges(masked, open, ret)) {
        if (masked.slice(start, end).includes('closeBatchDisabled()')) return source.slice(start, end)
    }
    return ''
}

describe('批次进度弹窗', () => {
    it('提交后打开弹窗，先给 0 / N 的进度读数', () => {
        const html = renderToStaticMarkup(
            <BatchProgressDialog open batchJobId="batch-abcdef123" total={5} onClose={() => {}} />,
        )
        expect(html).toContain('批量分析进度')
        expect(html).toContain('0 / 5')
        expect(html).toContain('已完成')
        expect(html).toContain('关闭')
        expect(html).toContain('width:0%')
    })

    it('完成后给出成功与失败摘要，失败项带标的与原因', () => {
        const html = renderToStaticMarkup(
            <BatchProgressBody
                snapshot={snapshot({
                    status: 'completed',
                    done: 3,
                    success: 2,
                    failed: 1,
                    symbols: [
                        { symbol: '600519', status: 'completed', error: null },
                        { symbol: '000858', status: 'completed', error: null },
                        { symbol: '000001', status: 'failed', error: '分析超时（500 秒）' },
                    ],
                })}
                pollError={null}
            />,
        )
        expect(html).toContain('3 / 5')
        expect(html).toContain('成功 2 只 · 失败 1 只')
        expect(html).toContain('000001')
        expect(html).toContain('分析超时（500 秒）')
    })

    it('批次已不可查询时切到终态提示，不再显示重试中', () => {
        const html = renderToStaticMarkup(
            <BatchProgressBody snapshot={snapshot({ done: 2, success: 2 })} pollError={null} pollTerminal="expired" />,
        )
        expect(html).toContain('该批次已过期或不可查询')
        expect(html).toContain('已过期')
        expect(html).not.toContain('重试中')
        expect(html).not.toContain('每 3 秒刷新一次')
        expect(html).not.toContain('已完成标的会在这里逐只出现')
    })

    it('取状态失败只提示重试中，不把任务画成失败', () => {
        const html = renderToStaticMarkup(
            <BatchProgressBody snapshot={snapshot({ done: 2, success: 2 })} pollError="网络抖动" />,
        )
        expect(html).toContain('状态获取失败，重试中')
        expect(html).toContain('进行中')
        expect(html).not.toContain('批次失败')
    })

    it('本账号关掉批量分析时写明「该功能已在本账号关闭」，不走「重试中」', () => {
        const html = renderToStaticMarkup(
            <BatchProgressBody snapshot={snapshot({ done: 2, success: 2 })} pollError={null} pollTerminal="disabled" />,
        )
        expect(html).toContain(BATCH_DISABLED_NOTICE)
        expect(html).toContain('已关闭')
        expect(html).not.toContain('状态获取失败，重试中')
        expect(html).not.toContain('每 3 秒刷新一次')
        expect(html).not.toContain('该批次已过期或不可查询')
    })
})

describe('选股中心接上进度弹窗', () => {
    it('提交成功后打开弹窗，不再只写一句提示', () => {
        expect(PICKER_SOURCE).toContain('<BatchProgressDialog')
        expect(PICKER_SOURCE).toContain('setBatchJob({ id: data.batch_job_id, total: data.total })')
        expect(PICKER_SOURCE).not.toContain('批量分析已提交')
    })
})

const SOURCE = readFileSync(new URL('../../../src/components/fusion/BatchProgressDialog.tsx', import.meta.url), 'utf8')

const A_SNAPSHOT: BatchReading<BatchJobSnapshot> = {
    batchJobId: 'batch-a',
    value: snapshot({
        batch_job_id: 'batch-a',
        done: 4,
        success: 3,
        failed: 1,
        symbols: [
            { symbol: '600519', status: 'completed', error: null },
            { symbol: '000858', status: 'failed', error: '分析超时（500 秒）' },
        ],
    }),
}

const A_ERROR: BatchReading<string> = { batchJobId: 'batch-a', value: '网络抖动' }
const A_TERMINAL: BatchReading<BatchTerminalKind> = { batchJobId: 'batch-a', value: 'expired' }
const A_DISABLED: BatchReading<BatchTerminalKind> = { batchJobId: 'batch-a', value: 'disabled' }

function readings(overrides: Partial<BatchReadings> = {}): BatchReadings {
    return { snapshot: null, error: null, terminal: null, ...overrides }
}

function renderBound(readingsInput: BatchReadings, batchJobId: string | null, total: number) {
    const bound = resolveBatchReadings(readingsInput, batchJobId, total)
    const html = renderToStaticMarkup(
        <BatchProgressBody
            snapshot={bound.view}
            pollError={bound.pollErrorMessage}
            pollTerminal={bound.pollTerminal}
        />,
    )
    return { bound, html }
}

describe('进度读数绑定批号', () => {
    it('切到新批号、第一轮轮询还没回来时，不渲染上一个批号的完成数与标的', () => {
        const { bound, html } = renderBound(
            readings({ snapshot: A_SNAPSHOT, error: A_ERROR, terminal: A_TERMINAL }),
            'batch-b',
            5,
        )
        expect(html).not.toContain('4 / 5')
        expect(html).not.toContain('600519')
        expect(html).not.toContain('000858')
        expect(html).not.toContain('分析超时（500 秒）')
        expect(html).not.toContain('该批次已过期或不可查询')
        expect(html).not.toContain('状态获取失败')
        expect(html).toContain('0 / 5')
        expect(bound.view.batch_job_id).toBe('batch-b')
        expect(bound.pollErrorMessage).toBeNull()
        expect(bound.pollTerminal).toBeNull()
    })

    it('新批号的轮询回来之后照常显示新批号的数据', () => {
        const { html } = renderBound(
            readings({
                snapshot: {
                    batchJobId: 'batch-b',
                    value: snapshot({
                        batch_job_id: 'batch-b',
                        total: 2,
                        done: 1,
                        success: 1,
                        symbols: [{ symbol: '000001', status: 'completed', error: null }],
                    }),
                },
            }),
            'batch-b',
            2,
        )
        expect(html).toContain('1 / 2')
        expect(html).toContain('000001')
        expect(html).not.toContain('600519')
    })

    it('同一个批号内后续轮询照常刷新，快照不是一次性的', () => {
        const first = renderBound(
            readings({ snapshot: { batchJobId: 'batch-a', value: snapshot({ done: 1, total: 5 }) } }),
            'batch-a',
            5,
        )
        const second = renderBound(
            readings({ snapshot: { batchJobId: 'batch-a', value: snapshot({ done: 3, total: 5 }) } }),
            'batch-a',
            5,
        )
        expect(first.html).toContain('1 / 5')
        expect(second.html).toContain('3 / 5')
    })

    it('关掉再开同一个批号，行为不变：仍显示这一批最近的读数', () => {
        const reopened = renderBound(readings({ snapshot: A_SNAPSHOT }), 'batch-a', 5)
        expect(reopened.html).toContain('4 / 5')
        expect(reopened.html).toContain('600519')
        const fresh = renderBound(readings(), 'batch-a', 5)
        expect(fresh.html).toContain('0 / 5')
    })

    it('三处读数同一种绑定方式：批号不符一律失效，批号相符一律生效', () => {
        const stale = resolveBatchReadings(
            readings({ snapshot: A_SNAPSHOT, error: A_ERROR, terminal: A_TERMINAL }),
            'batch-b',
            5,
        )
        expect(stale.pollErrorMessage).toBeNull()
        expect(stale.pollTerminal).toBeNull()
        expect(stale.view.batch_job_id).toBe('batch-b')
        expect(stale.view.done).toBe(0)
        expect(stale.view.symbols).toEqual([])

        const current = resolveBatchReadings(
            readings({ snapshot: A_SNAPSHOT, error: A_ERROR, terminal: A_TERMINAL }),
            'batch-a',
            5,
        )
        expect(current.pollErrorMessage).toBe('网络抖动')
        expect(current.pollTerminal).toBe('expired')
        expect(current.view.done).toBe(4)

        const closed = resolveBatchReadings(readings({ snapshot: A_SNAPSHOT, error: A_ERROR }), null, 0)
        expect(closed.pollErrorMessage).toBeNull()
        expect(closed.view.done).toBe(0)
    })

    it('弹窗渲染读数走同一个入口，不混用 useMemo', () => {
        expect(SOURCE).toContain('resolveBatchReadings(')
        expect(SOURCE).not.toContain('useMemo')
    })

    it('403 的读数按「功能已关闭」上屏，与自己那一批一起生效、换批号即失效', () => {
        const { bound, html } = renderBound(readings({ terminal: A_DISABLED }), 'batch-a', 5)
        expect(bound.pollTerminal).toBe('disabled')
        expect(html).toContain(BATCH_DISABLED_NOTICE)
        expect(html).toContain('已关闭')
        expect(html).not.toContain('状态获取失败')

        const other = resolveBatchReadings(readings({ terminal: A_DISABLED }), 'batch-b', 5)
        expect(other.pollTerminal).toBeNull()
    })
})

// 已经跑完的这一批：真实结果就在快照里，任何收尾状态都不许把它盖掉。
const DONE_SNAPSHOT: BatchReading<BatchJobSnapshot> = {
    batchJobId: 'batch-a',
    value: snapshot({
        batch_job_id: 'batch-a',
        status: 'completed',
        total: 5,
        done: 4,
        success: 3,
        failed: 1,
        symbols: [
            { symbol: '600519', status: 'completed', error: null },
            { symbol: '000001', status: 'failed', error: '分析超时（500 秒）' },
        ],
    }),
}

const FAILED_SNAPSHOT: BatchReading<BatchJobSnapshot> = {
    batchJobId: 'batch-a',
    value: snapshot({ batch_job_id: 'batch-a', status: 'failed', total: 5, done: 1, failed: 1, error: '运行器崩溃' }),
}

function terminalReading(kind: BatchTerminalKind): BatchReading<BatchTerminalKind> {
    return { batchJobId: 'batch-a', value: kind }
}

describe('快照优先：终态不许盖掉已经拿到的真实结果', () => {
    it('批次跑完后再拿到「本账号已关闭」：徽标与页脚都仍是这一批的真实结果', () => {
        const { bound, html } = renderBound(readings({ snapshot: DONE_SNAPSHOT, terminal: A_DISABLED }), 'batch-a', 5)
        // 徽标与页脚读同一个来源：快照已是终态，轮询终态这一轮不参与渲染
        expect(bound.pollTerminal).toBeNull()
        expect(html).toContain('已完成')
        expect(html).toContain('成功 3 只 · 失败 1 只')
        expect(html).not.toContain('已关闭')
        expect(html).not.toContain(BATCH_DISABLED_NOTICE)
    })

    it('待处理的五种终态（过期 / 运营未开启 / 本账号关闭 / 令牌失效 / 订阅到期 / 分不清）同样盖不掉完成快照', () => {
        for (const kind of ['expired', 'operator-off', 'disabled', 'auth', 'subscription', 'unknown'] as BatchTerminalKind[]) {
            const { bound, html } = renderBound(readings({ snapshot: DONE_SNAPSHOT, terminal: terminalReading(kind) }), 'batch-a', 5)
            expect([kind, bound.pollTerminal]).toEqual([kind, null])
            expect([kind, html.includes('成功 3 只 · 失败 1 只')]).toEqual([kind, true])
            expect([kind, html.includes(batchTerminalCopy(kind).notice)]).toEqual([kind, false])
        }
    })

    it('失败快照也算终态快照：批次失败的原因不被「已关闭」盖掉', () => {
        const { bound, html } = renderBound(readings({ snapshot: FAILED_SNAPSHOT, terminal: A_DISABLED }), 'batch-a', 5)
        expect(bound.pollTerminal).toBeNull()
        expect(html).toContain('批次失败')
        expect(html).toContain('运行器崩溃')
        expect(html).not.toContain(BATCH_DISABLED_NOTICE)
    })

    it('快照还在跑、或压根没有快照时，轮询终态照常兜底', () => {
        const running = readings({ snapshot: { batchJobId: 'batch-a', value: snapshot({ done: 2, success: 2 }) }, terminal: A_DISABLED })
        const guarded = renderBound(running, 'batch-a', 5)
        expect(guarded.bound.pollTerminal).toBe('disabled')
        expect(guarded.html).toContain(BATCH_DISABLED_NOTICE)

        const noSnapshot = renderBound(readings({ terminal: A_DISABLED }), 'batch-a', 5)
        expect(noSnapshot.bound.pollTerminal).toBe('disabled')
        expect(noSnapshot.html).toContain(BATCH_DISABLED_NOTICE)
    })

    it('徽标与页脚同一份收尾文案：不再各写一个 if', () => {
        expect(SOURCE).toContain('batchTerminalCopy(terminal).badge')
        expect(SOURCE).toContain('batchTerminalCopy(pollTerminal).notice')
        expect(SOURCE).toContain('batchTerminalCopy(pollTerminal).footer')
        expect(SOURCE).not.toContain("pollTerminal === 'disabled'")
    })
})

describe('收口与渲染同一个判据', () => {
    it('快照只认完成 / 失败为终态：还在跑、还没开始、压根没有快照都不算', () => {
        expect(batchSnapshotFinished(DONE_SNAPSHOT.value)).toBe(true)
        expect(batchSnapshotFinished(FAILED_SNAPSHOT.value)).toBe(true)
        expect(batchSnapshotFinished(snapshot({ status: 'running', done: 1 }))).toBe(false)
        expect(batchSnapshotFinished(snapshot({ status: 'pending' }))).toBe(false)
        expect(batchSnapshotFinished(null)).toBe(false)
    })

    it('收起弹窗这一步读的是同一个判据：渲染路径与 onDisabled 不许一处看快照一处看终态', () => {
        // 渲染路径：快照已是终态 → 轮询终态压成 null
        expect(SOURCE).toContain('const snapshotFinal = batchSnapshotFinished(snapshot)')
        // 收口路径：同一个判据不成立才回调页面（条件是合取的，不是只看 kind）
        expect(SOURCE).toContain("kind === 'disabled' && !batchSnapshotFinished(latestSnapshot)")
        expect(SOURCE).toContain('const latestSnapshot =')
    })
})

describe('403 各类来源各自的收尾文案', () => {
    it('运营层没上线：说「运营端未开启」，不说「你已在本账号关闭」', () => {
        const html = renderToStaticMarkup(
            <BatchProgressBody snapshot={snapshot({ done: 2, success: 2 })} pollError={null} pollTerminal="operator-off" />,
        )
        expect(html).toContain('运营端未开启')
        expect(html).not.toContain(BATCH_DISABLED_NOTICE)
        expect(html).not.toContain('状态获取失败，重试中')
        expect(html).not.toContain('每 3 秒刷新一次')
    })

    it('令牌失效：引导重新登录，不说成功能被关', () => {
        const html = renderToStaticMarkup(
            <BatchProgressBody snapshot={snapshot({ done: 2, success: 2 })} pollError={null} pollTerminal="auth" />,
        )
        expect(html).toContain('重新登录')
        expect(html).not.toContain('已关闭')
        expect(html).not.toContain('运营端')
        expect(html).not.toContain('状态获取失败，重试中')
    })

    it('订阅到期：说「续费后可继续」，不说成运营未开启或本账号关闭', () => {
        const html = renderToStaticMarkup(
            <BatchProgressBody snapshot={snapshot({ done: 2, success: 2 })} pollError={null} pollTerminal="subscription" />,
        )
        expect(html).toContain('订阅已到期')
        expect(html).toContain('续费')
        expect(html).not.toContain('运营端')
        expect(html).not.toContain('本账号')
        expect(html).not.toContain('状态获取失败，重试中')
    })

    it('分不清来源：中性提示，不指向任何一方', () => {
        const html = renderToStaticMarkup(
            <BatchProgressBody snapshot={snapshot({ done: 2, success: 2 })} pollError={null} pollTerminal="unknown" />,
        )
        expect(html).toContain(BATCH_UNKNOWN_NOTICE)
        expect(html).not.toContain('运营端')
        expect(html).not.toContain('本账号')
        expect(html).not.toContain('登录')
        expect(html).not.toContain('状态获取失败，重试中')
        // 既不是空白，也不留「每 3 秒刷新一次」这种还在轮询的话
        expect(html).not.toContain('每 3 秒刷新一次')
    })

    it('各类来源都停轮询：正文不再说还在刷状态', () => {
        for (const kind of ['operator-off', 'disabled', 'auth', 'subscription', 'unknown'] as BatchTerminalKind[]) {
            const html = renderToStaticMarkup(
                <BatchProgressBody snapshot={snapshot({ done: 1, success: 1 })} pollError={null} pollTerminal={kind} />,
            )
            expect([kind, html.includes('每 3 秒刷新一次')]).toEqual([kind, false])
            expect([kind, html.includes('没有可查的进度记录')]).toEqual([kind, true])
        }
    })
})

describe('403 的收尾接线', () => {
    it('弹窗把终态交给页面：403 时回调 onDisabled，404 时不回调', () => {
        expect(SOURCE).toContain("onDisabledRef.current?.(error instanceof Error ? error.message : '')")
        expect(SOURCE).toContain('onTerminal: (kind, error) =>')
        // 404 那一支留在弹窗里就地显示「已过期」，不收起弹窗
        expect(SOURCE).toContain("setTerminalReading({ batchJobId, value: kind })")
    })

    it('选股页接上收口：开关由开变关收起弹窗、清掉批号，并写明原因', () => {
        expect(PICKER_SOURCE).toContain('batchShouldCloseOnSwitchOff(batchOn, batchJob?.id ?? null)')
        expect(PICKER_SOURCE).toContain('setBatchJob(null)')
        expect(PICKER_SOURCE).toContain("setBatchMessage(reason.trim() || BATCH_DISABLED_NOTICE)")
        expect(PICKER_SOURCE).toContain('onDisabled={closeBatchDisabled}')
    })
})

describe('开关由开变关的收口放副作用', () => {
    it('渲染期没有任何 state 写入：收口只在 useEffect 的回调里执行', () => {
        expect(renderPhaseWrites(PICKER_SOURCE)).toEqual([])
        expect(closeEffectSource(PICKER_SOURCE)).toContain('closeBatchDisabled()')
    })

    it('只在「由开变关」那一次收口：首屏本来就关着不提示', () => {
        const effect = closeEffectSource(PICKER_SOURCE)
        expect(effect).not.toBe('')
        // 上一次的值放 ref：渲染期读不到，写它也不会再触发一轮渲染
        expect(PICKER_SOURCE).toContain('const prevBatchOnRef = useRef(batchOn)')
        const remember = effect.indexOf('prevBatchOnRef.current = batchOn')
        expect(remember).toBeGreaterThan(-1)
        const guard = effect.indexOf('if (!prevOn) return')
        expect(guard).toBeGreaterThan(-1)
        // 先记下这一轮的值再按上一轮判断，否则每次比的都是自己
        expect(remember).toBeLessThan(guard)
        // 早退在收口之前：prevOn 为假（首屏本来就关着）时一行收口都不执行
        expect(guard).toBeLessThan(effect.indexOf('closeBatchDisabled()'))
    })

    it('收口幂等：批号已经清掉时判定为假，重复执行不会清第二遍', () => {
        const effect = closeEffectSource(PICKER_SOURCE)
        expect(effect).toContain('batchShouldCloseOnSwitchOff(batchOn, batchJob?.id ?? null)')
        expect(batchShouldCloseOnSwitchOff(false, null)).toBe(false)
    })

    it('副作用只做收口：不借机发请求、不重载候选池、不导航', () => {
        const effect = closeEffectSource(PICKER_SOURCE)
        expect(effect).not.toContain('callFusionApi')
        expect(effect).not.toContain('loadPool')
        expect(effect).not.toContain('useNavigate')
        expect(effect).not.toContain('location')
    })
})
