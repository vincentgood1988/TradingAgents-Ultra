import { useEffect, useRef, useState } from 'react'

import Modal from '@/components/ui/Modal'
import { adminApi, type AdminFailureDetail, type AdminFailureDetailRow } from '@/services/adminApi'

import AdminConsole from './AdminConsole'
import { Icon } from './AdminNavIcons'
import {
    CardTitle,
    ErrorState,
    Kv,
    PageHead,
    RefreshAction,
    countText,
    pendingText,
    readText,
    renderReadEmptyState,
    stamp,
    type EmptyTexts,
} from './adminUi'
import { secondsOf, statusBadge, useAdminData } from './useAdminData'

const HEALTH_COLUMNS = ['任务', '上次执行', '耗时', '下次执行', '状态']

const ALERT_COLUMNS = ['时间', '级别', '类型', '摘要']

/** 聚合窗口没读到时，明细入口的说明：明细必须与聚合行同一个窗口，宁可不点也不发一个用默认窗口的请求。 */
const FAILURE_WINDOW_PENDING = '聚合分类还没读回来或读失败，明细入口暂不可点——明细必须与聚合行同一个窗口。'

const REFRESH_MS = 30000

const VOLUME_LIMIT_GB = 20

const PAGE_FALLBACK = '运行状态读取失败，请稍后重试'

const TASK_MATRIX_TEXTS: EmptyTexts = {
    empty: { title: '调度表里没有平台任务', message: '调度表里没有读到平台任务，请核对调度配置。' },
    loading: { title: '正在读取任务健康矩阵', message: '接口返回后在这里列出每个平台任务的上次执行与下次执行。' },
    failedTitle: '任务健康矩阵读取失败',
}

const FAILURE_CATEGORY_TEXTS: EmptyTexts = {
    empty: { title: '最近 24 小时没有用户级任务失败', message: '聚合只统计分类与次数；点开分类行才看含用户标识的明细。' },
    loading: { title: '正在读取用户级任务失败分类', message: '接口返回后在这里按失败次数列出分类。' },
    failedTitle: '用户级失败分类读取失败',
}

const FAILURE_DETAIL_TEXTS: EmptyTexts = {
    empty: { title: '这一类现在没有明细', message: '窗口内该分类已经没有失败行，回到列表重新读一次。' },
    loading: { title: '正在读取失败明细', message: '接口返回后在这里列出该分类的失败原文、次数、首末时间与触发用户。' },
    failedTitle: '失败明细读取失败',
}

const ALERT_DETAIL_TEXTS: EmptyTexts = {
    empty: { title: '没有告警', message: '最近 24 小时没有 WARNING 及以上的系统日志。' },
    loading: { title: '正在读取告警明细', message: '接口返回后在这里列出最近 24 小时的告警。' },
    failedTitle: '告警明细读取失败',
}

const DETAIL_COLUMNS = ['失败原文', '次数', '首次', '末次', '触发用户']

/** 明细弹窗的宽度：对齐 `admin.css` 的 `.modal.modal-wide`（820px）——Modal 的宽度走内联样式，会盖掉那条 CSS。 */
const DETAIL_MODAL_WIDTH = 820

/** 弹窗里那句自述：与聚合那句必须互补，别让人以为点开也看不到用户标识，或以为聚合里带用户。 */
const DETAIL_NOTE = '明细仅运营端可见，含用户标识；聚合不含。'

const LEVEL_BADGES: Record<string, string> = {
    ERROR: 'badge badge-rose',
    CRITICAL: 'badge badge-rose',
    WARNING: 'badge badge-amber',
    INFO: 'badge badge-slate',
    DEBUG: 'badge badge-slate',
}

export function levelBadge(level: string): string {
    return LEVEL_BADGES[level] || 'badge badge-slate'
}

export function percentOf(part: number, total: number): number {
    if (!total) return 0
    return Math.max(0, Math.min(100, Math.round((part / total) * 100)))
}

/** 失败次数的两个字段都到了才报读数；缺一个就按三态说，不把 undefined 印进标题。 */
export function failuresHint(
    failures: { window_hours?: number | null; total?: number | null } | null | undefined,
    error: string | null | undefined,
    long: boolean
): string {
    if (error) return '读取失败'
    const hours = failures?.window_hours
    const total = failures?.total
    if (typeof hours !== 'number' || typeof total !== 'number') return '正在读取…'
    return long ? `最近 ${hours} 小时用户级任务失败 ${total} 次` : `最近 ${hours} 小时 · 共 ${total} 次`
}

