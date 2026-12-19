import { useCallback, useEffect, useState } from 'react'

import { fetchFusionPrefs, saveFusionPref, type FusionPrefRow } from '@/services/fusionPrefs'

/**
 * 功能开关（双层模型）的进程内共享状态。
 *
 * 侧栏、设置页、闸门弹窗读同一份数据，避免每处各拉一遍；
 * 写入走 `POST /v1/fusion/prefs`，成功后用返回的单条结果就地更新并广播。
 * 未取到数据时一律按「运营层未开」处理（与设计稿默认全关一致），不做宽松放行。
 */
let cache: FusionPrefRow[] | null = null
let inflight: Promise<FusionPrefRow[]> | null = null
const listeners = new Set<(rows: FusionPrefRow[] | null) => void>()

function publish(rows: FusionPrefRow[] | null) {
    cache = rows
    listeners.forEach(listener => listener(rows))
}

export function loadFusionPrefs(force = false): Promise<FusionPrefRow[]> {
    if (!force && cache) return Promise.resolve(cache)
    if (inflight) return inflight
    const request = fetchFusionPrefs()
        .then(rows => {
            publish(rows)
            inflight = null
            return rows
        })
        .catch((error: unknown) => {
            inflight = null
            throw error
        })
    inflight = request
    return request
}

/** 退出登录 / 切换账号时清空缓存，避免把上一个用户的用户层设置带给下一个账号。 */
export function resetFusionPrefs() {
    publish(null)
}

/** 写入用户层并就地更新缓存；返回落库后的单条结果。 */
export async function writeFusionPref(key: string, enabled: boolean): Promise<FusionPrefRow> {
    const saved = await saveFusionPref(key, enabled)
    const current = cache ?? []
    const found = current.some(row => row.key === saved.key)
    publish(found ? current.map(row => (row.key === saved.key ? saved : row)) : [...current, saved])
    return saved
}

export type FusionPrefsState = {
    rows: FusionPrefRow[] | null
    loading: boolean
    error: string
    rowOf: (key: string) => FusionPrefRow | null
    /** 运营层是否上线该功能；取不到数据按未上线处理 */
    operatorOn: (key: string) => boolean
    /** 合并生效值（运营层 AND 用户层）；取不到数据按不生效处理 —— 入口与放行都读它 */
    effectiveOn: (key: string) => boolean
    reload: () => Promise<void>
    setEnabled: (key: string, enabled: boolean) => Promise<FusionPrefRow>
}

export function useFusionPrefs(): FusionPrefsState {
    const [rows, setRows] = useState<FusionPrefRow[] | null>(cache)
    const [loading, setLoading] = useState<boolean>(cache === null)
    const [error, setError] = useState('')

    useEffect(() => {
        let active = true
        const listener = (next: FusionPrefRow[] | null) => {
            if (!active) return
            setRows(next)
        }
        listeners.add(listener)
        if (cache === null) {
            // loading 初值已按 cache 是否为空设定，这里不再同步 setState（避免级联渲染）
            loadFusionPrefs()
                .catch((exc: unknown) => {
                    if (active) setError(exc instanceof Error ? exc.message : '读取功能开关失败')
                })
                .finally(() => {
                    if (active) setLoading(false)
                })
        }
        return () => {
            active = false
            listeners.delete(listener)
        }
    }, [])

    const reload = useCallback(async () => {
        setLoading(true)
        try {
            await loadFusionPrefs(true)
            setError('')
        } catch (exc) {
            setError(exc instanceof Error ? exc.message : '读取功能开关失败')
        } finally {
            setLoading(false)
        }
    }, [])

    const rowOf = useCallback(
        (key: string): FusionPrefRow | null => (rows ?? []).find(row => row.key === key) ?? null,
        [rows],
    )

    const operatorOn = useCallback(
        (key: string): boolean => (rows ?? []).find(row => row.key === key)?.operator_enabled === true,
        [rows],
    )

    // 生效值直接读后端给的 effective，不在前端重算 `operator && user`：合并口径只留一处，
    // 否则运营端改判定时前端会与后端放行对着走。
    const effectiveOn = useCallback(
        (key: string): boolean => (rows ?? []).find(row => row.key === key)?.effective === true,
        [rows],
    )

    const setEnabled = useCallback(async (key: string, enabled: boolean) => {
        try {
            const saved = await writeFusionPref(key, enabled)
            setError('')
            return saved
        } catch (exc) {
            const message = exc instanceof Error ? exc.message : '写入功能开关失败'
            setError(message)
            throw exc
        }
    }, [])

    return { rows, loading, error, rowOf, operatorOn, effectiveOn, reload, setEnabled }
}
