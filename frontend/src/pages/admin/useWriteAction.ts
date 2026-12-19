import { useCallback, useState } from 'react'

import type { ListMessage } from './useListPage'

interface WriteOptions {
    fallback: string
    validate?: string | null
    onError?: (message: string | null) => void
    onSuccess?: () => void | Promise<void>
    tone?: 'info' | 'danger'
    message?: string
}

/** 写操作公共骨架：忙碌标签、成功/失败提示、弹窗内联错误与收尾回读。 */
export function useWriteAction() {
    const [busy, setBusy] = useState<string | null>(null)
    const [message, setMessage] = useState<ListMessage | null>(null)

    const run = useCallback(
        async (label: string, action: () => Promise<{ message: string }>, options: WriteOptions) => {
            if (options.validate) {
                options.onError?.(options.validate)
                return false
            }
            setBusy(label)
            setMessage(null)
            options.onError?.(null)
            try {
                const result = await action()
                setMessage({ tone: options.tone || 'info', text: options.message || result.message })
                await options.onSuccess?.()
                return true
            } catch (err) {
                const text = err instanceof Error ? err.message : options.fallback
                if (options.onError) options.onError(text)
                else setMessage({ tone: 'danger', text })
                return false
            } finally {
                setBusy(null)
            }
        },
        []
    )

    return { busy, message, setMessage, run }
}
