/**
 * 受控 hooks 渲染器：前端测试环境没有 jsdom，页面级用例靠它在 node 里把组件真的挂起来跑，
 * 按钮、文案、样式都从渲染出来的元素树上读，不读源码字符串。
 *
 * 用法（两行，缺一不可）：模块体里 `const RENDER = createRenderHarness()`，
 * 再把 react 的五个 hook 换成 RENDER.hooks，然后 mount + round 驱动。
 *
 * 与真 React 对齐的三条语义：
 * 1) useState / useRef 按渲染游标占槽，值存在槽里，置脏的更新留到下一轮渲染；
 *    useRef 的槽里就是那一个可变对象，同一挂载周期内每轮渲染返回同一份引用（真 React 亦然）；
 * 2) useEffect 也按游标占槽：deps 变了先跑上一轮的 cleanup 再跑新的；
 *    本轮没再出现的槽位（条件 hooks、分支卸载）等于被移除，frame() 结束时补跑 cleanup 并摘掉槽位；
 * 3) useMemo / useCallback 在 deps 不变时保持身份与值不变，但每轮都把最新闭包记进槽位的可变引用，
 *    调用一律转发到最新闭包——组件体每轮重跑，只有最新闭包才读得到最新 state。
 */

export type HarnessRef = { current: unknown }

export type HarnessHooks = {
    useState: (initial: unknown) => unknown[]
    /** 与 useState 同一套槽位分配：同一挂载周期内重复调用返回同一个对象，写入跨渲染保留。 */
    useRef: (initial: unknown) => HarnessRef
    useMemo: (factory: () => unknown, deps: unknown[]) => unknown
    useCallback: (fn: unknown, deps: unknown[]) => unknown
    useEffect: (run: () => (() => void) | void, deps?: unknown[]) => void
}

export type RenderHarness = {
    hooks: HarnessHooks
    /** 用例自己 stub 的 setTimeout 往里塞，用来手动推进定时器 */
    timers: { fn: () => void }[]
    mount: (next: () => unknown) => void
    /** 一轮渲染 + 跑掉 deps 变化了的 effect；渲染中同步置脏的更新留到下一轮 */
    round: () => void
    tree: () => unknown
    dirty: () => boolean
    reset: () => void
}

/** 把受控 hooks 盖到真的 react 模块上，供 `vi.mock('react', ...)` 的工厂直接返回。 */
export function withHarnessHooks<T extends object>(actual: T, harness: RenderHarness): T {
    return {
        ...actual,
        useState: harness.hooks.useState,
        useRef: harness.hooks.useRef,
        useMemo: harness.hooks.useMemo,
        useCallback: harness.hooks.useCallback,
        useEffect: harness.hooks.useEffect,
    } as T
}

