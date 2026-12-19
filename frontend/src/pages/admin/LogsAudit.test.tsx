import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { renderToStaticMarkup } from 'react-dom/server'

import { createRenderHarness, withHarnessHooks } from '../../../tests/test/renderHarness'
import { textOf } from '../../../tests/support/text'

/**
 * 运营端没有 jsdom：用受控 hooks 把日志页真的挂起来，切视图时的读数从渲染出来的元素树上读。
 * fetch 换成按路径作答的桩，审计响应（没有 summary 键）就是白屏的成因，在这一层造出来。
 */
const RENDER = createRenderHarness()

vi.mock('react', async (importOriginal) => ({
    ...withHarnessHooks(await importOriginal<typeof import('react')>(), RENDER),
    useRef: (initial: unknown) => RENDER.hooks.useRef(initial),
}))
vi.mock('react-router-dom', () => ({ useNavigate: () => null, Link: () => null }))

const { default: AdminLogsAudit } = await import('@/pages/admin/LogsAudit')
const { default: ErrorBoundary } = await import('@/components/ErrorBoundary')

type HarnessNode = { type: unknown; props: Record<string, unknown> }

const isNode = (value: unknown): value is HarnessNode =>
    typeof value === 'object' && value !== null && '$$typeof' in value && 'props' in value

function walk(node: unknown, out: HarnessNode[] = []): HarnessNode[] {
    if (Array.isArray(node)) {
        node.forEach((item) => walk(item, out))
        return out
    }
    if (!isNode(node)) return out
    out.push(node)
    Object.values(node.props).forEach((value) => walk(value, out))
    return out
}

/** 只跟着 children 走：className / 图标名这类 props 不是屏幕上的字。 */
function childText(node: unknown): string {
    if (typeof node === 'string') return node
    if (typeof node === 'number') return String(node)
    if (Array.isArray(node)) return node.map(childText).join('')
    if (isNode(node)) return childText(node.props.children)
    return ''
}

const pageText = () => textOf(RENDER.tree())

async function settle() {
    for (let turn = 0; turn < 40; turn += 1) {
        await Promise.resolve()
        if (RENDER.dirty()) RENDER.round()
    }
}

async function mountPage(initialView?: 'system' | 'audit' | 'login') {
    const page = AdminLogsAudit as unknown as (props: { initialView?: string }) => unknown
    RENDER.mount(() => page({ initialView }))
    RENDER.round()
    await settle()
}

type Stubbed = { ok: boolean; status: number; url: string; headers: { get: () => string }; json: () => Promise<unknown> }

const okJson = (body: unknown): Stubbed => ({ ok: true, status: 200, url: 'http://test', headers: { get: () => '' }, json: async () => body })

function stubFetch(answer: (url: string) => Stubbed) {
    const stub = vi.fn((input: unknown) => Promise.resolve(answer(String(input))))
    vi.stubGlobal('fetch', stub)
    return stub
}

const VIEWER = { email: 'ops@example.com' }

/** 审计与登录响应里没有 summary 键 —— 切到「系统日志」时这一层就是白屏的触发条件。 */
const AUDIT_LIST = { items: [], total: 1, page: 1, page_size: 20, pages: 1, masked_fields: [], mask: '***', viewer: VIEWER }

const SYSTEM_LIST = {
    items: [{ id: '1', level: 'ERROR', source: 'api', message: '数据源超时', detail: null, created_at: '2026-11-05 08:00:00' }],
    total: 3,
    page: 1,
    page_size: 20,
    pages: 1,
    summary: { ERROR: 3 },
    levels: ['ERROR'],
    viewer: VIEWER,
}

const segByText = (label: string) =>
    walk(RENDER.tree()).filter((el) => el.props.role === 'button' && childText(el.props.children).trim() === label)

async function switchTo(label: string) {
    const seg = segByText(label)
    expect(seg, `视图切换项「${label}」不在页面上`).toHaveLength(1)
    ;(seg[0].props.onClick as () => void)()
    RENDER.round()
    await settle()
}

beforeEach(() => {
    vi.spyOn(console, 'error').mockImplementation(() => {})
})

