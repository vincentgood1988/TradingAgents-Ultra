import { useEffect, useMemo, useRef, useState } from 'react'
import type { LucideIcon } from 'lucide-react'
import {
    Bell,
    CreditCard,
    Crown,
    Gift,
    IdCard,
    LogOut,
    MessageSquare,
    Monitor,
    Moon,
    Settings,
    Sun,
} from 'lucide-react'
import { useLocation, useNavigate } from 'react-router-dom'
import type { RealnameStatus } from '@/services/adminApi'
import { billingApi } from '@/services/billingApi'
import { USER_ROUTE_PATHS, type UserRoutePath } from '@/services/userRoutes'
import { useAuthStore } from '@/stores/authStore'
import NotificationCenter, { siteNotifications, subscribeSiteNotifications } from './NotificationCenter'
import { resolveTopbarMeta } from './topbarMeta'

type ThemeMode = 'system' | 'light' | 'dark'

export interface UserMenuItem {
    /** 稳定标识：菜单项的判定一律按它，不按文案也不按两份地址比对。 */
    id: 'invite' | 'wallet' | 'realname' | 'subscription' | 'feedback' | 'settings'
    path: UserRoutePath
    label: string
    icon: LucideIcon
}

/**
 * 从路由真源里取一条地址：取到的是 `USER_ROUTE_PATHS` 里的那一条原样值，不是另写一份字符串。
 *
 * 参数类型就是真源成员的联合：真源里删掉某条成员，调用点 `userRoute('/invite')` 立刻
 * not assignable，报错里直接写着缺的是哪一条 —— 正常情况下构建期就拦住了。
 *
 * 下面那条「取不到」的分支是给「真源在运行期与类型声明不一致」留的：真源被改写、或被测试
 * 替换时会走到。它只做两件事 —— 日志点名缺哪条、别把整包渲染打挂；不是「缺了就悄悄退回旧
 * 地址」的策略，那种情况在编译期就过不去。
 */
function userRoute(member: UserRoutePath): UserRoutePath {
    const declared = USER_ROUTE_PATHS.find(path => path === member)
    if (declared !== undefined) return declared
    // 真源里已经没有这条：报出来，并照调用点给的地址出一个，别把整包渲染打挂
    console.error(`[header] 路由 ${member} 不在 USER_ROUTE_PATHS 中`)
    return member
}

/**
 * 实名入口的路径写成具名常量，且取自同一份路由真源，不靠显示文案反查：
 * 菜单文案改一个字就会让过滤失效，已认证账号的实名入口又会冒出来。
 */
const REALNAME_PATH = userRoute('/wallet/realname')
/** 实名入口的判定键：按菜单项的稳定 `id`，不拿两份地址互相比对。 */
const REALNAME_ITEM_ID: UserMenuItem['id'] = 'realname'

/** 用户菜单的顺序由产品定稿：邀请 → 钱包 → 实名 → 订阅 → 反馈 → 设置。 */
export const USER_MENU_ITEMS: UserMenuItem[] = [
    { id: 'invite', path: userRoute('/invite'), label: '我的邀请', icon: Gift },
    { id: 'wallet', path: userRoute('/wallet'), label: '钱包与提现', icon: CreditCard },
    { id: 'realname', path: REALNAME_PATH, label: '实名认证', icon: IdCard },
    { id: 'subscription', path: userRoute('/subscription'), label: '订阅与续费', icon: Crown },
    { id: 'feedback', path: userRoute('/feedback'), label: '反馈留言', icon: MessageSquare },
    { id: 'settings', path: userRoute('/settings'), label: '设置', icon: Settings },
]
/** 已通过审核的账号不再需要实名入口；取值类型与运营端同一份声明。 */
const REALNAME_APPROVED: RealnameStatus = 'approved'
const REALNAME_STATUSES: readonly RealnameStatus[] = ['pending', 'approved', 'rejected']

/**
 * 取数出口的窄化：钱包接口把实名状态给成裸字符串，跑到渲染层之前就收成声明里的三种取值。
 *
 * 认不出来的值一律按「未认证」处理（入口照常可见，不给隐藏的胆子），并留一行日志便于排查。
 * 这是全文件唯一允许出现 `string` 的地方，渲染层只收 `RealnameStatus | null`。
 */
export function toRealnameStatus(raw: string | null | undefined): RealnameStatus | null {
    if (raw === null || raw === undefined || raw === '') return null
    const known = REALNAME_STATUSES.find(status => status === raw)
    if (known) return known
    console.warn('[header] 未识别的实名状态，按未认证处理', raw)
    return null
}

