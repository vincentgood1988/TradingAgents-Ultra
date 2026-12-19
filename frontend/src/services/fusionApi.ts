import { describeHttpFailure, getBaseUrl } from '@/services/api'

export function authHeaders(): Record<string, string> {
    const token = (() => {
        try {
            return localStorage.getItem('ta-access-token')
        } catch {
            return null
        }
    })()
    return token ? { Authorization: `Bearer ${token}` } : {}
}

/** 失败文案与状态码挂在同一个错误对象上：调用方按状态码分辨登录过期，不用改各自的上屏写法。 */
function httpFailure(message: string, status: number): Error {
    return Object.assign(new Error(message), { status })
}

export function apiStatus(exc: unknown): number | null {
    if (!(exc instanceof Error)) return null
    const status = (exc as Error & { status?: unknown }).status
    return typeof status === 'number' ? status : null
}

export function isLoginExpired(exc: unknown): boolean {
    return apiStatus(exc) === 401
}

export async function callFusionApi<T>(path: string, init?: RequestInit): Promise<T> {
    const response = await fetch(`${getBaseUrl()}${path}`, {
        ...init,
        headers: {
            'Content-Type': 'application/json',
            ...authHeaders(),
            ...(init?.headers ?? {}),
        },
    })
    const raw = await response.text()
    if (!response.ok) {
        // 业务拒绝原因（未连接券商 / 权限不足 …）继续上屏；技术状态码只进 console
        let detail: unknown = null
        try {
            detail = raw ? (JSON.parse(raw) as { detail?: unknown })?.detail : null
        } catch {
            detail = null
        }
        if (typeof detail === 'string' && detail.trim()) {
            throw httpFailure(detail.trim(), response.status)
        }
        console.error(`[fusionApi] ${path} 返回 HTTP ${response.status}`, raw.slice(0, 200))
        throw httpFailure(describeHttpFailure(response.status), response.status)
    }
    const body = raw ? JSON.parse(raw) : null
    return body as T
}

export function toNumber(value: unknown): number | null {
    const number = typeof value === 'number' ? value : Number(value)
    return Number.isFinite(number) ? number : null
}

export function formatNumber(value: unknown, digits = 2): string {
    const number = toNumber(value)
    return number === null ? '—' : number.toFixed(digits)
}

export function formatAmount(value: unknown): string {
    const number = toNumber(value)
    if (number === null) return '—'
    const sign = number > 0 ? '+' : number < 0 ? '-' : ''
    const abs = Math.abs(number)
    if (abs >= 1e8) return `${sign}${(abs / 1e8).toFixed(2)} 亿`
    if (abs >= 1e4) return `${sign}${(abs / 1e4).toFixed(2)} 万`
    return `${sign}${abs.toFixed(0)}`
}

export function formatPercent(value: unknown): string {
    const number = toNumber(value)
    if (number === null) return '—'
    return `${number > 0 ? '+' : ''}${number.toFixed(2)}%`
}

export function trendClass(value: unknown): string {
    const number = toNumber(value)
    if (number === null) return 'text-slate-500 dark:text-slate-400'
    if (number > 0) return 'text-red-600 dark:text-red-400'
    if (number < 0) return 'text-emerald-600 dark:text-emerald-400'
    return 'text-slate-500 dark:text-slate-400'
}