afterEach(() => {
    RENDER.reset()
    vi.unstubAllGlobals()
    vi.restoreAllMocks()
})

describe('日志与审计页：切视图不许白屏', () => {
    it('审计响应缺 summary 键时点「系统日志」不抛错，页面不含 undefined，分布块给出兜底说明', async () => {
        stubFetch(() => okJson(AUDIT_LIST))
        await mountPage('audit')
        expect(pageText()).toContain('操作审计')

        await expect(switchTo('系统日志')).resolves.toBeUndefined()

        const text = pageText()
        expect(text).not.toContain('undefined')
        expect(text).toContain('分布只对系统日志按级别统计；审计与登录日志按条数分页浏览。')
    })

    it('系统日志响应带 summary 时，分布块按级别给出条数', async () => {
        stubFetch((url) => okJson(url.includes('/logs/system') ? SYSTEM_LIST : AUDIT_LIST))
        await mountPage('system')
        await switchTo('操作审计')
        await expect(switchTo('系统日志')).resolves.toBeUndefined()

        const text = pageText()
        expect(text).toContain('数据源超时')
        expect(text).toContain('ERROR')
        expect(text).toContain('3 条')
        expect(text).not.toContain('分布只对系统日志按级别统计')
        expect(text).not.toContain('undefined')
    })
})

/* ── 并发读取、刷新忙态与卸载后的落地 ───────────────────────── */

const AUDIT_ROW_LIST = {
    items: [
        {
            id: 9,
            actor: 'ops',
            action: 'plan.update',
            target: '年付套餐',
            before_json: null,
            after_json: null,
            before: null,
            after: null,
            ip: null,
            created_at: '2026-11-05 08:00:00',
        },
    ],
    total: 1,
    page: 1,
    page_size: 20,
    pages: 1,
    masked_fields: [],
    mask: '***',
    viewer: VIEWER,
}

/** 页头的刷新按钮：忙态与文案都从它的 props 与渲染结果上读。 */
const refreshNode = () => {
    const found = walk(RENDER.tree()).filter((el) => typeof el.type === 'function' && (el.type as { name?: string }).name === 'RefreshButton')
    expect(found).toHaveLength(1)
    return found[0]
}

const refreshHtml = () => renderToStaticMarkup(refreshNode() as JSX.Element)

const neverSettles = () => new Promise<Stubbed>(() => undefined)

async function flush() {
    for (let turn = 0; turn < 10; turn += 1) await Promise.resolve()
}

describe('列表读取的先后：先发后到的那次不许覆盖最新一次', () => {
    it('切视图时先发的系统日志晚回，页面留在后发的审计数据上', async () => {
        const held: { resolve: (value: Stubbed) => void } = { resolve: () => undefined }
        let calls = 0
        vi.stubGlobal(
            'fetch',
            vi.fn(() => {
                calls += 1
                if (calls === 1) {
                    return new Promise<Stubbed>((resolve) => {
                        held.resolve = resolve
                    })
                }
                return Promise.resolve(okJson(AUDIT_ROW_LIST))
            })
        )

        await mountPage('system')
        await switchTo('操作审计')
        expect(pageText()).toContain('年付套餐')

        // 先发的那次现在才回：它已经过期，不许落地
        held.resolve(okJson(SYSTEM_LIST))
        await settle()

        const text = pageText()
        expect(text).toContain('年付套餐')
        expect(text).not.toContain('数据源超时')
        expect(text).not.toContain('3 条')
    })
})

