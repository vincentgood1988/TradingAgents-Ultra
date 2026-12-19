import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { renderToStaticMarkup } from 'react-dom/server'

import { createRenderHarness, withHarnessHooks } from '../test/renderHarness'

/**
 * 分析状态机用例：把 ChatCopilotPanel 真的挂起来，喂 SSE 事件，再从渲染出的元素树上读
 * 气泡文案、失败卡片、以及还有没有转圈。不读源码字符串。
 */
const RENDER = createRenderHarness()

/**
 * useRef 必须跨渲染保留槽位：气泡 id、超时次数、静默定时器句柄都存在 ref 里，
 * 每轮换新对象等于把它们全冲掉，状态机也就测不出来。
 */
const refs = vi.hoisted(() => ({ slots: [] as { current: unknown }[], cursor: 0 }))
const useRefStub = (initial: unknown) => {
    const at = refs.cursor++
    if (!refs.slots[at]) refs.slots[at] = { current: initial }
    return refs.slots[at]
}

vi.mock('react', async (importOriginal) => ({
    ...withHarnessHooks(await importOriginal<typeof import('react')>(), RENDER),
    useRef: useRefStub,
}))

/** 假 store：只实现组件真正用到的字段与动作，动作就地改同一份 state，下一轮渲染读最新值。 */
const store = vi.hoisted(() => {
    const state = {
        chatMessages: [
            { id: 'init', role: 'assistant', content: '开场白', timestamp: '2026-01-01T00:00:00.000Z' },
        ] as { id: string; role: string; content: string; agent?: string; complete?: boolean; timestamp: string }[],
        isAnalyzing: false,
        analysisRunState: 'idle' as string,
        analysisRunStateError: null as string | null,
        analysisOvertimeNotice: null as string | null,
        currentJobId: null as string | null,
        currentSymbol: '000001.SH',
        currentHorizon: null as string | null,
        streamingSections: {} as Record<string, { buffer: string }>,
    }
    const patch = (updater: unknown) => {
        const next = typeof updater === 'function'
            ? (updater as (s: typeof state) => Partial<typeof state>)(state)
            : (updater as Partial<typeof state>)
        Object.assign(state, next)
    }
    const reset = () => {
        state.chatMessages = [
            { id: 'init', role: 'assistant', content: '开场白', timestamp: '2026-01-01T00:00:00.000Z' },
        ]
        state.isAnalyzing = false
        state.analysisRunState = 'idle'
        state.analysisRunStateError = null
        state.analysisOvertimeNotice = null
        state.currentJobId = null
        state.currentSymbol = '000001.SH'
        state.currentHorizon = null
        state.streamingSections = {}
    }
    return { state, patch, reset }
})

vi.mock('@/stores/analysisStore', () => {
    const useAnalysisStore = () => {
        const s = store.state
        const patch = store.patch
        const mapById = (id: string, next: (m: typeof s.chatMessages[number]) => typeof s.chatMessages[number]) => {
            s.chatMessages = s.chatMessages.map(m => (m.id === id ? next(m) : m))
        }
        return {
            chatMessages: s.chatMessages,
            isAnalyzing: s.isAnalyzing,
            analysisOvertimeNotice: s.analysisOvertimeNotice,
            setCurrentJobId: (id: string | null) => patch({ currentJobId: id }),
            setCurrentSymbol: (symbol: string) => patch({ currentSymbol: symbol }),
            setIsAnalyzing: (value: boolean) => patch({ isAnalyzing: value }),
            setIsConnected: () => {},
            setAnalysisRunState: (value: string, error: string | null = null) => (
                patch({ analysisRunState: value, analysisRunStateError: error })
            ),
            setAnalysisOvertimeNotice: (notice: string | null) => patch({ analysisOvertimeNotice: notice }),
            setCurrentHorizon: (horizon: string | null) => patch({ currentHorizon: horizon }),
            updateAgentStatus: () => {},
            updateAgentSnapshot: () => {},
            addAgentReport: () => {},
            addReportChunk: () => {},
            addChatMessage: (message: typeof s.chatMessages[number]) => {
                s.chatMessages = [...s.chatMessages, message]
            },
            appendToChatMessage: (id: string, chunk: string) => mapById(id, m => ({ ...m, content: m.content + chunk })),
            setMessageContent: (id: string, content: string) => mapById(id, m => ({ ...m, content })),
            setReport: () => {},
            setStructuredData: () => {},
            markAgentMessagesComplete: (ids?: string[]) => {
                s.chatMessages = s.chatMessages.map(m => {
                    if (m.role !== 'assistant' || !m.agent || m.complete) return m
                    if (ids && !ids.includes(m.id)) return m
                    return { ...m, complete: true }
                })
            },
            clearSession: () => {},
            addDebateMessage: () => {},
            appendDebateToken: () => {},
            reset: () => patch({
                currentJobId: null,
                analysisRunState: 'idle',
                analysisRunStateError: null,
                isAnalyzing: false,
                analysisOvertimeNotice: null,
                currentHorizon: null,
            }),
        }
    }
    return {
        useAnalysisStore: Object.assign(useAnalysisStore, {
            getState: () => store.state,
            setState: store.patch,
        }),
    }
})

