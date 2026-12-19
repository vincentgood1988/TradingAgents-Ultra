/**
 * 运营端页面共用的 localStorage 桩：一份实现，用例只传初始令牌。
 * 返回的 Map 就是「浏览器里现在有什么」：要断言清令牌，直接查它。
 */
import { vi } from 'vitest'

export const ADMIN_TOKEN_KEY = 'ta-admin-token'

export function stubAdminStorage(token: string | null = null): Map<string, string> {
    const store = new Map<string, string>()
    if (token) store.set(ADMIN_TOKEN_KEY, token)
    vi.stubGlobal('localStorage', {
        getItem: (key: string) => (store.has(key) ? (store.get(key) as string) : null),
        setItem: (key: string, value: string) => {
            store.set(key, String(value))
        },
        removeItem: (key: string) => {
            store.delete(key)
        },
        clear: () => store.clear(),
        key: (index: number) => Array.from(store.keys())[index] ?? null,
        get length() {
            return store.size
        },
    })
    return store
}
