import { apiStatus } from '@/services/fusionApi'

export type BatchSymbolState = {
    symbol: string | null
    status: string
    error?: string | null
}

export type BatchJobSnapshot = {
    batch_job_id: string
    status: string
    total: number
    done: number
    success: number
    failed: number
    error: string | null
    result: Record<string, unknown> | null
    symbols: BatchSymbolState[]
}

export const BATCH_POLL_INTERVAL_MS = 3000

export const BATCH_EXPIRED_NOTICE = '该批次已过期或不可查询'
// 轮询失败（网络抖动 / 5xx）时卡片上的同一句：错误语义与弹窗一致，轮询继续重试。
export const BATCH_POLL_ERROR_NOTICE = '状态获取失败，重试中'

/**
 * 发起批量分析后要跨页记住的那一批：只存批号与提交时的总数，
 * 控制台首卡据此轮询；批次进入终态后清掉，刷新页面就不再显示旧读数。
 */
export type ActiveBatchJob = { id: string; total: number }

export const ACTIVE_BATCH_JOB_KEY = 'ta-active-batch-job'

/** 隐私模式下 localStorage 可能直接抛：读不到就当没有批次，不影响批量分析本身。 */
function activeBatchStorage(): Storage | null {
    try {
        return typeof localStorage === 'undefined' ? null : localStorage
    } catch {
        return null
    }
}

/** 读回持久化的批次；损坏、缺字段、类型不对都按「没有批次」处理，不猜一个假批号去查。 */
export function readActiveBatchJob(): ActiveBatchJob | null {
    const storage = activeBatchStorage()
    if (!storage) return null
    try {
        const raw = storage.getItem(ACTIVE_BATCH_JOB_KEY)
        if (!raw) return null
        const parsed: unknown = JSON.parse(raw)
        if (!parsed || typeof parsed !== 'object') return null
        const { id, total } = parsed as { id?: unknown; total?: unknown }
        if (typeof id !== 'string' || id === '') return null
        if (typeof total !== 'number' || !Number.isFinite(total) || total < 0) return null
        return { id, total: Math.floor(total) }
    } catch {
        return null
    }
}

/** 传 `null` 清除。写不进去（隐私模式）时只影响跨页记忆，不打断提交结果。 */
export function writeActiveBatchJob(job: ActiveBatchJob | null): void {
    const storage = activeBatchStorage()
    if (!storage) return
    try {
        if (job === null) storage.removeItem(ACTIVE_BATCH_JOB_KEY)
        else storage.setItem(ACTIVE_BATCH_JOB_KEY, JSON.stringify({ id: job.id, total: job.total }))
    } catch {
        // 本次会话仍按内存里的状态展示
    }
}
// 用户在本账号关掉批量分析后，同一批号的查询恒回 403：这一批再也查不回来，
// 收尾口径与「批次被 TTL 清掉」同类，只是要告诉用户是这个功能被关了。
export const BATCH_DISABLED_NOTICE = '该功能已在本账号关闭'
// 运营层没上线这个模块（后端原文形如「融合模块未启用（FUSION_ENABLE_BATCH=false）」）：
// 这是「运营没上线」，不是「你自己关了」，措辞必须落到运营端。
export const BATCH_OPERATOR_OFF_NOTICE = '运营端未开启该功能'
// 令牌失效（过期 / 后端重启后配置回读被拒）：要引导重新登录，不能说成功能被关。
export const BATCH_AUTH_NOTICE = '登录状态已失效，请重新登录'
// 订阅到期闸（全局依赖）对到期用户返回 403，detail 是机器码 ``subscription_expired``。
// ``/v1/fusion/batch`` 属 analysis 能力，默认就在到期禁用清单里 —— 这是「该续费了」，
// 既不是运营没上线，也不是用户自己关了，措辞必须落到续费。
export const BATCH_SUBSCRIPTION_NOTICE = '订阅已到期，续费后可继续查询'
// 连机器码都认不出来时的中性口径：不指向运营端，也不指向本账号，只说这一次查不到。
export const BATCH_UNKNOWN_NOTICE = '暂时取不到这一批的进度，关闭窗口后可重新查询'

/**
 * 轮询的终态：作业已被清掉（404），以及 403 的四类来源 —— 运营层没上线（operator-off）、
 * 本账号自己关了（disabled）、令牌失效（auth）、订阅到期（subscription）；
 * 认不出是哪一类时落 unknown：中性文案照常交出，但它**不构成停轮询的理由**（见 startBatchPolling）。
 */