const apiMock = vi.hoisted(() => ({ chatCompletion: vi.fn() }))

vi.mock('@/services/api', () => ({ api: { chatCompletion: apiMock.chatCompletion } }))

/** 服务端没有 window / localStorage：定时器换成手动推进的假表，处理器与文本仍从真组件里跑。 */
const timers: { id: number; fn: () => void; delay: number; cleared: boolean }[] = []
let timerSeq = 1

const globals = globalThis as unknown as Record<string, unknown>
globals.localStorage = {
    getItem: () => null,
    setItem: () => {},
    removeItem: () => {},
}
/**
 * 浏览器通知的替身：授权状态写成 granted，所以只要代码里还留着 `new Notification(...)`，
 * 这一发就会被记下来 —— 「分析完成不再弹浏览器通知」那条用例的判别力就落在这里。
 */
const notificationCtor = vi.fn() as unknown as { permission: string }
notificationCtor.permission = 'granted'
globals.window = {
    Notification: notificationCtor,
    setTimeout: (fn: () => void, delay: number) => {
        const id = timerSeq++
        timers.push({ id, fn, delay, cleared: false })
        return id
    },
    clearTimeout: (id: number) => {
        const hit = timers.find(item => item.id === id)
        if (hit) hit.cleared = true
    },
    confirm: () => true,
}

const { default: ChatCopilotPanel, STREAM_EVENT_KINDS } = await import('@/components/ChatCopilotPanel')
const { siteNotifications, resetSiteNotifications } = await import('@/components/NotificationCenter')

const SLOW_LIMIT_MS = 10 * 60 * 1000
const encoder = new TextEncoder()

type El = { type: unknown; props: Record<string, unknown> }

const isEl = (value: unknown): value is El =>
    typeof value === 'object' && value !== null && '$$typeof' in value && 'props' in value

function collect(node: unknown, out: El[] = []): El[] {
    if (Array.isArray(node)) {
        node.forEach(item => collect(item, out))
        return out
    }
    if (!isEl(node)) return out
    out.push(node)
    Object.values(node.props).forEach(value => collect(value, out))
    return out
}

function textOf(node: unknown): string {
    if (typeof node === 'string') return node
    if (typeof node === 'number') return String(node)
    if (Array.isArray(node)) return node.map(textOf).join('')
    if (isEl(node)) return textOf(node.props.children)
    return ''
}

function buttonWithText(label: string): El {
    const hits = collect(RENDER.tree()).filter(el => el.type === 'button' && textOf(el.props.children).includes(label))
    expect(hits, `找不到「${label}」按钮`).toHaveLength(1)
    return hits[0]
}

const sse = (event: string, data: Record<string, unknown> = {}) => (
    `event: ${event}\ndata: ${JSON.stringify(data)}\n\n`
)

/** 事件喂完就挂住：真实流在任务没结束时不会 EOF，挂住才测得到「仍在分析」。 */
function streamThenHang(blocks: string[]) {
    let index = 0
    return {
        body: {
            getReader: () => ({
                read: () => (
                    index < blocks.length
                        ? Promise.resolve({ value: encoder.encode(blocks[index++]), done: false })
                        : new Promise<never>(() => {})
                ),
            }),
        },
    }
}

/** 事件喂完就 EOF：job.completed / job.failed 这类终态事件才用得到。 */
function streamToEnd(blocks: string[]) {
    let index = 0
    return {
        body: {
            getReader: () => ({
                read: () => (
                    index < blocks.length
                        ? Promise.resolve({ value: encoder.encode(blocks[index++]), done: false })
                        : Promise.resolve({ value: undefined, done: true })
                ),
            }),
        },
    }
}

function mountPanel(props: Record<string, unknown> = {}) {
    RENDER.mount(() => {
        refs.cursor = 0
        return (ChatCopilotPanel as unknown as (props: Record<string, unknown>) => unknown)({
            onSymbolDetected: () => {},
            ...props,
        })
    })
    RENDER.round()
}

const inputEl = () => {
    const found = collect(RENDER.tree()).filter(el => el.type === 'input')
    expect(found, '找不到输入框').toHaveLength(1)
    return found[0]
}

const formEl = () => {
    const found = collect(RENDER.tree()).filter(el => el.type === 'form')
    expect(found, '找不到提交表单').toHaveLength(1)
    return found[0]
}

function submit(prompt: string) {
    ;(inputEl().props.onChange as (e: unknown) => void)({ target: { value: prompt } })
    RENDER.round()
    ;(formEl().props.onSubmit as (e: unknown) => void)({ preventDefault: () => {} })
}

