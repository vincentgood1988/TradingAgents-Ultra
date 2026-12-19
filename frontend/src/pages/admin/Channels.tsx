import { useCallback, useEffect, useRef, useState } from 'react'

import { adminApi, type AdminChannel, type AdminChannelList } from '@/services/adminApi'

import { Icon } from './AdminNavIcons'
import { AdminModal, ErrorState, Kv, Notice, PageHead, stamp } from './adminUi'

const MASK = '••••••••'

function channelIcon(channel: AdminChannel): string {
    return channel.requires_credentials ? 'card' : 'banknote'
}

function chipClass(channel: AdminChannel): string {
    return channel.configured ? 'icon-chip chip-amber' : 'icon-chip chip-slate'
}

/** 徽标口径：已启用绿、缺凭据灰、无需凭据灰、停用灰。 */
function channelBadge(channel: AdminChannel) {
    if (channel.enabled) return <span className="badge badge-emerald">已启用</span>
    if (!channel.requires_credentials) return <span className="badge badge-slate">无需凭据</span>
    if (!channel.configured) return <span className="badge badge-slate">未配置</span>
    return <span className="badge badge-slate">已停用</span>
}

export function ChannelCard({
    channel,
    busy,
    onConfigure,
    onToggle,
}: {
    channel: AdminChannel
    busy: boolean
    onConfigure: (channel: AdminChannel) => void
    onToggle: () => void
}) {
    return (
        <div className="card">
            <div className="card-head">
                <h2 className="card-title">
                    <span className={chipClass(channel)}>
                        <Icon name={channelIcon(channel)} />
                    </span>
                    {channel.name}
                </h2>
                {channelBadge(channel)}
            </div>
            {channel.requires_credentials ? (
                channel.credentials.map((item) => (
                    <div key={item.key} className="kv">
                        <span className="kv-k">{item.label}</span>
                        <span className="kv-v">
                            <span className="mono">{item.masked || MASK}</span>
                        </span>
                    </div>
                ))
            ) : (
                <>
                    <div className="kv">
                        <span className="kv-k">凭据</span>
                        <span className="kv-v">
                            <span className="badge badge-slate">无需凭据</span>
                        </span>
                    </div>
                    <div className="kv">
                        <span className="kv-k">核销说明</span>
                        <span className="kv-v">{channel.note}</span>
                    </div>
                </>
            )}
            <div className="kv">
                <span className="kv-k">最后更新</span>
                <span className="kv-v">{channel.updated_at ? stamp(channel.updated_at) : '未配置'}</span>
            </div>
            <div className="row mt-8">
                <button className="btn btn-secondary btn-sm" type="button" onClick={() => onConfigure(channel)}>
                    <Icon name="gear" />
                    配置
                </button>
                <button className="btn btn-ghost btn-sm" type="button" disabled={busy} onClick={onToggle}>
                    {channel.enabled ? '停用' : '启用'}
                </button>
            </div>
        </div>
    )
}

/** 进行中的操作：操作标识用来看按钮文案，inFlight 用来做互斥。 */
type BusyState = { op: string | null; inFlight: boolean }

