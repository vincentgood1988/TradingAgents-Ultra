import { useEffect } from 'react'
import type { KeyboardEvent, ReactNode } from 'react'
import { useNavigate } from 'react-router-dom'

import { adminApi, adminBase, adminPath, readAdminToken, writeAdminToken, type AdminDashboard as AdminDashboardData, type AdminTrendPoint } from '@/services/adminApi'

import AdminConsole from './AdminConsole'
import { Icon } from './AdminNavIcons'
import { EmptyState, ErrorState, Notice, PageHead, RefreshAction, money, readStateOf, readText, stamp } from './adminUi'
import { useAdminData, type AdminData } from './useAdminData'

const REFRESH_MS = 60000

const CHART_WIDTH = 640
const CHART_HEIGHT = 210
const CHART_LEFT = 36
const CHART_RIGHT = 628
const CHART_TOP = 12
const CHART_BOTTOM = 186
const CHART_STEPS = 4

const NICE_STEPS = [1, 2, 5, 10, 20, 25, 50, 100, 200, 250, 500, 1000, 2000, 2500, 5000, 10000]

/** 指标卡的点击落点：四个页面都已在运营端路由表里注册。 */
export const STAT_PATHS = {
    users: 'users',
    subscriptions: 'subscriptions',
    revenue: 'orders',
    pending: 'withdrawals',
} as const

/** 指标卡跳转地址：与侧边栏同一套前缀规则，前缀由地址栏反推。 */
export function cardPath(page: string): string {
    return `/${adminPath()}/${page}`
}

/** 指标卡落点 → 站内跳转；页面把 navigate 交进来，路由方式与站内其它跳转一致。 */
export function openCard(navigate: (path: string) => void, page: string): void {
    navigate(cardPath(page))
}

/**
 * 指标文案：读数没回来（null / undefined）给破折号，值本身是 0 就照实写 0。
 * 空值只认 null / undefined，不按真假值判，否则 0 会被当成读不到。
 */
export function metricText(value: number | null | undefined, format: (input: number) => string = countText): string {
    if (value === null || value === undefined) return '—'
    return format(value)
}

/** 键盘激活键：可聚焦区域按 role=button 的口径，回车与空格都算。 */
const ACTIVATION_KEYS = ['Enter', ' ', 'Spacebar']

/** 千分位整数：指标卡的「4,286」。 */
export function countText(value: unknown): string {
    const number = Number(value || 0)
    return Number.isFinite(number) ? Math.round(number).toLocaleString('zh-CN') : '0'
}

/** 带符号的增减量：今日新增「+38」、本周净增「-6」。 */
export function signedCount(value: unknown): string {
    const number = Math.round(Number(value || 0))
    return `${number >= 0 ? '+' : ''}${countText(number)}`
}

/** 涨跌幅保留一位小数：0.082 → 「+8.2%」；昨日没有收入时返回空串。 */
export function ratioText(ratio: unknown): string {
    if (ratio === null || ratio === undefined || !Number.isFinite(Number(ratio))) return ''
    const percent = Number(ratio) * 100
    return `${percent >= 0 ? '+' : ''}${percent.toFixed(1)}%`
}

/** 纵轴上界取 4 等分的整数刻度，保证五条网格线都是整数。 */
export function niceTop(value: number): number {
    const target = Math.max(1, Math.ceil(Number(value) || 0))
    for (const step of NICE_STEPS) {
        if (step * CHART_STEPS >= target) return step * CHART_STEPS
    }
    return Math.ceil(target / CHART_STEPS) * CHART_STEPS
}

/** 五条网格线的取值，自下而上。 */
export function axisValues(top: number): number[] {
    return Array.from({ length: CHART_STEPS + 1 }, (_, index) => (top / CHART_STEPS) * index)
}

export function xOf(index: number, length: number): number {
    if (length <= 1) return CHART_LEFT
    return CHART_LEFT + (index * (CHART_RIGHT - CHART_LEFT)) / (length - 1)
}

export function yOf(value: number, top: number): number {
    const ratio = Math.min(1, Math.max(0, top ? value / top : 0))
    return CHART_BOTTOM - ratio * (CHART_BOTTOM - CHART_TOP)
}

/** 一条折线的坐标串；纵轴自下而上，值越大越靠上。 */
export function seriesPoints(items: AdminTrendPoint[], pick: (item: AdminTrendPoint) => number, top: number): string {
    return items
        .map((item, index) => `${xOf(index, items.length).toFixed(1)},${yOf(pick(item), top).toFixed(1)}`)
        .join(' ')
}

