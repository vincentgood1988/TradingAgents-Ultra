import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { Link } from 'react-router-dom'
import { ArrowRight, CalendarClock, CircleCheck, ClipboardList, Loader2, RefreshCw, Target, Trash, Upload, Wallet } from 'lucide-react'
import Badge from '@/components/ui/Badge'
import IconChip from '@/components/ui/IconChip'
import { InlineDisclaimer } from '@/components/ui/Disclaimer'
import { callFusionApi } from '@/services/fusionApi'
import { api } from '@/services/api'
import type { KlineCandle, TrackingBoardItem } from '@/types'

type Holding = {
    symbol: string
    name: string
    source: string
    current_position: number | null
    available_position: number | null
    average_cost: number | null
    market_value: number | null
    current_position_pct: number | null
    last_imported_at: string | null
}

type ImportState = {
    positions: Holding[]
    last_synced_at: string | null
    summary: { positions: number }
}

type PortfolioJob = {
    id: number
    schedule_cron: string
    last_run_at: string | null
    last_status: string | null
    last_message: string | null
    enabled: boolean
}

type JobsResponse = {
    jobs: PortfolioJob[]
    count: number
    default_cron: string
    holdings: { count: number; market_value: number; symbols: string[] }
    positions: { symbol: string; quantity: number; cost_price: number | null; status: string }[]
}

type ViewMode = 'detail' | 'compact'

const LABEL = 'tiny muted'
const SOFT = 'inline-flex items-center rounded-full border border-[color:var(--slate-300)] px-2 py-0.5 text-[11px] text-[color:var(--text-primary)] dark:border-[color:var(--slate-600)]'
const GAUGE = 'inline-flex items-center rounded-full border border-emerald-300 bg-emerald-50 px-2 py-0.5 text-[11px] text-emerald-700 dark:border-emerald-500/40 dark:bg-emerald-950/40 dark:text-emerald-300'
const LINE = 'flex items-center justify-between gap-3 py-1.5 small'

type ModelRangeState = { items: TrackingBoardItem[]; error: string }

const EMPTY_MODEL_RANGE: ModelRangeState = { items: [], error: '' }

/** 取数失败的说法：原始异常留给控制台，界面只拿一句可辨识的文案。 */
export function describeModelRangeFailure(exc: unknown): string {
    return exc instanceof Error && exc.message ? exc.message : '读取模型区间失败'
}

/** 模型区间取数：成功给条目、失败给错误文案，两条路径都返回结果，调用处不用再各自判空。 */
export async function loadModelRange(): Promise<ModelRangeState> {
    try {
        const response = await api.getDashboardTrackingBoard()
        return { items: response.items ?? [], error: '' }
    } catch (exc) {
        console.error('[portfolio] 读取模型区间失败', exc)
        return { items: [], error: describeModelRangeFailure(exc) }
    }
}

/** 标的代码的归一化：去掉首尾空白、统一大写，大小写与空白的差异不算换了一批标的。 */
export function normaliseSymbol(symbol: string): string {
    return symbol.trim().toUpperCase()
}

/** 持仓里的标的清单：按归一化后的代码去重，取数用第一次出现的写法（只去掉首尾空白）。 */
export function holdingSymbols(holdings: { symbol: string }[]): string[] {
    const seen = new Set<string>()
    const symbols: string[] = []
    holdings.forEach((item) => {
        const key = normaliseSymbol(item.symbol)
        if (!key || seen.has(key)) return
        seen.add(key)
        symbols.push(item.symbol.trim())
    })
    return symbols
}

/**
 * 标的集合的签名：归一化后去重排序，再按「长度:代码」逐项拼接。
 * 每一项自带长度，标的名里带逗号也不会拼出与另一组相同的串。
 */
export function symbolsSignature(symbols: string[]): string {
    const keys = Array.from(new Set(symbols.map(normaliseSymbol).filter(Boolean))).sort()
    return keys.map(key => `${key.length}:${key}`).join(',')
}

/** 一次取数的标记：持仓内容签名 + 显式刷新轮次。 */
export type RoundMark = { signature: string; round: number }

/** 上一次取数的记录：settled 为真表示那一轮的结果已经落到页面上。 */
export type RoundRecord = { mark: RoundMark; settled: boolean }

/**
 * 一轮刷新只取一次：
 * · 没有记录、或上一次请求被作废（挂载重跑 / 卸载）还没落地 → 必须取；
 * · 内容签名或刷新轮次变了 → 是新的一轮，必须取；
 * · 其余情况（同一轮里 holdings 只换了新数组）→ 跳过，不重复请求同一份数据。
 */
export function shouldFetchRound(last: RoundRecord | null, next: RoundMark): boolean {
    if (!last || !last.settled) return true
    return last.mark.signature !== next.signature || last.mark.round !== next.round
}

/** 一轮刷新对模型区间状态的影响只有三种：拿到新数据、瞬时失败、没有标的可对照。 */
export type ModelRangeOutcome =
    | { kind: 'loaded'; items: TrackingBoardItem[] }
    | { kind: 'failed'; error: string }
    | { kind: 'no-symbols' }

/**
 * 落状态：「哪一项替换、哪一项保留」的规则只在这里写一次。
 * · loaded     —— 条目与错误文案一起换成新的（成功要清掉上一轮的错误）；
 * · failed     —— 只换错误文案，已渲染的条目留在原地，瞬时失败不清表；
 * · no-symbols —— 条目与错误文案一起清空：没有标的就没有可重试的对象，
 *                 留着上一轮的错误只会让空持仓的用户看到一条永远等不到重试的告警。
 */
export function applyModelRange(current: ModelRangeState, outcome: ModelRangeOutcome): ModelRangeState {
    if (outcome.kind === 'loaded') return { items: outcome.items, error: '' }
    if (outcome.kind === 'failed') return { items: current.items, error: outcome.error }
    return { items: [], error: '' }
}

