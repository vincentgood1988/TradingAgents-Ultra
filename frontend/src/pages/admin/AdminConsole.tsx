import { useEffect, useState } from 'react'
import type { ReactNode } from 'react'
import { Link, useNavigate } from 'react-router-dom'

import {
    AdminApiError,
    adminApi,
    adminPageUrl,
    adminPath,
    readAdminToken,
    writeAdminToken,
    type AdminMe,
} from '@/services/adminApi'
import '@/styles/admin.css'

import ErrorBoundary from '@/components/ErrorBoundary'

import { Icon } from './AdminNavIcons'

/** 目录项：只有已实现的落地页挂 path，其余照静态稿保留位置但不做成可点链接。 */
interface NavItem {
    key: string
    label: string
    icon: string
    path?: string
    permission?: string | string[]
}

const NAV: Array<{ group: string; items: NavItem[] }> = [
    { group: '总览', items: [{ key: 'dashboard', label: '总览看板', icon: 'dashboard', path: 'dashboard', permission: 'view_log' }] },
    {
        group: '用户',
        items: [
            { key: 'users', label: '用户管理', icon: 'users', path: 'users', permission: 'user_mgmt' },
            { key: 'invites', label: '邀请关系', icon: 'link', path: 'invites', permission: 'user_mgmt' },
        ],
    },
    {
        group: '财务',
        // 佣金规则与套餐管理已并入「系统配置 → 财务参数」：导航不再出这两项。
        // 路由与页面照旧保留，深链 /admin/commission-rules、/admin/plans 仍可直达；
        // 直达时侧栏没有同 key 的项，因此不会有任何高亮（navItemClass 只在 active 命中时加 active）。
        items: [
            { key: 'subscriptions', label: '订阅列表', icon: 'receipt', path: 'subscriptions', permission: ['finance', 'approve'] },
            { key: 'orders', label: '支付订单', icon: 'card', path: 'orders', permission: ['finance', 'approve'] },
            { key: 'commission-records', label: '佣金流水', icon: 'coins', path: 'commission-records', permission: ['finance', 'approve'] },
        ],
    },
    {
        group: '审核',
        items: [
            { key: 'withdrawals', label: '提现审批', icon: 'hand-coin', path: 'withdrawals', permission: ['finance', 'approve'] },
            { key: 'realname', label: '实名审核', icon: 'idcard', path: 'realname', permission: 'approve' },
        ],
    },
    {
        group: '系统',
        items: [
            { key: 'config', label: '系统配置', icon: 'gear', path: 'config', permission: 'sys_config' },
            { key: 'tasks', label: '平台任务', icon: 'calendar', path: 'tasks', permission: 'task_admin' },
            { key: 'ops', label: '运行状态', icon: 'activity', path: 'ops', permission: 'view_log' },
            { key: 'logs', label: '日志与审计', icon: 'file', path: 'logs', permission: 'view_log' },
            { key: 'maintenance', label: '维护模式', icon: 'wrench', path: 'maintenance', permission: 'sys_config' },
        ],
    },
]

const THEME_KEY = 'ta-admin-theme'

function applyTheme(theme: 'dark' | 'light') {
    if (typeof document === 'undefined') return
    document.documentElement.setAttribute('data-theme', theme)
}

/** 超管视作全真；其余按权限点判定。传数组表示多个权限点同时成立（AND）。 */
export function canAccess(me: AdminMe | null, permission?: string | string[]): boolean {
    if (!permission) return true
    if (!me) return true
    if (me.role === 'super_admin') return true
    const keys = Array.isArray(permission) ? permission : [permission]
    const granted = me.permissions || []
    return keys.every((key) => granted.includes(key))
}

function navItemClass(item: NavItem, active: string): string {
    if (item.key === active) return 'sidebar-item active'
    if (!item.path) return 'sidebar-item is-inert'
    return 'sidebar-item'
}

function Crumb({ crumb }: { crumb: string }) {
    const parts = crumb.split('/').map((item) => item.trim()).filter(Boolean)
    return (
        <div className="topbar-crumb">
            <span className="admin-mark">运营管理端</span>
            {parts.map((part) => (
                <span key={part}>
                    <span className="sep">/</span>
                    <span>{part}</span>
                </span>
            ))}
        </div>
    )
}

/** 顶栏反馈铃铛：未回复数只进读屏/悬浮提示，界面上是 7px 小圆点，为 0 时不渲染。 */
export function FeedbackBell({ unread, onClick }: { unread: number; onClick: () => void }) {
    const label = unread > 0 ? `反馈留言（${unread} 条未回复）` : '反馈留言'
    return (
        <button className="icon-btn" type="button" title={label} aria-label={label} onClick={onClick}>
            <Icon name="bell" />
            {unread > 0 ? <span className="dot-badge" aria-hidden="true" /> : null}
        </button>
    )
}

