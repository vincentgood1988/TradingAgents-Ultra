import { useCallback, useEffect, useRef, useState } from 'react'
import { Download, Layers, Loader2, Search, Sparkles } from 'lucide-react'
import BatchProgressDialog from '@/components/fusion/BatchProgressDialog'
import {
    BATCH_DISABLED_NOTICE,
    batchShouldCloseOnSwitchOff,
    writeActiveBatchJob,
} from '@/components/fusion/batchProgressPolling'
import { callFusionApi, formatNumber } from '@/services/fusionApi'
import { FUSION_PREF_KEYS } from '@/services/fusionPrefs'
import { useFusionPrefs } from '@/hooks/useFusionPrefs'
import Badge from '@/components/ui/Badge'
import Btn from '@/components/ui/Btn'
import Card from '@/components/ui/Card'
import Divider from '@/components/ui/Divider'
import EmptyState from '@/components/ui/EmptyState'
import FootNote from '@/components/ui/FootNote'
import IconChip from '@/components/ui/IconChip'

type Strategy = {
    strategy_id: string
    name: string
    query_template: string
    // 后端按策略默认参数算好的完整条件串；旧版接口没有这个键，回退到 query_template
    query_preview?: string
    default_top_n: number
    buy_condition?: string
    sell_condition?: string
}

/** 输入框里该显示的条件串：优先用后端算好的完整串，其次原始模板，都没有就留空。 */
export function strategyQueryText(item: Strategy): string {
    return item.query_preview ?? item.query_template ?? ''
}

type PoolItem = {
    id?: number
    symbol: string
    name: string
    score?: number
    match_reason?: string
    source?: string
    report_id?: string | null
    [key: string]: unknown
}

type RunResponse = {
    strategy_id: string
    name: string
    status: string
    count: number
    query: string
    source: string
    items: PoolItem[]
    parsed?: { badges?: string[]; source?: string }
}

/**
 * 候选列表滚动高度：8 行候选实测 401.0px + 表头实测 35.69px = 436.69px。
 * 取 436px（测量值向下取整）让 8 行与更多行都落在同一个容器高度上，
 * 页面高度只由容器决定，不会因为候选条数变多而把整页撑高。
 */
const POOL_LIST_MAX_HEIGHT = 436

// 输入框为空时的示例条件：带行业，示范「行业取自用户输入」该怎么写。
// 它只是示例，不是默认筛选条件——默认串由后端 query_preview 下发，没传行业时不含行业段。
const QUERY_EXAMPLE = '近5日涨幅小于10%，资金净流入大于5000万，市盈率低于30，非ST，行业为半导体'
// 空输入点「开始选股」时的提示文案：与卡头的说明共用同一个 hint 位，用户重新输入内容后清掉
const EMPTY_QUERY_HINT = '请先输入选股条件，或点击上方策略卡片载入条件'
const DEFAULT_STRATEGY_ID = 'main_force'
const FALLBACK_STRATEGIES: Strategy[] = [
    { strategy_id: 'main_force', name: '主力选股', query_template: '', query_preview: '', default_top_n: 100 },
    { strategy_id: 'low_price_bull', name: '低价擒牛', query_template: '', query_preview: '', default_top_n: 5 },
    { strategy_id: 'small_cap', name: '小市值', query_template: '', query_preview: '', default_top_n: 5 },
    { strategy_id: 'value_low_pe', name: '低估值价值', query_template: '', query_preview: '', default_top_n: 10 },
    { strategy_id: 'profit_growth', name: '净利增长', query_template: '', query_preview: '', default_top_n: 5 },
]