/** 取数结果的入口：把 { items, error } 折成上面那三种之一，规则仍只有 applyModelRange 一份。 */
export function mergeModelRange(current: ModelRangeState, next: ModelRangeState): ModelRangeState {
    return applyModelRange(
        current,
        next.error ? { kind: 'failed', error: next.error } : { kind: 'loaded', items: next.items },
    )
}

/** 数值取数只认真正的有限数：字符串、布尔、NaN、Infinity 一律当缺失，不把空串与 false 折成 0。 */
export function asNumber(value: number | null | undefined): number | null {
    return typeof value === 'number' && Number.isFinite(value) ? value : null
}

/** 展示用数值：取不到数就写「—」，与 asNumber 同一条判据。 */
export function show(value: number | null | undefined, digits = 2): string {
    const number = asNumber(value)
    return number === null ? '—' : number.toFixed(digits)
}

function yuan(value: number | null | undefined): string {
    const number = asNumber(value)
    if (number === null) return '—'
    const sign = number < 0 ? '-' : ''
    return `${sign}¥${Math.abs(number).toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`
}

function latestPrice(item: Holding): number | null {
    const value = asNumber(item.market_value)
    const quantity = asNumber(item.current_position)
    if (value === null || !quantity) return null
    return value / quantity
}

function pnlOf(item: Holding): number | null {
    const value = asNumber(item.market_value)
    const cost = asNumber(item.average_cost)
    const quantity = asNumber(item.current_position)
    if (value === null || cost === null || quantity === null) return null
    return value - cost * quantity
}

function isoDay(date: Date): string {
    return date.toISOString().slice(0, 10)
}

function stampText(value: string | null | undefined): string {
    if (!value) return ''
    const parsed = new Date(/[Z+]/.test(value) ? value : `${value}Z`)
    if (Number.isNaN(parsed.getTime())) return value
    const pad = (n: number) => String(n).padStart(2, '0')
    return `${pad(parsed.getMonth() + 1)}-${pad(parsed.getDate())} ${pad(parsed.getHours())}:${pad(parsed.getMinutes())}`
}

function volumeText(value: number | null | undefined): string {
    if (value === null || value === undefined || !Number.isFinite(Number(value))) return '—'
    const number = Number(value)
    if (Math.abs(number) >= 1e8) return `${(number / 1e8).toFixed(2)} 亿`
    if (Math.abs(number) >= 1e4) return `${(number / 1e4).toFixed(2)} 万`
    return number.toFixed(0)
}

function amountText(value: number | null | undefined): string {
    if (value === null || value === undefined || !Number.isFinite(Number(value))) return '—'
    return `¥${volumeText(value)}`
}

function lastQuote(candles: KlineCandle[] | undefined): KlineCandle | null {
    if (!candles || candles.length === 0) return null
    return candles[candles.length - 1] ?? null
}

function prevQuote(candles: KlineCandle[] | undefined): KlineCandle | null {
    if (!candles || candles.length < 2) return null
    return candles[candles.length - 2] ?? null
}

function changePercent(candles: KlineCandle[] | undefined): number | null {
    const latest = lastQuote(candles)
    if (!latest) return null
    if (latest.change_percent !== null && latest.change_percent !== undefined) return latest.change_percent
    const prev = prevQuote(candles)
    if (!prev || !prev.close) return null
    return ((latest.close - prev.close) / prev.close) * 100
}

function SparkBars({ candles, up }: { candles: KlineCandle[] | undefined; up: boolean }) {
    const bars = (candles ?? []).slice(-8)
    if (bars.length === 0) return <span className="tiny muted">—</span>
    const lows = bars.map(bar => bar.low)
    const highs = bars.map(bar => bar.high)
    const min = Math.min(...lows)
    const max = Math.max(...highs)
    const span = max - min || 1
    return (
        <svg width={54} height={22} viewBox="0 0 54 22" preserveAspectRatio="none" className={up ? 'text-red-500' : 'text-emerald-500'}>
            {bars.map((bar, index) => {
                const height = Math.max(2, ((bar.high - bar.low) / span) * 18)
                const top = ((max - bar.high) / span) * 18
                return <rect key={bar.date} x={3 + index * 6} y={top} width={3} height={height} rx={1} fill="currentColor" />
            })}
        </svg>
    )
}

function rowQuote(
    item: Holding,
    candles: KlineCandle[] | undefined,
): { close: number | null; low: number | null; high: number | null; volume: number | null; amount: number | null } | null {
    const candle = lastQuote(candles)
    if (candle) {
        return {
            close: candle.close,
            low: candle.low,
            high: candle.high,
            volume: candle.volume ?? null,
            amount: candle.amount ?? null,
        }
    }
    const price = latestPrice(item)
    return price === null ? null : { close: price, low: null, high: null, volume: null, amount: null }
}

function rowChange(candles: KlineCandle[] | undefined): number | null {
    return changePercent(candles)
}

function rowRate(item: Holding): number | null {
    const value = pnlOf(item)
    const cost = asNumber(item.average_cost)
    const quantity = asNumber(item.current_position)
    if (value === null || cost === null || !quantity) return null
    return (value / (cost * quantity)) * 100
}

/** 刷新按钮的硬超时：请求悬挂时也要放开按钮，不能永久灰掉。 */
const REFRESH_TIMEOUT_MS = 15000

async function fetchPortfolio(signal?: AbortSignal): Promise<{ imported: ImportState; scheduled: JobsResponse }> {
    const [imported, scheduled] = await Promise.all([
        callFusionApi<ImportState>('/v1/portfolio/imports', { signal }),
        callFusionApi<JobsResponse>('/v1/fusion/portfolio/jobs', { signal }),
    ])
    return { imported, scheduled }
}

/** 超时由 AbortController 触发；浏览器与 node 的 fetch 都以 AbortError 拒绝。 */
function refreshFailureText(exc: unknown): string {
    const aborted = typeof exc === 'object' && exc !== null && (exc as { name?: unknown }).name === 'AbortError'
    if (aborted) return '刷新超时，可重试'
    return exc instanceof Error ? exc.message : '读取持仓失败'
}

