import { describe, expect, it } from 'vitest'
import { createRenderHarness } from './renderHarness'

/**
 * 渲染脚手架自己的用例：不挂任何页面，直接拿 RENDER.hooks 手写一个「组件」，
 * 验证它与真 React 的语义对齐——effect 槽位消失要跑 cleanup、deps 不变的回调读到的必须是最新 state。
 */

describe('渲染脚手架 · effect 槽位与 React 对齐', () => {
    it('分支里的 effect 被移除时补跑 cleanup，不是静悄悄留在槽位里', () => {
        const render = createRenderHarness()
        const log: string[] = []
        let extra = true
        render.mount(() => {
            render.hooks.useEffect(() => {
                log.push('主 effect')
                return () => log.push('主 cleanup')
            }, [])
            if (extra) {
                render.hooks.useEffect(() => {
                    log.push('分支 effect')
                    return () => log.push('分支 cleanup')
                }, [])
            }
            return null
        })

        render.round()
        expect(log).toEqual(['主 effect', '分支 effect'])

        extra = false
        render.round()
        // 槽位消失：真 React 会跑被移除 effect 的 cleanup，这里必须一样
        expect(log).toEqual(['主 effect', '分支 effect', '分支 cleanup'])

        // 只清一次，不会每轮回放
        render.round()
        expect(log).toEqual(['主 effect', '分支 effect', '分支 cleanup'])

        // 分支重新出现时槽位是干净的，effect 会重新执行
        extra = true
        render.round()
        expect(log).toEqual(['主 effect', '分支 effect', '分支 cleanup', '分支 effect'])
    })

    it('槽位序号前移（后面的 hook 顶上来）时，原槽位的 cleanup 也会被跑掉', () => {
        const render = createRenderHarness()
        const log: string[] = []
        let show = true
        render.mount(() => {
            // 分支 effect 在游标 0；show 关掉后，useState 顶到游标 0
            if (show) {
                render.hooks.useEffect(() => {
                    log.push('弹窗 effect')
                    return () => log.push('弹窗 cleanup')
                }, [])
            }
            const [count] = render.hooks.useState(0) as [number, () => void]
            return count
        })

        render.round()
        expect(log).toEqual(['弹窗 effect'])

        show = false
        render.round()
        expect(log).toEqual(['弹窗 effect', '弹窗 cleanup'])
        expect(render.tree()).toBe(0)
    })

    it('reset() 会把还活着的 effect 一并清理干净，下一例从空脚手架开始', () => {
        const render = createRenderHarness()
        const log: string[] = []
        render.mount(() => {
            render.hooks.useEffect(() => {
                log.push('effect')
                return () => log.push('cleanup')
            }, [])
            return null
        })

        render.round()
        render.reset()

        expect(log).toEqual(['effect', 'cleanup'])
    })
})

describe('渲染脚手架 · useCallback / useMemo 与 React 对齐', () => {
    /** 组件：一个计数 state + 一个 deps 恒为 [] 的 useCallback，回调返回当轮读到的计数。 */
    function counterView(render: ReturnType<typeof createRenderHarness>) {
        return () => {
            const [count, setCount] = render.hooks.useState(0) as [number, (next: number) => void]
            const read = render.hooks.useCallback(() => count, []) as () => number
            render.hooks.useMemo(() => count, [count])
            return { count, read, setCount }
        }
    }

    it('deps 不变时回调身份不变，但调用时读到的是最新 state', () => {
        const render = createRenderHarness()
        render.mount(counterView(render))
        render.round()

        const first = render.tree() as { count: number; read: () => number; setCount: (next: number) => void }
        expect(first.read()).toBe(0)
        const identity = first.read

        first.setCount(1)
        render.round()
        const second = render.tree() as { count: number; read: () => number; setCount: (next: number) => void }
        // deps 没变 → 身份不变（真 React 也是同一个引用）
        expect(second.read).toBe(identity)
        // 但函数体读到的是最新 state，不是第一次渲染时的 0
        expect(second.read()).toBe(1)

        second.setCount(2)
        render.round()
        const third = render.tree() as { count: number; read: () => number }
        expect(third.read).toBe(identity)
        expect(third.read()).toBe(2)
    })

    it('deps 变了时 useCallback 换身份，useMemo 重算', () => {
        const render = createRenderHarness()
        const seen: number[] = []
        render.mount(() => {
            const [count, setCount] = render.hooks.useState(0) as [number, (next: number) => void]
            const read = render.hooks.useCallback(() => count, [count]) as () => number
            const doubled = render.hooks.useMemo(() => {
                seen.push(count)
                return count * 2
            }, [count]) as number
            return { count, read, doubled, setCount }
        })

        render.round()
        const before = render.tree() as { read: () => number; doubled: number; setCount: (next: number) => void }
        expect(before.doubled).toBe(0)
        const identity = before.read

        before.setCount(3)
        render.round()
        const after = render.tree() as { read: () => number; doubled: number }
        expect(after.read).not.toBe(identity)
        expect(after.read()).toBe(3)
        expect(after.doubled).toBe(6)
        expect(seen).toEqual([0, 3])
    })

    it('useMemo 记出来的是函数时，调用同样落到最新 factory', () => {
        const render = createRenderHarness()
        render.mount(() => {
            const [count, setCount] = render.hooks.useState(0) as [number, (next: number) => void]
            const read = render.hooks.useMemo(() => () => count, []) as () => number
            return { read, setCount }
        })

        render.round()
        const first = render.tree() as { read: () => number; setCount: (next: number) => void }
        expect(first.read()).toBe(0)
        const identity = first.read

        first.setCount(7)
        render.round()
        const second = render.tree() as { read: () => number }
        expect(second.read).toBe(identity)
        expect(second.read()).toBe(7)
    })
})

