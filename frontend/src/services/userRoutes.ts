/** 用户端路由清单：App 的用户端路由表与运营端前缀推断都从这里取。 */

export const USER_ROUTE_PATHS = [
    '/',
    '/analysis',
    '/reports',
    '/portfolio',
    '/settings',
    '/picker',
    '/longhubang',
    '/macro',
    '/news-flow',
    '/sector',
    '/monitor',
    '/trading',
    '/portfolio-jobs',
    '/review',
    '/backtest',
    '/feedback',
    '/invite',
    '/wallet',
    '/wallet/realname',
    '/subscription',
] as const

export type UserRoutePath = (typeof USER_ROUTE_PATHS)[number]