function parseLines(text: string): Holding[] {
    const rows: Holding[] = []
    text
        .split('\n')
        .map((line) => line.trim())
        .filter(Boolean)
        .forEach((line) => {
            const cells = line.split(/[\s,，]+/)
            if (cells.length < 1) return
            rows.push({
                symbol: cells[0],
                name: cells[1] ?? cells[0],
                source: 'manual',
                current_position: cells[2] ? Number(cells[2]) : null,
                available_position: cells[2] ? Number(cells[2]) : null,
                average_cost: cells[3] ? Number(cells[3]) : null,
                market_value: cells[4] ? Number(cells[4]) : null,
                current_position_pct: null,
                last_imported_at: null,
            })
        })
    return rows
}

export default function Portfolio() {
    const [holdings, setHoldings] = useState<Holding[]>([])
    const [jobs, setJobs] = useState<PortfolioJob[]>([])
    const [summary, setSummary] = useState<JobsResponse['holdings']>({ count: 0, market_value: 0, symbols: [] })
    const [text, setText] = useState('')
    const [mode, setMode] = useState<ViewMode>('detail')
    const [cron, setCron] = useState('30 15 * * 1-5')
    const [note, setNote] = useState('')
    const [busy, setBusy] = useState(false)
    const [lastRefreshAt, setLastRefreshAt] = useState('')
    const [quotes, setQuotes] = useState<Record<string, KlineCandle[]>>({})
    const [modelRange, setModelRange] = useState<ModelRangeState>(EMPTY_MODEL_RANGE)
    const [savedAt, setSavedAt] = useState('')
    const fileRef = useRef<HTMLInputElement | null>(null)
    // 刷新轮次 + 最近一次已取数的标记：一轮刷新只放行一轮请求，判据见 shouldFetchRound。
    const roundRef = useRef(0)
    const fetchedRoundRef = useRef<RoundRecord | null>(null)
    // 刷新的调用序号与挂载标志：轮询和手动刷新可能并发，只让最后发起的那次落数据；
    // 卸载后不再 setState（请求最迟 15s 会被超时 abort）。
    const refreshSeqRef = useRef(0)
    const mountedRef = useRef(true)

    useEffect(() => {
        // StrictMode 会走 mount → cleanup → mount：每次 setup 都要重新置真。
        mountedRef.current = true
        return () => {
            mountedRef.current = false
        }
    }, [])

    const refresh = useCallback(async () => {
        const seq = refreshSeqRef.current + 1
        refreshSeqRef.current = seq
        const controller = new AbortController()
        const timer = setTimeout(() => controller.abort(), REFRESH_TIMEOUT_MS)
        try {
            const { imported, scheduled } = await fetchPortfolio(controller.signal)
            if (seq !== refreshSeqRef.current || !mountedRef.current) return
            roundRef.current += 1
            setHoldings(imported.positions ?? [])
            setJobs(scheduled.jobs ?? [])
            setSummary(scheduled.holdings)
            setCron(scheduled.jobs?.[0]?.schedule_cron ?? scheduled.default_cron)
            setSavedAt(stampText(imported.last_synced_at ?? imported.positions?.[0]?.last_imported_at))
            // 成功只更新「上次刷新」时刻，不写成功文案：刷新很频繁，任何 note 都会把保存/导入提示冲掉。
            setLastRefreshAt(new Date().toLocaleTimeString('zh-CN', { hour12: false }))
        } catch (exc) {
            if (seq === refreshSeqRef.current && mountedRef.current) setNote(refreshFailureText(exc))
        } finally {
            clearTimeout(timer)
        }
    }, [])

    useEffect(() => {
        let active = true
        // 挂载首取也占一个序号：随后发起的手动/轮询刷新会取代它，旧响应不再覆盖新数据。
        const seq = refreshSeqRef.current + 1
        refreshSeqRef.current = seq
        const run = async () => {
            try {
                const { imported, scheduled } = await fetchPortfolio()
                if (!active || seq !== refreshSeqRef.current) return
                roundRef.current += 1
                setHoldings(imported.positions ?? [])
                setJobs(scheduled.jobs ?? [])
                setSummary(scheduled.holdings)
                setCron(scheduled.jobs?.[0]?.schedule_cron ?? scheduled.default_cron)
                setSavedAt(stampText(imported.last_synced_at ?? imported.positions?.[0]?.last_imported_at))
                setNote('')
            } catch (exc) {
                if (active && seq === refreshSeqRef.current) {
                    setNote(exc instanceof Error ? exc.message : '读取持仓失败')
                }
            }
        }
        void run()
        return () => {
            active = false
        }
    }, [])

    // 行情与模型区间同一轮只取一次：两者共用一个 holdings 依赖、一个 active 取消标志，
    // 也没有第二份定时器 —— 60 秒轮询、「刷新」按钮、保存/清空持仓都走页面上那个入口。
    // 同一轮里 holdings 只是换了新数组（内容与轮次都没变）时，shouldFetchRound 会拦掉重复请求；
    // 只有显式刷新把轮次 +1，或者持仓内容真的变了，才发下一轮请求。
    useEffect(() => {
        const symbols = holdingSymbols(holdings)
        const mark: RoundMark = { signature: symbolsSignature(symbols), round: roundRef.current }
        if (!shouldFetchRound(fetchedRoundRef.current, mark)) return
        fetchedRoundRef.current = { mark, settled: false }
        if (symbols.length === 0) {
            // 没有持仓就没有区间可对照：清行情、列表落空态，连同上一轮的错误文案一起清掉——
            // 没有标的就没有可重试的对象，留着告警只会让空持仓的用户看到一条永远不会消失的失败提示。
            // 落状态仍只走 applyModelRange 那一处规则。
            fetchedRoundRef.current = { mark, settled: true }
            setQuotes({})
            setModelRange(current => applyModelRange(current, { kind: 'no-symbols' }))
            return
        }
        let active = true
        // 结果落地才记 settled：请求被取消（挂载重跑 / 卸载）时同一轮仍会重取。
        const settle = (next: ModelRangeState) => {
            fetchedRoundRef.current = { mark, settled: true }
            setModelRange(current => mergeModelRange(current, next))
        }
        const end = new Date()
        const start = new Date()
        start.setDate(start.getDate() - 20)
        void Promise.all(
            symbols.map(symbol =>
                api
                    .getKline(symbol, isoDay(start), isoDay(end))
                    .then(result => [symbol, result.candles ?? []] as const)
                    .catch(() => [symbol, []] as const),
            ),
        ).then(entries => {
            if (active) setQuotes(Object.fromEntries(entries))
        })
        void loadModelRange().then((next) => {
            if (active) settle(next)
        })
        return () => {
            active = false
        }
    }, [holdings])

    useEffect(() => {
        const timer = window.setInterval(() => {
            void refresh()
        }, 60000)
        return () => window.clearInterval(timer)
    }, [refresh])

    const totals = useMemo(() => {
        let marketValue = 0
        let pnl = 0
        let priced = 0
        holdings.forEach((item) => {
            marketValue += asNumber(item.market_value) ?? 0
            pnl += pnlOf(item) ?? 0
            if (latestPrice(item) !== null) priced += 1
        })
        return { marketValue, pnl, priced }
    }, [holdings])

    const saveHoldings = async () => {
        const parsed = parseLines(text)
        if (parsed.length === 0) {
            setNote('请先按「代码 名称 持仓数 成本价 市值」每行一条填写')
            return
        }
        setBusy(true)
        try {
            await callFusionApi('/v1/portfolio/imports', {
                method: 'POST',
                body: JSON.stringify({ positions: parsed, source: 'manual', auto_apply_scheduled: true }),
            })
            setText('')
            await refresh()
            setNote('持仓已保存')
        } catch (exc) {
            setNote(exc instanceof Error ? exc.message : '保存持仓失败')
        } finally {
            setBusy(false)
        }
    }

    const clearHoldings = async () => {
        setBusy(true)
        try {
            await callFusionApi('/v1/portfolio/imports', { method: 'DELETE' })
            await refresh()
            setNote('持仓已清空')
        } catch (exc) {
            setNote(exc instanceof Error ? exc.message : '清空持仓失败')
        } finally {
            setBusy(false)
        }
    }

    const uploadScreenshot = async (file: File) => {
        setBusy(true)
        try {
            const parsed = await api.parsePositionImage(file)
            const positions = parsed.positions ?? []
            if (positions.length === 0) {
                setNote('未从截图中识别到持仓，请换一张更清晰的持仓截图')
                return
            }
            setText(
                positions
                    .map(item =>
                        [item.symbol, item.name ?? '', item.current_position ?? '', item.average_cost ?? '', item.market_value ?? '']
                            .join(' ')
                            .trim(),
                    )
                    .join('\n'),
            )
            setNote(`已从截图识别 ${positions.length} 条持仓，核对后点「保存持仓」写入`)
        } catch (exc) {
            setNote(exc instanceof Error ? exc.message : '截图识别失败')
        } finally {
            setBusy(false)
        }
    }

    const createJob = async () => {
        setBusy(true)
        try {
            await callFusionApi('/v1/fusion/portfolio/jobs', {
                method: 'POST',
                body: JSON.stringify({ schedule_cron: cron, enabled: true }),
            })
            await refresh()
            setNote('定时分析任务已创建')
        } catch (exc) {
            setNote(exc instanceof Error ? exc.message : '创建任务失败')
        } finally {
            setBusy(false)
        }
    }

    const patchJob = async (job: PortfolioJob, payload: Record<string, unknown>) => {
        setBusy(true)
        try {
            await callFusionApi(`/v1/fusion/portfolio/jobs/${job.id}`, {
                method: 'PATCH',
                body: JSON.stringify(payload),
            })
            await refresh()
        } catch (exc) {
            setNote(exc instanceof Error ? exc.message : '修改任务失败')
        } finally {
            setBusy(false)
        }
    }

    const triggerJob = async (job: PortfolioJob) => {
        setBusy(true)
        try {
            const body = await callFusionApi<{ run: { total: number; status: string } }>(
                `/v1/fusion/portfolio/jobs/${job.id}/trigger`,
                { method: 'POST' },
            )
            await refresh()
            setNote(`已提交分析：${body.run.total} 只，状态 ${body.run.status}`)
        } catch (exc) {
            setNote(exc instanceof Error ? exc.message : '触发分析失败')
        } finally {
            setBusy(false)
        }
    }

    const activeJob = jobs[0] ?? null
    const lastTradeDate = useMemo(() => {
        const dates = Object.values(quotes)
            .map(candles => lastQuote(candles)?.date ?? '')
            .filter(Boolean)
            .sort()
        return dates.length > 0 ? dates[dates.length - 1] : '—'
    }, [quotes])

    return (
        <div className="space-y-4">
            <div className="flex flex-wrap items-start justify-between gap-3">
                <div>
                    <div className="page-head-title-row">
                        <h1 className="text-xl font-semibold text-[color:var(--text-primary)]">持仓跟踪</h1>
                        <InlineDisclaimer>免责声明：以上内容由模型基于公开数据、历史信息与预设规则自动生成，仅供研究参考，不构成任何投资建议、收益承诺或实际交易指令。</InlineDisclaimer>
                    </div>
                    <p className="mt-1 small muted">
                        导入持仓后自动补齐实时行情、区间表现与交易建议。
                    </p>
                </div>
                <div className="flex flex-wrap items-center gap-2">
                    <span className={SOFT}>自动刷新 60s</span>
                    <span className={SOFT}>上一交易日 {lastTradeDate}</span>
                    {lastRefreshAt ? <span className={SOFT}>上次刷新 {lastRefreshAt}</span> : null}
                    <button
                        className="btn btn-secondary btn-sm"
                        type="button"
                        disabled={busy}
                        onClick={() => {
                            setBusy(true)
                            void refresh().finally(() => {
                                if (mountedRef.current) setBusy(false)
                            })
                        }}
                    >
                        {busy ? <Loader2 size={14} className="animate-spin" /> : <RefreshCw size={14} />}
                        {busy ? ' 刷新中…' : ' 刷新'}
                    </button>
                </div>
            </div>

            {note ? <div className="card small text-[color:var(--text-primary)]">{note}</div> : null}

            <section className="card">
                <div className="card-head">
                    <h2 className="card-title">
                        <IconChip tone="cyan"><ClipboardList /></IconChip>
                        导入 / 管理持仓
                    </h2>
                    <span className={`${LABEL} min-w-0`}>支持手工录入与截图识别；每行一只股票，格式：代码 名称 持仓数 成本价 市值</span>
                    <Link className="flex items-center gap-1 small text-blue-600 hover:underline dark:text-blue-400 ml-auto" to="/monitor">
                        打开盯盘中心 <ArrowRight className="h-3.5 w-3.5" />
                    </Link>
                </div>
                <textarea
                    className="input w-full font-mono tiny"
                    rows={3}
                    value={text}
                    onChange={(ev) => setText(ev.target.value)}
                    placeholder={'例如：600519 贵州茅台 100 1800 180000'}
                />
                <div className="mt-3 flex flex-wrap items-center gap-2">
                    <button
                        className="btn btn-primary btn-sm"
                        type="button"
                        disabled={busy}
                        onClick={() => void saveHoldings()}
                    >
                        <CircleCheck size={14} /> 保存持仓
                    </button>
                    <button
                        className="btn btn-secondary btn-sm"
                        type="button"
                        disabled={busy}
                        onClick={() => fileRef.current?.click()}
                    >
                        <Upload size={14} /> 上传持仓截图
                    </button>
                    <input
                        ref={fileRef}
                        className="hidden"
                        type="file"
                        accept="image/*"
                        onChange={(ev) => {
                            const file = ev.target.files?.[0]
                            ev.target.value = ''
                            if (file) void uploadScreenshot(file)
                        }}
                    />
                    <button
                        className="btn btn-secondary btn-sm"
                        type="button"
                        disabled={busy}
                        onClick={() => void clearHoldings()}
                    >
                        <Trash size={14} /> 清空持仓
                    </button>
                    <span className={`${GAUGE} ml-auto`}>
                        已保存 {holdings.length} 条持仓{savedAt ? ` · ${savedAt}` : ''}
                    </span>
                </div>
            </section>

            <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-4">
                <div className="card">
                    <div className={LABEL}>持仓标的</div>
                    <div className="mt-2 text-xl font-semibold text-[color:var(--text-primary)]">{holdings.length} 只</div>
                    <div className={`${LABEL} mt-1`}>共 {holdings.length} 只标的</div>
                </div>
                <div className="card">
                    <div className={LABEL}>动态市值</div>
                    <div className="num mt-2 text-xl font-semibold text-[color:var(--text-primary)]">{yuan(totals.marketValue)}</div>
                    <div className={`${LABEL} mt-1`}>按导入市值汇总</div>
                </div>
                <div className="card">
                    <div className={LABEL}>浮动盈亏</div>
                    <div className={`num mt-2 text-xl font-semibold ${totals.pnl >= 0 ? 'text-red-600 dark:text-red-400' : 'text-emerald-600 dark:text-emerald-400'}`}>
                        {yuan(totals.pnl)}
                    </div>
                    <div className={`${LABEL} mt-1`}>
                        收益率 {totals.marketValue ? `${((totals.pnl / Math.max(totals.marketValue - totals.pnl, 1)) * 100).toFixed(2)}%` : '—'}
                    </div>
                </div>
                <div className="card">
                    <div className={LABEL}>价格覆盖</div>
                    <div className="mt-2 text-xl font-semibold text-[color:var(--text-primary)]">
                        {totals.priced} / {holdings.length}
                    </div>
                    <div className={`${LABEL} mt-1`}>按持仓市值 / 持仓数派生现价</div>
                </div>
            </div>

            {hasAnyModelRange(modelRange) ? (
                <section className="card">
                    <div className="card-head">
                        <h2 className="card-title">
                            <IconChip tone="violet"><Target /></IconChip>
                            模型区间对照
                            <span className="tiny font-normal muted">模型预测区间 vs 实盘走势，越界即时提示</span>
                        </h2>
                        <span className={LABEL}>现价对比最近一份报告的模型高低位</span>
                    </div>
                    <ModelRangeCompare items={modelRange.items} error={modelRange.error} />
                </section>
            ) : null}

            <section className="card">
                <div className="card-head">
                    <h2 className="card-title">
                        <IconChip tone={mode === 'detail' ? 'blue' : 'violet'}><Wallet /></IconChip>
                        我的持仓
                        <span className="tiny font-normal muted">
                            {mode === 'detail' ? '每只标的的行情、持仓表现、模型区间与交易建议' : '一屏看完全部标的'}
                        </span>
                    </h2>
                    <div className="flex items-center gap-1">
                        <button
                            className={`rounded-lg px-3 py-1 tiny ${mode === 'detail' ? 'bg-blue-600 text-white' : 'bg-[color:var(--slate-100)] text-[color:var(--slate-600)] dark:bg-[color:var(--slate-700)] dark:text-[color:var(--slate-300)]'}`}
                            type="button"
                            onClick={() => setMode('detail')}
                        >
                            详细版
                        </button>
                        <button
                            className={`rounded-lg px-3 py-1 tiny ${mode === 'compact' ? 'bg-blue-600 text-white' : 'bg-[color:var(--slate-100)] text-[color:var(--slate-600)] dark:bg-[color:var(--slate-700)] dark:text-[color:var(--slate-300)]'}`}
                            type="button"
                            onClick={() => setMode('compact')}
                        >
                            简洁版
                        </button>
                    </div>
                </div>

                {holdings.length === 0 ? (
                    <p className="mt-3 small muted">还没有导入持仓，按上面的格式粘贴后保存即可。</p>
                ) : mode === 'detail' ? (
                    <div className="mt-3 grid gap-3 lg:grid-cols-2">
                        {holdings.map((item) => {
                            const pnl = pnlOf(item)
                            const cost = asNumber(item.average_cost)
                            const rate = pnl !== null && cost && item.current_position ? (pnl / (cost * Number(item.current_position))) * 100 : null
                            const candles = quotes[item.symbol]
                            const quote = lastQuote(candles)
                            const previous = prevQuote(candles)
                            const change = changePercent(candles)
                            const prevClose = previous ? previous.close : null
                            const quantity = asNumber(item.current_position)
                            const staticValue = cost !== null && quantity !== null ? cost * quantity : null
                            return (
                                <div className="card" key={`${item.symbol}-${item.source}`}>
                                    <div className="card-head">
                                        <h3 className="card-title">
                                            {item.name} <span className="font-mono tiny muted">{item.symbol}</span>
                                        </h3>
                                        <span className="flex items-center gap-1">
                                            <Link className="btn btn-secondary btn-sm" to={`/trading?symbol=${encodeURIComponent(item.symbol)}&side=sell`}>
                                                卖出
                                            </Link>
                                            <Link className="btn btn-secondary btn-sm" to={`/analysis?symbol=${encodeURIComponent(item.symbol)}`}>
                                                发起分析
                                            </Link>
                                            <Link className="btn btn-secondary btn-sm" to={`/reports?symbol=${encodeURIComponent(item.symbol)}`}>
                                                查看报告
                                            </Link>
                                        </span>
                                    </div>
                                    <div className="mt-2 flex flex-wrap gap-1">
                                        <span className={SOFT}>持仓 {show(item.current_position, 0)}</span>
                                        <span className={SOFT}>可用 {show(item.available_position, 0)}</span>
                                        <span className={SOFT}>成本 {show(cost)}</span>
                                        <span className={SOFT}>仓位 {show(item.current_position_pct, 1)}%</span>
                                    </div>
                                    <div className="mt-2 flex items-center justify-between tiny muted">
                                        <span>实时价格</span>
                                        <span className="font-mono">更新时间 {quote?.date ?? '—'}</span>
                                    </div>
                                    <div className="mt-1 flex items-baseline gap-2">
                                        <span className="num text-2xl font-semibold text-[color:var(--text-primary)]">
                                            {quote ? show(quote.close) : '—'}
                                        </span>
                                        <span
                                            className={`num small font-semibold ${
                                                (change ?? 0) >= 0
                                                    ? 'text-red-600 dark:text-red-400'
                                                    : 'text-emerald-600 dark:text-emerald-400'
                                            }`}
                                        >
                                            {change === null ? '—' : `${change > 0 ? '+' : ''}${change.toFixed(2)}%`}
                                        </span>
                                    </div>
                                    <div className="mt-2 grid grid-cols-2 gap-x-4">
                                        <div>
                                            <div className={LINE}>
                                                <span className={LABEL}>今开</span>
                                                <span className="num">{quote ? show(quote.open) : '—'}</span>
                                            </div>
                                            <div className={LINE}>
                                                <span className={LABEL}>昨收</span>
                                                <span className="num">{show(prevClose)}</span>
                                            </div>
                                            <div className={LINE}>
                                                <span className={LABEL}>日高</span>
                                                <span className="num">{quote ? show(quote.high) : '—'}</span>
                                            </div>
                                        </div>
                                        <div>
                                            <div className={LINE}>
                                                <span className={LABEL}>日低</span>
                                                <span className="num">{quote ? show(quote.low) : '—'}</span>
                                            </div>
                                            <div className={LINE}>
                                                <span className={LABEL}>成交量</span>
                                                <span className="num">{volumeText(quote?.volume)}</span>
                                            </div>
                                            <div className={LINE}>
                                                <span className={LABEL}>成交额</span>
                                                <span className="num">{amountText(quote?.amount)}</span>
                                            </div>
                                        </div>
                                    </div>
                                    <div className="mt-2 flex items-center justify-between tiny muted">
                                        <span>持仓表现</span>
                                        <span className="font-mono">导入 {stampText(item.last_imported_at) || '—'}</span>
                                    </div>
                                    <div className="mt-1 grid grid-cols-2 gap-x-4">
                                        <div>
                                            <div className={LINE}>
                                                <span className={LABEL}>动态市值</span>
                                                <span className="num">{yuan(item.market_value)}</span>
                                            </div>
                                            <div className={LINE}>
                                                <span className={LABEL}>静态市值</span>
                                                <span className="num">{staticValue === null ? '—' : yuan(staticValue)}</span>
                                            </div>
                                            <div className={LINE}>
                                                <span className={LABEL}>浮动盈亏</span>
                                                <span
                                                    className={`num ${
                                                        (pnl ?? 0) >= 0
                                                            ? 'text-red-600 dark:text-red-400'
                                                            : 'text-emerald-600 dark:text-emerald-400'
                                                    }`}
                                                >
                                                    {yuan(pnl)}
                                                </span>
                                            </div>
                                        </div>
                                        <div>
                                            <div className={LINE}>
                                                <span className={LABEL}>收益率</span>
                                                <span className="num">{rate === null ? '—' : `${rate > 0 ? '+' : ''}${rate.toFixed(2)}%`}</span>
                                            </div>
                                            <div className={LINE}>
                                                <span className={LABEL}>价格源</span>
                                                <span className="tiny">{quote ? '行情主源' : '—'}</span>
                                            </div>
                                            <div className={LINE}>
                                                <span className={LABEL}>导入时间</span>
                                                <span className="font-mono tiny">{stampText(item.last_imported_at) || '—'}</span>
                                            </div>
                                        </div>
                                    </div>
                                    <div className="mt-2 flex items-center justify-between tiny muted">
                                        <span>模型分析</span>
                                        <span className="font-mono">生成 —</span>
                                    </div>
                                    <div className="mt-1 grid grid-cols-2 gap-x-4">
                                        <div className={LINE}>
                                            <span className={LABEL}>模型高位</span>
                                            <span className="num">—</span>
                                        </div>
                                        <div className={LINE}>
                                            <span className={LABEL}>模型低位</span>
                                            <span className="num">—</span>
                                        </div>
                                    </div>
                                    <div className="mt-2 tiny muted">交易员建议</div>
                                    <p className="mt-1 small text-[color:var(--text-primary)]">
                                        {quote
                                            ? '暂无分析结论，跑一次分析后在这里查看交易员建议。'
                                            : '暂无行情与建议，补齐行情后再看交易员建议。'}
                                    </p>
                                </div>
                            )
                        })}
                    </div>
                ) : (
                    <div className="mt-3 overflow-x-auto">
                        <table className="w-full small">
                            <thead>
                                <tr className="text-left tiny muted">
                                    <th className="py-2">标的</th>
                                    <th className="py-2">当日 K 线</th>
                                    <th className="py-2">最新价</th>
                                    <th className="py-2">涨跌幅</th>
                                    <th className="py-2">当日区间</th>
                                    <th className="py-2">持仓盈亏%</th>
                                    <th className="py-2">成交量 / 成交额</th>
                                    <th className="py-2 text-right">操作</th>
                                </tr>
                            </thead>
                            <tbody>
                                {holdings.map((item) => (
                                    <tr key={`row-${item.symbol}-${item.source}`} className="border-t border-[color:var(--slate-100)] dark:border-[color:var(--slate-700)]/60">
                                        <td className="py-2">
                                            {item.name} <span className="font-mono tiny muted">{item.symbol}</span>
                                        </td>
                                        <td className="py-2">
                                            <SparkBars candles={quotes[item.symbol]} up={(rowChange(quotes[item.symbol]) ?? 0) >= 0} />
                                        </td>
                                        <td className="num py-2">{show(rowQuote(item, quotes[item.symbol])?.close)}</td>
                                        <td
                                            className={`num py-2 ${
                                                (rowChange(quotes[item.symbol]) ?? 0) >= 0
                                                    ? 'text-red-600 dark:text-red-400'
                                                    : 'text-emerald-600 dark:text-emerald-400'
                                            }`}
                                        >
                                            {(() => {
                                                const value = rowChange(quotes[item.symbol])
                                                return value === null ? '—' : `${value > 0 ? '+' : ''}${value.toFixed(2)}%`
                                            })()}
                                        </td>
                                        <td className="py-2 font-mono tiny muted">
                                            {(() => {
                                                const candle = rowQuote(item, quotes[item.symbol])
                                                return candle ? `${show(candle.low)} ~ ${show(candle.high)}` : '—'
                                            })()}
                                        </td>
                                        <td className="num py-2">
                                            {(() => {
                                                const ratio = rowRate(item)
                                                return ratio === null ? '—' : `${ratio > 0 ? '+' : ''}${ratio.toFixed(2)}%`
                                            })()}
                                        </td>
                                        <td className="py-2 font-mono tiny muted">
                                            {(() => {
                                                const candle = rowQuote(item, quotes[item.symbol])
                                                return candle ? `${volumeText(candle.volume)} / ${amountText(candle.amount)}` : '—'
                                            })()}
                                        </td>
                                        <td className="py-2 text-right">
                                            <Link className="btn btn-secondary btn-sm" to={`/trading?symbol=${encodeURIComponent(item.symbol)}&side=sell`}>
                                                卖出
                                            </Link>
                                        </td>
                                    </tr>
                                ))}
                            </tbody>
                        </table>
                    </div>
                )}
            </section>

            <section className="card card-hover">
                <div className="card-head">
                    <h2 className="card-title">
                        <IconChip tone="emerald"><CalendarClock /></IconChip>
                        定时分析
                    </h2>
                    <span className={LABEL}>收盘后自动跑一遍全部持仓</span>
                </div>
                {activeJob ? (
                    <div className="mt-2">
                        <div className={LINE}>
                            <span className={LABEL}>启用状态</span>
                            <span className={activeJob.enabled ? 'badge-green' : SOFT}>{activeJob.enabled ? '已启用' : '已停用'}</span>
                        </div>
                        <div className={LINE}>
                            <span className={LABEL}>分析周期</span>
                            <span className="num font-mono tiny">{activeJob.schedule_cron}</span>
                        </div>
                        <div className={LINE}>
                            <span className={LABEL}>分析范围</span>
                            <span>全部持仓（{summary.count} 只）</span>
                        </div>
                        <div className={LINE}>
                            <span className={LABEL}>上次运行</span>
                            <span className="font-mono tiny">{activeJob.last_run_at ?? '—'} · {activeJob.last_status ?? '未运行'}</span>
                        </div>
                        {activeJob.last_message && (
                            <div className="tiny muted mt-8">{activeJob.last_message}</div>
                        )}
                        <div className={LINE}>
                            <span className={LABEL}>结果存放</span>
                            <span>
                                分析报告 › 批量分析记录{' '}
                                <Link className="tiny font-medium text-blue-600 hover:underline dark:text-blue-400" to="/reports">
                                    查看
                                </Link>
                            </span>
                        </div>
                        <div className="mt-3 flex flex-wrap items-center gap-2">
                            <button className="btn btn-secondary btn-sm" type="button" disabled={busy} onClick={() => void patchJob(activeJob, { enabled: !activeJob.enabled })}>
                                {activeJob.enabled ? '停用任务' : '启用任务'}
                            </button>
                            <input className="input w-40 tiny" value={cron} onChange={(ev) => setCron(ev.target.value)} />
                            <button className="btn btn-secondary btn-sm" type="button" disabled={busy} onClick={() => void patchJob(activeJob, { schedule_cron: cron })}>
                                修改周期
                            </button>
                            <button className="btn btn-primary btn-sm" type="button" disabled={busy} onClick={() => void triggerJob(activeJob)}>
                                立即分析一次
                            </button>
                        </div>
                    </div>
                ) : (
                    <div className="mt-2">
                        <p className="small muted">还没有定时分析任务；默认周期 {cron}，收盘后逐只跑一遍当前持仓。</p>
                        <div className="mt-3 flex flex-wrap items-center gap-2">
                            <input className="input w-40 tiny" value={cron} onChange={(ev) => setCron(ev.target.value)} />
                            <button className="btn btn-primary btn-sm" type="button" disabled={busy} onClick={() => void createJob()}>
                                创建任务
                            </button>
                        </div>
                    </div>
                )}
            </section>

        </div>
    )
}

