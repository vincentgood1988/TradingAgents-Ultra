import { useEffect, useState } from 'react'

import { callFusionApi } from '@/services/fusionApi'
import { useAuthStore } from '@/stores/authStore'

/**
 * 站内通知中心：顶栏铃铛展开的抽屉，外加一份进程内的本地通知队列。
 *
 * 用户看到的清单是两条来源合起来的：
 *
 * 1. **已落库事件**（``GET /v1/fusion/notifications/recent``）：只读，按当前登录用户过滤，
 *    来源是盯盘命中时落库的那张事件表；
 * 2. **本地即时通知**：分析完成这类「刚发生、没有落库形态」的事件由触发方
 *    （``ChatCopilotPanel``）写进本模块的队列，排在清单最前面。
 *
 * 这里**不碰浏览器通知**：既不读浏览器通知的授权状态，也不向浏览器申请授权。
 * 能不能看通知只取决于本抽屉打不打得开，与浏览器是否授权、页面是否安全上下文
 * （``isSecureContext``）都无关。
 */

export type NotificationLevel = 'info' | 'warning' | 'danger'

/** 清单里的一条：标题必填，正文与时间可以缺。 */
export type SiteNotification = {
    id: string
    title: string
    body: string
    at: string
    level: NotificationLevel
}

const LEVELS: readonly NotificationLevel[] = ['info', 'warning', 'danger']

/** 一次取多少条：与后端 ``RECENT_LIMIT_DEFAULT`` 同值，改了要一起改。 */
export const RECENT_LIMIT = 20

/**
 * 后端一条事件 → 一条站内通知；读不出标题就丢掉这一条。
 *
 * 丢掉而不是补一句标题：补出来的标题会让人以为告警说了什么，而这条本来就没有可读内容。
 */
export function toNotification(raw: unknown): SiteNotification | null {
    if (typeof raw !== 'object' || raw === null) return null
    const row = raw as Record<string, unknown>
    const title = String(row.title ?? '').trim()
    if (!title) return null
    const level = String(row.level ?? '')
    return {
        id: String(row.id ?? title),
        title,
        body: String(row.body ?? '').trim(),
        at: String(row.at ?? '').trim(),
        level: (LEVELS as readonly string[]).includes(level) ? (level as NotificationLevel) : 'info',
    }
}

/** 端点回包 → 清单；形状不对就是空清单，不拿残缺数据猜。 */
export function toRecentList(payload: unknown): SiteNotification[] {
    const rows = (payload as { events?: unknown } | null)?.events
    if (!Array.isArray(rows)) return []
    return rows.map(toNotification).filter((item): item is SiteNotification => item !== null)
}

// ── 本地通知队列 ──────────────────────────────────────────────
//
// 只存在内存里，刷新页面即清空：本期通知是「当场告诉你一声」，没有已读/未读模型，
// 也就不需要落库与迁移。

let localQueue: SiteNotification[] = []
let localSeq = 0
const listeners = new Set<() => void>()

/** 写一条本地通知，排在清单最前面。返回写进去的那一条。 */
export function pushSiteNotification(input: { title: string; body?: string }): SiteNotification {
    localSeq += 1
    const item: SiteNotification = {
        id: `local-${localSeq}`,
        title: input.title,
        body: input.body ?? '',
        at: new Date().toISOString(),
        level: 'info',
    }
    // 截到与远端同一个上限：远端那边有 RECENT_LIMIT，本地这条队列整个会话只增不减 ——
    // 分析做得多就一直在长，抽屉里的条目也一直跟着长。超出只丢最旧的那些，新的照旧排最前。
    localQueue = [item, ...localQueue].slice(0, RECENT_LIMIT)
    listeners.forEach(listener => listener())
    return item
}

/** 当前本地通知（最新在前）。 */
export function siteNotifications(): SiteNotification[] {
    return localQueue
}