export default function AdminChannels() {
    const [list, setList] = useState<AdminChannelList | null>(null)
    const [error, setError] = useState<string | null>(null)
    const [busy, setBusy] = useState<BusyState>({ op: null, inFlight: false })
    const [message, setMessage] = useState<{ tone: 'info' | 'danger'; text: string } | null>(null)
    const [editing, setEditing] = useState<AdminChannel | null>(null)
    const [drafts, setDrafts] = useState<Record<string, string>>({})
    const [unlocked, setUnlocked] = useState<Record<string, boolean>>({})
    // 互斥用 ref 而不是 state：同一个事件里连点两下时 state 还没重渲染，ref 已经改了。
    const busyRef = useRef(false)
    const mountedRef = useRef(true)

    useEffect(() => {
        mountedRef.current = true
        return () => {
            mountedRef.current = false
        }
    }, [])

    /** 占用「进行中」；已有操作在飞时返回 false，调用方直接放弃这一次点击。 */
    const begin = (op: string): boolean => {
        if (busyRef.current) return false
        busyRef.current = true
        setBusy({ op, inFlight: true })
        return true
    }

    const finish = () => {
        busyRef.current = false
        if (mountedRef.current) setBusy({ op: null, inFlight: false })
    }

    const load = useCallback(async () => {
        setError(null)
        try {
            const next = await adminApi.listChannels()
            if (!mountedRef.current) return
            setList(next)
        } catch (err) {
            if (!mountedRef.current) return
            setError(err instanceof Error ? err.message : '渠道列表读取失败，请稍后重试')
        }
    }, [])

    useEffect(() => {
        void load()
    }, [load])

    const openDialog = (channel: AdminChannel) => {
        setEditing(channel)
        setDrafts({})
        setUnlocked({})
        setMessage(null)
    }

    const closeDialog = () => {
        setEditing(null)
        setDrafts({})
        setUnlocked({})
    }

    const save = async () => {
        if (!editing) return
        const payload: Record<string, string> = {}
        Object.entries(drafts).forEach(([key, value]) => {
            if (unlocked[key] && value.trim()) payload[key] = value.trim()
        })
        // 凭据全空时不发请求、也不关弹窗：运营点「保存」却没点「修改」时，
        // 一次 `credentials: {}` 的 PUT 什么都不会改，却会关掉弹窗让人误以为已保存。
        if (Object.keys(payload).length === 0) {
            setMessage({ tone: 'danger', text: '没有可保存的凭据：请先点「修改」并填写至少一项' })
            return
        }
        if (!begin(`save-${editing.code}`)) return
        setMessage(null)
        try {
            const result = await adminApi.updateChannel(editing.code, payload)
            if (!mountedRef.current) return
            setMessage({ tone: 'info', text: result.message })
            closeDialog()
            await load()
        } catch (err) {
            if (!mountedRef.current) return
            setMessage({ tone: 'danger', text: err instanceof Error ? err.message : '凭据没有保存成功，请稍后重试' })
        } finally {
            finish()
        }
    }

    const test = async (code: string) => {
        if (!begin(`test-${code}`)) return
        setMessage(null)
        try {
            const result = await adminApi.testChannel(code)
            if (!mountedRef.current) return
            setMessage({ tone: result.ok ? 'info' : 'danger', text: result.message })
            await load()
        } catch (err) {
            if (!mountedRef.current) return
            setMessage({ tone: 'danger', text: err instanceof Error ? err.message : '连通性测试没有成功，请稍后重试' })
        } finally {
            finish()
        }
    }

    const toggle = async (channel: AdminChannel) => {
        if (!begin(`toggle-${channel.code}`)) return
        setMessage(null)
        try {
            const result = await adminApi.toggleChannel(channel.code, !channel.enabled)
            if (!mountedRef.current) return
            setMessage({ tone: 'info', text: result.message })
            setEditing((current) =>
                current && current.code === channel.code ? { ...current, enabled: !channel.enabled } : current
            )
            await load()
        } catch (err) {
            if (!mountedRef.current) return
            setMessage({ tone: 'danger', text: err instanceof Error ? err.message : '启停没有成功，请稍后重试' })
        } finally {
            finish()
        }
    }

    const items = list?.items || []
    const unconfigured = list?.unconfigured || 0

    const body = (
        <>
            <PageHead
                title="支付渠道"
                desc="各支付渠道的凭据、启用状态与更新时间。凭据一律以掩码展示。"
                actions={<span className="badge badge-amber">{unconfigured} 个渠道未配置</span>}
            />

            {error ? (
                <div className="card mt-16">
                    <ErrorState message={error} onRetry={() => void load()} />
                </div>
            ) : (
                <div className="grid-3 mt-16">
                    {items.map((channel) => (
                        <ChannelCard
                            key={channel.code}
                            channel={channel}
                            busy={busy.inFlight}
                            onConfigure={openDialog}
                            onToggle={() => void toggle(channel)}
                        />
                    ))}
                </div>
            )}

    

            {message && !editing ? <Notice tone={message.tone}>{message.text}</Notice> : null}

            <AdminModal
                show={editing !== null}
                icon={editing ? channelIcon(editing) : 'card'}
                title={editing ? `配置支付渠道 · ${editing.name}` : '配置支付渠道'}
                note="凭据一律以掩码展示，任何查看明文的动作都会写入审计。"
                onClose={closeDialog}
                footer={
                    <>
                        <button className="btn btn-ghost" type="button" onClick={closeDialog}>
                            取消
                        </button>
                        <button
                            className="btn btn-secondary"
                            type="button"
                            disabled={!editing || busy.inFlight}
                            aria-busy={busy.op === `test-${editing?.code}` || undefined}
                            onClick={() => editing && void test(editing.code)}
                        >
                            连通性测试
                        </button>
                        <button
                            className="btn btn-primary"
                            type="button"
                            disabled={!editing || busy.inFlight}
                            aria-busy={busy.op === `save-${editing?.code}` || undefined}
                            onClick={() => void save()}
                        >
                            保存
                        </button>
                    </>
                }
            >
                {/* 保存 / 测试的失败原因留在弹窗内部：页面级 Notice 在弹窗之后渲染，
                    弹窗开着时根本看不到，用户只会以为「点了没反应」。 */}
                {message ? <Notice tone={message.tone}>{message.text}</Notice> : null}
                {editing && editing.requires_credentials ? (
                    <div className="grid-2">
                        {editing.credentials.map((item) => (
                            <div key={item.key}>
                                <label className="field-label">{item.label}</label>
                                <div className="input-row">
                                    <input
                                        className="input mono"
                                        type={unlocked[item.key] ? 'text' : 'password'}
                                        value={unlocked[item.key] ? drafts[item.key] ?? '' : item.masked || MASK}
                                        readOnly={!unlocked[item.key]}
                                        onChange={(event) => setDrafts({ ...drafts, [item.key]: event.target.value })}
                                    />
                                    <button
                                        className="btn btn-secondary btn-sm"
                                        type="button"
                                        onClick={() => setUnlocked({ ...unlocked, [item.key]: true })}
                                    >
                                        修改
                                    </button>
                                </div>
                                {['api_key', 'sign_key', 'merchant_private_key', 'app_secret', 'api_v3_key'].includes(item.key) ? (
                                    <p className="tiny muted mt-8" style={{ marginBottom: 0 }}>
                                        凭据加密存储，保存后仅显示掩码。
                                    </p>
                                ) : null}
                            </div>
                        ))}
                    </div>
                ) : (
                    <p className="admin-section-missing">该渠道无需凭据，由运营在订单页人工确认到账。</p>
                )}
                <div className="kv mt-16">
                    <span className="kv-k">渠道启用</span>
                    <span className="kv-v">
                        {/* 真按钮而不是 span：原生按钮自带 Enter / Space 响应，
                            并挂 role="switch" + aria-checked；点击就是卡上那颗启停按钮的同一条路径。 */}
                        <button
                            type="button"
                            role="switch"
                            aria-checked={Boolean(editing?.enabled)}
                            aria-label="渠道启用开关"
                            className={editing?.enabled ? 'switch on' : 'switch'}
                            disabled={busy.inFlight}
                            aria-busy={busy.op === `toggle-${editing?.code}` || undefined}
                            style={{
                                border: 'none',
                                padding: 0,
                                cursor: busy.inFlight ? 'not-allowed' : 'pointer',
                            }}
                            onClick={() => editing && void toggle(editing)}
                        />
                    </span>
                </div>
                <div className="admin-alert mt-16">
                    <Icon name="shield" />
                    <div>修改凭据后需做一次连通性测试，测试通过才会在用户端下单页展示。</div>
                </div>
                {editing ? (
                    <Kv label="最近更新">{editing.updated_at ? stamp(editing.updated_at) : '未配置'}</Kv>
                ) : null}
            </AdminModal>
        </>
    )

    // 只由「系统配置」内容区挂载：整页外壳归那个容器，这里不再自带第二套导航。
    return body
}