export interface AdminConsoleProps {
    active: string
    title: string
    subtitle: string
    crumb: string
    children: ReactNode
}

export default function AdminConsole({ active, title, subtitle, crumb, children }: AdminConsoleProps) {
    const navigate = useNavigate()
    const [me, setMe] = useState<AdminMe | null>(null)
    const [theme, setTheme] = useState<'dark' | 'light'>('dark')
    const [unreadFeedback, setUnreadFeedback] = useState(0)

    useEffect(() => {
        let saved: string | null = null
        try {
            saved = localStorage.getItem(THEME_KEY)
        } catch {
            saved = null
        }
        const next: 'dark' | 'light' = saved === 'light' ? 'light' : 'dark'
        setTheme(next)
        applyTheme(next)
    }, [])

    useEffect(() => {
        if (!readAdminToken()) return
        let cancelled = false
        adminApi
            .feedbackUnread()
            .then((res) => {
                if (!cancelled) setUnreadFeedback(Number(res.unread) || 0)
            })
            .catch(() => {
                if (!cancelled) setUnreadFeedback(0)
            })
        return () => {
            cancelled = true
        }
    }, [])

    useEffect(() => {
        if (!readAdminToken()) {
            navigate(adminPageUrl('login'), { replace: true })
            return
        }
        let cancelled = false
        adminApi
            .me()
            .then((session) => {
                if (cancelled) return
                setMe(session)
                if (session.must_change_password) navigate(adminPageUrl('onboarding'), { replace: true })
            })
            .catch((err: unknown) => {
                if (cancelled) return
                if (err instanceof AdminApiError && err.status === 401) navigate(adminPageUrl('login'), { replace: true })
            })
        return () => {
            cancelled = true
        }
    }, [navigate])

    const toggleTheme = () => {
        const next: 'dark' | 'light' = theme === 'light' ? 'dark' : 'light'
        setTheme(next)
        applyTheme(next)
        try {
            localStorage.setItem(THEME_KEY, next)
        } catch {
            // 隐私模式下写不了 localStorage：本次会话按内存值生效
        }
    }

    const logout = async () => {
        try {
            await adminApi.logout()
        } finally {
            writeAdminToken(null)
            navigate(adminPageUrl('login'), { replace: true })
        }
    }

    const viewer = me?.email || '当前运营账号'
    const initial = viewer.slice(0, 1).toUpperCase()

    return (
        <>
            <aside className="layout-sidebar sidebar-admin">
                <div className="admin-brand">
                    <span className="admin-brand-logo">
                        <Icon name="chart" />
                    </span>
                    <span>
                        <span className="admin-brand-name">个人投研系统</span>
                        <br />
                        <span className="admin-brand-sub">运营管理端</span>
                    </span>
                </div>
                <nav className="sidebar-nav">
                    {NAV.map((group) => (
                        <div key={group.group}>
                            <div className="sidebar-group-label">{group.group}</div>
                            {group.items.map((item) =>
                                item.path && canAccess(me, item.permission) ? (
                                    <Link key={item.key} className={navItemClass(item, active)} to={`/${adminPath()}/${item.path}`} title={item.label}>
                                        <Icon name={item.icon} />
                                        <span>{item.label}</span>
                                    </Link>
                                ) : (
                                    <span key={item.key} className={navItemClass(item, active)} title={item.path ? item.label : `${item.label}（尚未开放）`}>
                                        <Icon name={item.icon} />
                                        <span>{item.label}</span>
                                    </span>
                                )
                            )}
                        </div>
                    ))}
                </nav>
            </aside>
            <header className="layout-topbar topbar-admin">
                <div>
                    <Crumb crumb={crumb} />
                    <div className="topbar-title-row">
                        <span className="topbar-title">{title}</span>
                        <span className="topbar-sub">{subtitle}</span>
                    </div>
                </div>
                <div className="topbar-actions">
                    <button className="icon-btn" type="button" title="切换深色/浅色主题" onClick={toggleTheme}>
                        <Icon name={theme === 'light' ? 'sun' : 'moon'} />
                    </button>
                    <FeedbackBell unread={unreadFeedback} onClick={() => navigate(`/${adminPath()}/feedback`)} />
                    <div className="admin-user" tabIndex={0}>
                        <span className="avatar" title="运营账号">
                            {initial}
                        </span>
                        <div className="admin-user-menu">
                            <Link className="admin-menu-item" to={`/${adminPath()}/profile`} title="个人中心">
                                <Icon name="user" />
                                个人中心
                            </Link>
                            <button className="admin-menu-item" type="button" onClick={() => void logout()}>
                                <Icon name="logout" />
                                登出
                            </button>
                        </div>
                    </div>
                </div>
            </header>
            <main className="layout-main main-admin">
                <ErrorBoundary title="这一块没有渲染出来">{children}</ErrorBoundary>
            </main>
        </>
    )
}
