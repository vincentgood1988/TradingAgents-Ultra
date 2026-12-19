import { useCallback, useEffect, useMemo, useRef, useState } from 'react'

import {
    adminApi,
    type AdminAuditList,
    type AdminAuditRow,
    type AdminLoginList,
    type AdminLoginRow,
    type AdminSystemLogList,
    type AdminSystemLogRow,
} from '@/services/adminApi'

import { Icon } from './AdminNavIcons'
import type { FilterField } from './adminFilterBar'
import { renderListPage, type ListView } from './adminListPage'
import type { TableColumn } from './adminTable'
import { ErrorState, Kv, RefreshButton, stamp } from './adminUi'
import { useListPage } from './useListPage'
import { levelBadge, percentOf } from './OpsStatus'

export type LogView = 'system' | 'audit' | 'login'

const VIEWS: Array<{ value: LogView; label: string }> = [
    { value: 'system', label: '系统日志' },
    { value: 'audit', label: '操作审计' },
    { value: 'login', label: '登录日志' },
]

const SYSTEM_COLUMNS = ['时间', '级别', '来源', '消息']

const AUDIT_COLUMNS = ['时间', '操作者', '动作', '对象', 'before / after']

const LOGIN_COLUMNS = ['时间', '账号', 'IP', '结果']

const LEVEL_OPTIONS = [
    { value: '', label: '全部级别' },
    { value: 'ERROR', label: 'ERROR' },
    { value: 'WARNING', label: 'WARN' },
    { value: 'INFO', label: 'INFO' },
    { value: 'DEBUG', label: 'DEBUG' },
]

const RESULT_OPTIONS = [
    { value: '', label: '全部结果' },
    { value: 'success', label: '成功' },
    { value: 'fail', label: '失败' },
]

const EMPTY_FILTERS = {
    view: 'system',
    level: '',
    actor: '',
    result: '',
    keyword: '',
    dateFrom: '',
    dateTo: '',
}

type LogFilters = typeof EMPTY_FILTERS

interface LogQuery {
    view?: string
    level?: string
    actor?: string
    result?: string
    keyword?: string
    date_from?: string
    date_to?: string
    page?: number
    page_size?: number
}

type AnyLogList = AdminSystemLogList | AdminAuditList | AdminLoginList

/** 一次读取的身份：只由 query 决定，同一份 query 每次算出来的字符串都一样。 */
export function logQueryKey(query: LogQuery): string {
    return [
        query.view,
        query.level,
        query.actor,
        query.result,
        query.keyword,
        query.date_from,
        query.date_to,
        query.page,
        query.page_size,
    ].join('|')
}

async function fetchLogs(query: LogQuery): Promise<AnyLogList> {
    const view = (query.view || 'system') as LogView
    if (view === 'audit') {
        return adminApi.auditLogs({ actor: query.actor, keyword: query.keyword, date_from: query.date_from, date_to: query.date_to, page: query.page, page_size: query.page_size })
    }
    if (view === 'login') {
        return adminApi.loginLogs({ result: query.result, keyword: query.keyword, date_from: query.date_from, date_to: query.date_to, page: query.page, page_size: query.page_size })
    }
    return adminApi.systemLogs({ level: query.level, keyword: query.keyword, date_from: query.date_from, date_to: query.date_to, page: query.page, page_size: query.page_size })
}

export function columnNames(view: LogView): string[] {
    if (view === 'audit') return AUDIT_COLUMNS
    if (view === 'login') return LOGIN_COLUMNS
    return SYSTEM_COLUMNS
}

export function hintOf(list: AnyLogList | null, view: LogView): string {
    if (!list) return '正在读取…'
    const label = VIEWS.find((item) => item.value === view)?.label || '日志'
    return `${label} · 共 ${list.total} 条 · 当前筛选 ${list.items.length} 条`
}

function auditBody(row: AdminAuditRow) {
    const text = (value: unknown) => (value === null || value === undefined ? '—' : JSON.stringify(value))
    return (
        <div className="report-body">
            <Kv label="before">
                <span className="mono small">{text(row.before)}</span>
            </Kv>
            <Kv label="after">
                <span className="mono small">{text(row.after)}</span>
            </Kv>
        </div>
    )
}