/** 跑完在飞的 promise，把置脏的 state 渲染出来。 */
async function settle(turns = 60) {
    for (let turn = 0; turn < turns; turn += 1) {
        await Promise.resolve()
        RENDER.round()
    }
}

const html = () => renderToStaticMarkup(RENDER.tree() as never)
const failureCards = () => collect(RENDER.tree()).filter(el => el.props['data-testid'] === 'analysis-failed-card')
const bubbleContents = () => store.state.chatMessages.map(m => m.content)

/** 面板自己排的静默判定定时器（系统里的其他定时器不掺进来）。 */
const silenceTimers = () => timers.filter(item => item.delay === SLOW_LIMIT_MS)

beforeEach(() => {
    RENDER.reset()
    refs.slots.length = 0
    refs.cursor = 0
    timers.length = 0
    timerSeq = 1
    store.reset()
    apiMock.chatCompletion.mockReset()
    vi.mocked(notificationCtor).mockReset()
    resetSiteNotifications()
    vi.spyOn(console, 'warn').mockImplementation(() => {})
    vi.spyOn(console, 'error').mockImplementation(() => {})
})

afterEach(() => {
    RENDER.reset()
    vi.restoreAllMocks()
})

describe('智能分析状态机 · 判失败即收', () => {
    it('① 立即失败：job.failed 把状态气泡换成失败卡片，转圈停', async () => {
        apiMock.chatCompletion.mockResolvedValue(streamToEnd([
            sse('job.ready', { job_id: 'job-1' }),
            sse('job.created', { job_id: 'job-1', symbol: '600519.SH' }),
            sse('job.running', {}),
            sse('job.failed', { error: '模型调用失败' }),
        ]))
        mountPanel()
        submit('分析 600519.SH')

        await settle()

        const page = html()
        expect(failureCards(), '状态气泡应换成失败卡片').toHaveLength(1)
        expect(page).toContain('分析失败')
        expect(page).toContain('模型调用失败')
        expect(page).toContain('重试')
        // 气泡不再出现转圈：状态气泡已被卡片替换，也不再有 analyzing 文案
        expect(page).not.toContain('animate-spin')
        expect(page).not.toContain('数据就绪，多智能体协作分析启动中')
        expect(bubbleContents().some(content => content.startsWith('__status:'))).toBe(false)
        expect(store.state.analysisRunState).toBe('failed')
        expect(store.state.analysisRunStateError).toBe('模型调用失败')
        expect(store.state.isAnalyzing).toBe(false)
    })

    it('② 单次超时：气泡改文案并继续转圈，不判失败', async () => {
        apiMock.chatCompletion.mockResolvedValue(streamThenHang([
            sse('job.ready', { job_id: 'job-2' }),
            sse('job.created', { job_id: 'job-2', symbol: '600519.SH' }),
            sse('job.running', {}),
            sse('job.overtime', { message: '分析耗时较长，后台仍在继续' }),
        ]))
        mountPanel()
        submit('分析 600519.SH')
        await settle()

        const page = html()
        expect(page).toContain('运行较慢，仍在分析（第 1 次超时）')
        expect(page).toContain('animate-spin')
        expect(failureCards()).toHaveLength(0)
        expect(bubbleContents()).toContain('__status:slow:1__')
        expect(store.state.analysisRunState).toBe('running')
        expect(store.state.isAnalyzing).toBe(true)
    })

    it('③ 三次超时：判失败，原因写明连续 3 次超时，转圈停', async () => {
        apiMock.chatCompletion.mockResolvedValue(streamThenHang([
            sse('job.ready', { job_id: 'job-3' }),
            sse('job.created', { job_id: 'job-3', symbol: '600519.SH' }),
            sse('job.running', {}),
            sse('job.overtime', {}),
            sse('job.overtime', {}),
            sse('job.overtime', {}),
        ]))
        mountPanel()
        submit('分析 600519.SH')
        await settle()

        const page = html()
        expect(failureCards(), '第三次超时要换失败卡片').toHaveLength(1)
        expect(page).toContain('连续 3 次超时')
        expect(page).not.toContain('animate-spin')
        expect(page).not.toContain('运行较慢，仍在分析')
        expect(store.state.analysisRunState).toBe('failed')
        expect(store.state.analysisRunStateError).toBe('连续 3 次超时')
        expect(store.state.isAnalyzing).toBe(false)
    })

    it('④ 超时计数在任务回到 running 时归零：不把新一段的超时累计成失败', async () => {
        apiMock.chatCompletion.mockResolvedValue(streamThenHang([
            sse('job.ready', { job_id: 'job-4' }),
            sse('job.created', { job_id: 'job-4', symbol: '600519.SH' }),
            sse('job.running', {}),
            sse('job.overtime', {}),
            sse('job.overtime', {}),
            sse('job.running', {}),
            sse('job.overtime', {}),
        ]))
        mountPanel()
        submit('分析 600519.SH')
        await settle()

        expect(failureCards(), '归零后这只是第 1 次超时').toHaveLength(0)
        expect(html()).toContain('运行较慢，仍在分析（第 1 次超时）')
        expect(bubbleContents()).toContain('__status:slow:1__')
        expect(store.state.analysisRunState).toBe('running')
    })

    it('⑤ 十分钟没有任何进度事件：判失败并停转圈', async () => {
        apiMock.chatCompletion.mockResolvedValue(streamThenHang([
            sse('job.ready', { job_id: 'job-5' }),
            sse('job.running', {}),
        ]))
        mountPanel()
        submit('分析 600519.SH')
        await settle()

        const armed = silenceTimers().filter(item => !item.cleared)
        expect(armed, '分析期间应当排着静默判定定时器').toHaveLength(1)
        expect(armed[0].delay).toBe(SLOW_LIMIT_MS)

        armed[0].fn()
        await settle()

        const page = html()
        expect(failureCards()).toHaveLength(1)
        expect(page).toContain('连续 10 分钟未收到任何分析进度事件')
        expect(page).not.toContain('animate-spin')
        expect(store.state.analysisRunState).toBe('failed')
    })

    it('⑥ 组件卸载时把静默定时器清掉，不留悬挂定时器', async () => {
        apiMock.chatCompletion.mockResolvedValue(streamThenHang([sse('job.running', {})]))
        mountPanel()
        submit('分析 600519.SH')
        await settle()

        const live = silenceTimers().filter(item => !item.cleared)
        expect(live).toHaveLength(1)

        RENDER.reset()
        expect(silenceTimers().find(item => item.id === live[0].id)?.cleared, '卸载后定时器必须被清掉').toBe(true)
    })

    it('⑧ 正常完成：job.completed 照旧收尾，不出现失败卡片，静默定时器撤掉', async () => {
        apiMock.chatCompletion.mockResolvedValue(streamToEnd([
            sse('job.ready', { job_id: 'job-8' }),
            sse('job.created', { job_id: 'job-8', symbol: '600519.SH' }),
            sse('job.running', {}),
            sse('job.overtime', {}),
            // 真实流程里 agent 一开始工作，状态气泡就由 agent.status 摘掉
            sse('agent.status', { agent: 'Market Analyst', status: 'in_progress' }),
            sse('agent.token', { agent: 'Market Analyst', report: 'market_report', token: '均线多头排列' }),
            sse('job.completed', { direction: '看多', decision: 'BUY' }),
        ]))
        mountPanel()
        submit('分析 600519.SH')
        await settle()

        const page = html()
        expect(page).toContain('分析完成')
        expect(page).not.toContain('运行较慢，仍在分析')
        expect(failureCards()).toHaveLength(0)
        expect(page).not.toContain('animate-spin')
        expect(store.state.analysisRunState).toBe('completed')
        expect(silenceTimers().filter(item => !item.cleared), '完成后不该还留着静默定时器').toHaveLength(0)
    })

    it('⑨ agent 已开工、状态气泡已被摘掉时才失败：失败卡片照样出，agent 气泡不再转圈', async () => {
        apiMock.chatCompletion.mockResolvedValue(streamToEnd([
            sse('job.ready', { job_id: 'job-9' }),
            sse('job.created', { job_id: 'job-9', symbol: '600519.SH' }),
            sse('job.running', {}),
            sse('agent.status', { agent: 'Market Analyst', status: 'in_progress' }),
            sse('job.failed', { error: '数据源鉴权失败' }),
        ]))
        mountPanel()
        submit('分析 600519.SH')
        await settle()

        const page = html()
        expect(failureCards(), '状态气泡没了也要落一张失败卡片').toHaveLength(1)
        expect(textOf(failureCards()[0].props.children)).toContain('数据源鉴权失败')
        expect(page).not.toContain('animate-spin')
        expect(page).not.toContain('正在推理分析中')
        expect(store.state.analysisRunState).toBe('failed')
    })

    it('⑦ 失败卡片的重试走既有提交入口：重新发起一次分析', async () => {
        apiMock.chatCompletion.mockResolvedValue(streamToEnd([
            sse('job.ready', { job_id: 'job-7' }),
            sse('job.running', {}),
            sse('job.failed', { error: '模型调用失败' }),
        ]))
        mountPanel()
        submit('分析 600519.SH')
        await settle()

        expect(textOf(failureCards()[0].props.children), '失败卡片要带失败原因').toContain('模型调用失败')
        const retry = buttonWithText('重试')

        apiMock.chatCompletion.mockResolvedValue(streamThenHang([sse('job.running', {})]))
        ;(retry.props.onClick as () => void)()
        await settle()

        expect(apiMock.chatCompletion, '重试要真的再发一次分析').toHaveBeenCalledTimes(2)
        expect(bubbleContents().filter(content => content === '分析 600519.SH'), '重试沿用上一次的提问').toHaveLength(2)
    })
})

