/**
 * SessionWindowField · 盯盘交易时段（多段增删 + 上下排序 + 三档预置）
 *
 * 写回格式固定为 ``HHMM-HHMM[,HHMM-HHMM]``：四位时分、英文逗号、不带冒号。
 * 这一段值同时被三处读走：配置校验（fusion/config/validate.py）、平台任务的时段解析
 * （admin/task_registry.py 只认四位纯数字）、盯盘判定（fusion/monitor/tick.py）。
 * 平台任务的解析器遇到冒号会直接抛错，让整批任务保存失败，所以「归一」只能发生在写入之前。
 *
 * 段序即生效顺序：上下排序只挪位置，不重排内容，也不去重、不合并。
 *
 * 语法合法性由本组件自己守着，且必须把结果告诉父组件（``onValidityChange``）：
 * 非法草稿只留在本组件的行里，父组件的 ``value`` 还是最后一个合法值 ——
 * 不上抛的话，界面上挂着红字、保存按钮却照旧可点，点下去只会得到「没有需要保存的修改」。
 *
 * 校验口径与后端 ``fusion/config/validate.py`` 的 ``_session_problem`` 逐条对齐，只有三条：
 * 能解析成四位时分、时分落在 0000-2359、起早于止。前端**不比后端严**：硬拦会造成
 * 「后端存得进去、页面上改不了」，用户被锁死在自己改不回来的值上。
 */
import { useEffect, useRef, useState } from 'react'

/**
 * 一段时段，两端都是四位时分（``0915`` / ``1500``）。
 * ``id`` 只给界面协调用（上移 / 下移 / 删除靠它认行，不靠下标）：格式与校验这两个纯函数不读它。
 */
export type SessionWindow = { start: string; end: string; id?: string }

/** 新增一段时的默认时分：出厂窗口的首段（集合竞价 09:15 到上午收盘 11:30）。 */
const MORNING_OPEN = '0915'
const MORNING_CLOSE = '1130'

/** 界面上的时间选择器给的是 ``09:15``，也容忍人手写 ``0915`` 或 ``9:15``。 */
const PIECE = /^(\d{1,2}):?(\d{2})\s*[-~]\s*(\d{1,2}):?(\d{2})$/

/** 段 id 的分配只有一处：解析库值与新增段时各领一个，之后随行对象一起被挪动。 */
let rowSeq = 0

function newRowId(): string {
    rowSeq += 1
    return `w${rowSeq}`
}

/**
 * 三档预置。第一档就是库里现值，也就是含集合竞价的出厂窗口。
 * 第三档是「开盘后盯到收盘」：单段跨午休是合法配置（午休不发信号而已，见 ``windowProblem``），
 * 所以不用拆成上午 + 下午两段。
 */
export const SESSION_PRESETS: Array<{ label: string; text: string }> = [
    { label: '含集合竞价 09:15-11:30 / 13:00-15:00', text: '0915-1130,1300-1500' },
    { label: '开盘后 09:30-11:30 / 13:00-15:00', text: '0930-1130,1300-1500' },
    { label: '开盘后盯到收盘 09:30-15:00', text: '0930-1500' },
]

/**
 * 四位时分：``09:15`` → ``0915``。
 * 有的浏览器 ``type="time"`` 会连秒一起回（``09:15:30``）：秒照截，前四位照收。
 * 整段丢掉等于把用户刚选好的时刻清空，只剩一句「起止时刻都要选到分钟」—— 宁可截断也不要丢。
 * 认不出（不足四位、不是时分形状）才给空串，交给校验去说清楚。
 */
export function writeClock(text: string): string {
    const raw = String(text ?? '')
    const withColon = /^\s*(\d{1,2}):(\d{2})(?::\d{2}(?:\.\d+)?)?\s*$/.exec(raw)
    if (withColon) return `${withColon[1].padStart(2, '0')}${withColon[2]}`
    const digits = raw.replace(/\D/g, '')
    if (digits.length === 4) return digits
    // 不带冒号的 HHMMSS：同样只取前四位
    if (digits.length === 6) return digits.slice(0, 4)
    return ''
}

/** 四位时分反过来上屏：``0915`` → ``09:15``；不是四位就给空串，时间框显示为未选。 */
export function readClock(stamp: string): string {
    return validClock(stamp) ? `${stamp.slice(0, 2)}:${stamp.slice(2)}` : ''
}

/** 四位纯数字：只判形状，不判时分范围。 */
function isClockShape(stamp: string): boolean {
    return /^\d{4}$/.test(stamp)
}

/** 四位时分且落在 0000-2359 之内：上屏与判定共用这一条。 */
function validClock(stamp: string): boolean {
    if (!isClockShape(stamp)) return false
    return Number(stamp.slice(0, 2)) <= 23 && Number(stamp.slice(2)) <= 59
}