function TrendChart({ items }: { items: AdminTrendPoint[] }) {
    const top = niceTop(Math.max(...items.map((item) => Math.max(item.users, item.subscriptions)), 0))
    const users = seriesPoints(items, (item) => item.users, top)
    const subscriptions = seriesPoints(items, (item) => item.subscriptions, top)
    const lastUsers = items.length ? yOf(items[items.length - 1].users, top) : CHART_BOTTOM
    const lastSubscriptions = items.length ? yOf(items[items.length - 1].subscriptions, top) : CHART_BOTTOM
    const lastX = items.length ? xOf(items.length - 1, items.length) : CHART_LEFT
    return (
        <div className="chart-box">
            <svg viewBox={`0 0 ${CHART_WIDTH} ${CHART_HEIGHT}`} role="img" aria-label="趋势折线图" style={{ display: 'block', width: '100%', height: 'auto' }}>
                {axisValues(top).map((value) => (
                    <g key={value}>
                        <line className="chart-grid-line" x1={CHART_LEFT} y1={yOf(value, top).toFixed(1)} x2={CHART_RIGHT} y2={yOf(value, top).toFixed(1)} />
                        <text className="chart-axis-text" x={CHART_LEFT - 6} y={(yOf(value, top) + 3).toFixed(1)} textAnchor="end">
                            {countText(value)}
                        </text>
                    </g>
                ))}
                {items.map((item, index) => (
                    <text key={item.date} className="chart-axis-text" x={xOf(index, items.length).toFixed(1)} y={204} textAnchor="middle">
                        {item.label}
                    </text>
                ))}
                <polygon className="chart-area" points={`${xOf(0, items.length).toFixed(1)},${CHART_BOTTOM} ${users} ${lastX.toFixed(1)},${CHART_BOTTOM}`} />
                <polyline className="chart-line-a" points={users} />
                <circle className="chart-dot" cx={lastX.toFixed(1)} cy={lastUsers.toFixed(1)} r={3.4} />
                <polyline className="chart-line-b" points={subscriptions} />
                <circle className="chart-dot-b" cx={lastX.toFixed(1)} cy={lastSubscriptions.toFixed(1)} r={3.4} />
            </svg>
        </div>
    )
}

export interface StatCardProps {
    icon: string
    label: string
    value: string
    unit: string
    foot: ReactNode
    /** 点击提示：进哪个页面，或读完失败时重读一次 */
    hint?: string
    /** 有了它才是可点区域：可聚焦、回车与空格都能触发 */
    onClick?: () => void
}

/** 指标卡：给了 onClick 就渲染成可点可聚焦的区域，没给就还是纯展示。 */
export function StatCard({ icon, label, value, unit, foot, hint, onClick }: StatCardProps) {
    const body = (
        <>
            <div className="stat-label">
                <span className="icon-chip chip-amber">
                    <Icon name={icon} />
                </span>
                {label}
            </div>
            <div className="stat-value num">
                {value}
                <span className="unit">{unit}</span>
            </div>
            <div className="stat-foot">{foot}</div>
        </>
    )
    if (!onClick) return <div className="card">{body}</div>
    const onKeyDown = (event: KeyboardEvent<HTMLDivElement>) => {
        if (!ACTIVATION_KEYS.includes(event.key)) return
        event.preventDefault()
        onClick()
    }
    return (
        <div className="card" role="button" tabIndex={0} title={hint} aria-label={hint} style={{ cursor: 'pointer' }} onClick={onClick} onKeyDown={onKeyDown}>
            {body}
        </div>
    )
}