/**
 * D5-R1 复核闭环（FIX29）：五条评审意见各配一条能证伪的用例。
 * 这些用例在修前代码上必须是红的，所以断言钉的是「用户能看到几张卡 / 定时器被谁续期」，
 * 不是源码里有没有某个字符串。
 */
describe('D5-R1 · 复核意见闭环', () => {
    it('⑩ 失败只落一张卡片：job.failed 不再追加一条普通「分析失败：」消息', async () => {
        apiMock.chatCompletion.mockResolvedValue(streamToEnd([
            sse('job.ready', { job_id: 'job-10' }),
            sse('job.running', {}),
            sse('job.failed', { error: '模型调用失败' }),
        ]))
        mountPanel()
        submit('分析 600519.SH')
        await settle()

        expect(failureCards(), '失败卡片只该有一张').toHaveLength(1)
        expect(
            bubbleContents().filter(content => content.startsWith('分析失败：')),
            '不得再追一条普通失败消息',
        ).toHaveLength(0)
        expect(html().match(/分析失败/g) ?? [], '整页只应出现一处「分析失败」').toHaveLength(1)
    })

    it('⑪ 只来心跳/信令事件、没有任何进度事件：静默定时器不被续期，满十分钟照样判失败', async () => {
        apiMock.chatCompletion.mockResolvedValue(streamThenHang([
            sse('ping', { timestamp: '2026-01-01T00:00:00.000Z' }),
            sse('agent.tool_call', { agent: '数据采集', tool: 'data_collector', description: '预加载行情…' }),
            sse('agent.writing', { agent: 'Market Analyst', report: 'market_report', status: 'writing' }),
        ]))
        mountPanel()
        submit('分析 600519.SH')

        // 提交时排下的那一条就是判定静默的钟；之后任何非进度事件都不许把它顶掉
        const armedAtSubmit = silenceTimers().filter(item => !item.cleared)
        expect(armedAtSubmit, '提交后应当排一条静默判定定时器').toHaveLength(1)

        await settle()

        expect(silenceTimers(), '心跳/信令事件不得再排新的静默定时器').toHaveLength(1)
        const armed = silenceTimers().filter(item => !item.cleared)
        expect(armed, '提交时排的那条必须还在').toHaveLength(1)
        expect(armed[0].id, '提交时排的那条不能被续期').toBe(armedAtSubmit[0].id)

        armed[0].fn()
        await settle()

        expect(failureCards(), '满十分钟没有进度事件就要判失败').toHaveLength(1)
        expect(html()).toContain('连续 10 分钟未收到任何分析进度事件')
        expect(store.state.analysisRunState).toBe('failed')
    })

    it('⑫ 终态事件之后不再武装静默定时器：不会再有第二次失败', async () => {
        apiMock.chatCompletion.mockResolvedValue(streamToEnd([
            sse('job.ready', { job_id: 'job-12' }),
            sse('job.running', {}),
            sse('job.failed', { error: '模型调用失败' }),
            // 判失败之后又来的噪音事件：不许把定时器重新武装起来
            sse('agent.tool_call', { agent: '数据采集', tool: 'data_collector', description: '收尾' }),
            'data: [DONE]\n\n',
        ]))
        mountPanel()
        submit('分析 600519.SH')
        await settle()

        expect(failureCards()).toHaveLength(1)
        expect(silenceTimers().filter(item => !item.cleared), '判失败之后不该还留着静默定时器').toHaveLength(0)

        // 就算有漏网的定时器还排着（修前代码就是这样被噪音事件重新武装的），
        // 触发它也不许再判第二次失败
        silenceTimers().filter(item => !item.cleared).forEach(item => item.fn())
        await settle()

        expect(failureCards(), '第二次失败不许出现').toHaveLength(1)
        expect(html()).not.toContain('连续 10 分钟未收到任何分析进度事件')
        expect(store.state.analysisRunStateError).toBe('模型调用失败')
    })

    it('⑬ 超时次数的解析不靠魔法偏移：畸形内容退化成不带次数的文案，正常内容照旧显示次数', async () => {
        apiMock.chatCompletion.mockResolvedValue(streamThenHang([sse('job.running', {})]))
        mountPanel()
        submit('分析 600519.SH')
        await settle()

        // 正常写入形态仍能读出次数
        store.state.chatMessages = [
            ...store.state.chatMessages,
            { id: 'slow-ok', role: 'assistant', content: '__status:slow:2__', timestamp: '2026-01-01T00:00:01.000Z' },
        ]
        RENDER.round()
        expect(html()).toContain('运行较慢，仍在分析（第 2 次超时）')

        // 内容畸形时不许静默变成「第 1 次超时」
        store.state.chatMessages = store.state.chatMessages.map(message => (
            message.id === 'slow-ok' ? { ...message, content: '__status:slow:abc__' } : message
        ))
        RENDER.round()
        const page = html()
        expect(page).toContain('运行较慢，仍在分析')
        expect(page, '畸形内容不该被 || 1 吞成第 1 次').not.toContain('第 1 次超时')
        expect(page).not.toContain('第 NaN 次超时')
    })

    it('⑭ 重新挂载后失败卡片仍能重试：按钮可用状态由会话里最后一条提问决定', async () => {
        apiMock.chatCompletion.mockResolvedValue(streamToEnd([
            sse('job.ready', { job_id: 'job-14' }),
            sse('job.running', {}),
            sse('job.failed', { error: '模型调用失败' }),
        ]))
        mountPanel()
        submit('分析 600519.SH')
        await settle()
        expect(failureCards()).toHaveLength(1)

        // 路由切走再切回：hook 槽位与 ref 全部重建，store 里的会话留着
        RENDER.reset()
        refs.slots.length = 0
        refs.cursor = 0
        mountPanel()

        const retry = buttonWithText('重试')
        expect(retry.props.disabled, '重新挂载后重试按钮不该是死键').toBe(false)

        apiMock.chatCompletion.mockResolvedValue(streamThenHang([sse('job.running', {})]))
        ;(retry.props.onClick as () => void)()
        await settle()

        expect(apiMock.chatCompletion, '重试要能再发一次分析').toHaveBeenCalledTimes(2)
        expect(bubbleContents().filter(content => content === '分析 600519.SH')).toHaveLength(2)
    })

    it('⑮ 超时提示只出现一处：job.overtime 走气泡文案，不再同时点亮全局横幅', async () => {
        apiMock.chatCompletion.mockResolvedValue(streamThenHang([
            sse('job.ready', { job_id: 'job-15' }),
            sse('job.running', {}),
            sse('job.overtime', {}),
        ]))
        mountPanel()
        submit('分析 600519.SH')
        await settle()

        const page = html()
        expect(page, '气泡里要有慢速文案').toContain('运行较慢，仍在分析（第 1 次超时）')
        expect(store.state.analysisOvertimeNotice, 'job.overtime 不该再点亮全局横幅').toBeNull()
        expect(page, '全局横幅文案不该同时出现').not.toContain('分析耗时较长，后台仍在继续')
    })

    it('⑯ 请求直接抛错收了任务：静默定时器跟着撤掉，不会十分钟后再补一张失败卡片', async () => {
        apiMock.chatCompletion.mockRejectedValue(new Error('网络中断'))
        mountPanel()
        submit('分析 600519.SH')
        await settle()

        expect(html()).toContain('请求失败：网络中断')
        expect(silenceTimers().filter(item => !item.cleared), '收尾之后不该还留着静默定时器').toHaveLength(0)

        // 漏网的定时器被触发，也不许在已收的任务上再补一张失败卡片
        silenceTimers().filter(item => !item.cleared).forEach(item => item.fn())
        await settle()
        expect(failureCards(), '已收的任务不该再出失败卡片').toHaveLength(0)
        expect(html()).not.toContain('连续 10 分钟未收到任何分析进度事件')
    })
})