/** 订阅本地通知的增删；返回退订函数。 */
export function subscribeSiteNotifications(listener: () => void): () => void {
    listeners.add(listener)
    return () => {
        listeners.delete(listener)
    }
}

/**
 * 清空本地通知：退出登录时调用。
 *
 * 队列是模块级的，不清就一直留到 SPA 刷新为止 —— 登出后换另一个账号登录，抽屉会把上一个
 * 账号的「分析完成」原样列出来。清完要通知订阅方，开着的抽屉当场变空，而不是等下次重挂。
 */
export function resetSiteNotifications(): void {
    localQueue = []
    localSeq = 0
    listeners.forEach(listener => listener())
}

// ── 登录身份 ──────────────────────────────────────────────────
//
// 抽屉里那份远端清单是「某个账号的通知」，不是「这台浏览器上的通知」：顶栏在登出后并不卸载，
// 换个人登录时它还挂着，所以清单必须连「它是谁的」一起记，不能只记内容。

type AuthSnapshot = { user?: { id?: string } | null } | null

/**
 * 登录态的只读口：身份只有一个定义处（``authStore``），这里不另存一份「当前是谁」。
 *
 * 用 ``getState()`` 而不是 hook 形态：要对的是「这一刻是谁」的一次性快照；订阅另走
 * :func:`subscribeUserId`。既有用例把 ``authStore`` 换成只有 hook 形态的桩，读不到 state
 * 就按未登录处理 —— 一处读口的形状差异不该让整棵顶栏炸掉。
 */
function authBridge(): {
    getState?: () => AuthSnapshot
    subscribe?: (listener: () => void) => () => void
} {
    return useAuthStore as unknown as {
        getState?: () => AuthSnapshot
        subscribe?: (listener: () => void) => () => void
    }
}

/** 当前登录用户的 id；未登录（或读不到登录态）是空串。 */
function currentUserId(): string {
    return authBridge().getState?.()?.user?.id ?? ''
}

/** 订阅登录身份变化；返回退订函数。拿不到订阅口时退订是空的。 */
export function subscribeUserId(listener: (userId: string) => void): () => void {
    const off = authBridge().subscribe?.(() => listener(currentUserId()))
    return typeof off === 'function' ? off : () => {}
}

/** 抽屉本体：纯渲染，无副作用，可直接静态渲染核对条目。 */
export function NotificationDrawer({
    open,
    onClose,
    notifications,
    loading = false,
    error = null,
}: {
    open: boolean
    onClose: () => void
    notifications: SiteNotification[]
    loading?: boolean
    error?: string | null
}) {
    if (!open) return null
    return (
        <div
            role="dialog"
            aria-label="站内通知"
            data-testid="notification-center"
            className="absolute right-0 top-[calc(100%+0.75rem)] w-80 rounded-3xl border border-[color:var(--border-color)] bg-white dark:bg-[color:var(--slate-950)] shadow-[0_24px_80px_rgba(15,23,42,0.18)] z-50 overflow-hidden"
        >
            <div className="row-between px-4 py-3 border-b border-[color:var(--slate-100)] dark:border-[color:var(--slate-900)]">
                <span className="field-label" style={{ marginBottom: 0 }}>站内通知</span>
                <button type="button" className="btn btn-ghost btn-sm" onClick={onClose}>
                    收起
                </button>
            </div>
            <div className="p-2 max-h-96 overflow-auto">
                {/* 加载中 / 出错 / 空态三者互斥：同一时刻只出现一个，不并列两句自相矛盾的话 */}
                {loading ? (
                    <p className="tiny muted" style={{ margin: 8 }}>正在读取通知…</p>
                ) : error ? (
                    <div className="modal-warn">{error}</div>
                ) : notifications.length === 0 ? (
                    <p className="tiny muted" style={{ margin: 8 }}>
                        还没有通知。分析完成与盯盘告警会出现在这里。
                    </p>
                ) : null}
                {notifications.map(item => (
                    <div className="panel-row" key={item.id} data-testid="notif-item" data-level={item.level}>
                        <div>
                            <div className="panel-row-title">{item.title}</div>
                            {item.body ? <div className="panel-row-desc">{item.body}</div> : null}
                            {item.at ? <div className="tiny muted">{item.at}</div> : null}
                        </div>
                    </div>
                ))}
            </div>
        </div>
    )
}

