/**
 * 订阅状态的测试替身：`ExpiredGate` 与能力映射两份用例都用它，避免各写一份 12 行的常量表。
 *
 * 只给测试用：应用代码不引用本文件（不会被页面打到包里）。
 */
import type { SubscriptionState } from '@/services/subscription'

/** 卡面 11 项禁用清单 */
export const DISABLED_CAPABILITIES = [
    'portfolio',
    'analysis',
    'picker',
    'longhubang',
    'sector',
    'macro',
    'news-flow',
    'monitor',
    'trading',
    'backtest',
    'review',
]

/** 造一份订阅状态：locked=true 表示已到期并进入只读引导 */
export function makeSubscriptionState(locked: boolean): SubscriptionState {
    return {
        status: locked ? 'expired' : 'active',
        status_label: locked ? '已到期' : '生效中',
        expired: locked,
        subscribed: true,
        days_left: locked ? 0 : 12,
        plan_id: 'PLAN-1',
        plan_name: '月付套餐',
        started_at: '2026-10-01T00:00:00+00:00',
        expires_at: '2026-11-01T00:00:00+00:00',
        source: 'paid',
        source_label: '付费购买',
        locked,
        capabilities: {
            disabled: DISABLED_CAPABILITIES,
            disabled_pages: ['/portfolio', '/analysis', '/picker'],
            enabled: ['invite', 'wallet', 'realname', 'subscription'],
            labels: { picker: '选股中心' },
            always_available: ['invite', 'wallet', 'realname', 'subscription'],
            locked,
        },
    }
}