/**
 * D5-R2 复核闭环（FIX30）：气泡被摘掉之后的那次超时，以及「进度事件清单」的单一真源。
 * 断言钉的是「用户还看不看得到提示 / 静默钟被谁续期」，不读源码字符串。
 */
describe('D5-R2 · 气泡摘掉后的超时提示 + 进度事件单一真源', () => {
    const PROGRESS_NAMES = [
        'job.started', 'job.created', 'job.ready', 'job.running',
        'agent.status', 'agent.horizon_start', 'agent.horizon_done',
        'agent.token', 'agent.report', 'agent.report.chunk',
        'agent.milestone', 'agent.debate', 'agent.debate.token',
    ]

    it('⑰ 进度事件只有一份清单：每个事件续不续期，都与它登记的那一格一致', async () => {
        const declared = Object.entries(STREAM_EVENT_KINDS) as [string, string][]
        expect(
            declared.filter(([, kind]) => kind === 'progress').map(([name]) => name),
            '进度事件的语义不许减少',
        ).toEqual(PROGRESS_NAMES)

        for (const [name, kind] of declared) {
            RENDER.reset()
            refs.slots.length = 0
            refs.cursor = 0
            timers.length = 0
            store.reset()
            apiMock.chatCompletion.mockReset()

            apiMock.chatCompletion.mockResolvedValue(streamThenHang([sse(name, {})]))
            mountPanel()
            submit('分析 600519.SH')
            await settle()

            const armed = silenceTimers().filter(item => !item.cleared)
            if (kind === 'progress') {
                expect(silenceTimers(), `${name} 是进度事件，必须排一条新的静默钟`).toHaveLength(2)
                expect(armed, `${name} 之后应当只剩一条在跑的静默钟`).toHaveLength(1)
            } else if (kind === 'terminal') {
                expect(armed, `${name} 是终态事件，静默钟必须撤掉`).toHaveLength(0)
            } else {
                expect(silenceTimers(), `${name} 不是进度事件，不许续期`).toHaveLength(1)
                expect(armed, `${name} 之后提交时排的那条必须还在`).toHaveLength(1)
            }
        }
    })

    it('⑱ agent 已开工、状态气泡已被摘掉之后才超时：横幅亮起，「运行较慢」仍可见且只一处', async () => {
        apiMock.chatCompletion.mockResolvedValue(streamThenHang([
            sse('job.ready', { job_id: 'job-18' }),
            sse('job.created', { job_id: 'job-18', symbol: '600519.SH' }),
            sse('job.running', {}),
            // 真实流程里 agent 一开工就把状态气泡从会话里摘掉
            sse('agent.status', { agent: 'Market Analyst', status: 'in_progress' }),
            sse('job.overtime', { message: '分析耗时较长，后台仍在继续' }),
        ]))
        mountPanel()
        submit('分析 600519.SH')
        await settle()

        const page = html()
        expect(
            bubbleContents().some(content => content.startsWith('__status:slow:')),
            '气泡已被摘掉，这一轮写不进气泡',
        ).toBe(false)
        expect(page.match(/运行较慢/g) ?? [], '提示必须让用户看得见，且同一时刻只一处').toHaveLength(1)
        expect(page, '横幅要带超时次数').toContain('运行较慢，仍在分析（第 1 次超时）')
        expect(store.state.analysisOvertimeNotice).toBe('运行较慢，仍在分析（第 1 次超时）')
        expect(failureCards(), '才第一次超时，不判失败').toHaveLength(0)
        expect(store.state.analysisRunState).toBe('running')
        expect(store.state.isAnalyzing).toBe(true)
    })

    it('⑲ 气泡还在时超时：只写气泡，横幅不亮，同一时刻仍只有一处提示', async () => {
        apiMock.chatCompletion.mockResolvedValue(streamThenHang([
            sse('job.ready', { job_id: 'job-19' }),
            sse('job.running', {}),
            sse('job.overtime', {}),
        ]))
        mountPanel()
        submit('分析 600519.SH')
        await settle()

        const page = html()
        expect(bubbleContents()).toContain('__status:slow:1__')
        expect(store.state.analysisOvertimeNotice, '气泡还在就不许再点亮横幅').toBeNull()
        expect(page.match(/运行较慢/g) ?? [], '横幅与气泡不许同时亮').toHaveLength(1)
    })

    it('⑳ 横幅亮过之后任务完成：横幅跟着撤掉，不留一条挂着的「运行较慢」', async () => {
        apiMock.chatCompletion.mockResolvedValue(streamToEnd([
            sse('job.ready', { job_id: 'job-20' }),
            sse('job.running', {}),
            sse('agent.status', { agent: 'Market Analyst', status: 'in_progress' }),
            sse('job.overtime', {}),
            sse('job.completed', { direction: '看多', decision: 'BUY' }),
        ]))
        mountPanel()
        submit('分析 600519.SH')
        await settle()

        expect(store.state.analysisOvertimeNotice, '收尾之后横幅必须撤').toBeNull()
        expect(html(), '任务已收，不该还挂着超时横幅').not.toContain('运行较慢')
        expect(store.state.analysisRunState).toBe('completed')
    })
})