/** 现价与模型高低位各取一次：预警与偏差共用同一份取数，不再各转一遍。 */
function modelRangeNumbers(item: TrackingBoardItem): { live: number | null; low: number | null; high: number | null } {
    return {
        live: asNumber(item.live_price),
        low: asNumber(item.analysis?.low_price),
        high: asNumber(item.analysis?.high_price),
    }
}

/**
 * 有没有可对照的模型区间：high 与 low 都取不到数的标的没有区间可言，整行不渲染。
 * 只有一侧为空时仍有区间，按原口径展示（缺的那一侧写 --），不在这里扩判据。
 */
export function hasModelRange(item: TrackingBoardItem): boolean {
    const { low, high } = modelRangeNumbers(item)
    return low !== null || high !== null
}

/** 整卡显隐：有错误必须给出错误块；否则至少一条标的带区间才渲染这张卡。 */
export function hasAnyModelRange(state: ModelRangeState): boolean {
    return state.error !== '' || state.items.some(hasModelRange)
}

/** 「模型区间对照」的预警判据：阈值语义沿用看板原实现，不得改口径。 */
function modelRangeAlert(item: TrackingBoardItem): { tone: 'danger' | 'warning'; message: string } | null {
    const { live, low, high } = modelRangeNumbers(item)
    if (live === null) return null
    if (low !== null && live < low) return { tone: 'danger', message: '预警：已跌破模型低位' }
    if (high !== null && live > high) return { tone: 'warning', message: '预警：已突破模型高位' }
    return null
}