/** 库里的串读成行：中文逗号 / 分号当逗号用，认不出的那一段原样留成空行让人重选；每段当场领一个 id。 */
export function parseSessionText(raw: string): SessionWindow[] {
    const text = String(raw ?? '').replace(/[，；;]/g, ',').trim()
    if (!text) return []
    return text.split(',').map((chunk) => {
        const matched = PIECE.exec(chunk.trim())
        if (!matched) return { id: newRowId(), start: '', end: '' }
        return {
            id: newRowId(),
            start: `${matched[1].padStart(2, '0')}${matched[2]}`,
            end: `${matched[3].padStart(2, '0')}${matched[4]}`,
        }
    })
}

/** 行写成库里的串：不排序、不去重，顺序就是运营排的顺序。 */
export function formatSessionText(rows: SessionWindow[]): string {
    return rows.map((row) => `${row.start}-${row.end}`).join(',')
}

/**
 * 单行的判定，返回一句中文原因（空串 = 这一段可以用）。
 * 口径与后端 ``fusion/config/validate.py`` 的 ``_session_problem`` 逐条对齐，只有三条：
 * 能解析成四位时分、时分落在 0000-2359、起早于止。**不额外限制交易时段范围**。
 *
 * 不许再拿「必须整段落在上午或下午」或「整段落在 09:15-15:00 之内」去拦：
 * 后端只认上面三条，`1000-1600`、`0900-1130`、`1130-1300` 都是它照收的值。
 * 前端更严就是「后端存得进去、页面上改不了」—— 用户被锁死在自己改不回来的值上，连别的字段都存不了。
 * 业务合理性靠三档预置按钮引导，不靠硬拦。
 */
function windowProblem(row: SessionWindow): string {
    if (!isClockShape(row.start) || !isClockShape(row.end)) return '起止时刻都要选到分钟'
    for (const stamp of [row.start, row.end]) {
        if (!validClock(stamp)) {
            return `时分必须在 00:00-23:59 之间：${stamp.slice(0, 2)}:${stamp.slice(2)}`
        }
    }
    if (row.start >= row.end) return '结束必须晚于开始，时段不许跨天'
    return ''
}

/** 整份时段的判定：返回第一段的问题原文，全过才给空串。 */
export function sessionWindowProblem(rows: SessionWindow[]): string {
    if (!rows.length) return '至少要有一段交易时段'
    for (const [index, row] of rows.entries()) {
        const problem = windowProblem(row)
        if (problem) return `第 ${index + 1} 段：${problem}`
    }
    return ''
}

/** 编排动作都走纯函数：组件只负责把结果写进状态，判定与序列化一处不散。 */
export function addWindow(rows: SessionWindow[]): SessionWindow[] {
    return [...rows, { id: newRowId(), start: MORNING_OPEN, end: MORNING_CLOSE }]
}

export function removeWindow(rows: SessionWindow[], index: number): SessionWindow[] {
    return rows.filter((_, at) => at !== index)
}

/** 上下挪一段；到边界就原样返回，不做环回。 */
export function moveWindow(rows: SessionWindow[], index: number, delta: number): SessionWindow[] {
    const to = index + delta
    if (index < 0 || index >= rows.length || to < 0 || to >= rows.length) return rows
    const next = [...rows]
    const [moved] = next.splice(index, 1)
    next.splice(to, 0, moved)
    return next
}

/** 改一段：整行展开保留 id，行挪了位置也还是同一行。 */
export function replaceWindow(rows: SessionWindow[], index: number, patch: Partial<SessionWindow>): SessionWindow[] {
    return rows.map((row, at) => (at === index ? { ...row, ...patch } : row))
}

/**
 * 提交前的最后一道：合法才给写回串，不合法给 ``error`` 且 ``text`` 为空。
 * 调用方拿空 ``text`` 时不许写草稿 —— 带病写下去就是库里存着界面上看不出来的坏值。
 * 但「不写草稿」不等于「不上报」：非法这件事必须由下面的 ``onValidityChange`` 说出去。
 */
export function commitWindows(rows: SessionWindow[]): { text: string; error: string } {
    const error = sessionWindowProblem(rows)
    return { text: error ? '' : formatSessionText(rows), error }
}

export interface SessionWindowFieldProps {
    /** 库里 / 草稿里的现值，``HHMM-HHMM[,HHMM-HHMM]`` */
    value: string
    /** 只接收合法串：写回格式由本组件保证，调用方不再二次拼装 */
    onChange: (value: string) => void
    /**
     * 当前草稿是否合法，行状态一变就报一次（含挂载那一次）。
     * 父组件据此禁用保存按钮 / 上屏「有未通过的修改」：非法草稿不许成为父组件看不见的暗状态。
     */
    onValidityChange?: (valid: boolean) => void
    disabled?: boolean
}