export type BatchTerminalKind =
    | 'expired'
    | 'operator-off'
    | 'disabled'
    | 'auth'
    | 'subscription'
    | 'unknown'

/** 单条终态的全部上屏文案：徽标、正文提示、页脚三处共用一份，避免半句改、半句忘。 */
const TERMINAL_COPY: Record<BatchTerminalKind, { badge: string; notice: string; footer: string }> = {
    expired: {
        badge: '已过期',
        notice: BATCH_EXPIRED_NOTICE,
        footer: '服务端已不再保留这一批的进度，关闭窗口即可。',
    },
    'operator-off': {
        badge: '未开启',
        notice: BATCH_OPERATOR_OFF_NOTICE,
        footer: '该功能在运营端尚未开启，开启后才能继续查询这一批。',
    },
    disabled: {
        badge: '已关闭',
        notice: BATCH_DISABLED_NOTICE,
        footer: '本账号的批量分析已关闭，这一批不会再更新。',
    },
    auth: {
        badge: '需登录',
        notice: BATCH_AUTH_NOTICE,
        footer: '登录状态失效后进度查询会被拒绝，重新登录后可再打开这一批查看结果。',
    },
    subscription: {
        badge: '需续费',
        notice: BATCH_SUBSCRIPTION_NOTICE,
        footer: '订阅到期后这些功能只读，续费后可继续查看这一批。',
    },
    unknown: {
        badge: '暂不可查',
        notice: BATCH_UNKNOWN_NOTICE,
        footer: '原因未知，关闭窗口后可重新提交这一批。',
    },
}

export function batchTerminalCopy(kind: BatchTerminalKind) {
    return TERMINAL_COPY[kind]
}

// 403 三种来源的判定词：都在服务端拒绝原文里，前端只认这些词，不复述一套自己的原因。
// 一句都没命中就是「分不清」，交给中性口径 —— 不许当成「你自己关了」。
const DISABLED_HINTS = ['已在本账号关闭', '本账号关闭']
// 运营层关闭只认服务端真实会发的那两句，且要连上下文一起认：
//   ① deps.py 的运营层闸 —— `融合模块未启用（FUSION_ENABLE_BATCH=false）`，带具体配置键；
//   ② prefs.py 的运营策略口径 —— `运营端未开启该功能，用户层无法自行打开`。
// `未开启` / `未启用` 这两个词本身太泛，不许单独当判据：`凭据回显未开启（FUSION_CREDENTIAL_ECHO=false）`、
// `实采开关未开启` 同样以它收尾，却与功能开关无关。判成 operator-off 就是终态，
// 用户会看到一句「运营端没给你开」的错死因，而真实原因在别处。
const OPERATOR_OFF_PATTERNS: readonly RegExp[] = [
    /融合模块未启用[（(]\s*[A-Z][A-Z0-9_]*\s*=\s*false\s*[）)]/,
    /运营端未开启该功能/,
]
const AUTH_HINTS = ['登录', '认证', '身份验证', '令牌', 'token', 'unauthorized', 'not authenticated']
// 订阅闸给的是机器码而不是人话，整串比对，不做子串猜测。
const SUBSCRIPTION_HINTS = ['subscription_expired']

function hasHint(text: string, hints: readonly string[]): boolean {
    const lower = text.toLowerCase()
    return hints.some(hint => lower.includes(hint.toLowerCase()))
}

/** 带上下文的匹配：只认那几句原文的完整形态，不复用泛词兜。 */
function hasOperatorOffShape(text: string): boolean {
    return OPERATOR_OFF_PATTERNS.some(pattern => pattern.test(text))
}

/**
 * 403 按服务端原文分流：运营层没上线 / 本账号关了 / 令牌失效 / 订阅到期。
 * 判定顺序固定为先认「本账号关闭」——它是最具体的一句，被别的词罩住就会认错归属。
 */
export function batchForbiddenKind(detail: string): BatchTerminalKind {
    const text = detail.trim()
    if (!text) return 'unknown'
    if (hasHint(text, DISABLED_HINTS)) return 'disabled'
    if (hasOperatorOffShape(text)) return 'operator-off'
    if (hasHint(text, AUTH_HINTS)) return 'auth'
    if (hasHint(text, SUBSCRIPTION_HINTS)) return 'subscription'
    return 'unknown'
}