/** 现价相对模型区间的偏离：区间内写「在区间内」，越界写相对被击穿那一侧边界的百分比。 */
function modelRangeDeviation(item: TrackingBoardItem): string {
    const { live, low, high } = modelRangeNumbers(item)
    if (live === null || low === null || high === null) return '--'
    if (live < low) return low === 0 ? '--' : `${(((live - low) / low) * 100).toFixed(2)}%`
    if (live > high) return high === 0 ? '--' : `+${(((live - high) / high) * 100).toFixed(2)}%`
    return '在区间内'
}

/** 区间来源标注：昨日报告与最近报告分开写，避免把上一交易日的高低位当成今天的。 */
function modelRangeSource(analysis: TrackingBoardItem['analysis']): string {
    if (!analysis) return '暂无模型区间'
    if (analysis.is_previous_trade_day) return '昨日报告高低位'
    return `最近报告高低位 · ${analysis.trade_date || '--'}`
}

/** 区间相关数值的空值写法：卡片统一用 --，不编造 0。 */
function modelRangeText(value: number | null | undefined): string {
    const number = asNumber(value)
    return number === null ? '--' : number.toFixed(2)
}

/**
 * 模型区间对照：模型预测区间 vs 实盘走势 + 越界预警。
 * 只吃 api.getDashboardTrackingBoard() 的 items，不引新依赖，也不新增样式文件。
 */
