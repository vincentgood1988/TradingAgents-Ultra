import { useRef, useState } from 'react'

import Drawer from '@/components/ui/Drawer'
import { adminApi, type AdminTaskItem, type AdminTaskRun, type AdminTaskRunList } from '@/services/adminApi'

import AdminConsole from './AdminConsole'
import { Icon } from './AdminNavIcons'
import { ActionButton, AdminModal, CardTitle, ErrorState, Kv, Notice, PageHead, RefreshAction, countText, readBadgeClass, readStateOf, renderReadEmptyState, stamp, type EmptyTexts } from './adminUi'
import { secondsOf, statusBadge, useAdminData } from './useAdminData'
import { useWriteAction } from './useWriteAction'

const COLUMNS = ['任务名', '时间表', '上次执行时间', '上次结果', '状态', '操作']

const RUN_COLUMNS = ['开始时间', '耗时', '结果', '错误摘要']

const EMPTY_RUNS: AdminTaskRun[] = []

const PLATFORM_TASK_TEXTS: EmptyTexts = {
    empty: { title: '没有可展示的平台任务', message: '调度表里没有读到平台任务，请核对调度配置。' },
    loading: { title: '正在读取平台任务', message: '接口返回后在这里列出平台任务的启停与时间表。' },
    failedTitle: '平台任务读取失败',
}

interface ScheduleDraft {
    time_window: string
    interval_sec: string
    trading_day_only: boolean
}

function draftOf(item: AdminTaskItem): ScheduleDraft {
    return {
        time_window: item.schedule.time_window || '',
        interval_sec: item.schedule.interval_sec === null ? '' : String(item.schedule.interval_sec),
        trading_day_only: item.schedule.trading_day_only,
    }
}