export function createRenderHarness(): RenderHarness {
    type Cell = { value: unknown }
    type Memo = { deps?: unknown[]; value: unknown; latest: () => unknown; ready: boolean }
    type Side = { deps?: unknown[]; done?: unknown[]; cleanup?: () => void; run: () => (() => void) | void }

    const cells = new Map<number, Cell>()
    const refs = new Map<number, HarnessRef>()
    const memos = new Map<number, Memo>()
    const sides = new Map<number, Side>()
    const timers: { fn: () => void }[] = []
    let cursor = 0
    let stale = false
    let view: () => unknown = () => null
    let shot: unknown = null
    /** 本轮渲染实际调用过的 effect 槽位；frame() 收尾时据此判断哪些槽位已经消失。 */
    let live: Set<number> | null = null

    const same = (a?: unknown[], b?: unknown[]) => {
        if (!a || !b) return a === b
        return a.length === b.length && a.every((value, index) => Object.is(value, b[index]))
    }

    const cellAt = (create: () => Cell): Cell => {
        const at = cursor++
        const found = cells.get(at)
        if (found) return found
        const made = create()
        cells.set(at, made)
        return made
    }

    /** 引用槽与 state 槽同机制不同表：真 React 里两者互不占位，这里也一样。 */
    const refAt = (initial: unknown): HarnessRef => {
        const at = cursor++
        const found = refs.get(at)
        if (found) return found
        // 真 React 不会调用函数初值：传给 useRef 的函数就是值本身
        const made: HarnessRef = { current: initial }
        refs.set(at, made)
        return made
    }

    /** 记忆槽按游标占位：deps 首次或变化时重建身份，之后只把最新闭包换进去。 */
    const memoAt = (): Memo => {
        const at = cursor++
        const found = memos.get(at)
        if (found) return found
        const made: Memo = { deps: undefined, value: undefined, latest: () => undefined, ready: false }
        memos.set(at, made)
        return made
    }

    const hooks: HarnessHooks = {
        useState(initial: unknown) {
            const cell = cellAt(() => ({
                value: typeof initial === 'function' ? (initial as () => unknown)() : initial,
            }))
            return [
                cell.value,
                (next: unknown) => {
                    cell.value = typeof next === 'function'
                        ? (next as (prev: unknown) => unknown)(cell.value)
                        : next
                    stale = true
                },
            ]
        },
        useRef(initial: unknown) {
            return refAt(initial)
        },
        useMemo(factory: () => unknown, deps: unknown[]) {
            const memo = memoAt()
            memo.latest = factory
            if (!memo.ready || !same(memo.deps, deps)) {
                memo.deps = deps
                memo.ready = true
                const made = factory()
                // 记忆出来的是函数（memo 的回调）时同样转发到最新 factory：
                // 身份跟着 deps 走，函数体读到的仍是最新 state。
                memo.value = typeof made === 'function'
                    ? (...args: unknown[]) => {
                        const fresh = memo.latest()
                        return (typeof fresh === 'function' ? fresh : made)(...args)
                    }
                    : made
            }
            return memo.value
        },
        useCallback(fn: unknown, deps: unknown[]) {
            const memo = memoAt()
            memo.latest = fn as () => unknown
            if (!memo.ready || !same(memo.deps, deps)) {
                memo.deps = deps
                memo.ready = true
                // 身份随 deps 变；函数体转发到 memo.latest，所以调一次就读到当轮 state
                memo.value = (...args: unknown[]) => (memo.latest as (...rest: unknown[]) => unknown)(...args)
            }
            return memo.value
        },
        useEffect(run: () => (() => void) | void, deps?: unknown[]) {
            const at = cursor++
            live?.add(at)
            sides.set(at, { ...sides.get(at), deps, run })
        },
    }

    const frame = () => {
        stale = false
        cursor = 0
        live = new Set<number>()
        shot = view()
        for (const side of sides.values()) {
            if (!side || same(side.deps, side.done)) continue
            side.cleanup?.()
            side.done = side.deps
            const cleanup = side.run()
            side.cleanup = typeof cleanup === 'function' ? cleanup : undefined
        }
        // 本轮没再调用到的槽位就是被移除的 effect（条件 hooks、分支卸载）：真 React 会在这时跑 cleanup，
        // 这里补上并把槽位摘掉。判据用「本轮实际调用过的槽位集合」而不是单纯的高水位：
        // 高水位只覆盖尾部消失，分支卸载后后面的 hook 顶上来时，序号前移的空槽一样要清掉。
        for (const [at, side] of [...sides]) {
            if (live.has(at)) continue
            side.cleanup?.()
            sides.delete(at)
        }
        live = null
    }

    return {
        hooks,
        timers,
        mount(next: () => unknown) {
            view = next
        },
        round() {
            for (let pass = 0; pass < 10; pass += 1) {
                frame()
                if (!stale) return
            }
        },
        tree: () => shot,
        dirty: () => stale,
        reset() {
            for (const side of sides.values()) side?.cleanup?.()
            sides.clear()
            cells.clear()
            refs.clear()
            memos.clear()
            timers.length = 0
            cursor = 0
            stale = false
            shot = null
        },
    }
}
