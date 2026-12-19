/**
 * 运营端页面清单。
 *
 * 路由表与入口前缀反推都从这里取：新增页面只在这张表里加一行，
 * 反推规则跟着表走，不会再出现「加了页面、前缀却反推失败」。
 */

export const ADMIN_PAGE_SLUGS = [
    'login',
    'onboarding',
    'dashboard',
    'profile',
    'users',
    'feedback',
    'operators',
    'plans',
    'subscriptions',
    'orders',
    'commission-rules',
    'commission-records',
    'withdrawals',
    'invites',
    'realname',
    'config',
    'tasks',
    'ops',
    'logs',
    'maintenance',
] as const

export type AdminPageSlug = (typeof ADMIN_PAGE_SLUGS)[number]
