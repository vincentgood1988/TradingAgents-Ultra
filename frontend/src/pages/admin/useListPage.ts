import { useCallback, useEffect, useRef, useState } from 'react'

import { useCsvExport } from './useCsvExport'

export const PAGE_SIZE = 20

export interface ListMessage {
    tone: 'info' | 'danger'
    text: string
}

type Paged = { page?: number; page_size?: number }

/**
 * 列表读取的三个标记，职责各不相同，混用任何一个都会让状态卡死或者串数据：
 * - seq：谁的结果允许落地。每次发起读取都自增，refresh 与 load 共用一份，
 *   所以「先发后到」的旧响应永远抢不走表里的数据；
 * - refreshSeq：刷新的忙态归谁收尾。只有最新那一次刷新能把它关掉，
 *   别的请求发号无权让刷新悬空，刷新也不会因为别人发号就跳过自己的收尾；
 * - alive：还挂着没有。卸载时落成 false，重新挂载时由 effect 重新置真。
 */
interface LoadGuard {
    seq: number
    refreshSeq: number
    alive: boolean
}

/** 读取守卫的初值：一份在整个挂载周期内不变的标记对象。 */
const freshGuard = (): LoadGuard => ({ seq: 0, refreshSeq: 0, alive: true })

/** 列表页公共骨架：筛选草稿、查询条件、分页取数、错误与操作提示、导出状态。 */
export function useListPage<F extends Record<string, string>, TList, TQuery extends Paged>(
    fetcher: (query: TQuery) => Promise<TList>,
    initialFilters: F,
    fallback: string,
    toQuery: (draft: F) => Partial<TQuery>
) {
    const [draft, setDraft] = useState<F>(initialFilters)
    const [query, setQuery] = useState<TQuery>({ page: 1, page_size: PAGE_SIZE } as TQuery)
    const [list, setList] = useState<TList | null>(null)
    const [error, setError] = useState<string | null>(null)
    // 进页就发一次读取，所以初值是「正在读」，不是「读完了」。
    const [loading, setLoading] = useState(true)
    const [busy, setBusy] = useState<string | null>(null)
    const [refreshing, setRefreshing] = useState(false)
    const [message, setMessage] = useState<ListMessage | null>(null)
    const csv = useCsvExport()
    // 请求序号与存活标记：要跨渲染保持同一份，且在渲染之外被读写，所以放 ref，不放 state。
    const guard = useRef<LoadGuard>(freshGuard())
    const fetcherRef = useRef(fetcher)
    useEffect(() => {
        fetcherRef.current = fetcher
    }, [fetcher])

    // 存活标记每次进入 effect 都要重新置真：StrictMode 下同一个组件实例会走
    // mount → cleanup → mount，只在初始化时置一次的话，第二次挂载后每个响应都会被
    // 当成「已卸载」丢掉，页面永远是空的。
    useEffect(() => {
        // cleanup 里读到的是同一个守卫对象：guard.current 的引用一次挂载周期内不会换，先取出来再读写。
        const state = guard.current
        state.alive = true
        return () => {
            state.alive = false
        }
    }, [])

    const run = useCallback(
        async (fromRefresh: boolean) => {
            guard.current.seq += 1
            const mine = guard.current.seq
            // 只有「还挂着」且「仍是最新那一次」的请求能动列表与错误；过期响应连 finally 也一起丢掉。
            const current = () => guard.current.alive && guard.current.seq === mine
            // 刷新忙态由刷新自己的号归属：别的请求发号不会让它悬空，也不会替它收尾。
            let mineRefresh = 0
            if (fromRefresh) {
                guard.current.refreshSeq += 1
                mineRefresh = guard.current.refreshSeq
                setRefreshing(true)
            }
            setLoading(true)
            setError(null)
            try {
                const next = await fetcherRef.current(query)
                if (current()) setList(next)
            } catch (err) {
                if (current()) setError(err instanceof Error ? err.message : fallback)
            } finally {
                if (guard.current.alive) {
                    if (mineRefresh !== 0 && guard.current.refreshSeq === mineRefresh) setRefreshing(false)
                    if (current()) setLoading(false)
                }
            }
        },
        [query, fallback]
    )

    /** 进页、筛选、翻页、切视图都走这里：这些加载不算用户在刷新，按钮不进忙态。 */
    const load = useCallback(() => run(false), [run])

    /** 只有页头的刷新按钮走这里：进忙态、由这一次刷新自己收尾。 */
    const refresh = useCallback(() => run(true), [run])

    useEffect(() => {
        void load()
    }, [load])

    const patch = (key: string, value: string) => setDraft((prev) => ({ ...prev, [key]: value }))

    const apply = (next: Partial<TQuery>) => setQuery((prev) => ({ ...prev, ...next, page: 1 }))

    const applyFilters = () => apply(toQuery(draft))

    const reset = () => {
        setDraft(initialFilters)
        setQuery({ page: 1, page_size: PAGE_SIZE } as TQuery)
    }

    const goto = (page: number) => setQuery((prev) => ({ ...prev, page }))

    return {
        draft,
        patch,
        query,
        list,
        error,
        loading,
        busy,
        setBusy,
        refreshing,
        message,
        setMessage,
        csv,
        load,
        refresh,
        apply,
        applyFilters,
        reset,
        goto,
    }
}