describe('刷新按钮的忙态：只有点了刷新才转', () => {
    it('首屏读取还没落地：按钮是「刷新」且可点，不是「刷新中…」', async () => {
        vi.stubGlobal('fetch', vi.fn(neverSettles))
        await mountPage('system')

        expect(refreshNode().props.busy).toBe(false)
        expect(refreshHtml()).toContain('刷新')
        expect(refreshHtml()).not.toContain('刷新中…')
        expect(refreshHtml()).not.toContain('disabled')
    })

    it('切视图的加载还在飞：按钮不进忙态，落地后也不进', async () => {
        const held: { resolve: (value: Stubbed) => void } = { resolve: () => undefined }
        let calls = 0
        vi.stubGlobal(
            'fetch',
            vi.fn(() => {
                calls += 1
                if (calls === 1) return Promise.resolve(okJson(SYSTEM_LIST))
                return new Promise<Stubbed>((resolve) => {
                    held.resolve = resolve
                })
            })
        )

        await mountPage('system')
        expect(refreshNode().props.busy).toBe(false)

        await switchTo('操作审计')
        expect(refreshNode().props.busy).toBe(false)
        expect(refreshHtml()).not.toContain('刷新中…')

        held.resolve(okJson(AUDIT_ROW_LIST))
        await settle()
        expect(refreshNode().props.busy).toBe(false)
        expect(pageText()).toContain('年付套餐')
    })

    it('点了刷新才进忙态，落地后复原', async () => {
        const held: { resolve: (value: Stubbed) => void } = { resolve: () => undefined }
        let calls = 0
        vi.stubGlobal(
            'fetch',
            vi.fn(() => {
                calls += 1
                if (calls === 1) return Promise.resolve(okJson(SYSTEM_LIST))
                return new Promise<Stubbed>((resolve) => {
                    held.resolve = resolve
                })
            })
        )

        await mountPage('system')
        ;(refreshNode().props.onRefresh as () => void)()
        RENDER.round()
        expect(refreshNode().props.busy).toBe(true)
        expect(refreshHtml()).toContain('刷新中…')
        expect(refreshHtml()).toContain('disabled=""')
        expect(refreshHtml()).toContain('class="spin"')

        held.resolve(okJson(SYSTEM_LIST))
        await settle()
        expect(refreshNode().props.busy).toBe(false)
        expect(refreshHtml()).toContain('刷新')
        expect(refreshHtml()).not.toContain('刷新中…')
    })
})

describe('卸载之后：晚到的响应不再改状态', () => {
    it('刷新还没落地就卸载，promise 落地后不产生新的状态更新', async () => {
        const held: { resolve: (value: Stubbed) => void } = { resolve: () => undefined }
        let calls = 0
        vi.stubGlobal(
            'fetch',
            vi.fn(() => {
                calls += 1
                if (calls === 1) return Promise.resolve(okJson(SYSTEM_LIST))
                return new Promise<Stubbed>((resolve) => {
                    held.resolve = resolve
                })
            })
        )

        await mountPage('system')
        ;(refreshNode().props.onRefresh as () => void)()
        RENDER.round()
        expect(RENDER.dirty()).toBe(false)

        RENDER.reset()
        held.resolve(okJson(SYSTEM_LIST))
        await flush()

        expect(RENDER.dirty()).toBe(false)
    })
})

describe('刷新与普通加载各记各的号：刷新自己收尾，不被别人抢', () => {
    it('刷新还在飞时切视图引发一次加载，刷新落地后按钮复原，表里也留在后发的审计数据上', async () => {
        const held: { resolve: (value: Stubbed) => void } = { resolve: () => undefined }
        let calls = 0
        vi.stubGlobal(
            'fetch',
            vi.fn(() => {
                calls += 1
                if (calls === 1) return Promise.resolve(okJson(SYSTEM_LIST))
                if (calls === 2) {
                    // 第 2 次是用户点的刷新：按住不落地
                    return new Promise<Stubbed>((resolve) => {
                        held.resolve = resolve
                    })
                }
                return Promise.resolve(okJson(AUDIT_ROW_LIST))
            })
        )

        await mountPage('system')
        expect(pageText()).toContain('数据源超时')

        ;(refreshNode().props.onRefresh as () => void)()
        RENDER.round()
        expect(refreshNode().props.busy).toBe(true)

        // 刷新没落地之前，用户又切了视图：这一次是普通加载，不是刷新
        await switchTo('操作审计')
        expect(pageText()).toContain('年付套餐')
        expect(refreshNode().props.busy).toBe(true)

        // 刷新这一次现在才回：它已经过期，只许自己收尾，不许落地
        held.resolve(okJson(SYSTEM_LIST))
        await settle()

        expect(refreshNode().props.busy).toBe(false)
        expect(refreshHtml()).toContain('刷新')
        expect(refreshHtml()).not.toContain('刷新中…')
        expect(refreshHtml()).not.toContain('disabled')
        expect(pageText()).toContain('年付套餐')
        expect(pageText()).not.toContain('数据源超时')
    })
})