/**
 * 远端那一份清单，连同「它是哪个身份取回来的」一起存。
 *
 * 只存内容不存归属，换人之后就没法判断这些条目属于谁 —— 顶栏登出后不卸载，那一份会原样
 * 画给下一个登录的人看；拉取失败时更糟，它连刷新都没有，停在旧值上一直显示别人的告警。
 */
type RemoteList = {
    /** 取数那一刻的身份；与当前身份不同，这一份就不属于任何人 */
    identity: string
    items: SiteNotification[]
    /** 这个身份取回过没有；换了人就等于没取过，抽屉重新显示「正在读取通知…」 */
    loaded: boolean
    /** 最近一次取数的失败原因；成功一次就抹掉 */
    error: string | null
}

/**
 * 抽屉入口的接线：展开时取一次已落库事件，并把本地队列一起并进来。
 *
 * 取数只在「展开」这一件事上发生：收起时不发请求，也不在挂载期预取 —— 顶栏在每个页面都
 * 挂着，预取等于每次翻页都多打一次接口。身份换人时同样重取一次：新账号该看到自己的清单。
 */
export default function NotificationCenter({ open, onClose }: { open: boolean; onClose: () => void }) {
    // 当前登录身份：远端清单、空态、加载态都按它来判，不经手「谁是当前用户」的第二份状态
    const [identity, setIdentity] = useState<string>(currentUserId)
    const [remote, setRemote] = useState<RemoteList>({ identity, items: [], loaded: false, error: null })
    const [local, setLocal] = useState<SiteNotification[]>(() => siteNotifications())

    // 本地通知是模块级队列：订阅之后，抽屉开着时新写的通知立刻出现
    useEffect(() => subscribeSiteNotifications(() => setLocal(siteNotifications())), [])
    // 登录身份换人：不卸载也要当场跟上，否则「A 退出、B 登录」这条路上抽屉还是 A 的内容
    useEffect(() => subscribeUserId(setIdentity), [])

    useEffect(() => {
        if (!open) return
        // 取数那一刻的身份：回包只认它 —— 中途换了人，这一份直接丢掉，不写进当前清单
        const scope = identity
        let cancelled = false
        callFusionApi<unknown>(`/v1/fusion/notifications/recent?limit=${RECENT_LIMIT}`)
            .then(payload => {
                if (cancelled || currentUserId() !== scope) return
                setRemote({ identity: scope, items: toRecentList(payload), loaded: true, error: null })
            })
            .catch(exc => {
                if (cancelled || currentUserId() !== scope) return
                // 重取失败只报原因，同一身份下不动已有清单：把清单清空等于让用户手里那份
                // 上一次成功拉到的通知凭空消失。「从来没有成功过」时清单本来就是空的，
                // 空态照旧成立，不需要为这件事再加一个状态位。
                const message = exc instanceof Error ? exc.message : '站内通知读取失败'
                setRemote(prev =>
                    prev.identity === scope
                        ? { ...prev, loaded: true, error: message }
                        : { identity: scope, items: [], loaded: true, error: message },
                )
            })
        return () => {
            cancelled = true
        }
    }, [open, identity])

    // 只认属于当前身份的那一份：换人之后旧清单在派生这一步就断了，不靠「先清一次」
    const mine = remote.identity === identity ? remote : null

    return (
        <NotificationDrawer
            open={open}
            onClose={onClose}
            notifications={[...local, ...(mine?.items ?? [])]}
            loading={open && !(mine?.loaded ?? false)}
            error={mine?.error ?? null}
        />
    )
}
