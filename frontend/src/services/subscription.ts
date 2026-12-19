/**
 * 订阅状态与能力开关（用户前端唯一一份口径）。
 *
 * 服务端在 `/v1/auth/me` 的 `subscription` 里下发：状态、到期时间、能力开关。
 * 这里只做两件事：
 *   1. 页面路径 → 能力名（与后端 `admin/readonly_capabilities.CAPABILITIES` 一一对应）；
 *   2. `isCapabilityLocked`：是否该给这一页渲染「订阅到期」引导。
 *
 * 菜单不做任何过滤：禁用项照旧出现在侧边栏（卡面要求「菜单不隐藏」），
 * 用户点进去看到的是引导页而不是被藏起来的入口。
 */

export interface SubscriptionPlan {
    id: string | null
    name: string | null
    price_cents: number
    period_unit: string | null
    period_count: number | null
    period_days: number
}

export interface CapabilitySwitches {
    disabled: string[]
    disabled_pages: string[]
    enabled: string[]
    labels: Record<string, string>
    always_available: string[]
    locked: boolean
}

export interface SubscriptionState {
    status: string
    status_label: string
    expired: boolean
    subscribed: boolean
    days_left: number
    plan_id: string | null
    plan_name: string | null
    started_at: string | null
    expires_at: string | null
    source: string | null
    source_label: string
    plan?: SubscriptionPlan
    locked: boolean
    capabilities: CapabilitySwitches
}

/** 页面路径 → 能力名；顺序无关，匹配时按最长前缀。 */
export const CAPABILITY_PAGES: Record<string, string> = {
    '/': 'dashboard',
    '/analysis': 'analysis',
    '/reports': 'reports',
    '/portfolio': 'portfolio',
    '/settings': 'settings',
    '/picker': 'picker',
    '/longhubang': 'longhubang',
    '/sector': 'sector',
    '/macro': 'macro',
    '/news-flow': 'news-flow',
    '/monitor': 'monitor',
    '/trading': 'trading',
    '/backtest': 'backtest',
    '/review': 'review',
    '/portfolio-jobs': 'portfolio-jobs',
    '/feedback': 'feedback',
    '/invite': 'invite',
    '/wallet': 'wallet',
    '/wallet/realname': 'realname',
    '/subscription': 'subscription',
}

/** 当前路径对应的能力名；`/wallet/realname` 按最长前缀归到 realname。 */
export function capabilityOfPath(pathname: string): string | null {
    const trimmed = (pathname || '/').replace(/\/+$/, '')
    const path = trimmed || '/'
    let best: string | null = null
    let bestLength = -1
    Object.entries(CAPABILITY_PAGES).forEach(([page, capability]) => {
        const matched = page === '/' ? path === '/' : path === page || path.startsWith(`${page}/`)
        if (matched && page.length > bestLength) {
            best = capability
            bestLength = page.length
        }
    })
    return best
}

/** 这一页是否该显示「订阅到期」引导：已到期 + 该能力在禁用清单里。 */
export function isCapabilityLocked(
    subscription: SubscriptionState | null | undefined,
    capability: string | null,
): boolean {
    if (!subscription || !capability) return false
    if (!subscription.locked) return false
    return (subscription.capabilities?.disabled ?? []).includes(capability)
}

/** 到期时间按北京时间显示（只到分钟）；空值回破折号。 */
export function expiresText(subscription: SubscriptionState | null | undefined): string {
    const raw = subscription?.expires_at
    if (!raw) return '—'
    const stamp = new Date(/[Z+]/.test(raw) ? raw : `${raw}Z`)
    if (Number.isNaN(stamp.getTime())) return raw
    const text = stamp.toLocaleString('zh-CN', {
        timeZone: 'Asia/Shanghai',
        year: 'numeric',
        month: '2-digit',
        day: '2-digit',
        hour: '2-digit',
        minute: '2-digit',
        hour12: false,
    })
    return `${text}（北京时间）`
}