describe('列表读取在飞时的 loading：只有最新那一次落地才收尾', () => {
    it('先发的那次更早落地：按钮仍禁用；最新那次落地才恢复', async () => {
        const held: Array<(value: Stubbed) => void> = []
        let calls = 0
        vi.stubGlobal(
            'fetch',
            vi.fn(() => {
                calls += 1
                if (calls === 1) return Promise.resolve(okJson(SYSTEM_LIST))
                return new Promise<Stubbed>((resolve) => {
                    held.push(resolve)
                })
            })
        )

        await mountPage('system')
        // 判据是「这一份 query 答过、又插了一次读取」，所以先让「操作审计」这一份真的答过
        await switchTo('操作审计')
        held[0](okJson(AUDIT_ROW_LIST))
        await settle()
        expect(refreshNode().props.disabled).toBe(false)

        // 再连按两次同一个视图：两次读的都是这一份 query，按钮全程禁用 ——
        // 下面靠 disabled 观察 loading 有没有被「先发的那次」收掉。
        await switchTo('操作审计')
        expect(refreshNode().props.disabled).toBe(true)
        await switchTo('操作审计')
        expect(held).toHaveLength(3)

        // 先发的那次更早落地：它的响应过期，loading 不许被它收掉
        held[1](okJson(AUDIT_ROW_LIST))
        await settle()
        expect(refreshNode().props.disabled).toBe(true)
        expect(pageText()).toContain('年付套餐')

        // 最新那次落地：loading 收尾，按钮恢复可点
        held[2](okJson(AUDIT_ROW_LIST))
        await settle()
        expect(refreshNode().props.disabled).toBe(false)
        expect(pageText()).toContain('年付套餐')
    })
})

describe('刷新按钮的禁用：列表正在做别的操作时不许再点', () => {
    it('本视图答过后一次普通加载还在飞：按钮禁用，但不转圈也不改文案', async () => {
        const held: { resolve: (value: Stubbed) => void } = { resolve: () => undefined }
        let calls = 0
        vi.stubGlobal(
            'fetch',
            vi.fn(() => {
                calls += 1
                if (calls === 1) return Promise.resolve(okJson(SYSTEM_LIST))
                return new Promise<Stubbed>((resolve) => {
                    held.resolve = resolve
                })
            })
        )

        await mountPage('system')
        expect(pageText()).toContain('数据源超时')
        expect(refreshNode().props.disabled).toBe(false)

        // 让「操作审计」这一份先答过，再按同一个视图插一次普通加载（刷新之外的那条路），按住不让它落地
        await switchTo('操作审计')
        held.resolve(okJson(AUDIT_ROW_LIST))
        await settle()
        expect(refreshNode().props.disabled).toBe(false)
        await switchTo('操作审计')

        expect(refreshNode().props.busy).toBe(false)
        expect(refreshNode().props.disabled).toBe(true)
        const html = refreshHtml()
        expect(html).toContain('disabled=""')
        expect(html).toContain('刷新')
        expect(html).not.toContain('刷新中…')
        expect(html).not.toContain('class="spin"')

        held.resolve(okJson(AUDIT_ROW_LIST))
        await settle()
        expect(refreshNode().props.disabled).toBe(false)
        expect(refreshHtml()).not.toContain('disabled')
        expect(pageText()).toContain('年付套餐')
    })
})

type Boundary = InstanceType<typeof ErrorBoundary>

const boundaryOf = (children: unknown) => new ErrorBoundary({ children: children as never }) as Boundary

/** 兜底的实际接管路径：React 先调 getDerivedStateFromError，再渲染兜底 UI。 */
const fallbackHtml = (boundary: Boundary) => {
    boundary.state = { ...boundary.state, ...ErrorBoundary.getDerivedStateFromError() }
    return renderToStaticMarkup(boundary.render() as JSX.Element)
}