export default function SessionWindowField({
    value,
    onChange,
    onValidityChange,
    disabled = false,
}: SessionWindowFieldProps) {
    const [rows, setRows] = useState<SessionWindow[]>(() => parseSessionText(value))
    // 校验结果每次渲染现算：行是本组件唯一的真源，不再另存一份会跑偏的状态
    const error = sessionWindowProblem(rows)

    // 外部换了值（重置草稿、重新读配置）才重铺，而且只在 effect 里写状态。
    // 判据不是「value 变没变」，而是「本地草稿与 value 还一不一致」：库里留着带空段的非法遗留值、
    // 用户又删掉过那一行时，父级重新下发的串可能与上一轮逐字相同 —— 只比 value 会放过这处残留，
    // 界面停在用户删过的行上，父级手里却是另一份值。
    // 比的是归一后的串（``formatSessionText``），不比行对象引用：``id`` 只给界面认行，不参与语义。
    // 依赖数组仍是 ``[value]``：value 没变这条 effect 根本不跑，所以「草稿已分叉」要等外部值
    // 重新下发才重铺 —— 正在编辑、外部值没变的人不会被打回去。
    const rowsRef = useRef<SessionWindow[]>(rows)
    useEffect(() => {
        if (formatSessionText(rowsRef.current) === value) return
        const seeded = parseSessionText(value)
        setRows(seeded)
        rowsRef.current = seeded
    }, [value])

    // 父组件把回调写成内联箭头函数（``(valid) => onValidity(item.key, valid)``）时，引用每轮渲染都变；
    // 直接把它写进下面那条上报 effect 的依赖，effect 就会跟着父渲染重跑，上报又引起父渲染。
    // 所以回调先落进 ref（这个 effect 只赋值，不产生任何外部动作），上报只认 error。
    const reportValidity = useRef(onValidityChange)
    useEffect(() => {
        reportValidity.current = onValidityChange
    }, [onValidityChange])

    // 合法性上抛：渲染期一个状态都不写，父组件的禁用态统一由这一条决定
    useEffect(() => {
        reportValidity.current?.(error === '')
    }, [error])

    const apply = (next: SessionWindow[]) => {
        setRows(next)
        // 与 state 同步写 ref：重铺 effect 读的是最新草稿，不读上一轮的 rows 闭包
        rowsRef.current = next
        const result = commitWindows(next)
        if (!result.error) onChange(result.text)
    }

    return (
        <div className="stack">
            <div className="row-between">
                <span className="tiny muted">北京时间 · 段序即生效顺序</span>
                <span className="tiny muted">支持多段</span>
            </div>
            <div className="stack mt-8">
                {rows.map((row, index) => (
                    <div key={row.id} className="input-row">
                        <span className="tiny muted">{index + 1}</span>
                        <input
                            className="input"
                            type="time"
                            aria-label={`第 ${index + 1} 段开始时间`}
                            value={readClock(row.start)}
                            disabled={disabled}
                            onChange={(event) => apply(replaceWindow(rows, index, { start: writeClock(event.target.value) }))}
                        />
                        <span className="muted">至</span>
                        <input
                            className="input"
                            type="time"
                            aria-label={`第 ${index + 1} 段结束时间`}
                            value={readClock(row.end)}
                            disabled={disabled}
                            onChange={(event) => apply(replaceWindow(rows, index, { end: writeClock(event.target.value) }))}
                        />
                        <button
                            className="btn btn-ghost btn-sm"
                            type="button"
                            aria-label={`上移第 ${index + 1} 段`}
                            disabled={disabled || index === 0}
                            onClick={() => apply(moveWindow(rows, index, -1))}
                        >
                            上移
                        </button>
                        <button
                            className="btn btn-ghost btn-sm"
                            type="button"
                            aria-label={`下移第 ${index + 1} 段`}
                            disabled={disabled || index === rows.length - 1}
                            onClick={() => apply(moveWindow(rows, index, 1))}
                        >
                            下移
                        </button>
                        <button
                            className="btn btn-ghost btn-sm"
                            type="button"
                            aria-label={`删除第 ${index + 1} 段`}
                            disabled={disabled}
                            onClick={() => apply(removeWindow(rows, index))}
                        >
                            删除
                        </button>
                    </div>
                ))}
            </div>
            <div className="row mt-8">
                <button
                    className="btn btn-secondary btn-sm"
                    type="button"
                    disabled={disabled}
                    onClick={() => apply(addWindow(rows))}
                >
                    添加时段
                </button>
                {SESSION_PRESETS.map((preset) => (
                    <button
                        key={preset.text}
                        className="btn btn-ghost btn-sm"
                        type="button"
                        aria-label={`预置 ${preset.text}`}
                        disabled={disabled}
                        onClick={() => apply(parseSessionText(preset.text))}
                    >
                        {preset.label}
                    </button>
                ))}
            </div>
            {error ? <p className="modal-warn mt-8">{error}</p> : null}
            {error ? null : (
                <p className="tiny muted mt-8">
                    将写入 <span className="mono">{formatSessionText(rows)}</span>（四位数时分、逗号分隔、不带冒号）
                </p>
            )}
        </div>
    )
}
