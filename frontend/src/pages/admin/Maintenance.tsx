import { useEffect, useState } from 'react'

import { adminApi, type AdminMaintenance, type AdminMaintenanceQuery } from '@/services/adminApi'

import DatePicker from '@/components/ui/DatePicker'

import AdminConsole from './AdminConsole'
import { Icon } from './AdminNavIcons'
import { CardTitle, ErrorState, Notice, PageHead, RefreshButton, stamp } from './adminUi'
import { useAdminData } from './useAdminData'
import { useWriteAction } from './useWriteAction'

const FIELDS = ['维护开始时间', '预计恢复时间', '影响范围', '放行白名单']

const NOTICE_LIMIT = 300

interface Draft {
    enabled: boolean
    started_at: string
    expected_end: string
    scope: string
    allow_list: string
    notice: string
}

function draftOf(state: AdminMaintenance): Draft {
    return {
        enabled: state.enabled,
        started_at: state.started_at || '',
        expected_end: state.expected_end || '',
        scope: state.scope,
        allow_list: (state.allow_list || []).join(', '),
        notice: state.notice || '',
    }
}

function payloadOf(draft: Draft): AdminMaintenanceQuery {
    return {
        enabled: draft.enabled,
        started_at: draft.started_at || null,
        expected_end: draft.expected_end || null,
        scope: draft.scope,
        allow_list: draft.allow_list
            .split(',')
            .map((item) => item.trim())
            .filter(Boolean),
        notice: draft.notice,
    }
}

