import { useCallback, useEffect, useMemo, useState, type ReactNode } from 'react'
import { useSearchParams } from 'react-router-dom'
import { Activity, Bell, LineChart, Plus, Settings2, Trash2 } from 'lucide-react'
import { callFusionApi } from '@/services/fusionApi'
import {
    checkPositionSizePct,
    planWatchRemoval,
    DEFAULT_POSITION_SIZE_PCT,
    MAX_POSITION_SIZE_PCT,
    MIN_POSITION_SIZE_PCT,
} from './monitorWatch'
import Badge from '@/components/ui/Badge'
import Btn from '@/components/ui/Btn'
import Card from '@/components/ui/Card'
import EmptyState from '@/components/ui/EmptyState'
import FootNote from '@/components/ui/FootNote'
import IconChip from '@/components/ui/IconChip'

type ConditionSwitch = Record<string, boolean>

type WatchSettings = {
    change_up: number
    change_down: number
    cross_up: number | null
    cross_down: number | null
    custom_price_1: number | null
    custom_price_2: number | null
    custom_price_3: number | null
    volume_ratio: number
    turnover_rate: number
    combine: string
    cooldown_minutes: number
    switches: ConditionSwitch
}

type WatchRow = {
    id?: number
    symbol: string
    entry_low: number | null
    entry_high: number | null
    take_profit: number | null
    stop_loss: number | null
    enabled: boolean
    auto_execute: boolean
    position_size_pct: number
    conditions: WatchSettings
    condition_text: string
    persisted: boolean
}

/** 条件弹窗的表单行：仓位上限存用户敲的原文（空串 = 未填），提交前由 checkPositionSizePct 判。 */
type WatchForm = Omit<WatchRow, 'position_size_pct'> & { position_size_pct: number | string }

type MonitorEvent = {
    id: number
    symbol: string
    trigger_type: string
    trigger_type_label: string
    price: number | null
    ai_note: string
    notified: boolean
    channels: string[]
    triggered_at: string
    level: string
}

type MonitorResponse = {
    events: MonitorEvent[]
    watches: WatchRow[]
    auto_execute: boolean
    count: number
}

type DraftWatch = {
    symbol: string
    entry_low: string
    entry_high: string
    take_profit: string
    stop_loss: string
    position_size_pct: string
    custom_price_1: string
    custom_price_2: string
    custom_price_3: string
}

/** 输入框判红用的边框色，与其它页面的非法输入一致。 */
const INVALID_FIELD = { borderColor: 'var(--rose-500)' }

const EMPTY_DRAFT: DraftWatch = {
    symbol: '',
    entry_low: '',
    entry_high: '',
    take_profit: '',
    stop_loss: '',
    position_size_pct: String(DEFAULT_POSITION_SIZE_PCT),
    custom_price_1: '',
    custom_price_2: '',
    custom_price_3: '',
}

/**
 * 委托行点「监控」会带 ?symbol= 进来：等盯盘清单首次到货再判断，
 * 已在清单里就切到该标的，不在就开新增弹窗并把标的预填进去。
 * 判断完立刻把参数从地址栏抹掉（replace），刷新或前进后退都不会再弹一次。
 */
function SymbolFromQuery({
    ready,
    watches,
    onWatched,
    onMissing,
}: {
    ready: boolean
    watches: WatchRow[]
    onWatched: (symbol: string) => void
    onMissing: (symbol: string) => void
}) {
    const [params, setParams] = useSearchParams()
    const symbol = params.get('symbol')

    useEffect(() => {
        if (!ready || !symbol) return
        if (watches.some((item) => item.symbol === symbol)) onWatched(symbol)
        else onMissing(symbol)
        const next = new URLSearchParams(params)
        next.delete('symbol')
        setParams(next, { replace: true })
    }, [ready, symbol, watches, onWatched, onMissing, params, setParams])

    return null
}

/** 告警时间线定高：4 条时间线项实测 339.87px，向上取整 340px（超出由时间线内部滚动） */
const TIMELINE_MAX_HEIGHT = 340

const FIELD = 'input'