export default function Picker() {
    const [strategies, setStrategies] = useState<Strategy[]>(FALLBACK_STRATEGIES)
    const [activeStrategy, setActiveStrategy] = useState(DEFAULT_STRATEGY_ID)
    // 初值留空：接口回来前不显示任何「看着像条件串、其实不会被提交」的文本；
    // 空串时 placeholder 照旧给出示例条件，接口回来后再填默认策略的条件串
    const [query, setQuery] = useState('')
    // 用户是否动过输入框：动过才按文本解析，没动过仍按策略 id 选股
    const [queryDirty, setQueryDirty] = useState(false)
    // 同一事实的异步可读副本：策略接口回来时靠它判断要不要填模板（读 state 会拿到挂载时的旧值）
    const queryDirtyRef = useRef(false)
    const [items, setItems] = useState<PoolItem[]>([])
    const [badges, setBadges] = useState<string[]>([])
    const [selected, setSelected] = useState<string[]>([])
    const [running, setRunning] = useState(false)
    const [batching, setBatching] = useState(false)
    // 提交成功后打开的进度弹窗：只记批号与总数，进度由弹窗自己轮询
    const [batchJob, setBatchJob] = useState<{ id: string; total: number } | null>(null)
    const [message, setMessage] = useState('')
    // 这条提示是不是一次失败：失败按红色徽标展示，成功仍是灰色摘要
    const [messageError, setMessageError] = useState(false)
    // 批量分析提交自己的提示：与「开始选股」的提示分开，各贴在自己那张卡里
    const [batchMessage, setBatchMessage] = useState('')
    const [lastRun, setLastRun] = useState('')
    // 空输入点「开始选股」的提示：占卡头那行说明的位置（hint），不另起一块 UI
    const [hint, setHint] = useState('')
    // 清提示同样只有一个写入口：条件一变就调它，免得各处各写一遍 setHint('')
    const clearHint = useCallback(() => setHint(''), [])

    // 脏标记只有这一个写入口：state 管渲染与分流，ref 管异步回调，两处永远同步
    const applyQueryDirty = useCallback((dirty: boolean) => {
        queryDirtyRef.current = dirty
        setQueryDirty(dirty)
    }, [])

    // 批量分析是独立功能开关：合并生效值为假（运营端没上线或本账号自己关了）时入口整块不渲染
    const { effectiveOn } = useFusionPrefs()
    const batchOn = effectiveOn(FUSION_PREF_KEYS.batch)

    // 批量分析在本账号不可用的两种收口（轮询拿到 403 / 开关被关掉）：收起弹窗、清掉批号，
    // 并在候选池那张卡上写明原因 —— 界面不能莫名一空，用户要看得见是这个功能被关了。
    const closeBatchDisabled = useCallback((reason = '') => {
        setBatchJob(null)
        // 这一批再也查不回来：控制台首卡不该继续轮询一个必然 403 的批号。
        writeActiveBatchJob(null)
        // 403 时页面照原样显示服务端那句拒绝原文；开关被关掉这条没有服务端原文，用本地那句兜底。
        setBatchMessage(reason.trim() || BATCH_DISABLED_NOTICE)
    }, [])

    // 开关由开变关：弹窗里那一批的下一次请求只会拿到 403，留着就是个永远等不到结果的窗口。
    // 收口放在副作用里，不在渲染期写 state —— 渲染期写只在「更新本组件自己的 state」时被 React 容忍，
    // 严格模式双渲染、或别的组件正在渲染时都会判成不纯。
    // 上一轮的值用来区分「由开变关」与「首屏本来就关着」：后者用户没动过，不该当成一次关闭去提示。
    const prevBatchOnRef = useRef(batchOn)
    useEffect(() => {
        const prevOn = prevBatchOnRef.current
        prevBatchOnRef.current = batchOn
        // 首屏与稳态的关都走这条早退：只有带着「刚才还开着」这一事实的下一次执行才算一次关闭
        if (!prevOn) return
        // 幂等：batchJob 已被清掉时这里的判定为假，重复执行不会再清一遍、也不会重写提示
        if (batchShouldCloseOnSwitchOff(batchOn, batchJob?.id ?? null)) closeBatchDisabled()
    }, [batchJob, batchOn, closeBatchDisabled])

    const loadPool = useCallback(async (strategyId?: string) => {
        try {
            const suffix = strategyId ? `?strategy_id=${encodeURIComponent(strategyId)}&limit=50` : '?limit=50'
            const data = await callFusionApi<{ items: PoolItem[]; latest_run: { finished_at?: string } | null }>(
                `/v1/fusion/picker/pool${suffix}`,
            )
            setItems(data.items ?? [])
            const stamp = data.latest_run?.finished_at || ''
            setLastRun(stamp ? stamp.slice(11, 16) : '')
        } catch (error) {
            setMessage(error instanceof Error ? error.message : '候选池读取失败')
        }
    }, [])

    useEffect(() => {
        callFusionApi<{ strategies: Strategy[] }>('/v1/fusion/picker/strategies')
            .then(data => {
                if (!data.strategies?.length) return
                setStrategies(data.strategies)
                // 首屏把默认策略的条件串填进输入框（后端已替换占位符），用户没动过才填
                const current = data.strategies.find(item => item.strategy_id === DEFAULT_STRATEGY_ID)
                const template = current ? strategyQueryText(current) : ''
                if (template && !queryDirtyRef.current) {
                    setQuery(template)
                    // 接口晚回来填了条件串，之前那条「请先输入」就不再成立，一并清掉
                    clearHint()
                }
            })
            .catch(() => setStrategies(FALLBACK_STRATEGIES))
        void loadPool()
    }, [clearHint, loadPool])

    const allItems = items

    // 勾选的唯一写入口：换选必然让上一条批量分析提示过期（「先勾选候选标的」尤其明显），
    // 所以清提示并在这里做，别让调用点各写一遍。
    const applySelection = useCallback((next: string[] | ((current: string[]) => string[])) => {
        setSelected(next)
        setBatchMessage('')
    }, [])

    const runPicker = useCallback(
        async (mode: 'text' | 'strategy') => {
            setRunning(true)
            setMessage('')
            setMessageError(false)
            // 换一次选股，上一条批量分析提示（含「先勾选候选标的」）就过期了
            setBatchMessage('')
            try {
                const body =
                    mode === 'text'
                        ? { text: query }
                        : { strategy_id: activeStrategy }
                const data = await callFusionApi<RunResponse>('/v1/fusion/picker/run', {
                    method: 'POST',
                    body: JSON.stringify(body),
                })
                setItems(data.items ?? [])
                setBadges(data.parsed?.badges ?? [])
                applySelection([])
                setMessage(`命中 ${data.count} 只 · 取数通道 ${data.source}`)
            } catch (error) {
                // 条件落不了地时后端回 400 并点名哪一条：错误原文直接展示，不再降级继续跑
                setMessage(error instanceof Error ? error.message : '选股失败')
                setMessageError(true)
            } finally {
                setRunning(false)
            }
        },
        [activeStrategy, applySelection, query],
    )

    // 分流点：改过输入框走文本解析，没改过仍按策略 id，走的是策略里定义的 filters。
    // 只拦「改过又清空」：那时界面上是空白输入框，却按 activeStrategy 的 filters 跑出结果，
    // 用户看不到任何回落说明，等于静默换了口径；这里返回并给出可见提示。
    // 没改过的空输入不是这种情况——接口失败时兜底策略的 query_template 就是空串，
    // 输入框空着、高亮策略看得见，按策略 id 执行才是它本来就该走的路，必须放行。
    const submitQuery = useCallback(() => {
        if (!query.trim() && queryDirty) {
            // 上一条运行摘要一并清掉：卡头在要条件，正文不该还挂着上一次的命中数
            setMessage('')
            setHint(EMPTY_QUERY_HINT)
            return
        }
        clearHint()
        if (queryDirty) {
            void runPicker('text')
        } else {
            void runPicker('strategy')
        }
    }, [clearHint, queryDirty, query, runPicker])

    const runBatch = useCallback(async () => {
        if (!selected.length) {
            setBatchMessage('先勾选候选标的再发起批量分析')
            return
        }
        setBatching(true)
        setBatchMessage('')
        try {
            const data = await callFusionApi<{ batch_job_id: string; total: number }>('/v1/fusion/batch/analyze', {
                method: 'POST',
                body: JSON.stringify({ symbols: selected, max_concurrent: 3 }),
            })
            setBatchJob({ id: data.batch_job_id, total: data.total })
            // 批号持久化：刷新页面或切到控制台后，首卡仍能接着轮询这一批
            writeActiveBatchJob({ id: data.batch_job_id, total: data.total })
        } catch (error) {
            // 提交失败的文案（含 429 每日配额超限）贴在候选池这张卡里：上一次的写法把它塞进
            // 上方「选股条件」卡片的提示行，用户点的是候选池的按钮，提示却出现在别处。
            setBatchMessage(error instanceof Error ? error.message : '批量分析提交失败')
        } finally {
            setBatching(false)
        }
    }, [selected])

    const exportCsv = useCallback(() => {
        const header = '代码,名称,现价,涨跌幅,命中原因,评分,取数通道'
        const lines = items.map(item =>
            [
                item.symbol,
                item.name,
                formatNumber(item['最新价']),
                formatNumber(item['涨跌幅']),
                (item.match_reason ?? '').replace(/,/g, '，'),
                formatNumber(item.score),
                item.source ?? '',
            ].join(','),
        )
        const blob = new Blob([`\ufeff${[header, ...lines].join('\n')}`], { type: 'text/csv;charset=utf-8' })
        const url = URL.createObjectURL(blob)
        const link = document.createElement('a')
        link.href = url
        link.download = `候选池-${new Date().toISOString().slice(0, 10)}.csv`
        link.click()
        URL.revokeObjectURL(url)
    }, [items])

    const toggle = (symbol: string) => {
        applySelection(current =>
            current.includes(symbol) ? current.filter(item => item !== symbol) : [...current, symbol],
        )
    }

    const allSelected = allItems.length > 0 && allItems.every(item => selected.includes(item.symbol))

    return (
        <div>
            <div className="page-head">
                <div className="page-head-row">
                    <div>
                        <h1>选股中心</h1>
                        <p>用一句话描述选股条件，系统解析成资金面 / 技术面 / 估值面条件后给出候选池，可一键批量分析。</p>
                    </div>
                    <div className="row">
                        <Badge tone="slate">最近运行 {lastRun || '—'}</Badge>
                        <Badge tone="blue">候选 {items.length} 只</Badge>
                    </div>
                </div>
            </div>

            <Card
                className="mt-16"
                title="选股条件"
                icon={<IconChip tone="blue"><Search /></IconChip>}
                hint={
                    hint ? (
                        // .badge 自带 nowrap，提示是一整句，窄屏要允许折行，免得溢出卡头
                        <Badge tone="amber" style={{ whiteSpace: 'normal' }}>{hint}</Badge>
                    ) : (
                        '用自然语言描述条件，回车即可解析'
                    )
                }
            >
                <div className="input-row">
                    <input
                        className="input"
                        value={query}
                        placeholder={`例如：${QUERY_EXAMPLE}`}
                        onChange={event => {
                            setQuery(event.target.value)
                            applyQueryDirty(true)
                            // 一开始编辑就清掉空输入提示：留着过期提示比没有更误导
                            clearHint()
                        }}
                        onKeyDown={event => {
                            if (event.key === 'Enter' && !running) submitQuery()
                        }}
                    />
                    <Btn variant="primary" size="sm" onClick={submitQuery} disabled={running}>
                        {running ? <Loader2 className="animate-spin" /> : <Search />}
                        开始选股
                    </Btn>
                </div>

                <div className="row mt-12" style={{ gap: 6 }}>
                    <span className="tiny muted">策略</span>
                    {strategies.map(item => (
                        <button
                            key={item.strategy_id}
                            type="button"
                            onClick={() => {
                                setActiveStrategy(item.strategy_id)
                                setQuery(strategyQueryText(item))
                                applyQueryDirty(false)
                                // 载入策略条件串也算「重新给了条件」，提示一并清掉
                                clearHint()
                            }}
                            className={['tag', activeStrategy === item.strategy_id ? 'active' : ''].filter(Boolean).join(' ')}
                        >
                            {item.name}
                        </button>
                    ))}
                </div>

                {badges.length > 0 && (
                    <>
                        <Divider />
                        <div className="row" style={{ gap: 8 }}>
                            <span className="tiny muted">解析结果</span>
                            {badges.map(badge => (
                                <Badge key={badge} tone="blue">
                                    {badge}
                                </Badge>
                            ))}
                        </div>
                    </>
                )}

                {message && (
                    messageError ? (
                        <div className="mt-8">
                            <Badge tone="rose">{message}</Badge>
                        </div>
                    ) : (
                        <p className="tiny muted mt-8">{message}</p>
                    )
                )}
            </Card>

            <Card
                className="mt-16"
                title="候选池"
                icon={<IconChip tone="violet"><Layers /></IconChip>}
                actions={
                    <>
                        <span className="card-hint">命中 {allItems.length} 只 · 列表内滚动</span>
                        <Btn variant="secondary" size="sm" onClick={exportCsv}>
                            <Download />
                            导出 CSV
                        </Btn>
                        {batchOn ? (
                            <Btn
                                variant="primary"
                                size="sm"
                                onClick={() => void runBatch()}
                                // 候选池空着时没有可勾的标的：按钮不可点，引导交给下方空态，
                                // 免得同一张卡里同时出现「先勾选候选标的」与「今日尚未选股」。
                                disabled={batching || allItems.length === 0}
                            >
                                {batching ? <Loader2 className="animate-spin" /> : <Sparkles />}
                                批量分析
                            </Btn>
                        ) : null}
                    </>
                }
            >
                {batchMessage && <p className="tiny muted mt-8">{batchMessage}</p>}
                {allItems.length === 0 ? (
                    <EmptyState
                        state="empty"
                        title="今日尚未选股"
                        description="输入条件后点「开始选股」，命中结果会进入候选池。"
                    />
                ) : (
                    <div
                        className="table-scroll"
                        style={{ maxHeight: POOL_LIST_MAX_HEIGHT, overflowY: 'auto' }}
                    >
                        <table className="table">
                            <thead>
                                <tr>
                                    <th style={{ width: 36 }}>
                                        <input
                                            type="checkbox"
                                            checked={allSelected}
                                            aria-label="全选候选标的"
                                            onChange={() => {
                                                if (allSelected) {
                                                    applySelection(current => current.filter(item => !allItems.some(row => row.symbol === item)))
                                                } else {
                                                    applySelection(current => [...new Set([...current, ...allItems.map(row => row.symbol)])])
                                                }
                                            }}
                                        />
                                    </th>
                                    <th>代码</th>
                                    <th>名称</th>
                                    <th>现价</th>
                                    <th>涨跌幅</th>
                                    <th>命中原因</th>
                                    <th style={{ width: 84 }}>操作</th>
                                </tr>
                            </thead>
                            <tbody>
                                {allItems.map(item => {
                                    const change = Number(item['涨跌幅'])
                                    const up = Number.isFinite(change) && change >= 0
                                    return (
                                        <tr key={`${item.symbol}-${item.id ?? item.strategy_id}`}>
                                            <td style={{ width: 36 }}>
                                                <input
                                                    type="checkbox"
                                                    checked={selected.includes(item.symbol)}
                                                    aria-label={`选择 ${item.name}`}
                                                    onChange={() => toggle(item.symbol)}
                                                />
                                            </td>
                                            <td className="mono">{item.symbol}</td>
                                            <td>{item.name}</td>
                                            <td className="num">{formatNumber(item['最新价'])}</td>
                                            <td>
                                                <span className={`num ${Number.isFinite(change) ? (up ? 'quote-up' : 'quote-down') : 'muted'}`}>
                                                    {Number.isFinite(change) ? `${change > 0 ? '+' : ''}${change.toFixed(2)}%` : '—'}
                                                </span>
                                            </td>
                                            <td className="muted">{item.match_reason || '—'}</td>
                                            <td>
                                                <a className="btn btn-secondary btn-sm" href={`/analysis?symbol=${item.symbol}`}>
                                                    分析
                                                </a>
                                            </td>
                                        </tr>
                                    )
                                })}
                            </tbody>
                        </table>
                    </div>
                )}
                <FootNote className="mt-12">选中的标的可直接发起分析</FootNote>
            </Card>

            <BatchProgressDialog
                key={batchJob?.id ?? 'idle'}
                open={batchJob !== null}
                batchJobId={batchJob?.id ?? null}
                total={batchJob?.total ?? 0}
                onClose={() => setBatchJob(null)}
                onDisabled={closeBatchDisabled}
            />
        </div>
    )
}