export function uptimeText(seconds: number): string {
    const hours = Math.floor(seconds / 3600)
    if (hours >= 24) return `${Math.floor(hours / 24)} 天 ${hours % 24} 小时`
    if (hours >= 1) return `${hours} 小时 ${Math.floor((seconds % 3600) / 60)} 分`
    return `${Math.max(1, Math.floor(seconds / 60))} 分`
}

/** 单个接口的读数：读到了就带值，读失败就只带原因，两者不会同时出现。 */
interface Read<T> {
    data: T | null
    error: string | null
}

/** 六个读数各自收口：一个失败只影响自己那一块，不把整页拖成「没数据」。 */
async function readOf<T>(load: () => Promise<T>, fallback: string): Promise<Read<T>> {
    try {
        return { data: await load(), error: null }
    } catch (err) {
        return { data: null, error: err instanceof Error && err.message ? err.message : fallback }
    }
}

/** 弹窗的开关与读数：`reason` 记着当前看的是哪一类，晚回来的读数与它的序号对不上就丢掉。 */
type FailureDetailState = { reason: string; read: Read<AdminFailureDetail> | null }

/** 明细行的用户标识：有邮箱显示邮箱，只有账号 ID 显示 ID，两者都没有才给破折号。 */
export function userMarkOf(row: AdminFailureDetailRow): string {
    const email = String(row.user_email || '').trim()
    if (email) return email
    const userId = String(row.user_id || '').trim()
    return userId || '—'
}

/** 可聚焦行的键盘激活：回车与空格都算点一下，空格要吃掉页面滚动。 */
function activateOnKey(event: { key: string; preventDefault: () => void }, run: () => void): void {
    if (event.key !== 'Enter' && event.key !== ' ') return
    event.preventDefault()
    run()
}

/** 弹窗标题：只走 Modal 的标题位，弹窗体内不再另写一个标题元素。 */
function detailTitle(reason: string): string {
    return `失败明细：${reason || '未选分类'}`
}

/**
 * 弹窗顶部的一句读数：读失败说失败、没读回来说读取中、读到才说次数，不把 undefined 印成数字。
 * `count` 是窗口内的真实次数，所以被截断时同句必须补一句：补「仅显示前 N 条」，N 取真渲染出来的
 * 行数（组数被上限截断时它就等于上限，扫描上限先咬住时它比上限小，都不至于印一个屏幕上没有的数）；
 * 一行都没显示却说被截断时补「明细未显示」——次数是真的、明细藏着，不能读成「这一类只有这么多」。
 * 两个方向的截断说的不是一件事，据 `scanned` 与行数分开说：扫描上限先咬住时明细只是这一类的一部分，
 * 得点名「只扫到其中多少次」，否则「仅显示前 N 条」会被读成「第 N 行之后还有行」；组数多过 `limit`
 * 时这一类已经扫全了，只是没铺满。
 */
export function detailSummary(detail: AdminFailureDetail | null, error: string | null | undefined): string {
    if (error) return '读取失败'
    if (!detail) return '正在读取…'
    const head = `最近 ${detail.window_hours} 小时共 ${detail.count} 次`
    if (!detail.truncated) return head
    const shown = detail.items.length
    if (shown === 0) return `${head}，明细未显示`
    if (detail.scanned < detail.count) return `${head}，仅显示前 ${shown} 条（明细只扫到其中 ${detail.scanned} 次）`
    return `${head}，仅显示前 ${shown} 条`
}