/** 菜单里实际要渲染的项：拿到已认证状态时把实名入口摘掉。 */
export function visibleUserMenuItems(realnameStatus: RealnameStatus | null): UserMenuItem[] {
    const approved = realnameStatus === REALNAME_APPROVED
    return USER_MENU_ITEMS.filter(item => !(approved && item.id === REALNAME_ITEM_ID))
}

/**
 * 飞行中的请求按账号一行：键是账号标识。
 *
 * 不按账号绑定的全局单例会把别人的请求端给你 —— A 退出、B 登录时 A 那一单还在飞，
 * B 就会复用 A 的实名状态（A 已认证连 B 的实名入口一起藏掉）。落地即删，
 * 不把结果锁死到刷新。
 */
const inflightRealname = new Map<string, Promise<RealnameStatus | null>>()

/**
 * 取实名状态。
 *
 * `force` 用在「不许沿用旧在飞请求」的时刻：进钱包区（可能刚提交或刚审核完）时即便同一账号
 * 已有一单在飞，也再发一单；旧那单落地后不会回写任何状态，只在它仍是当前那一单时才清缓存。
 */
function loadRealnameStatus(
    userId: string | number,
    options: { force?: boolean } = {},
): Promise<RealnameStatus | null> {
    const account = String(userId)
    if (!options.force) {
        const cached = inflightRealname.get(account)
        if (cached) return cached
    }
    const slot: { promise: Promise<RealnameStatus | null> | null } = { promise: null }
    const request = billingApi
        .wallet()
        .then(res => toRealnameStatus(res?.realname?.status))
        .catch(error => {
            console.error('[header] 读取实名状态失败', error)
            return null
        })
        .finally(() => {
            // 只清自己那一单：force 之后同一账号可能已经有新的一单在飞，别把新的删掉
            if (slot.promise && inflightRealname.get(account) === slot.promise) {
                inflightRealname.delete(account)
            }
        })
    slot.promise = request
    inflightRealname.set(account, request)
    return request
}

/** 钱包区外的路径共用的取数键：这些页面之间跳转不重取。 */
const NON_WALLET_KEY = 'outside-wallet'

/** 退出登录（userId 变空）时清空在飞缓存：上一账号的结果不留给下一个账号。 */
function resetRealnameCache(): void {
    inflightRealname.clear()
}

const MENU_ITEM_CLASS =
    'w-full flex items-center gap-3 rounded-2xl px-3 py-2.5 small text-[color:var(--text-primary)] hover:bg-[color:var(--slate-100)] dark:hover:bg-[color:var(--slate-900)] transition-colors'
const MENU_ICON_CLASS =
    'w-8 h-8 rounded-xl bg-[color:var(--slate-100)] dark:bg-[color:var(--slate-900)] flex items-center justify-center'

export function renderUserMenuItems({
    realnameStatus,
    onSelect,
}: {
    realnameStatus: RealnameStatus | null
    onSelect: (path: string) => void
}) {
    return visibleUserMenuItems(realnameStatus).map(item => (
        <button
            key={item.path}
            type="button"
            data-menu-path={item.path}
            onClick={() => onSelect(item.path)}
            className={MENU_ITEM_CLASS}
        >
            <div className={MENU_ICON_CLASS}>
                <item.icon className="w-4 h-4" />
            </div>
            {item.label}
        </button>
    ))
}

function getInitials(email?: string): string {
    if (!email) return 'TA'
    return email.slice(0, 2).toUpperCase()
}