function downloadText(fileName: string, content: string, mime: string) {
    const blob = new Blob([content], { type: `${mime};charset=utf-8` })
    const url = URL.createObjectURL(blob)
    const anchor = document.createElement('a')
    anchor.href = url
    anchor.download = fileName
    document.body.appendChild(anchor)
    anchor.click()
    anchor.remove()
    URL.revokeObjectURL(url)
}

export default function AdminLogsAudit({ initialView = 'system' }: { initialView?: LogView }) {
    // 「本视图答过没有」= 这一份 query 的读取真的收尾过。
    // 记录点放在取数这一层，跟着回包一起带出它自己的 key，不从 loading 的跳变反推：
    // loading 归 useListPage 管（前一笔还在飞时 setLoading(true) 是空操作，只有最新那笔能把它置回 false），
    // 而 key 来自当前渲染 —— 两者不是同一次读取的读数，拼在一起就可能把「另一份 query 答过」记到本视图上。
    // 失败也记：一次失败同样给了这份 query 一个结论（页面上已显示错误、重试入口就在错误块里），
    // 此时刷新按钮再挡一次只会多出一个入口，不会让用户少看到什么。
    const [answeredKey, setAnsweredKey] = useState<string | null>(null)
    // 与 useListPage 的 seq 同口径，判据是「`mine` 比当前号更小就不记」：
    // 取数函数由 run() 在同一个同步块里调用（它先自增自己的 seq，再调本函数），所以「谁先进来」就是「谁后发出」。
    // 两个请求当然可以乱序落地，但只有最新那次能把 key 写上去；旧回包的 mine 更小，一个字段都不写 ——
    // 记上去等于把「答过」标回一份已经作废的 query，刷新按钮的判据就会跟着走错。
    // 卸载之后一个字也不写：回包落地时组件可能已经不在树上，此时 setAnsweredKey 没有任何渲染消费者，
    // 却会让「卸载后不产生状态更新」破功。跟 useListPage 的 alive 同口径 —— cleanup 置假、每次进 effect 置真
    // （StrictMode 会走 mount → cleanup → mount，只在初始化时置一次会让第二次挂载后的回包全被丢掉）。
    const alive = useRef(true)
    useEffect(() => {
        alive.current = true
        return () => {
            alive.current = false
        }
    }, [])
    const fetchSeq = useRef(0)
    const fetchLogged = useCallback(async (query: LogQuery) => {
        fetchSeq.current += 1
        const mine = fetchSeq.current
        const key = logQueryKey(query)
        // 两个条件各管一件事：alive 管「还挂着没有」，mine 管「是不是最新那一次」。
        const record = () => {
            if (!alive.current) return
            if (mine === fetchSeq.current) setAnsweredKey(key)
        }
        try {
            const list = await fetchLogs(query)
            record()
            return list
        } catch (err) {
            record()
            throw err
        }
    }, [])
    const page = useListPage<LogFilters, AnyLogList, LogQuery>(
        fetchLogged,
        { ...EMPTY_FILTERS, view: initialView },
        '日志读取失败，请稍后重试',
        (draft) => ({
            view: draft.view,
            level: draft.level,
            actor: draft.actor,
            result: draft.result,
            keyword: draft.keyword,
            date_from: draft.dateFrom,
            date_to: draft.dateTo,
        })
    )
    const [exportError, setExportError] = useState<string | null>(null)
    const [exportBusy, setExportBusy] = useState<string | null>(null)
    const view = (page.draft.view || initialView) as LogView
    const list = page.list

    const fields = useMemo<FilterField[]>(
        () => [
            { kind: 'select', key: 'level', label: '级别', options: LEVEL_OPTIONS },
            { kind: 'select', key: 'result', label: '结果', options: RESULT_OPTIONS },
            { kind: 'text', key: 'keyword', label: '关键字', width: 'fw-lg', placeholder: '如 datasource / 超时 / 用户 ID' },
            { kind: 'dateRange', key: 'dateFrom', toKey: 'dateTo', label: '时间范围' },
        ],
        []
    )

    const systemRows: AdminSystemLogRow[] = list && view === 'system' ? (list as AdminSystemLogList).items : []
    const auditRows: AdminAuditRow[] = list && view === 'audit' ? (list as AdminAuditList).items : []
    const loginRows: AdminLoginRow[] = list && view === 'login' ? (list as AdminLoginList).items : []

    const columns: Array<TableColumn<{ id: string | number }>> =
        view === 'system'
            ? [
                  { title: SYSTEM_COLUMNS[0], render: (row) => <span className="mono">{stamp((row as AdminSystemLogRow).created_at)}</span> },
                  { title: SYSTEM_COLUMNS[1], render: (row) => <span className={levelBadge((row as AdminSystemLogRow).level)}>{(row as AdminSystemLogRow).level}</span> },
                  { title: SYSTEM_COLUMNS[2], render: (row) => <span className="mono tiny">{(row as AdminSystemLogRow).source}</span> },
                  { title: SYSTEM_COLUMNS[3], render: (row) => (row as AdminSystemLogRow).message },
              ]
            : view === 'audit'
              ? [
                    { title: AUDIT_COLUMNS[0], render: (row) => <span className="mono">{stamp((row as AdminAuditRow).created_at)}</span> },
                    { title: AUDIT_COLUMNS[1], render: (row) => (row as AdminAuditRow).actor || '—' },
                    { title: AUDIT_COLUMNS[2], render: (row) => <span className="badge badge-amber">{(row as AdminAuditRow).action}</span> },
                    { title: AUDIT_COLUMNS[3], render: (row) => <span className="mono tiny">{(row as AdminAuditRow).target || '—'}</span> },
                    {
                        title: AUDIT_COLUMNS[4],
                        render: (row) => (
                            <details className="report-section">
                                <summary className="small">查看 before / after</summary>
                                {auditBody(row as AdminAuditRow)}
                            </details>
                        ),
                    },
                ]
              : [
                    { title: LOGIN_COLUMNS[0], render: (row) => <span className="mono">{stamp((row as AdminLoginRow).created_at)}</span> },
                    { title: LOGIN_COLUMNS[1], render: (row) => (row as AdminLoginRow).email || '—' },
                    { title: LOGIN_COLUMNS[2], render: (row) => <span className="mono">{(row as AdminLoginRow).ip || '—'}</span> },
                    {
                        title: LOGIN_COLUMNS[3],
                        render: (row) => (
                            <span className={(row as AdminLoginRow).result === 'success' ? 'badge badge-emerald' : 'badge badge-rose'}>
                                {(row as AdminLoginRow).result_label}
                            </span>
                        ),
                    },
                ]

    const rows = view === 'system' ? systemRows : view === 'audit' ? auditRows : loginRows

    const switchView = (next: LogView) => {
        page.patch('view', next)
        page.apply({ view: next })
    }

    const exportAs = async (format: 'csv' | 'json') => {
        setExportError(null)
        setExportBusy(format)
        try {
            const payload = await adminApi.exportLogs({
                view,
                format,
                level: page.draft.level,
                actor: page.draft.actor,
                result: page.draft.result,
                keyword: page.draft.keyword,
                date_from: page.draft.dateFrom,
                date_to: page.draft.dateTo,
            })
            downloadText(payload.file_name, payload.content, payload.format === 'json' ? 'application/json' : 'text/csv')
        } catch (err) {
            setExportError(err instanceof Error ? err.message : '导出失败，请稍后重试')
        } finally {
            setExportBusy(null)
        }
    }

    const listView: ListView<{ id: string | number }> = {
        active: 'logs',
        title: '日志与审计',
        subtitle: '系统日志 · 操作审计 · 登录日志',
        crumb: '系统 / 日志与审计',
        headTitle: '日志与审计',
        headDesc: '系统日志、操作审计与登录日志的统一检索入口。审计类日志只读，保留 180 天。',
        cardIcon: 'file',
        cardTitle: VIEWS.find((item) => item.value === view)?.label || '系统日志',
        hint: hintOf(list, view),
        empty: { title: '没有匹配的日志', message: '调整级别、结果、关键字或时间范围后重新查询。' },
        fields,
        columns,
        rows: rows as unknown as Array<{ id: string | number }>,
    }

    // 列表正在做别的操作时不许再点一次刷新。首屏那一次不在此列：本视图还没答过，
    // 点刷新与进页读的是同一份 query，不存在两份结果打架；本视图答过之后再发读取就不一样了，
    // 表随时会被换掉，此时再插一次读取只会让用户看不出哪一份是最新的。
    // 判据只看「当前这份 query 答过没有」，不看 rows.length：rows 是 list 派生出来的，
    // 切视图/改筛选时旧结果还在 list 里，行数非零 —— 用它当判据，被挡住的恰恰是旧结果已经过期的那个窗口。
    // answeredKey 记的是「回包属于哪一份 query」（见上面的取数处），所以「有请求在飞但本视图还没答过」
    // 不会被误判成答过；也不是「有请求在飞」就挡 —— 挡的只有「本视图答过、又插了一次读取」。
    // 「正在刷新」不用在这里重复：那一路由 busy 自己禁用，两个状态各管一件事。
    const queryKey = logQueryKey(page.query)
    const refreshBlocked = page.loading && answeredKey === queryKey

    const headActions = (
        <>
            <button className="btn btn-secondary btn-sm" type="button" disabled={exportBusy !== null} onClick={() => void exportAs('csv')}>
                <Icon name="download" />
                导出 CSV
            </button>
            <button className="btn btn-ghost btn-sm" type="button" disabled={exportBusy !== null} onClick={() => void exportAs('json')}>
                <Icon name="download" />
                导出 JSON
            </button>
            <RefreshButton busy={page.refreshing} disabled={refreshBlocked} onRefresh={() => void page.refresh()} />
        </>
    )

    const tabs = (
        <div className="card mt-16">
            <div className="filter-bar">
                <span className="filter-bar-label">日志视图</span>
                <span className="seg">
                    {VIEWS.map((item) => (
                        <span
                            key={item.value}
                            className={item.value === view ? 'seg-item active' : 'seg-item'}
                            role="button"
                            tabIndex={0}
                            onClick={() => switchView(item.value)}
                            onKeyDown={(event) => event.key === 'Enter' && switchView(item.value)}
                        >
                            {item.label}
                        </span>
                    ))}
                </span>
                <span className="filter-bar-label">级别 / 操作者</span>
                <span className="small muted">{list && 'summary' in list ? `合计 ${list.total} 条` : '—'}</span>
            </div>
        </div>
    )

    return (
        <>
            {renderListPage(
                { ...page, notice: exportError ? { tone: 'danger', text: exportError } : page.message },
                listView,
                headActions,
                undefined,
                undefined,
                tabs,
            )}
            {page.error ? (
                <div className="card mt-16">
                    <ErrorState message={page.error} onRetry={() => void page.load()} />
                </div>
            ) : null}
            <div className="card mt-16">
                <div className="card-head">
                    <h2 className="card-title">
                        <span className="icon-chip chip-amber">
                            <Icon name="chart" />
                        </span>
                        分布
                    </h2>
                </div>
                {list && view === 'system' && 'summary' in list ? (
                    Object.entries((list as AdminSystemLogList).summary).map(([level, count]) => (
                        <div className="trend-row" key={level}>
                            <span className="trend-name">{level}</span>
                            <span className="trend-bar">
                                <i className="admin-fill-rose" style={{ left: 0, width: `${percentOf(count, (list as AdminSystemLogList).total || 1)}%` }} />
                            </span>
                            <span className="trend-val">{count} 条</span>
                        </div>
                    ))
                ) : (
                    <p className="small muted">分布只对系统日志按级别统计；审计与登录日志按条数分页浏览。</p>
                )}
            </div>
        </>
    )
}