/**
 * V4-18 条18：「重新分析」必须真的发起一次分析。
 * 两条路径各自钉住：autoSubmit 为真才发送；?symbol= 深链的默认输入只填输入框。
 */
describe('V4-18 · 挂载即发送（autoSubmit）', () => {
    it('① autoSubmit + seed：挂载后走既有提交入口发一次，值就是 seed', async () => {
        apiMock.chatCompletion.mockResolvedValue(streamThenHang([sse('job.running', {})]))
        mountPanel({ initialInput: '分析 600519 今日走势', autoSubmit: true })
        await settle()

        expect(apiMock.chatCompletion, '挂载后应自动发起一次分析').toHaveBeenCalledTimes(1)
        expect(apiMock.chatCompletion.mock.calls[0][0]).toEqual([
            { role: 'user', content: '分析 600519 今日走势' },
        ])
        expect(bubbleContents(), '自动发送的那条提问要进会话').toContain('分析 600519 今日走势')
    })

    it('② 没有 autoSubmit（?symbol= 深链）：只填输入框，一次请求都不发', async () => {
        mountPanel({ initialInput: '分析 600519 今日走势' })
        await settle()

        expect(apiMock.chatCompletion, '深链默认输入不许自动分析').toHaveBeenCalledTimes(0)
        expect(inputEl().props.value).toBe('分析 600519 今日走势')
    })

    it('③ 流式期间重渲染不重复自动发送：同一次挂载只发一次', async () => {
        apiMock.chatCompletion.mockResolvedValue(streamThenHang([sse('job.running', {})]))
        mountPanel({ initialInput: '分析 600519 今日走势', autoSubmit: true })
        await settle()
        expect(apiMock.chatCompletion).toHaveBeenCalledTimes(1)

        RENDER.round()
        RENDER.round()
        await settle()
        expect(apiMock.chatCompletion, '重渲染不得再发第二次').toHaveBeenCalledTimes(1)
    })

    it('④ autoSubmit 但 seed 全是空白：不发送', async () => {
        mountPanel({ initialInput: '   ', autoSubmit: true })
        await settle()

        expect(apiMock.chatCompletion).toHaveBeenCalledTimes(0)
    })

    it('⑤ 重新挂载（「重新分析」每次都会换 key）后可以再自动发送一次', async () => {
        apiMock.chatCompletion.mockResolvedValue(streamToEnd([
            sse('job.ready', { job_id: 'job-5a' }),
            sse('job.running', {}),
            sse('job.completed', { job_id: 'job-5a', direction: '看多', decision: 'BUY' }),
        ]))
        mountPanel({ initialInput: '分析 600519 今日走势', autoSubmit: true })
        await settle()
        expect(apiMock.chatCompletion, '第一次挂载发一次').toHaveBeenCalledTimes(1)

        // 页面每次点「重新分析」都会 setChatKey(k+1)，React 按 key 卸载重挂、ref 重新初始化。
        // 这里模拟同样的重挂：上一轮已收尾（isAnalyzing=false），新的挂载要再发一次。
        RENDER.reset()
        refs.slots.length = 0
        refs.cursor = 0
        apiMock.chatCompletion.mockResolvedValue(streamThenHang([sse('job.running', {})]))
        mountPanel({ initialInput: '分析 600519 今日走势', autoSubmit: true })
        await settle()

        expect(apiMock.chatCompletion, '第二次重新分析也要再发一次').toHaveBeenCalledTimes(2)
    })
})