/** 触发条件弹窗：两列表格（成对字段同行）；minmax(0,1fr) 让单元格可收缩，不再靠固定宽度撑出横向滚动条 */
const COND_GRID = { display: 'grid', gridTemplateColumns: 'repeat(2, minmax(0, 1fr))', gap: '10px 14px' }

/** 操作栏两个按钮同一行水平排列：inline-flex + nowrap，窄屏也不折成上下两行 */
const ACTION_ROW = { display: 'inline-flex', alignItems: 'center', flexWrap: 'nowrap', gap: 8 } as const

function CondCell({ label, children, span }: { label: string; children: ReactNode; span?: 1 | 2 }) {
    return (
        <div style={{ display: 'flex', flexDirection: 'column', gap: 4, minWidth: 0, gridColumn: span === 2 ? '1 / -1' : undefined }}>
            <span className="field-label">{label}</span>
            {children}
        </div>
    )
}

/**
 * 自定义价格三槽：价格上触或下触该价位都算命中，与「价格上穿 / 价格下穿」的方向性触发是两套入口。
 * 留空或填 0 表示该槽不参与；负数与非法数字在保存期拒收。
 */
const CUSTOM_PRICE_ROWS = [
    { key: 'custom_price_1', label: '自定义价格1' },
    { key: 'custom_price_2', label: '自定义价格2' },
    { key: 'custom_price_3', label: '自定义价格3' },
] as const

type CustomPriceKey = (typeof CUSTOM_PRICE_ROWS)[number]['key']

const SWITCH_ROWS: { code: string; label: string }[] = [
    { code: 'change_pct', label: '涨跌幅阈值' },
    { code: 'price_cross_up', label: '价格上穿' },
    { code: 'price_cross_down', label: '价格下穿' },
    { code: 'entry_range', label: '进场区间' },
    { code: 'take_profit', label: '止盈价' },
    { code: 'stop_loss', label: '止损价' },
    { code: 'volume_ratio', label: '量比阈值' },
    { code: 'turnover_rate', label: '换手率阈值' },
]

function clockOf(raw: string): string {
    if (!raw) return '—'
    const stamp = new Date(/[Z+]/.test(raw) ? raw : `${raw}Z`)
    if (Number.isNaN(stamp.getTime())) return raw.slice(11, 19)
    return stamp.toLocaleTimeString('zh-CN', { hour12: false })
}

function priceOf(value: number | null | undefined): string {
    if (value === null || value === undefined || !Number.isFinite(Number(value))) return '—'
    return Number(value).toFixed(2)
}

/**
 * 一条监控配置的提交体：后端 `save_watch` 是全量 upsert，`validate()` 从 DEFAULT_WATCH 起算，
 * 缺哪个字段就把哪一列写成默认值。所以任何一次回写都得带上整行——价格区间、止盈止损、
 * 自动执行、仓位上限与条件组合一个不能少，只改想改的那一项。
 */
/** 仓位上限只认第二个参数（已经过 checkPositionSizePct），watch 上同名字段一律不读。 */
function watchPayload(watch: Omit<WatchForm, 'position_size_pct'>, positionSizePct: number) {
    return {
        symbol: watch.symbol,
        entry_low: watch.entry_low,
        entry_high: watch.entry_high,
        take_profit: watch.take_profit,
        stop_loss: watch.stop_loss,
        enabled: watch.enabled,
        auto_execute: watch.auto_execute,
        position_size_pct: positionSizePct,
        conditions: watch.conditions,
    }
}

/** 盯盘配置的写入端点：保存条件走这条，payload 由 watchPayload 拼。 */
function postWatch(payload: ReturnType<typeof watchPayload>) {
    return callFusionApi('/v1/fusion/monitor/watch', { method: 'POST', body: JSON.stringify(payload) })
}


function isWarn(event: MonitorEvent): boolean {
    return event.level === 'danger' || event.trigger_type === 'take_profit' || event.trigger_type === 'stop_loss'
}

async function fetchMonitor(): Promise<MonitorResponse> {
    return callFusionApi<MonitorResponse>('/v1/fusion/monitor/events?limit=50')
}