describe('渲染兜底：子树抛错时给兜底页，不留白屏', () => {
    it('没出错时原样渲染子树', () => {
        expect(renderToStaticMarkup(boundaryOf('正常内容').render() as JSX.Element)).toContain('正常内容')
    })

    it('子组件抛错后出现兜底文案与重试按钮，原始报错只进控制台、不进页面', () => {
        const boundary = boundaryOf('正常内容')
        const error = new Error('SECRET_TOKEN_LEAK')
        const html = fallbackHtml(boundary)

        expect(html).toContain('这一块没有渲染出来')
        expect(html).toContain('页面出了点问题，请重试。')
        expect(html).toContain('重试')
        expect(html).not.toContain('正常内容')
        expect(html).not.toContain('SECRET_TOKEN_LEAK')

        boundary.componentDidCatch(error, { componentStack: 'at Boom' } as never)
        expect(console.error).toHaveBeenCalled()
        // 控制台里拿到的是 Error 对象本身（JSON.stringify 会把它序列化成 {}），按 message 读
        const logged = vi
            .mocked(console.error)
            .mock.calls.flat()
            .map((value) => (value instanceof Error ? value.message : String(value)))
            .join(' ')
        expect(logged).toContain('SECRET_TOKEN_LEAK')
    })

    it('兜底样式写在自己身上：不加载 admin.css 也有字号、内边距与主色', () => {
        // 本文件不 import 任何样式表，渲染环境等同于「运营端样式还没加载」：兜底不许靠 .empty
        const html = fallbackHtml(boundaryOf('正常内容'))

        expect(html).not.toContain('class="empty"')
        expect(html).toMatch(/style="[^"]*font-size:13px/)
        expect(html).toMatch(/style="[^"]*padding:30px 16px/)
        expect(html).toContain('var(--text-primary')
        expect(html).toContain('页面出了点问题，请重试。')
    })

    it('点重试清掉错误并换 key，子树重新挂载', () => {
        const boundary = boundaryOf('正常内容')
        fallbackHtml(boundary)
        const before = boundary.state.attempt

        // 脱离真渲染器时把 setState 落成一次状态合并，行为与 React 对同一分支的处理一致
        boundary.setState = ((next: unknown) => {
            boundary.state = { ...boundary.state, ...(next as (prev: Boundary['state']) => object)(boundary.state) }
        }) as Boundary['setState']

        const retry = walk(boundary.render()).filter((el) => el.type === 'button' && childText(el.props.children).trim() === '重试')
        expect(retry).toHaveLength(1)
        ;(retry[0].props.onClick as () => void)()

        expect(boundary.state.failed).toBe(false)
        expect(boundary.state.attempt).toBe(before + 1)
        const html = renderToStaticMarkup(boundary.render() as JSX.Element)
        expect(html).toContain('正常内容')
        expect(html).not.toContain('这一块没有渲染出来')
    })
})

