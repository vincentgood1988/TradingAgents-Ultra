import { useCallback, useState } from 'react'

interface RejectDialogOptions {
    fallback: string
    emptyReason: string
    done: () => void | Promise<void>
    succeeded?: (message: string) => void
}

/** 驳回弹窗的公共骨架：目标行、原因草稿、内联错误、忙碌态与提交都在这一处。 */
export function useRejectDialog<TRow extends { id: string }>(
    submit: (id: string, reason: string) => Promise<{ message: string }>,
    options: RejectDialogOptions
) {
    const [target, setTarget] = useState<TRow | null>(null)
    const [reason, setReason] = useState('')
    const [error, setError] = useState<string | null>(null)
    const [busy, setBusy] = useState(false)

    const open = useCallback((row: TRow) => {
        setTarget(row)
        setReason('')
        setError(null)
    }, [])

    const close = useCallback(() => {
        setTarget(null)
        setError(null)
    }, [])

    const confirm = useCallback(async () => {
        if (!target) return
        const text = reason.trim()
        if (!text) {
            setError(options.emptyReason)
            return
        }
        setBusy(true)
        setError(null)
        try {
            const result = await submit(target.id, text)
            setTarget(null)
            options.succeeded?.(result.message)
            await options.done()
        } catch (err) {
            setError(err instanceof Error ? err.message : options.fallback)
        } finally {
            setBusy(false)
        }
    }, [target, reason, submit, options])

    return { target, reason, error, busy, open, close, setReason, confirm }
}
