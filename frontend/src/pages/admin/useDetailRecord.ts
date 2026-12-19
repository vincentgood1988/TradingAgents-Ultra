import { useCallback, useState } from 'react'

/** 列表页的详情弹窗：打开即取数，关闭即清空，失败原因留在弹窗里。 */
export function useDetailRecord<TDetail>(fetchDetail: (id: string) => Promise<TDetail>, fallback: string) {
    const [recordId, setRecordId] = useState<string | null>(null)
    const [record, setRecord] = useState<TDetail | null>(null)
    const [failure, setFailure] = useState<string | null>(null)

    const open = useCallback(
        async (id: string) => {
            setRecordId(id)
            setFailure(null)
            try {
                setRecord(await fetchDetail(id))
            } catch (err) {
                setRecord(null)
                setFailure(err instanceof Error ? err.message : fallback)
            }
        },
        [fetchDetail, fallback]
    )

    const close = useCallback(() => {
        setRecordId(null)
        setRecord(null)
        setFailure(null)
    }, [])

    return { recordId, record, failure, open, close, visible: recordId !== null }
}