/** 四张指标卡：0 与破折号的口径、点击落点只在这里写一次，四张卡不会一张一个样。 */
export function MetricGrid({
    metrics,
    failed,
    onRetry,
    onOpen,
}: {
    metrics: AdminDashboardData['metrics'] | null
    failed: boolean
    onRetry: () => void
    onOpen: (page: string) => void
}) {
    const users = metrics?.users
    const subscriptions = metrics?.subscriptions
    const revenue = metrics?.revenue
    const pending = metrics?.pending
    const ratio = ratioText(revenue?.delta_ratio)
    const net = Number(subscriptions?.week_net || 0)
    /** 卡片显示数字就进对应页面，显示破折号（读失败或还没回来）就点一下重读。 */
    const action = (ready: boolean, page: string, target: string) =>
        ready && !failed ? { hint: `进入${target}`, onClick: () => onOpen(page) } : { hint: '重新读取', onClick: onRetry }
    return (
        <div className="grid-4 mt-16">
            <StatCard
                icon="users"
                label="注册用户数"
                value={metricText(users?.total)}
                unit="人"
                {...action(Boolean(users), STAT_PATHS.users, '用户管理')}
                foot={
                    <>
                        今日新增 <span className="num quote-up">{metricText(users?.today, signedCount)}</span> · 本周{' '}
                        <span className="num quote-up">{metricText(users?.week, signedCount)}</span>
                    </>
                }
            />
            <StatCard
                icon="receipt"
                label="当前有效订阅"
                value={metricText(subscriptions?.active)}
                unit="份"
                {...action(Boolean(subscriptions), STAT_PATHS.subscriptions, '订阅列表')}
                foot={
                    <>
                        付费 <span className="num">{metricText(subscriptions?.paid)}</span> · 授予{' '}
                        <span className="num">{metricText(subscriptions?.granted)}</span> · 本周净增{' '}
                        <span className={net >= 0 ? 'num quote-up' : 'num quote-down'}>{metricText(subscriptions?.week_net, signedCount)}</span>
                    </>
                }
            />
            <StatCard
                icon="coins"
                label="今日收入"
                value={metricText(revenue?.today_cents, money)}
                unit="元"
                {...action(Boolean(revenue), STAT_PATHS.revenue, '支付订单')}
                foot={
                    <>
                        较昨日 <span className={ratio.startsWith('-') ? 'num quote-down' : 'num quote-up'}>{ratio || '—'}</span> · 订单{' '}
                        <span className="num">{metricText(revenue?.orders)}</span> 笔
                    </>
                }
            />
            <StatCard
                icon="shield"
                label="待审批事项"
                value={metricText(pending?.total)}
                unit="件"
                {...action(Boolean(pending), STAT_PATHS.pending, '提现审批')}
                foot={
                    <>
                        提现 <span className="num">{metricText(pending?.withdraw)}</span> · 实名{' '}
                        <span className="num">{metricText(pending?.realname)}</span>
                    </>
                }
            />
        </div>
    )
}


/** 一个数据集的只读同步状态：与运营端 ``GET /macro/datasets`` 同形。 */
interface MacroDatasetRow {
    key: string
    name: string
    path: string
    /** 已落库的最新数据期；从没采到过是 null，不是空串。 */
    period: string | null
    count: number
    /** 采到过才有同步时刻；没采到就是 null，不拿批次时刻伪造。 */
    last_sync: string | null
    collected: boolean
    status: string
    status_label: string
    /** 本次同步的失败原因；没有失败就是空串。 */
    error: string
}

interface MacroDatasetStatus {
    status: string
    computed_at: string | null
    data_date: string
    message: string
    datasets: MacroDatasetRow[]
}

/** 宏观数据同步状态：运营端令牌直取，失败把状态码留在错误文案里。 */
async function readMacroDatasets(): Promise<MacroDatasetStatus> {
    const token = readAdminToken()
    let response: Response
    try {
        response = await fetch(`${adminBase()}/macro/datasets`, {
            credentials: 'include',
            headers: token ? { Authorization: `Bearer ${token}` } : {},
        })
    } catch {
        // 断网与跨域失败都只有浏览器那句 TypeError；换成运营端读得懂的话，交给卡片显示与重试。
        throw new Error('宏观数据同步状态读取失败，请检查网络后重试')
    }
    if (!response.ok) {
        if (response.status === 401) {
            // 与 adminApi.request 同口径：令牌失效就清掉，别让每隔 60 秒的轮询一直带着旧令牌。
            writeAdminToken(null)
            throw new Error('运营端登录状态已失效，请重新登录')
        }
        if (response.status === 403) throw new Error('当前账号没有该权限')
        throw new Error(`宏观数据同步状态读取失败（HTTP ${response.status}）`)
    }
    return (await response.json()) as MacroDatasetStatus
}

/**
 * 宏观数据同步状态卡：只读回放已落库快照，补采走「平台任务 › 宏观每日」。
 *
 * 读数由页面统一持有（与趋势卡一起刷新、一起重试），本卡只负责展示：
 * 自己再开一份轮询，页头「刷新」就刷不到它，两块卡会各停在不同的时刻。
 */