/** 某个失败分类的明细弹窗：只读展示，明细含用户标识，聚合行里不带。 */
export function FailureDetailModal({
    reason,
    show,
    read,
    onClose,
}: {
    reason: string
    show: boolean
    read: Read<AdminFailureDetail> | null
    onClose: () => void
}) {
    const detail = read?.data ?? null
    // 关着就整块不渲染，与页面上一直的行为一致；显隐由调用方的 show 决定，所以这里传给 Modal 的 open 恒为真。
    if (!show) return null
    return (
        <Modal
            open
            className="modal-wide"
            width={DETAIL_MODAL_WIDTH}
            icon={
                <span className="icon-chip chip-amber">
                    <Icon name="alert" />
                </span>
            }
            title={detailTitle(reason)}
            note={DETAIL_NOTE}
            onClose={onClose}
            footer={
                <button className="btn btn-ghost" type="button" onClick={onClose}>
                    关闭
                </button>
            }
        >
            <p className="tiny muted">{detailSummary(detail, read?.error)}</p>
            <div className="table-scroll mt-8">
                <table className="table">
                    <thead>
                        <tr>
                            {DETAIL_COLUMNS.map((column) => (
                                <th key={column}>{column}</th>
                            ))}
                        </tr>
                    </thead>
                    <tbody>
                        {(detail?.items ?? []).map((row, at) => (
                            // 后端按「错误原文 × 用户标识」分组，两列都可能为空，光靠这两列做 key 会重。
                            // 组内序号一起进 key：位置由这一份读数决定，同一份读数里不会重复。
                            <tr key={`${row.error ?? ''}|${row.user_id ?? ''}|${at}`}>
                                <td>{row.error || '—'}</td>
                                <td>
                                    <span className="num">{row.count}</span> 次
                                </td>
                                <td>
                                    <span className="mono">{stamp(row.first_seen)}</span>
                                </td>
                                <td>
                                    <span className="mono">{stamp(row.last_seen)}</span>
                                </td>
                                <td>
                                    <span className="mono">{userMarkOf(row)}</span>
                                </td>
                            </tr>
                        ))}
                        {detail?.items?.length ? null : (
                            <tr>
                                <td colSpan={DETAIL_COLUMNS.length}>
                                    {renderReadEmptyState({
                                        data: detail?.items ?? null,
                                        error: read?.error,
                                        texts: FAILURE_DETAIL_TEXTS,
                                    })}
                                </td>
                            </tr>
                        )}
                    </tbody>
                </table>
            </div>
        </Modal>
    )
}

function StatCard({ label, value, foot, icon }: { label: string; value: string; foot: string; icon: string }) {
    return (
        <div className="card">
            <div className="stat-label">
                <span className="icon-chip chip-amber">
                    <Icon name={icon} />
                </span>
                {label}
            </div>
            <div className="stat-value num">{value}</div>
            <div className="stat-foot">{foot}</div>
        </div>
    )
}