export default function AdminPlatformTasks() {
    const tasks = useAdminData(() => adminApi.listTasks(), '平台任务读取失败，请稍后重试')
    const write = useWriteAction()
    const [records, setRecords] = useState<{ item: AdminTaskItem; list: AdminTaskRunList | null } | null>(null)
    const [recordsOpen, setRecordsOpen] = useState(false)
    const [recordsError, setRecordsError] = useState<string | null>(null)
    const recordsSeq = useRef(0)
    const [editing, setEditing] = useState<AdminTaskItem | null>(null)
    const [draft, setDraft] = useState<ScheduleDraft>({ time_window: '', interval_sec: '', trading_day_only: true })
    const [formError, setFormError] = useState<string | null>(null)

    const reload = async () => {
        await tasks.load()
    }

    const openRecords = async (item: AdminTaskItem) => {
        const seq = ++recordsSeq.current
        setRecordsError(null)
        setRecords({ item, list: null })
        setRecordsOpen(true)
        try {
            const list = await adminApi.listTaskRuns({ task_type: item.task_type, page: 1, page_size: 5 })
            if (seq !== recordsSeq.current) return
            setRecords({ item, list })
        } catch (err) {
            if (seq !== recordsSeq.current) return
            setRecordsError(err instanceof Error ? err.message : '执行记录读取失败，请稍后重试')
        }
    }

    const closeRecords = () => {
        recordsSeq.current += 1
        setRecordsOpen(false)
        setRecords(null)
        setRecordsError(null)
    }

    const runNow = (item: AdminTaskItem) =>
        void write.run('run', () => adminApi.runTaskNow(item.task_type), {
            fallback: '立即执行没有成功，请稍后重试',
            onSuccess: reload,
        })

    const toggle = (item: AdminTaskItem) =>
        void write.run('toggle', () => adminApi.toggleTask(item.task_type, !item.enabled), {
            fallback: '启停没有成功，请稍后重试',
            onSuccess: reload,
        })

    const openSchedule = (item: AdminTaskItem) => {
        setEditing(item)
        setDraft(draftOf(item))
        setFormError(null)
    }

    const saveSchedule = () =>
        void write.run(
            'schedule',
            () =>
                adminApi.saveTaskSchedule(editing?.task_type || '', {
                    time_window: draft.time_window,
                    interval_sec: draft.interval_sec === '' ? null : Number(draft.interval_sec),
                    trading_day_only: draft.trading_day_only,
                }),
            {
                fallback: '时间表保存失败，请稍后重试',
                validate: draft.interval_sec !== '' && !Number.isFinite(Number(draft.interval_sec)) ? '间隔需要填整数秒' : null,
                onError: setFormError,
                onSuccess: async () => {
                    setEditing(null)
                    await tasks.load()
                },
            }
        )

    const items = tasks.data?.items || []
    const running = tasks.data?.running
    const runs = records?.list?.items || EMPTY_RUNS

    return (
        <AdminConsole active="tasks" title="平台任务" subtitle="时间表 · 启停 · 执行记录" crumb="系统 / 平台任务">
            <PageHead
                title="平台任务"
                desc="平台级定时任务的启停、立即执行与执行记录。任务归属为平台，与单个用户无关。"
                actions={
                    <RefreshAction
                        badgeClass={readBadgeClass(readStateOf(running, tasks.error))}
                        badge={countText(running, tasks.error, (count) => `${count} 个运行中`)}
                        label="刷新状态"
                        buttonClass="btn btn-secondary btn-sm"
                        busy={tasks.busy}
                        onRefresh={() => void tasks.load()}
                    />
                }
            />
            <div className="card mt-16">
                <CardTitle icon="calendar" hint="时区 UTC+8">
                    任务列表
                </CardTitle>
                {tasks.error ? (
                    <ErrorState message={tasks.error} onRetry={() => void tasks.load()} />
                ) : (
                    <div className="table-scroll">
                        <table className="table">
                            <thead>
                                <tr>
                                    {COLUMNS.map((column) => (
                                        <th key={column}>{column}</th>
                                    ))}
                                </tr>
                            </thead>
                            <tbody>
                                {items.map((item) => (
                                    <tr key={item.task_type} data-task-type={item.task_type}>
                                        <td>
                                            <span className="strong">{item.label}</span>
                                            <div className="tiny muted mono">{item.task_type}</div>
                                        </td>
                                        <td>
                                            <span className="mono tiny">{item.schedule.schedule_text}</span>
                                        </td>
                                        <td>
                                            <span className="mono">{stamp(item.last_run_at)}</span>
                                        </td>
                                        <td>{item.last_status_label}</td>
                                        <td>
                                            <span className={statusBadge(item.last_status_key)}>
                                                {item.enabled ? item.last_status_label : '已停用'}
                                            </span>
                                        </td>
                                        <td>
                                            <div className="table-actions">
                                                <span
                                                    role="switch"
                                                    aria-checked={item.enabled}
                                                    aria-label={`${item.label}启停`}
                                                    className={item.enabled ? 'switch on' : 'switch'}
                                                    onClick={() => toggle(item)}
                                                />
                                                <ActionButton icon="check" tip="时间表" onClick={() => openSchedule(item)} />
                                                <ActionButton icon="refresh" tip="立即执行" onClick={() => runNow(item)} />
                                                <ActionButton icon="file" tip="查看记录" onClick={() => void openRecords(item)} />
                                            </div>
                                        </td>
                                    </tr>
                                ))}
                                {!items.length ? (
                                    <tr>
                                        <td colSpan={COLUMNS.length}>
                                            {renderReadEmptyState({ data: tasks.data?.items, error: tasks.error, texts: PLATFORM_TASK_TEXTS })}
                                        </td>
                                    </tr>
                                ) : null}
                            </tbody>
                        </table>
                    </div>
                )}
            </div>
            <p className="small muted mt-8">点任务行里的「查看记录」读取该任务的执行记录。读取条数为最近 5 次。</p>
            {recordsOpen ? (
                <Drawer
                    open
                    onClose={closeRecords}
                    title={`执行记录 · ${records?.item.label || ''}`}
                    icon={
                        <span className="icon-chip chip-amber">
                            <Icon name="file" />
                        </span>
                    }
                    actions={<span className="badge badge-slate">最近 5 次</span>}
                >
                    {recordsError ? (
                        <ErrorState message={recordsError} onRetry={() => records && void openRecords(records.item)} />
                    ) : !records || records.list === null ? (
                        <p className="small muted">正在读取执行记录…</p>
                    ) : runs.length ? (
                        <div className="table-scroll">
                            <table className="table">
                                <thead>
                                    <tr>
                                        {RUN_COLUMNS.map((column) => (
                                            <th key={column}>{column}</th>
                                        ))}
                                    </tr>
                                </thead>
                                <tbody>
                                    {runs.map((run: AdminTaskRun) => (
                                        <tr key={run.id}>
                                            <td className="mono">{stamp(run.started_at)}</td>
                                            <td className="num">{secondsOf(run.duration_ms)}</td>
                                            <td>
                                                <span className={statusBadge(run.status)}>{run.status_label}</span>
                                            </td>
                                            <td className="small muted">{run.message || '—'}</td>
                                        </tr>
                                    ))}
                                </tbody>
                            </table>
                        </div>
                    ) : (
                        <p className="small muted">该任务最近 5 次没有执行记录。</p>
                    )}
                </Drawer>
            ) : null}
            {write.message ? <Notice tone={write.message.tone}>{write.message.text}</Notice> : null}
            <div className="admin-alert mt-16">
                <Icon name="alert" />
                <div>用户级任务不在本页管理，仅在「运行状态」页作为聚合数字呈现；平台任务失败不会影响用户个人任务队列。</div>
            </div>
            <AdminModal
                show={editing !== null}
                icon="calendar"
                title={`时间表 · ${editing?.label || ''}`}
                note="时段写法为 四位起止时间，多段用逗号分隔；留空表示全天。"
                onClose={() => setEditing(null)}
                footer={
                    <>
                        <button className="btn btn-ghost" type="button" onClick={() => setEditing(null)}>
                            取消
                        </button>
                        <button className="btn btn-primary" type="button" disabled={write.busy === 'schedule'} onClick={saveSchedule}>
                            保存
                        </button>
                    </>
                }
            >
                <Kv label="任务类型">
                    <span className="mono">{editing?.task_type || '—'}</span>
                </Kv>
                <div className="mt-16">
                    <label className="field-label">允许时段</label>
                    <span className="input-wrap w-full">
                        <input
                            className="input mono"
                            type="text"
                            placeholder="如 0915-1130,1300-1500"
                            value={draft.time_window}
                            onChange={(event) => setDraft({ ...draft, time_window: event.target.value })}
                        />
                    </span>
                </div>
                <div className="mt-16">
                    <label className="field-label">间隔（秒）</label>
                    <span className="input-wrap w-full">
                        <input
                            className="input mono"
                            type="number"
                            value={draft.interval_sec}
                            onChange={(event) => setDraft({ ...draft, interval_sec: event.target.value })}
                        />
                    </span>
                </div>
                <div className="row mt-16" style={{ gap: 8 }}>
                    <span
                        role="switch"
                        aria-checked={draft.trading_day_only}
                        aria-label="只在交易日执行"
                        className={draft.trading_day_only ? 'switch on' : 'switch'}
                        onClick={() => setDraft({ ...draft, trading_day_only: !draft.trading_day_only })}
                    />
                    <span className="small">只在交易日执行</span>
                </div>
                {formError ? <Notice tone="danger">{formError}</Notice> : null}
            </AdminModal>
        </AdminConsole>
    )
}
