import { useMemo } from 'react'

/**
 * 融合页统一的演示开关：URL 上带 `demo=true` 时改用后端内置样例。
 * 演示口径不读库、不写库、不发外部请求，页面对两个模式用同一套渲染。
 */
export function useDemoMode(): boolean {
    return useMemo(() => {
        try {
            return new URLSearchParams(window.location.search).get('demo') === 'true'
        } catch {
            return false
        }
    }, [])
}