export function MacroStatusCard({ page }: { page: AdminData<MacroDatasetStatus> }) {
    const data = page.data
    return (
        <div className="card">
            <div className="card-head">
                <h2 className="card-title">
                    <span className="icon-chip chip-cyan">
                        <Icon name="database" />
                    </span>
                    宏观数据同步状态
                </h2>
                <span className="card-hint">统计局数据直连 · 只读</span>
            </div>
            {page.error ? (
                <ErrorState message={page.error} onRetry={() => void page.load()} />
            ) : !data ? (
                <EmptyState title="正在读取宏观数据同步状态" message="接口返回后在这里列出五个数据集的同步状态。" />
            ) : (
                <>
                    {data.message ? <p className="tiny muted">{data.message}</p> : null}
                    <div className="table-scroll">
                        <table className="table">
                            <thead>
                                <tr>
                                    <th>数据集</th>
                                    <th>上次同步</th>
                                    <th>状态</th>
                                </tr>
                            </thead>
                            <tbody>
                                {(data.datasets ?? []).map((row) => (
                                    <tr key={row.key}>
                                        <td>
                                            {row.name}
                                            <div className="tiny muted">{row.path}</div>
                                        </td>
                                        <td className="num">{row.collected ? stamp(row.last_sync) : '未采到'}</td>
                                        <td>
                                            <span className={row.collected ? 'badge badge-emerald' : 'badge badge-amber'}>
                                                {row.status_label}
                                            </span>
                                            {row.error ? <div className="tiny muted">{row.error}</div> : null}
                                        </td>
                                    </tr>
                                ))}
                            </tbody>
                        </table>
                    </div>
                </>
            )}
        </div>
    )
}

/** 看板只读现算读数：刷新按钮重取一次，每 60 秒也会自动重取。 */
export default function AdminDashboard() {
    const navigate = useNavigate()
    const page = useAdminData(async () => adminApi.dashboard(), '总览看板读取失败，请稍后重试')
    const macro = useAdminData(readMacroDatasets, '宏观数据同步状态读取失败，请稍后重试')
    const { load } = page
    const { load: loadMacro } = macro

    useEffect(() => {
        const timer = setInterval(() => {
            void load()
            void loadMacro()
        }, REFRESH_MS)
        return () => clearInterval(timer)
    }, [load, loadMacro])

    const data = page.data
    const trend = data?.trend.items || []

    return (
        <AdminConsole active="dashboard" title="总览看板" subtitle="用户 · 订阅 · 收入 · 佣金 · 提现" crumb="总览">
            <PageHead
                title="总览看板"
                desc="用户与订阅规模、今日收入与佣金、提现概况一屏总览；任务与告警明细见「平台任务」「运行状态」页。"
                actions={
                    <RefreshAction
                        badgeClass={readStateOf(data, page.error) === 'failed' ? 'badge badge-rose' : 'badge badge-amber'}
                        badge={readText(data, page.error, data ? `数据截至 ${stamp(data.generated_at).slice(11)}` : '—')}
                        busy={page.busy}
                        onRefresh={() => {
                            void load()
                            void loadMacro()
                        }}
                    />
                }
            />
            {page.error ? (
                <div className="card mt-16">
                    <ErrorState message={page.error} onRetry={() => void load()} />
                </div>
            ) : null}
            {data?.warnings.length ? <Notice tone="danger">{data.warnings.join('；')}</Notice> : null}
            <MetricGrid
                metrics={data?.metrics ?? null}
                failed={Boolean(page.error)}
                onRetry={() => void load()}
                onOpen={(target) => openCard(navigate, target)}
            />
            <div className="grid-2 mt-16">
                <div className="card">
                    <div className="card-head">
                        <h2 className="card-title">
                            <span className="icon-chip chip-amber">
                                <Icon name="chart" />
                            </span>
                            注册与订阅趋势
                        </h2>
                        <span className="card-hint">最近 7 天</span>
                    </div>
                    <div className="row-between">
                        <div className="chart-legend">
                            <span>
                                <i className="sw-a" />
                                新增注册
                            </span>
                            <span>
                                <i className="sw-b" />
                                新增订阅
                            </span>
                        </div>
                        <span className="tiny muted">单位：人 / 份</span>
                    </div>
                    {page.error ? (
                        <ErrorState message={page.error} onRetry={() => void load()} />
                    ) : trend.length ? (
                        <TrendChart items={trend} />
                    ) : (
                        <EmptyState title="正在读取注册与订阅趋势" message="接口返回后在这里画出最近七天的两条折线。" />
                    )}
                </div>
                <MacroStatusCard page={macro} />
            </div>
        </AdminConsole>
    )
}