export default function Monitor() {
    const [data, setData] = useState<MonitorResponse | null>(null)
    const [error, setError] = useState('')
    const [busy, setBusy] = useState(false)
    const [condOpen, setCondOpen] = useState(false)
    const [draftOpen, setDraftOpen] = useState(false)
    const [draft, setDraft] = useState<DraftWatch>(EMPTY_DRAFT)
    const [activeSymbol, setActiveSymbol] = useState('')
    const [form, setForm] = useState<WatchForm | null>(null)
    const [formError, setFormError] = useState('')
    const [draftError, setDraftError] = useState('')
    const [draftPriceError, setDraftPriceError] = useState<{ key: CustomPriceKey; message: string } | null>(null)

    const load = useCallback(async () => {
        try {
            setData(await fetchMonitor())
            setError('')
        } catch (exc) {
            setError(exc instanceof Error ? exc.message : '读取盯盘数据失败')
        } finally {
            setBusy(false)
        }
    }, [])

    useEffect(() => {
        let active = true
        const run = async () => {
            try {
                const body = await fetchMonitor()
                if (active) {
                    setData(body)
                    setError('')
                }
            } catch (exc) {
                if (active) setError(exc instanceof Error ? exc.message : '读取盯盘数据失败')
            }
        }
        void run()
        return () => {
            active = false
        }
    }, [])

    const watches = useMemo(() => data?.watches ?? [], [data])
    const events = useMemo(() => data?.events ?? [], [data])
    const latestBySymbol = useMemo(() => {
        const map = new Map<string, MonitorEvent>()
        events.forEach((item) => {
            if (!map.has(item.symbol)) map.set(item.symbol, item)
        })
        return map
    }, [events])

    const focus = useMemo(
        () => watches.find((item) => item.symbol === activeSymbol) ?? watches[0] ?? null,
        [watches, activeSymbol],
    )
    const latestFocused = focus ? latestBySymbol.get(focus.symbol) ?? null : null

    /** 打开新增监控：草稿沿用（可能还留着上次填的内容），上一轮那句判红不再跟着进来。 */
    const openDraft = () => {
        setDraftError('')
        setDraftPriceError(null)
        setDraftOpen(true)
    }

    /** 深链带进来的标的不在清单里：先预填标的，再走新增监控的同一条开窗路径。 */
    const openDraftWith = (symbol: string) => {
        setDraft({ ...EMPTY_DRAFT, symbol })
        openDraft()
    }

    const openConditions = (symbol: string) => {
        const target = watches.find((item) => item.symbol === symbol)
        if (!target) return
        setActiveSymbol(symbol)
        setForm(JSON.parse(JSON.stringify(target)) as WatchRow)
        setFormError('')
        setCondOpen(true)
    }

    /** 恢复默认把整行换成库里的值：上一轮那句「仓位上限不合法」跟着一起撤掉。 */
    const restoreForm = () => {
        if (!focus) return
        setForm(JSON.parse(JSON.stringify(focus)) as WatchRow)
        setFormError('')
    }

    const saveForm = async () => {
        if (!form) return
        const size = checkPositionSizePct(form.position_size_pct)
        if (!size.ok) {
            setFormError(size.message)
            return
        }
        setFormError('')
        setBusy(true)
        try {
            await postWatch(watchPayload(form, size.value))
            setCondOpen(false)
            await load()
        } catch (exc) {
            setError(exc instanceof Error ? exc.message : '保存触发条件失败')
        } finally {
            setBusy(false)
        }
    }

    const createWatch = async () => {
        const size = checkPositionSizePct(draft.position_size_pct)
        if (!size.ok) {
            setDraftPriceError(null)
            setDraftError(size.message)
            return
        }
        const customPrices: Record<CustomPriceKey, number | null> = {
            custom_price_1: null,
            custom_price_2: null,
            custom_price_3: null,
        }
        for (const row of CUSTOM_PRICE_ROWS) {
            const raw = draft[row.key].trim()
            if (!raw) continue
            const value = Number(raw)
            if (!Number.isFinite(value)) {
                setDraftError('')
                setDraftPriceError({ key: row.key, message: `${row.label}不是有效数字；留空或填 0 表示该槽不参与` })
                return
            }
            if (value < 0) {
                setDraftError('')
                setDraftPriceError({ key: row.key, message: `${row.label}不能为负数；留空或填 0 表示该槽不参与` })
                return
            }
            customPrices[row.key] = value
        }
        setDraftError('')
        setDraftPriceError(null)
        setBusy(true)
        try {
            await callFusionApi('/v1/fusion/monitor/watch', {
                method: 'POST',
                body: JSON.stringify({
                    symbol: draft.symbol,
                    entry_low: draft.entry_low ? Number(draft.entry_low) : null,
                    entry_high: draft.entry_high ? Number(draft.entry_high) : null,
                    take_profit: draft.take_profit ? Number(draft.take_profit) : null,
                    stop_loss: draft.stop_loss ? Number(draft.stop_loss) : null,
                    position_size_pct: size.value,
                    auto_execute: false,
                    conditions: customPrices,
                }),
            })
            setDraft(EMPTY_DRAFT)
            setDraftOpen(false)
            await load()
        } catch (exc) {
            setError(exc instanceof Error ? exc.message : '新增监控失败')
        } finally {
            setBusy(false)
        }
    }

    /**
     * 删一行：只有库里有行的才走物理删除。
     * 派生行（persisted=false）库里没有行可删，直接拒绝并说明原因——给它写 enabled=0
     * 会凭空落一条幻影配置，还会永久压住兜底集合。
     */
    const removeWatch = async (watch: WatchRow) => {
        const plan = planWatchRemoval(watch)
        if (plan.kind === 'refuse') {
            setError(plan.message)
            return
        }
        setBusy(true)
        try {
            await callFusionApi(`/v1/fusion/monitor/watch/${plan.id}`, { method: 'DELETE' })
            await load()
        } catch (exc) {
            const reason = exc instanceof Error && exc.message ? `：${exc.message}` : ''
            setError(`移除 ${watch.symbol} 监控失败${reason}`)
        } finally {
            setBusy(false)
        }
    }

    const toggleSwitch = (code: string) => {
        if (!form) return
        const switches = { ...form.conditions.switches, [code]: !form.conditions.switches[code] }
        setForm({ ...form, conditions: { ...form.conditions, switches } })
    }

    return (
        <div>
            <SymbolFromQuery
                ready={data !== null}
                watches={watches}
                onWatched={setActiveSymbol}
                onMissing={openDraftWith}
            />
            <div className="page-head">
                <div className="page-head-row">
                    <div>
                        <h1>盯盘中心</h1>
                        <p>为关注的标的设置价格与量能触发条件，命中后按告警时间线逐条推送，不会漏掉盘中异动。</p>
                    </div>
                    <div className="row">
                        <Badge tone="slate">{data?.auto_execute ? '当前：自动执行' : '当前：仅通知'}</Badge>
                        <Badge tone="blue">监控标的 {watches.length}</Badge>
                        <Badge tone="rose">今日告警 {events.length}</Badge>
                        <Btn variant="primary" size="sm" onClick={openDraft}>
                            <Plus />
                            新增监控
                        </Btn>
                        <Btn
                            variant="secondary"
                            size="sm"
                            aria-label="触发条件设置"
                            title="触发条件配置"
                            onClick={() => focus && openConditions(focus.symbol)}
                        >
                            <Settings2 />
                        </Btn>
                    </div>
                </div>
            </div>

            {error && (
                <Card className="mt-16">
                    <EmptyState
                        state="error"
                        title="盯盘数据读取失败"
                        description={error}
                        actionLabel="重试"
                        onAction={() => { void load() }}
                    />
                </Card>
            )}

            <Card
                className="mt-16"
                title="监控标的列表"
                icon={<IconChip tone="blue"><Activity /></IconChip>}
                hint="现价取自最近一次命中事件"
            >
                {watches.length === 0 ? (
                    <EmptyState
                        state="empty"
                        title="还没有盯盘标的"
                        description="点右上角「新增监控」添加；底座自选股与导入持仓会自动纳入兜底监控。"
                        actionLabel="新增监控"
                        onAction={openDraft}
                    />
                ) : (
                    <div className="table-scroll">
                        <table className="table">
                            <thead>
                                <tr>
                                    <th>代码</th>
                                    <th>名称</th>
                                    <th>现价</th>
                                    <th>涨跌幅</th>
                                    <th>触发条件</th>
                                    <th>状态</th>
                                    <th style={{ width: 96 }}>操作</th>
                                </tr>
                            </thead>
                            <tbody>
                                {watches.map((item) => {
                                    const latest = latestBySymbol.get(item.symbol)
                                    return (
                                        <tr key={item.symbol}>
                                            <td className="mono">{item.symbol}</td>
                                            <td className="muted">—</td>
                                            <td className="num">{priceOf(latest?.price)}</td>
                                            <td className="muted">—</td>
                                            <td className="small muted">{item.condition_text}</td>
                                            <td>
                                                <Badge tone={item.enabled ? 'blue' : 'slate'}>
                                                    {item.enabled ? '监控中' : '已暂停'}
                                                </Badge>
                                            </td>
                                            <td>
                                                <div style={ACTION_ROW}>
                                                    <Btn variant="ghost" size="sm" onClick={() => openConditions(item.symbol)}>
                                                        条件
                                                    </Btn>
                                                    {item.persisted ? (
                                                        <Btn
                                                            variant="ghost"
                                                            size="sm"
                                                            aria-label={`移除 ${item.symbol} 监控`}
                                                            onClick={() => void removeWatch(item)}
                                                        >
                                                            <Trash2 />
                                                        </Btn>
                                                    ) : null}
                                                </div>
                                            </td>
                                        </tr>
                                    )
                                })}
                            </tbody>
                        </table>
                    </div>
                )}
            </Card>

            <Card
                className="mt-16"
                title="K 线 AI 标注"
                icon={<IconChip tone="violet"><LineChart /></IconChip>}
                hint={focus ? `焦点标的 ${focus.symbol}` : '未选中标的'}
            >
                <div className="grid-2">
                    <div className="chart-box" style={{ padding: 12 }}>
                        {events.length === 0 ? (
                            <EmptyState
                                state="empty"
                                title="暂无命中事件"
                                description="命中后在 K 线上标出触发位置。"
                            />
                        ) : (
                            <div className="row" style={{ alignItems: 'flex-end', gap: 4, height: 160 }}>
                                {events
                                    .slice(0, 20)
                                    .reverse()
                                    .map((item, index) => (
                                        <i
                                            key={`mark-${item.id}`}
                                            className={isWarn(item) ? 'bg-amber-400' : 'bg-red-400'}
                                            style={{ width: 8, height: `${20 + ((index % 5) * 15)}%`, borderRadius: 2 }}
                                            title={`${item.symbol} ${item.trigger_type_label}`}
                                        />
                                    ))}
                            </div>
                        )}
                    </div>
                    <div className="stack">
                        <div className="panel-row">
                            <div>
                                <div className="panel-row-title">量价配合</div>
                                <div className="panel-row-desc">{latestFocused?.ai_note ?? '等待命中后生成研判'}</div>
                            </div>
                        </div>
                        <div className="panel-row">
                            <div>
                                <div className="panel-row-title">所处位置</div>
                                <div className="panel-row-desc">
                                    {focus
                                        ? `现价 ${priceOf(latestFocused?.price)} ｜ 进场区间 ${priceOf(focus.entry_low)} ~ ${priceOf(focus.entry_high)}`
                                        : '未选中标的'}
                                </div>
                            </div>
                        </div>
                        <div className="panel-row">
                            <div>
                                <div className="panel-row-title">T+1 提示</div>
                                <div className="panel-row-desc">
                                    {focus
                                        ? `止盈 ${priceOf(focus.take_profit)} / 止损 ${priceOf(focus.stop_loss)}，自动执行${focus.auto_execute ? '已开启' : '默认关闭'}`
                                        : '未选中标的'}
                                </div>
                            </div>
                        </div>
                    </div>
                </div>
            </Card>

            <Card
                className="mt-16"
                title="告警时间线"
                icon={<IconChip tone="amber"><Bell /></IconChip>}
                actions={
                    <>
                        <Badge tone="violet">已推送 {events.filter((item) => item.notified).length} 条</Badge>
                        <span className="card-hint">共 {events.length} 条</span>
                    </>
                }
            >
                {events.length === 0 ? (
                    <EmptyState
                        state="empty"
                        title="暂无命中事件"
                        description="交易时段每分钟轮询一次，命中后在这里按时间倒序排列。"
                    />
                ) : (
                    <div className="timeline" style={{ maxHeight: TIMELINE_MAX_HEIGHT, overflowY: 'auto' }}>
                        {events.map((item) => (
                            <div key={item.id} className={isWarn(item) ? 'timeline-item warn' : 'timeline-item'}>
                                <div className="timeline-time">{clockOf(item.triggered_at)}</div>
                                <div className="small">
                                    {item.symbol} {item.trigger_type_label}
                                    {item.price !== null ? ` · 现价 ${priceOf(item.price)}` : ''}
                                </div>
                                <div className="tiny muted" style={{ marginTop: 4 }}>{item.ai_note}</div>
                                <div className="tiny muted">
                                    {item.channels.length ? `已推送：${item.channels.join(' / ')}` : '站内通知（通道未开启）'}
                                </div>
                            </div>
                        ))}
                    </div>
                )}
            </Card>

            <FootNote>标注结果随告警一并存档；命中告警按时间倒序排列。</FootNote>

            {condOpen && form ? (
                <div className="modal-mask show">
                                        <div className="modal" style={{ maxWidth: 560 }}>
                        <div className="modal-head">
                            <div>
                                <h2 className="modal-title">
                                    <IconChip tone="violet"><Settings2 /></IconChip>
                                    触发条件配置
                                </h2>
                                <p className="modal-note">{form.symbol}</p>
                            </div>
                            <Btn variant="ghost" size="sm" onClick={() => setCondOpen(false)}>
                                关闭
                            </Btn>
                        </div>
                        <div className="modal-body" style={COND_GRID}>
                            <CondCell label="涨跌幅阈值 · 上涨">
                                <input className={FIELD} type="number" step="0.1" value={form.conditions.change_up} onChange={(ev) => setForm({ ...form, conditions: { ...form.conditions, change_up: Number(ev.target.value) } })} />
                            </CondCell>
                            <CondCell label="涨跌幅阈值 · 下跌">
                                <input className={FIELD} type="number" step="0.1" value={form.conditions.change_down} onChange={(ev) => setForm({ ...form, conditions: { ...form.conditions, change_down: Number(ev.target.value) } })} />
                            </CondCell>
                            <CondCell label="价格上穿">
                                <input className={FIELD} type="number" step="0.01" value={form.conditions.cross_up ?? ''} onChange={(ev) => setForm({ ...form, conditions: { ...form.conditions, cross_up: ev.target.value ? Number(ev.target.value) : null } })} />
                            </CondCell>
                            <CondCell label="价格下穿">
                                <input className={FIELD} type="number" step="0.01" value={form.conditions.cross_down ?? ''} onChange={(ev) => setForm({ ...form, conditions: { ...form.conditions, cross_down: ev.target.value ? Number(ev.target.value) : null } })} />
                            </CondCell>
                            <CondCell label="进场区间 · 下沿">
                                <input className={FIELD} type="number" step="0.01" value={form.entry_low ?? ''} onChange={(ev) => setForm({ ...form, entry_low: ev.target.value ? Number(ev.target.value) : null })} />
                            </CondCell>
                            <CondCell label="进场区间 · 上沿">
                                <input className={FIELD} type="number" step="0.01" value={form.entry_high ?? ''} onChange={(ev) => setForm({ ...form, entry_high: ev.target.value ? Number(ev.target.value) : null })} />
                            </CondCell>
                            <CondCell label="止盈价">
                                <input className={FIELD} type="number" step="0.01" value={form.take_profit ?? ''} onChange={(ev) => setForm({ ...form, take_profit: ev.target.value ? Number(ev.target.value) : null })} />
                            </CondCell>
                            <CondCell label="止损价">
                                <input className={FIELD} type="number" step="0.01" value={form.stop_loss ?? ''} onChange={(ev) => setForm({ ...form, stop_loss: ev.target.value ? Number(ev.target.value) : null })} />
                            </CondCell>
                            <CondCell label="量比阈值">
                                <input className={FIELD} type="number" step="0.1" value={form.conditions.volume_ratio} onChange={(ev) => setForm({ ...form, conditions: { ...form.conditions, volume_ratio: Number(ev.target.value) } })} />
                            </CondCell>
                            <CondCell label="换手率阈值">
                                <input className={FIELD} type="number" step="0.1" value={form.conditions.turnover_rate} onChange={(ev) => setForm({ ...form, conditions: { ...form.conditions, turnover_rate: Number(ev.target.value) } })} />
                            </CondCell>
                            <CondCell label="条件组合方式">
                                <select className="select" value={form.conditions.combine} onChange={(ev) => setForm({ ...form, conditions: { ...form.conditions, combine: ev.target.value } })}>
                                    <option value="OR">满足任一（OR）</option>
                                    <option value="AND">全部满足（AND）</option>
                                </select>
                            </CondCell>
                            <CondCell label="告警冷却时间">
                                <span className="row" style={{ gap: 6, flexWrap: 'nowrap' }}>
                                    <input className="input" style={{ flex: 1, minWidth: 0 }} type="number" min={0} step="1" value={form.conditions.cooldown_minutes} onChange={(ev) => setForm({ ...form, conditions: { ...form.conditions, cooldown_minutes: Number(ev.target.value) } })} />
                                    <span className="tiny muted">分钟</span>
                                </span>
                            </CondCell>
                            <CondCell label="自动执行">
                                <span className="row" style={{ gap: 8, flexWrap: 'nowrap' }}>
                                    <button
                                        type="button"
                                        className="cursor-pointer"
                                        onClick={() => setForm({ ...form, auto_execute: !form.auto_execute })}
                                    >
                                        <Badge tone={form.auto_execute ? 'rose' : 'slate'}>
                                            {form.auto_execute ? '已开启' : '默认关闭'}
                                        </Badge>
                                    </button>
                                    <span className="tiny muted" style={{ lineHeight: 1.4 }}>命中即自动下单，实盘还需再开实盘总开关</span>
                                </span>
                            </CondCell>
                            <CondCell label="单标的仓位上限">
                                <span className="row" style={{ gap: 6, flexWrap: 'nowrap' }}>
                                    <input
                                        className="input"
                                        style={formError ? { flex: 1, minWidth: 0, ...INVALID_FIELD } : { flex: 1, minWidth: 0 }}
                                        type="number"
                                        min={MIN_POSITION_SIZE_PCT}
                                        max={MAX_POSITION_SIZE_PCT}
                                        step="any"
                                        aria-invalid={formError ? true : undefined}
                                        aria-describedby={formError ? 'monitor-position-size-hint' : undefined}
                                        value={form.position_size_pct}
                                        onChange={(ev) => {
                                            // 存什么收什么：数值转换只在保存期由 checkPositionSizePct 做一次。
                                            // number 输入框对不合法的字会报空串，空串在保存期同样被拒。
                                            setFormError('')
                                            setForm({ ...form, position_size_pct: ev.target.value })
                                        }}
                                    />
                                    <span className="tiny muted">%</span>
                                </span>
                            </CondCell>
                            <CondCell label="生效条件" span={2}>
                                <div className="check-row" style={{ marginTop: 0, flexWrap: 'wrap', rowGap: 6 }}>
                                    {SWITCH_ROWS.map((row) => (
                                        <button
                                            key={row.code}
                                            type="button"
                                            className="cursor-pointer"
                                            onClick={() => toggleSwitch(row.code)}
                                        >
                                            <Badge tone={form.conditions.switches[row.code] ? 'blue' : 'slate'}>{row.label}</Badge>
                                        </button>
                                    ))}
                                </div>
                            </CondCell>
                        </div>
                        <div className="modal-foot">
                            {formError ? (
                                <p id="monitor-position-size-hint" className="tiny" role="alert" style={{ color: 'var(--rose-500)', marginRight: 'auto' }}>
                                    {formError}
                                </p>
                            ) : null}
                            <Btn variant="secondary" size="sm" onClick={restoreForm}>
                                恢复默认
                            </Btn>
                            <Btn variant="primary" size="sm" disabled={busy} onClick={() => void saveForm()}>
                                保存条件
                            </Btn>
                        </div>
                    </div>
                </div>
            ) : null}

            {draftOpen ? (
                <div className="modal-mask show">
                    <div className="modal" style={{ maxWidth: 560, maxHeight: '80vh', overflow: 'auto' }}>
                        <div className="modal-head">
                            <div>
                                <h2 className="modal-title">
                                    <IconChip tone="blue"><Plus /></IconChip>
                                    新增监控
                                </h2>
                                <p className="modal-note">填好标的代码与关键价位，保存后立即纳入盯盘。</p>
                            </div>
                            <Btn variant="ghost" size="sm" onClick={() => setDraftOpen(false)}>
                                关闭
                            </Btn>
                        </div>
                        <div className="modal-body">
                            {(
                                [
                                    ['symbol', '标的代码'],
                                    ['entry_low', '进场下沿'],
                                    ['entry_high', '进场上沿'],
                                    ['take_profit', '止盈价'],
                                    ['stop_loss', '止损价'],
                                    ['position_size_pct', '仓位上限（%）'],
                                ] as [keyof DraftWatch, string][]
                            ).map(([key, label]) => (
                                <div className="kv" key={key}>
                                    <span className="kv-k">{label}</span>
                                    <span className="kv-v">
                                        <input
                                            className="input w-40"
                                            inputMode={key === 'position_size_pct' ? 'decimal' : undefined}
                                            value={draft[key]}
                                            onChange={(ev) => {
                                                if (key === 'position_size_pct') setDraftError('')
                                                setDraft({ ...draft, [key]: ev.target.value })
                                            }}
                                        />
                                    </span>
                                </div>
                            ))}
                            {CUSTOM_PRICE_ROWS.map((row) => (
                                <div className="kv" key={row.key}>
                                    <span className="kv-k">{row.label}</span>
                                    <span className="kv-v">
                                        <input
                                            className="input w-40"
                                            type="number"
                                            step="0.01"
                                            aria-label={row.label}
                                            aria-invalid={draftPriceError?.key === row.key ? true : undefined}
                                            aria-describedby={draftPriceError?.key === row.key ? 'monitor-draft-custom-price-hint' : undefined}
                                            style={draftPriceError?.key === row.key ? INVALID_FIELD : undefined}
                                            value={draft[row.key]}
                                            onChange={(ev) => {
                                                setDraftPriceError(null)
                                                setDraft({ ...draft, [row.key]: ev.target.value })
                                            }}
                                        />
                                    </span>
                                </div>
                            ))}
                        </div>
                        <div className="modal-foot">
                            {draftError ? (
                                <p className="tiny" role="alert" style={{ color: 'var(--rose-500)', marginRight: 'auto' }}>
                                    {draftError}
                                </p>
                            ) : null}
                            {draftPriceError ? (
                                <p id="monitor-draft-custom-price-hint" className="tiny" role="alert" style={{ color: 'var(--rose-500)', marginRight: 'auto' }}>
                                    {draftPriceError.message}
                                </p>
                            ) : null}
                            <Btn variant="primary" size="sm" disabled={busy || !draft.symbol} onClick={() => void createWatch()}>
                                保存
                            </Btn>
                        </div>
                    </div>
                </div>
            ) : null}
        </div>
    )
}