export default function AdminOpsStatus() {
    const { data, error, busy, load } = useAdminData(async () => {
        const [status, datasource, notify, failures, versions, tasks] = await Promise.all([
            readOf(() => adminApi.opsStatus(), '服务状态读取失败，请稍后重试'),
            readOf(() => adminApi.datasourceHealth(), '数据源健康读取失败，请稍后重试'),
            readOf(() => adminApi.notifyHealth(), '通知通道读取失败，请稍后重试'),
            readOf(() => adminApi.failureCategories(), '用户级任务失败分类读取失败，请稍后重试'),
            readOf(() => adminApi.versionStats(), '客户端版本分布读取失败，请稍后重试'),
            readOf(() => adminApi.listTasks(), '平台任务健康矩阵读取失败，请稍后重试'),
        ])
        return { status, datasource, notify, failures, versions, tasks }
    }, PAGE_FALLBACK)
    const [detail, setDetail] = useState<FailureDetailState | null>(null)
    /**
     * 明细请求的序号（照 `useListPage` 的 `seq`）：每发一次自增，只有最新那一次的读数允许落地。
     * 只看 `reason` 判不出来——关掉再打开同一类时两次读数同 reason，晚到的旧响应会把新响应盖掉。
     */
    const detailSeq = useRef(0)

    // hook 全摆在组件顶部、无条件调用：下面那些普通计算里哪天有人加一句早退分支，hook 顺序也不会跟着变。
    useEffect(() => {
        const timer = setInterval(() => void load(), REFRESH_MS)
        return () => clearInterval(timer)
    }, [load])

    const statusRead = data?.status
    const status = statusRead?.data ?? null
    const database = status?.database ?? null
    const datasourceRead = data?.datasource
    const datasource = datasourceRead?.data ?? null
    const notifyRead = data?.notify
    const notify = notifyRead?.data ?? null
    const failuresRead = data?.failures
    const failures = failuresRead?.data ?? null
    /**
     * 明细请求要带的窗口：只认聚合行自己报的 `window_hours`。它是明细与聚合行对齐的唯一依据——
     * 缺了就落回后端默认窗口，弹窗里的 N 与聚合行的 N 会变成两个数，还都像真的。
     */
    const failureWindow = typeof failures?.window_hours === 'number' ? failures.window_hours : null
    const versionsRead = data?.versions
    const versions = versionsRead?.data ?? null
    const tasksRead = data?.tasks
    const worstShare = failures?.categories.length ? Math.max(...failures.categories.map((item) => item.share)) : 0
    const taskItems = tasksRead?.data?.items ?? []
    const alerts = statusRead?.data?.alerts ?? []
    const reads = data ? [data.status, data.datasource, data.notify, data.failures, data.versions, data.tasks] : []
    const allFailed = reads.length > 0 && reads.every((read) => read.error)
    const pageFailure = error || (allFailed ? reads[0].error || PAGE_FALLBACK : null)

    /**
     * 点开一类：先把弹窗立起来（读数位置留「正在读取…」），回来再按序号落读数。
     * 窗口没读到就一次都不请求：入口渲染时已不可点，这里再兜一层，`hours` 不会以 undefined 出门。
     */
    const openDetail = (reason: string) => {
        if (failureWindow === null) return
        detailSeq.current += 1
        const mine = detailSeq.current
        setDetail({ reason, read: null })
        void readOf(() => adminApi.failureDetail(reason, failureWindow), PAGE_FALLBACK).then((read) => {
            if (detailSeq.current !== mine) return
            setDetail({ reason, read })
        })
    }

    /** 关弹窗：序号往前推一格，在途请求就算回来也落不了地，不会把弹窗重新顶开。 */
    const closeDetail = () => {
        detailSeq.current += 1
        setDetail(null)
    }

    return (
        <AdminConsole active="ops" title="运行状态" subtitle="服务 · 数据库 · 数据源 · 任务健康" crumb="系统 / 运行状态">
            <PageHead
                title="运行状态"
                desc="服务、数据库、数据源与通知通道的健康度，平台任务健康矩阵与用户级任务失败聚合分类。"
                actions={
                    <RefreshAction
                        badgeClass="badge badge-slate"
                        badge="每 30 秒自动刷新"
                        label="立即刷新"
                        busy={busy}
                        onRefresh={() => void load()}
                    />
                }
            />
            {pageFailure ? (
                <div className="card mt-16">
                    <ErrorState message={pageFailure} onRetry={() => void load()} />
                </div>
            ) : null}
            <div className="grid-4 mt-16">
                <StatCard
                    label="服务状态"
                    value={status ? (status.service.status === 'ok' ? '正常' : '异常') : pendingText(statusRead?.error, '读取中', '读取失败')}
                    foot={status ? `版本 ${status.service.version} · 已运行 ${uptimeText(status.service.uptime_sec)}` : pendingText(statusRead?.error)}
                    icon="activity"
                />
                <StatCard
                    label="数据库"
                    value={database ? (database.status === 'ok' ? '正常' : '降级') : pendingText(statusRead?.error, '读取中', '读取失败')}
                    foot={database ? `${database.tables} 张表 · ${database.size_mb} MB` : pendingText(statusRead?.error)}
                    icon="database"
                />
                <StatCard
                    label="数据源健康"
                    value={datasource ? (datasource.status === 'ok' ? '正常' : '降级') : pendingText(datasourceRead?.error, '读取中', '读取失败')}
                    foot={datasource ? (datasource.degraded.length ? `降级：${datasource.degraded.join('、')}` : '已配置数据源全部正常') : pendingText(datasourceRead?.error)}
                    icon="chart"
                />
                <StatCard
                    label="通知通道"
                    value={notify ? (notify.status === 'ok' ? '正常' : '部分降级') : pendingText(notifyRead?.error, '读取中', '读取失败')}
                    foot={notify ? (notify.degraded.length ? `降级：${notify.degraded.join('、')}` : `已启用：${notify.enabled.join('、') || '无'}`) : pendingText(notifyRead?.error)}
                    icon="bell"
                />
            </div>
            <div className="grid-2 mt-16">
                <div className="card">
                    <CardTitle
                        icon="calendar"
                        hint={countText(tasksRead?.data?.count, tasksRead?.error, (count) => `${count} 个平台任务`)}
                    >
                        平台任务健康矩阵
                    </CardTitle>
                    <div className="table-scroll">
                        <table className="table">
                            <thead>
                                <tr>
                                    {HEALTH_COLUMNS.map((column) => (
                                        <th key={column}>{column}</th>
                                    ))}
                                </tr>
                            </thead>
                            <tbody>
                                {taskItems.map((item) => (
                                    <tr key={item.task_type}>
                                        <td>{item.label}</td>
                                        <td>
                                            <span className="mono">{stamp(item.last_run_at)}</span>
                                        </td>
                                        <td>
                                            <span className="num">{secondsOf(item.last_duration_ms)}</span>
                                        </td>
                                        <td>
                                            <span className="mono">{stamp(item.next_run_at)}</span>
                                        </td>
                                        <td>
                                            <span className={statusBadge(item.last_status_key)}>{item.last_status_label}</span>
                                        </td>
                                    </tr>
                                ))}
                                {!taskItems.length ? (
                                    <tr>
                                        <td colSpan={HEALTH_COLUMNS.length}>
                                            {renderReadEmptyState({ data: tasksRead?.data?.items, error: tasksRead?.error, texts: TASK_MATRIX_TEXTS })}
                                        </td>
                                    </tr>
                                ) : null}
                            </tbody>
                        </table>
                    </div>
                </div>
                <div className="card">
                    <CardTitle
                        icon="chart"
                        hint={readText(
                            failuresRead?.data,
                            failuresRead?.error,
                            failuresHint(failures, failuresRead?.error, false)
                        )}
                    >
                        用户级任务失败原因分类
                    </CardTitle>
                    {failures && failures.categories.length ? (
                        // 窗口没读到就整行不可点：没有 role/tabIndex/点击回调，键盘也进不去，点不出一个用默认窗口的请求。
                        failures.categories.map((item) => (
                            <div
                                aria-label={failureWindow === null ? undefined : `查看「${item.reason}」的失败明细`}
                                className="trend-row"
                                key={item.reason}
                                role={failureWindow === null ? undefined : 'button'}
                                style={{ cursor: failureWindow === null ? 'default' : 'pointer' }}
                                tabIndex={failureWindow === null ? undefined : 0}
                                onClick={failureWindow === null ? undefined : () => openDetail(item.reason)}
                                onKeyDown={failureWindow === null ? undefined : (event) => activateOnKey(event, () => openDetail(item.reason))}
                            >
                                <span className="trend-name">{item.reason}</span>
                                <span className="trend-bar">
                                    <i className="admin-fill-rose" style={{ left: 0, width: `${percentOf(item.count, Math.max(1, failures.categories[0]?.count || 1))}%` }} />
                                </span>
                                <span className="trend-val">{item.count} 次</span>
                            </div>
                        ))
                    ) : (
                        renderReadEmptyState({ data: failuresRead?.data?.categories, error: failuresRead?.error, texts: FAILURE_CATEGORY_TEXTS })
                    )}
                    <p className="tiny muted mt-12">
                        {failureWindow === null ? FAILURE_WINDOW_PENDING : '按失败次数降序；点开一行看明细。'}
                        {DETAIL_NOTE}
                    </p>
                </div>
                <FailureDetailModal
                    reason={detail?.reason ?? ''}
                    show={detail !== null}
                    read={detail?.read ?? null}
                    onClose={closeDetail}
                />
            </div>
            <div className="grid-2 mt-16">
                <div className="card">
                    <CardTitle icon="database" hint="容量水位">
                        数据库连接池与库体积
                    </CardTitle>
                    {database ? (
                        <>
                            <Kv label="连接池占用">
                                <span className="num">
                                    {database.pool.checked_out ?? '—'} / {database.pool.size ?? '—'}
                                </span>
                            </Kv>
                            <div className="bar mt-8">
                                <i style={{ width: `${percentOf(database.pool.checked_out || 0, database.pool.size || 0)}%` }} />
                            </div>
                            <div className="kv mt-16">
                                <span className="kv-k">库体积</span>
                                <span className="kv-v">
                                    <span className="num">{database.size_mb}</span> MB / 上限 {VOLUME_LIMIT_GB} GB
                                </span>
                            </div>
                            <div className="bar mt-8">
                                <i style={{ width: `${percentOf(database.size_mb, VOLUME_LIMIT_GB * 1024)}%` }} />
                            </div>
                            <Kv label="数据表数量">
                                <span className="num">{database.tables}</span>
                            </Kv>
                            <Kv label="慢查询（24h）">
                                <span className="num">{database.slow_queries}</span> 条
                            </Kv>
                        </>
                    ) : (
                        <p className="small muted">
                            {pendingText(statusRead?.error, '正在读取数据库读数…', '数据库读数读取失败，本块读数不可用。')}
                        </p>
                    )}
                </div>
                <div className="card">
                    <CardTitle icon="shield" hint="最近 24 小时">
                        告警与登录安全
                    </CardTitle>
                    {status ? (
                        <>
                            <Kv label="登录失败（24h）">
                                <span className="num">{status.security.login_failures}</span> 次
                            </Kv>
                            <Kv label="触发账号锁定">
                                <span className="num">{status.security.locked}</span> 个
                            </Kv>
                            <Kv label="告警条数（24h）">
                                <span className="num">{status.security.alerts}</span> 条
                            </Kv>
                            <div className="divider" />
                            <Kv label="客户端版本分布">
                                {readText(
                                    versionsRead?.data,
                                    versionsRead?.error,
                                    versions && versions.versions.length
                                        ? versions.versions.map((item) => `${item.version} ${Math.round(item.share * 100)}%`).join(' · ')
                                        : '暂无上报'
                                )}
                            </Kv>
                            <Kv label="活跃 IP 段">
                                <span className="mono">
                                    {readText(
                                        versionsRead?.data,
                                        versionsRead?.error,
                                        versions && versions.ip_segments.length
                                            ? versions.ip_segments.map((item) => item.segment).join(' / ')
                                            : '暂无上报'
                                    )}
                                </span>
                            </Kv>
                        </>
                    ) : (
                        <p className="small muted">
                            {pendingText(statusRead?.error, '正在读取告警与登录安全读数…', '告警与登录安全读数读取失败，本块读数不可用。')}
                        </p>
                    )}
                </div>
            </div>
            <div className="card mt-16">
                <CardTitle
                    icon="bell"
                    hint={readText(statusRead?.data, statusRead?.error, `最近 24 小时 · 共 ${alerts.length} 条`)}
                >
                    告警明细
                </CardTitle>
                <div className="table-scroll">
                    <table className="table">
                        <thead>
                            <tr>
                                {ALERT_COLUMNS.map((column) => (
                                    <th key={column}>{column}</th>
                                ))}
                            </tr>
                        </thead>
                        <tbody>
                            {alerts.map((row) => (
                                <tr key={row.id}>
                                    <td>
                                        <span className="mono">{stamp(row.created_at)}</span>
                                    </td>
                                    <td>
                                        <span className={levelBadge(row.level)}>{row.level}</span>
                                    </td>
                                    <td>{row.source}</td>
                                    <td>{row.message}</td>
                                </tr>
                            ))}
                            {!alerts.length ? (
                                <tr>
                                    <td colSpan={ALERT_COLUMNS.length}>
                                        {renderReadEmptyState({ data: statusRead?.data?.alerts, error: statusRead?.error, texts: ALERT_DETAIL_TEXTS })}
                                    </td>
                                </tr>
                            ) : null}
                        </tbody>
                    </table>
                </div>
            </div>
            <div className="card mt-16">
                <CardTitle icon="check" hint="平台级">
                    {readText(
                        failuresRead?.data,
                        failuresRead?.error,
                        failuresHint(failures, failuresRead?.error, true)
                    )}
                </CardTitle>
                <p className="small muted">
                    平台任务失败会进入「告警明细」；本块只呈现用户级任务的聚合次数
                    {failures ? `，最高一类占比 ${Math.round(worstShare * 100)}%。` : '。'}
                </p>
            </div>
        </AdminConsole>
    )
}
