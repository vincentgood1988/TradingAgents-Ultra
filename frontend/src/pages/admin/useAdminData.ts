import { useCallback, useEffect, useRef, useState } from 'react'

/** 单份读数的公共骨架：首次加载、手动重读、错误文案与忙碌态只在这里写一次。 */
export interface AdminData<T> {
    data: T | null
    error: string | null
    busy: boolean
    load: () => Promise<void>
}

export function useAdminData<T>(loader: () => Promise<T>, fallback: string, autoLoad = true): AdminData<T> {
    const [data, setData] = useState<T | null>(null)
    const [error, setError] = useState<string | null>(null)
    const [busy, setBusy] = useState(false)
    const loaderRef = useRef(loader)
    useEffect(() => {
        loaderRef.current = loader
    }, [loader])

    const load = useCallback(async () => {
        setBusy(true)
        setError(null)
        try {
            setData(await loaderRef.current())
        } catch (err) {
            setError(err instanceof Error ? err.message : fallback)
        } finally {
            setBusy(false)
        }
    }, [fallback])

    useEffect(() => {
        if (autoLoad) void load()
    }, [autoLoad, load])

    return { data, error, busy, load }
}

/** 毫秒转「42.6 秒」；没有读数时给破折号。 */
export function secondsOf(ms: unknown): string {
    if (ms === null || ms === undefined || ms === '') return '—'
    const value = Number(ms)
    if (!Number.isFinite(value) || value < 0) return '—'
    return `${(value / 1000).toFixed(1)} 秒`
}

export const STATUS_BADGES: Record<string, string> = {
    ok: 'badge badge-emerald',
    success: 'badge badge-emerald',
    normal: 'badge badge-emerald',
    degraded: 'badge badge-amber',
    error: 'badge badge-rose',
    running: 'badge badge-blue',
    idle: 'badge badge-slate',
}

export function statusBadge(key: string | null | undefined): string {
    return STATUS_BADGES[String(key || 'idle')] || 'badge badge-slate'
}