export default function Header() {
    const navigate = useNavigate()
    const location = useLocation()
    const { user, logout } = useAuthStore()
    const [themeMode, setThemeMode] = useState<ThemeMode>('system')
    // 站内通知抽屉开合：铃铛只切这一个布尔，与浏览器通知权限无关
    const [notifOpen, setNotifOpen] = useState(false)
    // 本地站内通知的未读数：只认 NotificationCenter 的内存队列，不落库、不轮询
    const [unreadSite, setUnreadSite] = useState(0)
    const readSiteIds = useRef<Set<string>>(new Set())
    const notifOpenRef = useRef(false)
    const [menuOpen, setMenuOpen] = useState(false)
    // 实名状态取自钱包接口（与钱包页同一字段），失败时照常显示实名入口
    const [realnameStatus, setRealnameStatus] = useState<RealnameStatus | null>(null)
    const menuRef = useRef<HTMLDivElement | null>(null)
    /** 通知抽屉的容器（铃铛与抽屉都在里面）：外部点击判据与用户菜单同一套，不另写一份。 */
    const notifRef = useRef<HTMLDivElement | null>(null)
    const userId = user?.id
    // 进钱包区（可能刚提交或刚审核完）与换账号都重取一次，状态不会一直停在旧值上
    // 前缀也向路由真源要：真源里改了 /wallet，这条判定跟着一起走，不会静默失配
    const walletArea = location.pathname.startsWith(userRoute('/wallet'))
    /**
     * 一次取数对应一个键：钱包区内**每个路径**都是新键——`/wallet` 与 `/wallet/realname`
     * 来回走也要重取，否则刚审核通过的账号回到 `/wallet` 时入口不消失。
     * 钱包区外的路径共用同一个键，那些页面之间翻来翻去不发新请求。
     */
    const realnameKey = walletArea ? location.pathname : NON_WALLET_KEY

    useEffect(() => {
        // 换账号先清旧状态；退回未登录则连同在飞缓存一起清掉
        setRealnameStatus(null)
        if (!userId) resetRealnameCache()
    }, [userId])

    useEffect(() => {
        if (!userId) return
        let cancelled = false
        // 进钱包区就是「刚提交或刚审核完」的那一刻：不复用跳转前的在飞请求，真的再取一次
        // 「是不是在钱包区」只有上面那一处判定，这里直接用，不再按取数键反推一遍
        const enteringWallet = walletArea
        loadRealnameStatus(userId, { force: enteringWallet }).then(status => {
            if (cancelled) return
            setRealnameStatus(status)
        })
        return () => {
            cancelled = true
        }
    }, [userId, realnameKey, walletArea])

    useEffect(() => {
        const saved = (localStorage.getItem('ta-theme') || 'system') as ThemeMode
        const mode: ThemeMode = ['system', 'light', 'dark'].includes(saved) ? saved : 'system'
        setThemeMode(mode)
        applyTheme(mode)
    }, [])

    // 浮层的两条关闭路径：点外部关、按 Esc 关。用户菜单与通知抽屉共用这份监听与同一条
    // `contains` 判据 —— 点抽屉内部（收起按钮、条目）不算外部，点页面别处才算。
    useEffect(() => {
        const onClick = (event: MouseEvent) => {
            if (menuRef.current && !menuRef.current.contains(event.target as Node)) {
                setMenuOpen(false)
            }
            if (notifRef.current && !notifRef.current.contains(event.target as Node)) {
                setNotifOpen(false)
            }
        }
        const onKeyDown = (event: KeyboardEvent) => {
            if (event.key === 'Escape') setNotifOpen(false)
        }
        document.addEventListener('mousedown', onClick)
        document.addEventListener('keydown', onKeyDown)
        return () => {
            document.removeEventListener('mousedown', onClick)
            document.removeEventListener('keydown', onKeyDown)
        }
    }, [])

    // 路由变化时收起用户菜单与站内通知抽屉，避免翻页后浮层悬在新页面上
    useEffect(() => {
        setMenuOpen(false)
        setNotifOpen(false)
    }, [location.pathname])

    /**
     * 小红点只由既有的本地通知队列推导：没打开过的新条目算未读。
     * 退出登录会清空队列并把编号归零，已读集合跟着清掉，不把上一账号的已读记录带到下一账号。
     */
    useEffect(() => {
        const sync = () => {
            const queue = siteNotifications()
            if (queue.length === 0) {
                readSiteIds.current.clear()
                setUnreadSite(0)
                return
            }
            const liveIds = new Set(queue.map(item => item.id))
            readSiteIds.current = new Set([...readSiteIds.current].filter(id => liveIds.has(id)))
            // 抽屉开着时新到的通知就摆在眼前，直接算已读
            if (notifOpenRef.current) queue.forEach(item => readSiteIds.current.add(item.id))
            setUnreadSite(queue.filter(item => !readSiteIds.current.has(item.id)).length)
        }
        sync()
        return subscribeSiteNotifications(sync)
    }, [])

    // 打开抽屉即视为已读：把当前队列整批记进已读集合并清掉圆点
    useEffect(() => {
        notifOpenRef.current = notifOpen
        if (!notifOpen) return
        siteNotifications().forEach(item => readSiteIds.current.add(item.id))
        setUnreadSite(0)
    }, [notifOpen])

    const applyTheme = (mode: ThemeMode) => {
        const root = document.documentElement
        const systemDark = window.matchMedia('(prefers-color-scheme: dark)').matches
        const shouldBeDark = mode === 'system' ? systemDark : mode === 'dark'
        root.classList.toggle('dark', shouldBeDark)
        // 两套主题载体必须同时切换：Tailwind 依据 class="dark"，CSS 变量依据 data-theme。
        // 只切其中一个会导致同一页面出现深浅混排。index.html 首屏内联脚本同样两处都设。
        root.setAttribute('data-theme', shouldBeDark ? 'dark' : 'light')
    }

    const cycleTheme = () => {
        const next: ThemeMode =
            themeMode === 'system' ? 'light' : themeMode === 'light' ? 'dark' : 'system'
        setThemeMode(next)
        localStorage.setItem('ta-theme', next)
        applyTheme(next)
    }

    /**
     * 铃铛只负责开合站内通知抽屉。
     *
     * 以前这里问浏览器要通知权限：被拒绝就 alert 让用户去浏览器设置里开，没设置过就弹窗申请。
     * 站内通知不依赖那条通路 —— 不读浏览器通知权限、不向浏览器申请授权，
     * 页面是否安全上下文也不参与判断。
     */
    const toggleNotifications = () => {
        setNotifOpen(open => !open)
    }

    const themeLabel = themeMode === 'system' ? '跟随系统' : themeMode === 'light' ? '浅色' : '深色'
    const ThemeIcon = themeMode === 'system' ? Monitor : themeMode === 'light' ? Sun : Moon
    const accountTone = useMemo(() => getInitials(user?.email), [user?.email])
    const topbar = resolveTopbarMeta(location.pathname)
    // 铃铛的文案只说「开 / 合」：它现在代表站内通知清单，不再代表浏览器权限状态
    const notifLabel = notifOpen ? '收起站内通知' : '站内通知'

    return (
        <header className="h-16 sticky top-0 z-40 border-b border-[color:var(--slate-200)]/80 dark:border-[color:var(--slate-800)] bg-white/88 dark:bg-[color:var(--slate-950)]/78 backdrop-blur-xl">
            <div className="h-full px-6 flex items-center justify-between gap-4">
                {/* 左侧：页面标题 + 副标题，随路由变化（设计稿 topbar-title / topbar-sub） */}
                <div className="min-w-0 flex-1">
                    <div className="topbar-title truncate">{topbar.title}</div>
                    {topbar.subtitle && <div className="topbar-sub truncate">{topbar.subtitle}</div>}
                </div>

                {/* 右侧：主题切换 / 通知 / 头像（设计稿 topbar-actions） */}
                <div className="topbar-actions shrink-0">
                    <button
                        type="button"
                        onClick={cycleTheme}
                        className="icon-btn"
                        title={`切换深色/浅色主题（当前：${themeLabel}）`}
                        aria-label={`切换深色/浅色主题（当前：${themeLabel}）`}
                    >
                        <ThemeIcon />
                    </button>

                    <div className="relative" ref={notifRef}>
                        <button
                            type="button"
                            onClick={toggleNotifications}
                            className="icon-btn"
                            title={notifLabel}
                            aria-label={notifLabel}
                            aria-expanded={notifOpen}
                            aria-haspopup="dialog"
                        >
                            <Bell />
                            {unreadSite > 0 ? <span className="dot-badge" aria-hidden="true" /> : null}
                        </button>
                        <NotificationCenter open={notifOpen} onClose={() => setNotifOpen(false)} />
                    </div>

                    {user && (
                        <div className="relative" ref={menuRef}>
                            <button
                                type="button"
                                onClick={() => setMenuOpen(v => !v)}
                                className="avatar"
                                title="用户菜单"
                                aria-label="用户菜单"
                            >
                                {accountTone}
                            </button>

                            {menuOpen && (
                                <div className="absolute right-0 top-[calc(100%+0.75rem)] w-64 rounded-3xl border border-[color:var(--border-color)] bg-white dark:bg-[color:var(--slate-950)] shadow-[0_24px_80px_rgba(15,23,42,0.18)] overflow-hidden">
                                    <div className="px-4 py-3.5 border-b border-[color:var(--slate-100)] dark:border-[color:var(--slate-900)]">
                                        <div className="text-[11px] tracking-[0.18em] muted">研究空间</div>
                                        <div className="mt-1.5 small font-medium leading-6 text-[color:var(--slate-950)] dark:text-[color:var(--slate-50)] break-all">{user.email}</div>
                                    </div>
                                    <div className="p-2">
                                        {renderUserMenuItems({
                                            realnameStatus,
                                            onSelect: path => {
                                                setMenuOpen(false)
                                                navigate(path)
                                            },
                                        })}
                                    </div>
                                    <div className="p-2 border-t border-[color:var(--slate-100)] dark:border-[color:var(--slate-900)]">
                                        <button
                                            onClick={() => {
                                                setMenuOpen(false)
                                                logout()
                                            }}
                                            className="w-full flex items-center gap-3 rounded-2xl px-3 py-2.5 small text-rose-600 dark:text-rose-400 hover:bg-rose-50 dark:hover:bg-rose-500/10 transition-colors"
                                        >
                                            <div className="w-8 h-8 rounded-xl bg-rose-50 dark:bg-rose-500/10 flex items-center justify-center">
                                                <LogOut className="w-4 h-4" />
                                            </div>
                                            退出登录
                                        </button>
                                    </div>
                                </div>
                            )}
                        </div>
                    )}
                </div>
            </div>
        </header>
    )
}
