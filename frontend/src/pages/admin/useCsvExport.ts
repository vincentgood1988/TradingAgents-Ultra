import { useCallback, useState } from 'react'

import { downloadCsv } from '@/services/adminCsv'

export interface CsvMessage {
    tone: 'info' | 'danger'
    text: string
}

export interface CsvRows {
    rows: Array<Array<unknown>>
    count: number
}

/** 列表页导出：取当前筛选结果、落成 CSV，并把成功/失败都交给页面提示。 */
export function useCsvExport() {
    const [busy, setBusy] = useState(false)
    const [message, setMessage] = useState<CsvMessage | null>(null)

    const run = useCallback(async (filename: string, header: string[], load: () => Promise<CsvRows>) => {
        setBusy(true)
        setMessage(null)
        try {
            const payload = await load()
            downloadCsv(filename, header, payload.rows)
            setMessage({ tone: 'info', text: `导出已开始，本次 ${payload.count} 条。` })
        } catch (err) {
            setMessage({ tone: 'danger', text: err instanceof Error ? err.message : '导出失败，请稍后重试' })
        } finally {
            setBusy(false)
        }
    }, [])

    return { busy, message, run }
}

/** 把「一页数据 + 行映射」收成导出载荷，列表页不必各写一遍。 */
export async function csvPayload<T>(load: () => Promise<{ items: T[] }>, toRow: (item: T) => unknown[]): Promise<CsvRows> {
    const payload = await load()
    return { count: payload.items.length, rows: payload.items.map(toRow) }
}

export function todayIso(): string {
    return new Date().toISOString().slice(0, 10)
}