describe('分析完成 · 站内通知（不再弹浏览器通知）', () => {
    it('① job.completed 写一条站内通知，且 new Notification 一次都没构造', async () => {
        apiMock.chatCompletion.mockResolvedValue(streamToEnd([
            sse('job.ready', { job_id: 'job-1' }),
            sse('job.created', { job_id: 'job-1', symbol: '600519.SH' }),
            sse('job.running', {}),
            sse('job.completed', {
                job_id: 'job-1',
                result: { symbol: '600519.SH' },
                direction: '看多',
                decision: 'BUY',
            }),
        ]))
        mountPanel()
        expect(siteNotifications()).toHaveLength(0)

        submit('分析 600519.SH')
        await settle()

        const written = siteNotifications()
        expect(written, '分析完成要写一条站内通知').toHaveLength(1)
        expect(written[0].title).toBe('TradingAgents 分析完成')
        expect(written[0].body).toContain('看多')
        expect(written[0].body).toContain('BUY')
        expect(vi.mocked(notificationCtor), '不再构造浏览器通知').not.toHaveBeenCalled()
        expect(vi.mocked(notificationCtor).mock.calls).toHaveLength(0)
    })

    it('② 浏览器说「已授权」也不改这个口径：站内通知照写，浏览器通知照旧不弹', async () => {
        // 桩里授权状态一直是 granted（见文件顶部）；旧写法在这一步会真的去 new Notification
        expect((globals.window as { Notification: { permission: string } }).Notification.permission).toBe('granted')
        apiMock.chatCompletion.mockResolvedValue(streamToEnd([
            sse('job.ready', { job_id: 'job-2' }),
            sse('job.created', { job_id: 'job-2', symbol: '000001.SH' }),
            sse('job.completed', { job_id: 'job-2', result: { symbol: '000001.SH' }, decision: 'HOLD' }),
        ]))
        mountPanel()
        submit('分析 000001.SH')
        await settle()

        expect(siteNotifications()).toHaveLength(1)
        expect(vi.mocked(notificationCtor)).not.toHaveBeenCalled()
    })

    it('③ 没有方向时那条文案不承诺「点击查看」：抽屉条目是纯文本，点了不会发生任何事', async () => {
        apiMock.chatCompletion.mockResolvedValue(streamToEnd([
            sse('job.ready', { job_id: 'job-3' }),
            sse('job.completed', { job_id: 'job-3', result: { symbol: '600519.SH' }, decision: 'HOLD' }),
        ]))
        mountPanel()
        submit('分析 600519.SH')
        await settle()

        const written = siteNotifications()
        expect(written, '分析完成照写一条站内通知，本地队列不许为了避嫌整条去掉').toHaveLength(1)
        expect(written[0].body, '不承诺点开能看报告').not.toContain('点击')
        expect(written[0].body, '要说清楚去哪儿看完整内容').toContain('对话')
    })
})