export function ModelRangeCompare({ items, error = '' }: { items: TrackingBoardItem[]; error?: string }) {
    // 没有区间的标的不进表格：high 与 low 都取不到数的行连「--」也不出现。
    const rows = items.filter(hasModelRange)
    // 全部标的都没有区间且没有错误：整卡不渲染（标题由调用处的 hasAnyModelRange 一并收掉），不给空表。
    if (!error && rows.length === 0) return null
    return (
        <div className="mt-3">
            {error ? (
                <div
                    role="alert"
                    data-range-state="error"
                    className="rounded-2xl border border-rose-200 bg-rose-50 px-4 py-3 small text-rose-600 dark:border-rose-900/50 dark:bg-rose-950/30 dark:text-rose-300"
                >
                    模型区间数据读取失败：{error}（可点右上角「刷新」重试）
                </div>
            ) : null}
            {rows.length === 0 ? null : (
                <div className="table-scroll">
                    <table className="table">
                        <thead>
                            <tr>
                                <th>标的</th>
                                <th>现价</th>
                                <th>当日高低</th>
                                <th>模型高低</th>
                                <th>偏差</th>
                                <th>预警</th>
                                <th>报告</th>
                            </tr>
                        </thead>
                        <tbody>
                            {rows.map((item) => {
                                const analysis = item.analysis ?? null
                                const alert = modelRangeAlert(item)
                                return (
                                    <tr key={item.symbol}>
                                        <td>
                                            <div className="font-medium">{item.name || '--'}</div>
                                            <div className="tiny muted font-mono">{item.symbol}</div>
                                        </td>
                                        <td className="num">{modelRangeText(item.live_price)}</td>
                                        <td className="num font-mono tiny muted">
                                            {modelRangeText(item.day_low)} ~ {modelRangeText(item.day_high)}
                                        </td>
                                        <td>
                                            <div className="num">
                                                {modelRangeText(analysis?.low_price)} ~ {modelRangeText(analysis?.high_price)}
                                            </div>
                                            <div className="tiny muted">{modelRangeSource(analysis)}</div>
                                        </td>
                                        <td className="num">{modelRangeDeviation(item)}</td>
                                        <td>
                                            {alert ? (
                                                <Badge tone={alert.tone === 'danger' ? 'rose' : 'amber'}>{alert.message}</Badge>
                                            ) : null}
                                        </td>
                                        <td>
                                            {analysis?.report_id ? (
                                                <Link
                                                    className="tiny font-medium text-blue-600 hover:underline dark:text-blue-400"
                                                    to={`/reports?report=${encodeURIComponent(analysis.report_id)}`}
                                                >
                                                    查看报告
                                                </Link>
                                            ) : (
                                                <span className="tiny muted">--</span>
                                            )}
                                        </td>
                                    </tr>
                                )
                            })}
                        </tbody>
                    </table>
                </div>
            )}
        </div>
    )
}