describe('渲染脚手架 · useMemo 的数组/对象缓存与 React 对齐', () => {
    /** 组件：一个计数 state + 一个 deps 跟着计数走的 useMemo，工厂产出对象并记一次调用。 */
    function boxView(render: ReturnType<typeof createRenderHarness>, built: number[]) {
        return () => {
            const [count, setCount] = render.hooks.useState(0) as [number, (next: number) => void]
            const box = render.hooks.useMemo(() => {
                built.push(count)
                return { count, tag: 'box' }
            }, [count]) as { count: number; tag: string }
            return { box, count, setCount }
        }
    }

    it('deps 不变时拿到同一个对象引用，宿主反复渲染也不换，工厂只跑一次', () => {
        const render = createRenderHarness()
        const built: number[] = []
        render.mount(boxView(render, built))
        render.round()

        const ref = (render.tree() as { box: unknown }).box
        // 宿主重渲染两次：state 没动，deps 也就没动
        render.round()
        render.round()

        expect((render.tree() as { box: unknown }).box).toBe(ref)
        expect(built).toEqual([0])
    })

    it('deps 变了时换新引用、工厂重跑，旧引用保持原值不被就地改写', () => {
        const render = createRenderHarness()
        const built: number[] = []
        render.mount(boxView(render, built))
        render.round()

        const first = render.tree() as { box: { count: number; tag: string }; setCount: (next: number) => void }
        const ref = first.box
        first.setCount(1)
        render.round()

        const second = render.tree() as { box: { count: number; tag: string } }
        expect(second.box).not.toBe(ref)
        expect(second.box).toEqual({ count: 1, tag: 'box' })
        expect(ref).toEqual({ count: 0, tag: 'box' })
        expect(built).toEqual([0, 1])
    })

    it('缓存数组时同样按 deps 换身份：不动 deps 就还是同一个数组', () => {
        const render = createRenderHarness()
        render.mount(() => {
            const [count, setCount] = render.hooks.useState(0) as [number, (next: number) => void]
            const list = render.hooks.useMemo(() => [count, count + 1], [count]) as number[]
            return { list, setCount }
        })
        render.round()

        const first = render.tree() as { list: number[]; setCount: (next: number) => void }
        const ref = first.list
        expect(Array.isArray(ref)).toBe(true)
        render.round()
        expect((render.tree() as { list: number[] }).list).toBe(ref)

        first.setCount(5)
        render.round()
        const after = (render.tree() as { list: number[] }).list
        expect(after).not.toBe(ref)
        expect(after).toEqual([5, 6])
        expect(ref).toEqual([0, 1])
    })

    it('deps 为空数组时 state 变化也不会重跑工厂', () => {
        const render = createRenderHarness()
        const built: number[] = []
        render.mount(() => {
            const [count, setCount] = render.hooks.useState(0) as [number, (next: number) => void]
            const cached = render.hooks.useMemo(() => {
                built.push(count)
                return { at: count }
            }, []) as { at: number }
            return { cached, count, setCount }
        })
        render.round()

        const first = render.tree() as { cached: unknown; setCount: (next: number) => void }
        const ref = first.cached
        first.setCount(9)
        render.round()

        const second = render.tree() as { cached: { at: number } }
        expect(second.cached).toBe(ref)
        expect(built).toEqual([0])
        expect(second.cached).toEqual({ at: 0 })
    })
})