/**
 * 这一次失败归到哪一类：404 与 401、403 都在这里分流，非终态失败返回 null。
 * 注意 unknown **不是**终态：一次说不清原因的拒绝，不构成「别再问了」的理由，轮询会继续重查。
 * 403 的收尾文案按来源分几句，401 是同一族里的令牌失效（服务端对过期令牌也用这个码）。
 */
export function batchTerminalKind(error: unknown): BatchTerminalKind | null {
    const status = apiStatus(error)
    if (status === 404) return 'expired'
    if (status === 403) return batchForbiddenKind(error instanceof Error ? error.message : '')
    if (status === 401) return 'auth'
    return null
}

/** 开关由开变关时，已开着的批次弹窗必须收起：它的下一次请求只会拿到 403。 */
export function batchShouldCloseOnSwitchOff(batchOn: boolean, batchJobId: string | null): boolean {
    return !batchOn && batchJobId !== null
}

export function isBatchTerminal(status: string): boolean {
    return status === 'completed' || status === 'failed'
}

/**
 * 快照已拿到终态（完成 / 失败）：这一批的真实结果就在手上。
 *
 * 收口与渲染必须用同一个判据 —— 渲染路径（resolveBatchReadings）靠它把轮询终态压成 null，
 * 收口路径（弹窗的 onTerminal）靠它决定要不要通知页面收起弹窗。两处各写一套，就会出现
 * 「上面写成功 N 只、页面却被要求收弹窗」这种自相矛盾的画面。
 */
export function batchSnapshotFinished(snapshot: BatchJobSnapshot | null): boolean {
    return snapshot !== null && isBatchTerminal(snapshot.status)
}

export interface BatchPolling {
    stop: () => void
    running: () => boolean
}

export interface BatchPollingOptions {
    fetchSnapshot: () => Promise<BatchJobSnapshot>
    onSnapshot: (snapshot: BatchJobSnapshot) => void
    onError: (error: unknown) => void
    onTerminal?: (kind: BatchTerminalKind, error: unknown) => void
    intervalMs?: number
}

/**
 * 轮询用单条 setTimeout 链而不是 setInterval：上一轮拿到响应才排下一轮，
 * 请求慢的时候不会叠出一串并发请求；stop 之后连正在排的那一次也一起清掉。
 */
export function startBatchPolling(options: BatchPollingOptions): BatchPolling {
    const intervalMs = options.intervalMs ?? BATCH_POLL_INTERVAL_MS
    let timer: ReturnType<typeof setTimeout> | null = null
    let stopped = false

    const stop = () => {
        stopped = true
        if (timer !== null) {
            clearTimeout(timer)
            timer = null
        }
    }

    const schedule = () => {
        if (stopped) return
        timer = setTimeout(() => {
            void tick()
        }, intervalMs)
    }

    const tick = async () => {
        timer = null
        if (stopped) return
        try {
            const snapshot = await options.fetchSnapshot()
            if (stopped) return
            options.onSnapshot(snapshot)
            // 任务已结束时不再排下一轮，弹窗留在终态读数上
            if (isBatchTerminal(snapshot.status)) return
            schedule()
        } catch (error) {
            if (stopped) return
            // 终态：404 是作业已被 TTL 清掉；403 是运营层没上线 / 本账号关了 / 令牌失效 / 订阅到期之一。
            // 这几种再试都不会变好，再排下一轮只会永远显示「重试中」，各自的原因由收尾文案说清。
            // 分不清归属的 403（unknown）不算在内：原因没说清，就还得接着问。
            const terminal = batchTerminalKind(error)
            if (terminal === 'unknown') {
                // 分不清是哪一类：中性文案照常交给弹窗，但**不停轮询** —— 说不清原因的这一次拒绝
                // 不构成「别再问了」的理由；猜成任何一方都会给用户一句错的死因。
                options.onTerminal?.('unknown', error)
                schedule()
                return
            }
            if (terminal !== null) {
                stop()
                options.onTerminal?.(terminal, error)
                return
            }
            // 网络抖动与 5xx 属自愈型失败，继续按间隔重试；不设次数上限——3 秒间隔本身限流，
            // 弹窗可随时关闭即停；恒定的 404 / 401 与分得清来源的 403 已由上面的终态分支收敛，不会走到这里
            options.onError(error)
            schedule()
        }
    }

    schedule()
    return { stop, running: () => !stopped }
}