describe('兜底的重试有上限：确定性错误不许在崩溃与兜底之间来回循环', () => {
    /** 脱离真渲染器时把 setState 落成一次状态合并，与 React 对同一分支的处理一致。 */
    const mergeState = (boundary: Boundary) => {
        boundary.setState = ((next: unknown) => {
            if (next === null) return
            // 两种写法都要落成一次状态合并：retry 传 updater，恢复归零传的是对象。
            const patch = typeof next === 'function' ? (next as (prev: Boundary['state']) => object)(boundary.state) : (next as object)
            boundary.state = { ...boundary.state, ...patch }
        }) as Boundary['setState']
    }

    const retryButton = (boundary: Boundary) =>
        walk(boundary.render()).filter((el) => el.type === 'button' && childText(el.props.children).trim() === '重试')

    /** 点一次重试，再让子树照旧抛错：真 React 里「重试 → 渲染 → 抛错 → 兜底」就是这两步。 */
    const retryOnceThenThrow = (boundary: Boundary) => {
        const retry = retryButton(boundary)
        expect(retry).toHaveLength(1)
        ;(retry[0].props.onClick as () => void)()
        boundary.state = { ...boundary.state, ...ErrorBoundary.getDerivedStateFromError() }
    }

    it('连点两次重试后按钮禁用，并改口提示刷新整个页面', () => {
        const boundary = boundaryOf('正常内容')
        mergeState(boundary)
        fallbackHtml(boundary)

        retryOnceThenThrow(boundary)
        // 还没到顶：按钮照旧可点，也不该提前改口
        const midway = renderToStaticMarkup(boundary.render() as JSX.Element)
        expect(boundary.state.retries).toBe(1)
        expect(midway).not.toContain('disabled')
        expect(midway).not.toContain('刷新整个页面')

        retryOnceThenThrow(boundary)
        expect(boundary.state.retries).toBe(2)

        const capped = renderToStaticMarkup(boundary.render() as JSX.Element)
        expect(capped).toContain('刷新整个页面')
        expect(capped).toContain('disabled=""')
        expect(retryButton(boundary)).toHaveLength(1)

        // 提示里的次数必须与实际点过的次数一致：两次点击 = 两次重挂载，不是一次报错就抹掉额度
        expect(boundary.state.attempt).toBe(2)
        expect(boundary.state.retries).toBe(2)
        expect(capped).toContain(`重试 ${boundary.state.retries} 次`)

        // 到顶之后再点也不会有第三次尝试：循环到此为止
        const before = boundary.state.attempt
        ;(retryButton(boundary)[0].props.onClick as () => void)()
        expect(boundary.state.attempt).toBe(before)
        expect(boundary.state.failed).toBe(true)
    })

    it('子树恢复成功后计数归零：一次早期崩溃不会把之后的重试永久用光', () => {
        const boundary = boundaryOf('正常内容')
        mergeState(boundary)
        // 已经点满 2 次：此刻到顶
        boundary.state = { failed: true, attempt: 2, retries: 2 }
        expect(renderToStaticMarkup(boundary.render() as JSX.Element)).toContain('刷新整个页面')

        // 子树这一次真渲染成功：failed 由 true 落回 false，React 只在提交成功时才走 componentDidUpdate
        const prev = { ...boundary.state }
        boundary.state = { ...prev, failed: false }
        boundary.componentDidUpdate({ children: '正常内容' } as never, prev)

        expect(boundary.state.retries).toBe(0)
        expect(renderToStaticMarkup(boundary.render() as JSX.Element)).toContain('正常内容')

        // 之后再来一次全新错误：额度从零开始，按钮可点、也不许改口
        boundary.state = { ...boundary.state, ...ErrorBoundary.getDerivedStateFromError() }
        const fresh = renderToStaticMarkup(boundary.render() as JSX.Element)
        expect(fresh).not.toContain('刷新整个页面')
        expect(fresh).not.toContain('disabled')
        expect(retryButton(boundary)).toHaveLength(1)
    })

    it('onError 是补充上报：控制台那份照写，上报口自己抛错也吃不掉它', () => {
        const onError = vi.fn()
        const reported = new ErrorBoundary({ children: '正常内容' as never, onError }) as Boundary
        const error = new Error('REPORT_ME')
        reported.componentDidCatch(error, { componentStack: 'at Boom' } as never)

        expect(onError).toHaveBeenCalledTimes(1)
        expect(onError.mock.calls[0][0]).toBe(error)
        expect(console.error).toHaveBeenCalled()

        // 没接 onError：只写控制台，行为与改动前一致
        vi.mocked(console.error).mockClear()
        const plain = boundaryOf('正常内容')
        plain.componentDidCatch(new Error('CONSOLE_ME'), { componentStack: 'at Boom' } as never)
        expect(console.error).toHaveBeenCalledTimes(1)

        // 上报口自己抛错：原错误那条仍在控制台，上报口的失败另记一条
        vi.mocked(console.error).mockClear()
        const busted = new ErrorBoundary({
            children: '正常内容' as never,
            onError: () => {
                throw new Error('REPORTER_BROKE')
            },
        }) as Boundary
        busted.componentDidCatch(new Error('ORIGINAL'), { componentStack: 'at Boom' } as never)
        const logged = vi
            .mocked(console.error)
            .mock.calls.flat()
            .map((value) => (value instanceof Error ? value.message : String(value)))
            .join(' ')
        expect(logged).toContain('ORIGINAL')
        expect(logged).toContain('REPORTER_BROKE')
    })
})