export default function AdminMaintenancePage() {
    const state = useAdminData(() => adminApi.maintenance(), '维护状态读取失败，请稍后重试')
    const write = useWriteAction()
    // 刷新态只算「用户点了刷新这一次」。useAdminData 的 busy 也包住保存成功后的那次重读
    // （见 save 的 onSuccess），拿它当 busy 会让刚点过保存的按钮转圈并改口说「刷新中…」——
    // adminUi 里 RefreshButton/RefreshAction 的契约是 busy=正在刷新、别的操作走 disabled。
    const [refreshing, setRefreshing] = useState(false)
    const refresh = async () => {
        setRefreshing(true)
        try {
            await state.load()
        } finally {
            setRefreshing(false)
        }
    }
    const [draft, setDraft] = useState<Draft>({ enabled: false, started_at: '', expected_end: '', scope: 'all', allow_list: '', notice: '' })

    const loaded = state.data
    useEffect(() => {
        if (loaded) setDraft(draftOf(loaded))
    }, [loaded])

    const patch = (key: keyof Draft, value: string | boolean) => setDraft((prev) => ({ ...prev, [key]: value }))

    const save = () =>
        void write.run('save', () => adminApi.saveMaintenance(payloadOf(draft)), {
            fallback: '维护设置保存失败，请稍后重试',
            validate: draft.notice.length > NOTICE_LIMIT ? `公告最多 ${NOTICE_LIMIT} 字` : null,
            onSuccess: () => state.load(),
        })

    const editable = Boolean(loaded?.can_edit)

    return (
        <AdminConsole active="maintenance" title="维护模式" subtitle="总开关 · 公告 · 警示条" crumb="系统 / 维护模式">
            <PageHead
                title="维护模式"
                desc="一键把用户端切到维护态：业务接口返回占位提示，登录与只读页面仍然放行。"
                actions={
                    <>
                        <span className={draft.enabled ? 'badge badge-amber' : 'badge badge-emerald'}>
                            {draft.enabled ? '当前：维护中' : '当前：正常运行'}
                        </span>
                        <RefreshButton busy={refreshing} disabled={state.busy} onRefresh={() => void refresh()} />
                    </>
                }
            />
            {state.error ? (
                <div className="card mt-16">
                    <ErrorState message={state.error} onRetry={() => void state.load()} />
                </div>
            ) : null}
            <div className="card mt-16">
                <CardTitle icon="wrench" hint="影响用户端，不影响运营端">
                    维护模式总开关
                </CardTitle>
                <div className="row-between">
                    <div>
                        <div className="panel-row-title">开启维护模式</div>
                        <div className="panel-row-desc">
                            开启后用户端业务接口返回 503 与服务公告；登录、订阅页与只读页面仍放行，运营端永不受影响。
                        </div>
                    </div>
                    <div className="row">
                        <span
                            role="switch"
                            aria-checked={draft.enabled}
                            aria-label="维护模式开关"
                            className={draft.enabled ? 'switch switch-lg on' : 'switch switch-lg'}
                            onClick={() => editable && patch('enabled', !draft.enabled)}
                        />
                        <span className={draft.enabled ? 'badge badge-amber' : 'badge badge-slate'}>
                            {draft.enabled ? '已开启' : '已关闭'}
                        </span>
                    </div>
                </div>
                {draft.enabled ? (
                    <div className="admin-alert mt-12" id="maintenance-alert">
                        <Icon name="alert" />
                        <div>
                            <strong>维护模式已开启</strong>：用户端业务接口返回 503，登录与只读页面仍放行，运营端不受影响。当前操作人：
                            {loaded?.updated_by || '—'}，更新时间 {stamp(loaded?.updated_at)}。
                        </div>
                    </div>
                ) : null}
                <div className="divider" />
                <div className="grid-2">
                    <div>
                        <label className="field-label">{FIELDS[0]}</label>
                        <DatePicker
                            className="w-full"
                            value={draft.started_at.slice(0, 10)}
                            disabled={!editable}
                            onChange={(value) => patch('started_at', value)}
                        />
                    </div>
                    <div>
                        <label className="field-label">{FIELDS[1]}</label>
                        <DatePicker
                            className="w-full"
                            value={draft.expected_end.slice(0, 10)}
                            disabled={!editable}
                            onChange={(value) => patch('expected_end', value)}
                        />
                    </div>
                    <div>
                        <label className="field-label">{FIELDS[2]}</label>
                        <select
                            className="select"
                            value={draft.scope}
                            disabled={!editable}
                            onChange={(event) => patch('scope', event.target.value)}
                        >
                            {(loaded?.scopes || [{ value: 'all', label: '用户端业务接口（全部）' }]).map((item) => (
                                <option key={item.value} value={item.value}>
                                    {item.label}
                                </option>
                            ))}
                        </select>
                    </div>
                    <div>
                        <label className="field-label">{FIELDS[3]}</label>
                        <span className="input-wrap w-full">
                            <input
                                className="input mono"
                                type="text"
                                placeholder="账号 ID，多个用逗号分隔"
                                value={draft.allow_list}
                                disabled={!editable}
                                onChange={(event) => patch('allow_list', event.target.value)}
                            />
                        </span>
                        <p className="tiny muted mt-8" style={{ marginBottom: 0 }}>
                            命中白名单的账号在维护期间不受影响，用于运营自查。白名单只在登录后可见。
                        </p>
                    </div>
                </div>
            </div>
            <div className="grid-2 mt-16">
                <div className="card">
                    <CardTitle icon="file" hint={`最多 ${NOTICE_LIMIT} 字`}>
                        用户端公告文案
                    </CardTitle>
                    <textarea
                        className="textarea"
                        rows={7}
                        maxLength={NOTICE_LIMIT}
                        value={draft.notice}
                        disabled={!editable}
                        onChange={(event) => patch('notice', event.target.value)}
                    />
                    <p className="tiny muted mt-8">
                        {draft.notice.length} / {NOTICE_LIMIT} 字 · 公告会展示在用户端维护页与顶部提示条，支持纯文本，换行保留。
                    </p>
                </div>
                <div className="card">
                    <CardTitle icon="eye" hint="预览为示意">
                        公告预览（用户端）
                    </CardTitle>
                    <div className="chart-box" style={{ padding: 16 }}>
                        <div className="row" style={{ gap: 8, marginBottom: 10 }}>
                            <span className="icon-chip chip-amber">
                                <Icon name="alert" />
                            </span>
                            <span className="strong">系统维护中</span>
                            <span className="badge badge-amber">{draft.expected_end ? `预计 ${draft.expected_end.slice(0, 10)} 恢复` : '恢复时间待定'}</span>
                        </div>
                        <p className="small muted" style={{ margin: 0 }}>
                            {draft.notice || loaded?.default_notice || '暂无公告文案'}
                        </p>
                    </div>
                </div>
            </div>
            <div className="row mt-16">
                <button className="btn btn-primary" type="button" disabled={!editable || write.busy === 'save'} onClick={save}>
                    <Icon name="check" />
                    保存
                </button>
                <button className="btn btn-ghost" type="button" disabled={!loaded} onClick={() => loaded && setDraft(draftOf(loaded))}>
                    取消
                </button>
                {!editable ? <span className="tiny muted">当前账号没有维护模式开关权限</span> : null}
            </div>
            {write.message ? <Notice tone={write.message.tone}>{write.message.text}</Notice> : null}
            <div className="admin-alert mt-16">
                <Icon name="alert" />
                <div>开启维护模式不会影响运营端任何入口，避免开启后再也关不掉；未登录也能读取「是否在维护」。</div>
            </div>
        </AdminConsole>
    )
}
