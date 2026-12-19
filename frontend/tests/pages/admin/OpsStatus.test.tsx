import { readFileSync } from 'node:fs'

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { renderToStaticMarkup } from 'react-dom/server'

import { ADMIN_TOKEN_KEY, stubAdminStorage } from '../../test/adminStorageStub'
import { createRenderHarness, withHarnessHooks } from '../../test/renderHarness'
import { textOf } from '../../support/text'

/**
 * 运营端页面没有 jsdom：用受控 hooks 把两个页面真的挂起来，读数状态从渲染出来的元素树上读。
 * fetch 换成按接口路径作答的桩，六个读数接口全失败 / 字段缺失都在这一层造出来。
 */
const RENDER = createRenderHarness()
const navigate = vi.fn()

vi.mock('react', async (importOriginal) => ({
    ...withHarnessHooks(await importOriginal<typeof import('react')>(), RENDER),
    useRef: (initial: unknown) => RENDER.hooks.useRef(initial),
}))

vi.mock('react-router-dom', () => ({ useNavigate: () => navigate, Link: () => null }))

const { default: AdminOpsStatus, FailureDetailModal, detailSummary, userMarkOf } = await import('@/pages/admin/OpsStatus')
const { default: AdminPlatformTasks } = await import('@/pages/admin/PlatformTasks')

const OPS_PATHS = ['/ops/status', '/ops/datasource-health', '/ops/notify-health', '/ops/failures', '/ops/version-stats', '/tasks']

type Stubbed = {
    ok: boolean
    status: number
    url: string
    headers: { get: () => string }
    json: () => Promise<unknown>
}

const okJson = (body: unknown): Stubbed => ({ ok: true, status: 200, url: 'http://test', headers: { get: () => '' }, json: async () => body })

const httpError = (status = 500): Stubbed => ({ ok: false, status, url: 'http://test', headers: { get: () => '' }, json: async () => ({}) })

function stubFetch(answer: (url: string) => Stubbed) {
    const stub = vi.fn((input: unknown) => Promise.resolve(answer(String(input))))
    vi.stubGlobal('fetch', stub)
    return stub
}

const requestedUrls = (stub: { mock: { calls: unknown[][] } }) => stub.mock.calls.map((call) => String(call[0]))

const pageText = () => textOf(RENDER.tree())

async function settle() {
    for (let turn = 0; turn < 40; turn += 1) {
        await Promise.resolve()
        if (RENDER.dirty()) RENDER.round()
    }
}

async function mountPage(page: unknown) {
    RENDER.mount(page as () => unknown)
    RENDER.round()
    await settle()
}

const OPS_OK: Array<[string, unknown]> = [
    [
        '/ops/status',
        {
            service: { status: 'ok', version: '1.0.0', pid: 1, started_at: '2026-11-05 08:00', uptime_sec: 3600 },
            database: { status: 'ok', pool: { size: 5, checked_out: 1, overflow: 0 }, tables: 20, size_bytes: 1, size_mb: 12.5, slow_queries: 0 },
            security: { login_failures: 0, locked: 0, alerts: 0 },
            alerts: [],
            generated_at: '2026-11-05 09:00',
            viewer: { email: 'ops@example.com' },
        },
    ],
    ['/ops/datasource-health', { status: 'ok', items: [], degraded: [], note: '', viewer: { email: 'ops@example.com' } }],
    ['/ops/notify-health', { status: 'ok', channels: [], enabled: [], degraded: [], viewer: { email: 'ops@example.com' } }],
    [
        '/ops/failures',
        { window_hours: 24, total: 0, categories: [], sources: { reports: 0, scheduled_analyses: 0 }, viewer: { email: 'ops@example.com' } },
    ],
    ['/ops/version-stats', { window_hours: 24, total: 0, versions: [], ip_segments: [], active_ips: 0, viewer: { email: 'ops@example.com' } }],
    ['/tasks', { items: [], count: 0, task_types: [], running: 0, viewer: { email: 'ops@example.com' } }],
]

const SESSION = { email: 'ops@example.com', role: 'super_admin', permissions: ['*'], must_change_password: false, totp_enabled: true, admin_path: 'admin', session_hours: 12, lock_seconds_left: 0 }

function answerFrom(table: Array<[string, unknown]>) {
    return (url: string): Stubbed => {
        const hit = table.find(([path]) => url.includes(path))
        return hit ? okJson(hit[1]) : okJson(SESSION)
    }
}

beforeEach(() => {
    navigate.mockReset()
    vi.spyOn(console, 'error').mockImplementation(() => {})
})

afterEach(() => {
    RENDER.reset()
    vi.unstubAllGlobals()
    vi.restoreAllMocks()
})

describe('运行状态页：读失败不许说成读取中或没有告警', () => {
    it('六个读数接口全失败：内层区块只报失败，不出现「正在读取」「没有告警」「没有用户级任务失败」', async () => {
        const fetchStub = stubFetch(() => httpError(500))
        await mountPage(AdminOpsStatus)

        const urls = requestedUrls(fetchStub)
        for (const path of OPS_PATHS) {
            expect(urls.some((url) => url.includes(path)), `没有请求到 ${path}`).toBe(true)
        }

        const text = pageText()
        expect(text).not.toContain('正在读取')
        expect(text).not.toContain('没有告警')
        expect(text).not.toContain('最近 24 小时没有用户级任务失败')
        expect(text).not.toContain('暂无上报')
        expect(text).not.toContain('已配置数据源全部正常')
        expect(text).not.toContain('最近 24 小时无平台任务失败')
        expect(text).not.toContain('最高一类占比')
    })

    it('读失败时每一块都给出具名的失败文案', async () => {
        stubFetch(() => httpError(500))
        await mountPage(AdminOpsStatus)

        const text = pageText()
        expect(text).toContain('服务暂时不可用，请稍后重试')
        expect(text).toContain('任务健康矩阵读取失败')
        expect(text).toContain('用户级失败分类读取失败')
        expect(text).toContain('告警明细读取失败')
        expect(text).toContain('这次请求没有读回来，本块读数不可用。')
        expect(text).toContain('数据库读数读取失败，本块读数不可用。')
        expect(text).toContain('告警与登录安全读数读取失败，本块读数不可用。')
    })

    it('六个接口都读到时，「没有告警」「没有用户级任务失败」照旧出现', async () => {
        stubFetch(answerFrom(OPS_OK))
        await mountPage(AdminOpsStatus)

        const text = pageText()
        expect(text).toContain('没有告警')
        expect(text).toContain('最近 24 小时没有用户级任务失败')
        expect(text).toContain('已配置数据源全部正常')
        expect(text).toContain('0 个平台任务')
        expect(text).not.toContain('读取失败')
    })
})

describe('平台任务页：读数缺失不许渲染 undefined', () => {
    it('running 字段缺失：不出现 undefined，也不当成 0', async () => {
        stubFetch(
            answerFrom([
                ['/tasks', { items: [], count: 0, task_types: [], viewer: { email: 'ops@example.com' } }],
            ])
        )
        await mountPage(AdminPlatformTasks)

        const text = pageText()
        expect(text).not.toContain('undefined')
        expect(text).not.toContain('0 个运行中')
        expect(text).toContain('正在读取…')
        expect(text).toContain('没有可展示的平台任务')
    })

    it('平台任务接口失败：不说「正在读取」，也不说「没有可展示的平台任务」', async () => {
        stubFetch(() => httpError(500))
        await mountPage(AdminPlatformTasks)

        const text = pageText()
        expect(text).not.toContain('正在读取')
        expect(text).not.toContain('没有可展示的平台任务')
        expect(text).toContain('服务暂时不可用，请稍后重试')
        expect(text).toContain('读取失败')
    })
})

const ADMIN_PAGE_PATHS = ['/users', '/operators']

/** 只让账号列表这类接口失败，页面外壳要的会话读数照旧成功。 */
function failOnly(paths: string[]) {
    return (url: string): Stubbed =>
        paths.some((path) => url.includes(path)) ? httpError(500) : okJson(SESSION)
}

describe('用户页与运营账号页：首屏读失败不许停在「正在读取…」', () => {
    it('用户页首屏读到 500：出现失败文案，不出现「正在读取」', async () => {
        stubFetch(failOnly(ADMIN_PAGE_PATHS))
        const { default: AdminUsers } = await import('@/pages/admin/Users')
        await mountPage(AdminUsers)

        const text = pageText()
        expect(text).toContain('读取失败')
        expect(text).toContain('服务暂时不可用，请稍后重试')
        expect(text).not.toContain('正在读取')
        expect(text).not.toContain('没有匹配的账号')
    })

    it('运营账号页首屏读到 500：出现失败文案，不出现「正在读取」也不说「还没有运营账号」', async () => {
        stubFetch(failOnly(ADMIN_PAGE_PATHS))
        // 运营账号已并入系统配置内容区：挂无页头、无整页外壳的 OperatorsPanel，它自己不读路由。
        const { OperatorsPanel } = await import('@/pages/admin/Operators')
        await mountPage(OperatorsPanel)

        const text = pageText()
        expect(text).toContain('读取失败')
        expect(text).toContain('服务暂时不可用，请稍后重试')
        expect(text).not.toContain('正在读取')
        expect(text).not.toContain('还没有运营账号')
    })

    it('运营账号页读到空：照旧说「还没有运营账号」', async () => {
        stubFetch(
            answerFrom([
                ['/operators', { items: [], total: 0, page: 1, page_size: 20, pages: 0, super_admin_count: 0, viewer: { email: 'ops@example.com' } }],
            ])
        )
        const { OperatorsPanel } = await import('@/pages/admin/Operators')
        await mountPage(OperatorsPanel)

        const text = pageText()
        expect(text).toContain('还没有运营账号')
        expect(text).not.toContain('读取失败')
    })
})

describe('运行状态页：失败次数缺字段不把 undefined 印给用户', () => {
    it('failures 只给了 categories：标题不出现 undefined，按读取中处理', async () => {
        stubFetch(
            answerFrom([
                ['/ops/failures', { categories: [], viewer: { email: 'ops@example.com' } }],
                ...OPS_OK.filter(([path]) => !path.includes('/ops/failures')),
            ])
        )
        await mountPage(AdminOpsStatus)

        const text = pageText()
        expect(text).not.toContain('undefined')
        expect(text).not.toContain('NaN')
        expect(text).toContain('正在读取…')
    })

    it('failures 读到 24 小时 3 次：标题照旧报出这两个数', async () => {
        stubFetch(
            answerFrom([
                ['/ops/failures', { window_hours: 24, total: 3, categories: [], viewer: { email: 'ops@example.com' } }],
                ...OPS_OK.filter(([path]) => !path.includes('/ops/failures')),
            ])
        )
        await mountPage(AdminOpsStatus)

        const text = pageText()
        expect(text).toContain('最近 24 小时 · 共 3 次')
        expect(text).toContain('最近 24 小时用户级任务失败 3 次')
    })
})

describe('列表页首屏还在读：说「正在读取」，不说「没有…」', () => {
    const never = () => new Promise<Stubbed>(() => {})

    it('用户页首屏还在读：说「正在读取」，不说「没有匹配的账号」', async () => {
        vi.stubGlobal('fetch', vi.fn(never))
        const { default: AdminUsers } = await import('@/pages/admin/Users')
        await mountPage(AdminUsers)

        const text = pageText()
        expect(text).toContain('正在读取用户列表')
        expect(text).not.toContain('没有匹配的账号')
    })

    it('运营账号页首屏还在读：说「正在读取」，不说「还没有运营账号」', async () => {
        vi.stubGlobal('fetch', vi.fn(never))
        const { OperatorsPanel } = await import('@/pages/admin/Operators')
        await mountPage(OperatorsPanel)

        const text = pageText()
        expect(text).toContain('正在读取账号列表')
        expect(text).not.toContain('还没有运营账号')
    })

    it('用户页读到空：照旧说「没有匹配的账号」，不说读取中、不说失败', async () => {
        stubFetch(
            answerFrom([
                [
                    '/users',
                    {
                        items: [],
                        total: 0,
                        page: 1,
                        page_size: 20,
                        pages: 0,
                        subscription: { available: true, reason: null },
                        viewer: { email: 'ops@example.com' },
                    },
                ],
            ])
        )
        const { default: AdminUsers } = await import('@/pages/admin/Users')
        await mountPage(AdminUsers)

        const text = pageText()
        expect(text).toContain('没有匹配的账号')
        expect(text).toContain('调整筛选条件后重新查询。')
        expect(text).not.toContain('正在读取用户列表')
        expect(text).not.toContain('用户列表读取失败')
    })

    it('支付订单页首屏还在读：表格里说「正在读取」，不说「没有匹配的订单」', async () => {
        vi.stubGlobal('fetch', vi.fn(never))
        const { default: AdminOrders } = await import('@/pages/admin/Orders')
        await mountPage(AdminOrders)

        const text = pageText()
        expect(text).toContain('正在读取…')
        expect(text).not.toContain('没有匹配的订单')
    })
})

/* ── 失败明细：分类行可点开，弹窗带 error 原文与用户标识 ────────────── */

type TreeEl = { type: unknown; props: Record<string, unknown> }

const isEl = (value: unknown): value is TreeEl =>
    typeof value === 'object' && value !== null && '$$typeof' in (value as object) && 'props' in (value as object)

/** 元素 key 挂在元素对象本身上、不进 props：服务端渲染看不见它，判重只能在元素树上读。 */
const keyOf = (el: TreeEl): string | null => (el as TreeEl & { key?: string | null }).key ?? null

/** 只在元素树的 children 上走：harness 不展开子组件，命中判据交给调用方按 props 自述。 */
function findAll(node: unknown, hit: (el: TreeEl) => boolean, out: TreeEl[] = []): TreeEl[] {
    if (Array.isArray(node)) {
        for (const child of node) findAll(child, hit, out)
        return out
    }
    if (!isEl(node)) return out
    if (hit(node)) out.push(node)
    findAll(node.props.children, hit, out)
    return out
}

const FAILURE_AGGREGATE = {
    window_hours: 24,
    total: 6,
    categories: [{ reason: '数据源超时', count: 6, share: 1 }],
    sources: { reports: 6, scheduled_analyses: 0 },
    viewer: { email: 'ops@example.com' },
}

const DETAIL_OK = {
    reason: '数据源超时',
    window_hours: 24,
    count: 6,
    // 后端回的扫描条数：这一份明细扫到的 6 行全落在本分类，所以它等于 count、没截断
    scanned: 6,
    limit: 50,
    truncated: false,
    items: [
        {
            error: '数据源超时：read timed out',
            count: 4,
            first_seen: '2026-11-14T22:00:00+00:00',
            last_seen: '2026-11-14T23:30:00+00:00',
            user_id: 'U-0001',
            user_email: 'dropper@example.com',
        },
        {
            error: '数据源超时：timeout',
            count: 2,
            first_seen: '2026-11-14T21:00:00+00:00',
            last_seen: '2026-11-14T23:00:00+00:00',
            user_id: 'U-GHOST',
            user_email: null,
        },
    ],
    viewer: { email: 'ops@example.com' },
}

/** 明细路径必须排在聚合路径前面：`includes` 的先后决定谁先命中 `/ops/failures` 这一截。 */
const failureTable = (detail: unknown = DETAIL_OK): Array<[string, unknown]> => [
    ['/ops/failures/detail', detail],
    ['/ops/failures', FAILURE_AGGREGATE],
    ...OPS_OK.filter(([path]) => !path.includes('/ops/failures')),
]

const detailUrls = (stub: { mock: { calls: unknown[][] } }) =>
    requestedUrls(stub).filter((url) => url.includes('/ops/failures/detail'))

const failureRows = () => findAll(RENDER.tree(), (el) => el.props.role === 'button')

const detailModal = () => findAll(RENDER.tree(), (el) => el.type === FailureDetailModal)[0]

describe('运行状态页：失败原因分类可点出明细', () => {
    it('分类行是 role=button 且可聚焦：6 条同一分类的失败照聚合行渲染', async () => {
        stubFetch(answerFrom(failureTable()))
        await mountPage(AdminOpsStatus)

        const rows = failureRows()
        expect(rows).toHaveLength(1)
        expect(rows[0].props.tabIndex).toBe(0)
        expect(textOf(rows[0])).toContain('数据源超时')
        expect(textOf(rows[0])).toContain('6 次')
        expect(detailModal().props.show).toBe(false)
    })

    it('点一下分类行：请求明细端点，弹窗里是 6 次 + error 原文 + 用户标识', async () => {
        const fetchStub = stubFetch(answerFrom(failureTable()))
        await mountPage(AdminOpsStatus)
        expect(detailUrls(fetchStub)).toHaveLength(0)

        ;(failureRows()[0].props.onClick as () => void)()
        await settle()

        const asked = detailUrls(fetchStub).map((url) => decodeURIComponent(url))
        expect(asked.some((url) => url.includes('reason=数据源超时')), asked.join(' | ')).toBe(true)
        expect(asked.some((url) => url.includes('hours=24')), asked.join(' | ')).toBe(true)

        const modal = detailModal()
        expect(modal.props.show).toBe(true)
        expect(modal.props.reason).toBe('数据源超时')
        const read = modal.props.read as { data: typeof DETAIL_OK; error: string | null }
        expect(read.error).toBeNull()
        expect(read.data.count).toBe(6)
        expect(read.data.items[0].error).toBe('数据源超时：read timed out')
        expect(read.data.items[0].user_email).toBe('dropper@example.com')
        expect(pageText()).toContain('明细仅运营端可见，含用户标识；聚合不含。')
    })

    it('回车与空格都能开：别的键既不请求明细也不拦默认行为', async () => {
        const fetchStub = stubFetch(answerFrom(failureTable()))
        await mountPage(AdminOpsStatus)
        const keyDown = failureRows()[0].props.onKeyDown as (event: { key: string; preventDefault: () => void }) => void
        let prevented = 0
        const preventDefault = () => {
            prevented += 1
        }

        keyDown({ key: 'Enter', preventDefault })
        keyDown({ key: ' ', preventDefault })
        keyDown({ key: 'a', preventDefault })
        await settle()

        expect(detailUrls(fetchStub)).toHaveLength(2)
        expect(prevented).toBe(2)
        expect(detailModal().props.show).toBe(true)
    })

    it('分类次数为 0：那一行不渲染，文案照旧「最近 24 小时没有用户级任务失败」', async () => {
        stubFetch(
            answerFrom([
                [
                    '/ops/failures',
                    { window_hours: 24, total: 0, categories: [], sources: { reports: 0, scheduled_analyses: 0 }, viewer: { email: 'ops@example.com' } },
                ],
                ...OPS_OK.filter(([path]) => !path.includes('/ops/failures')),
            ])
        )
        await mountPage(AdminOpsStatus)

        expect(failureRows()).toHaveLength(0)
        expect(pageText()).toContain('最近 24 小时没有用户级任务失败')
        expect(detailModal().props.show).toBe(false)
    })

    it('明细接口回 401：令牌被清空，提示与其它接口同一句', async () => {
        const store = stubAdminStorage('admin-token-expired')
        vi.stubGlobal(
            'fetch',
            vi.fn((input: unknown) => {
                const url = String(input)
                if (url.includes('/ops/failures/detail')) return Promise.resolve(httpError(401))
                return Promise.resolve(answerFrom(failureTable())(url))
            })
        )
        await mountPage(AdminOpsStatus)
        expect(store.get(ADMIN_TOKEN_KEY)).toBe('admin-token-expired')

        ;(failureRows()[0].props.onClick as () => void)()
        await settle()

        const read = detailModal().props.read as { data: unknown; error: string | null }
        expect(read.data).toBeNull()
        expect(read.error).toBe('运营端登录状态已失效，请重新登录')
        expect(store.get(ADMIN_TOKEN_KEY) ?? null).toBeNull()
    })

    it('连着开两次同一分类：后发的响应落地，先发的慢响应被丢掉', async () => {
        const pending: Array<(body: unknown) => void> = []
        vi.stubGlobal(
            'fetch',
            vi.fn((input: unknown) => {
                const url = String(input)
                if (!url.includes('/ops/failures/detail')) return Promise.resolve(answerFrom(failureTable())(url))
                return new Promise<Stubbed>((resolve) => pending.push((body) => resolve(okJson(body))))
            })
        )
        await mountPage(AdminOpsStatus)
        const open = failureRows()[0].props.onClick as () => void

        open()
        await settle()
        open()
        await settle()
        expect(pending).toHaveLength(2)

        pending[1]({ ...DETAIL_OK, count: 2, items: [DETAIL_OK.items[1]] })
        await settle()
        expect((detailModal().props.read as { data: { count: number } }).data.count).toBe(2)

        pending[0]({ ...DETAIL_OK, count: 9, items: DETAIL_OK.items })
        await settle()
        expect((detailModal().props.read as { data: { count: number } }).data.count).toBe(2)
        expect(pageText()).not.toContain('共 9 次')
    })

    it('关掉弹窗：在途请求作废，晚到的响应不会把弹窗重新顶开', async () => {
        const pending: Array<(body: unknown) => void> = []
        vi.stubGlobal(
            'fetch',
            vi.fn((input: unknown) => {
                const url = String(input)
                if (!url.includes('/ops/failures/detail')) return Promise.resolve(answerFrom(failureTable())(url))
                return new Promise<Stubbed>((resolve) => pending.push((body) => resolve(okJson(body))))
            })
        )
        await mountPage(AdminOpsStatus)
        ;(failureRows()[0].props.onClick as () => void)()
        await settle()
        expect(detailModal().props.show).toBe(true)

        ;(detailModal().props.onClose as () => void)()
        await settle()
        expect(detailModal().props.show).toBe(false)

        pending[0](DETAIL_OK)
        await settle()
        expect(detailModal().props.show).toBe(false)
    })

    it('明细读失败：弹窗照样开，只说读取失败，不把次数印成 0', async () => {
        const fetchStub = vi.fn((input: unknown) =>
            Promise.resolve(String(input).includes('/ops/failures/detail') ? httpError(500) : answerFrom(failureTable())(String(input)))
        )
        vi.stubGlobal('fetch', fetchStub)
        await mountPage(AdminOpsStatus)

        ;(failureRows()[0].props.onClick as () => void)()
        await settle()

        const read = detailModal().props.read as { data: unknown; error: string | null }
        expect(read.data).toBeNull()
        // 明细走同一条 request()：文案就是共用的那句兜底，不再有页面自己的一套
        expect(read.error).toBe('服务暂时不可用，请稍后重试')
    })
})

const ADMIN_API_SOURCE = readFileSync(new URL('../../../src/services/adminApi.ts', import.meta.url), 'utf8')

/** 取出 `export interface Name { … }` 连同它头上那段文档注释：注释与字段要一起看，注释写错比字段缺失更危险。 */
function interfaceBlock(source: string, name: string): string {
    const head = source.indexOf(`export interface ${name} {`)
    if (head < 0) throw new Error(`源码里找不到 ${name}`)
    const doc = source.lastIndexOf('/**', head)
    const close = source.indexOf('\n}', head)
    if (close < 0) throw new Error(`${name} 的接口体没有闭合`)
    return source.slice(doc < 0 ? head : doc, close)
}

describe('失败明细接口类型：字段与注释都不许说谎', () => {
    it('AdminFailureDetail 带 scanned：后端返回体里那个字段不再被类型漏掉', () => {
        const block = interfaceBlock(ADMIN_API_SOURCE, 'AdminFailureDetail')
        expect(block).toContain('scanned: number')
        // 前提钉死：抓到的是失败明细那一份类型，不是别的同名片段
        expect(block).toContain('truncated: boolean')
        expect(block).toContain('items: AdminFailureDetailRow[]')
    })

    it('注释不再说总数字段会退化：它讲清总数是窗口内真实次数，明细扫到多少看 scanned', () => {
        const block = interfaceBlock(ADMIN_API_SOURCE, 'AdminFailureDetail')
        expect(block).toContain('窗口内的真实次数')
        expect(block).toContain('scanned')
        // 上一轮改的是实现，这两句是改之前的旧行为，留着就是让后来人照着错的读
        expect(block).not.toContain('退化成')
        expect(block).not.toContain('别拿它当全窗口总数做占比')
    })
})

describe('运行状态页：明细窗口必须与聚合行同一个，不许静默落回后端默认', () => {
    it('聚合读失败：分类行不可点、明细端点一次都没请求，块里有明确提示', async () => {
        const fetchStub = stubFetch((url) => (url.includes('/ops/failures') ? httpError(500) : answerFrom(OPS_OK)(url)))
        await mountPage(AdminOpsStatus)

        expect(requestedUrls(fetchStub).some((url) => url.includes('/ops/failures'))).toBe(true)
        expect(requestedUrls(fetchStub).some((url) => url.includes('/ops/failures/detail'))).toBe(false)
        expect(failureRows()).toHaveLength(0)

        const text = pageText()
        expect(text).toContain('用户级失败分类读取失败')
        expect(text).toContain('明细入口暂不可点')
        // 弹窗也不许被顶开：没有窗口就没有「最近 N 小时」这句可写
        expect(detailModal().props.show).toBe(false)
    })

    it('聚合读到分类却缺 window_hours：行照渲染但不可点，明细端点一次都没请求', async () => {
        const fetchStub = stubFetch(
            answerFrom([
                [
                    '/ops/failures',
                    {
                        total: 6,
                        categories: [{ reason: '数据源超时', count: 6, share: 1 }],
                        sources: { reports: 6, scheduled_analyses: 0 },
                        viewer: { email: 'ops@example.com' },
                    },
                ],
                ...OPS_OK.filter(([path]) => !path.includes('/ops/failures')),
            ])
        )
        await mountPage(AdminOpsStatus)

        // 行还在（分类读到了），但既没有 role=button 也没有点击回调：入口不可点
        expect(pageText()).toContain('数据源超时')
        expect(failureRows()).toHaveLength(0)
        expect(findAll(RENDER.tree(), (el) => el.props['aria-label'] === '查看「数据源超时」的失败明细')).toHaveLength(0)
        expect(detailUrls(fetchStub)).toHaveLength(0)
        expect(pageText()).toContain('明细入口暂不可点')
    })

    it('聚合窗口 48 小时（后端默认 24）：请求带 hours=48，弹窗与聚合行同一个数', async () => {
        const fetchStub = stubFetch(
            answerFrom([
                ['/ops/failures/detail', { ...DETAIL_OK, window_hours: 48 }],
                ['/ops/failures', { ...FAILURE_AGGREGATE, window_hours: 48 }],
                ...OPS_OK.filter(([path]) => !path.includes('/ops/failures')),
            ])
        )
        await mountPage(AdminOpsStatus)

        const row = failureRows()[0]
        expect(textOf(row)).toContain('6 次')
        ;(row.props.onClick as () => void)()
        await settle()

        const asked = detailUrls(fetchStub).map((url) => decodeURIComponent(url))
        expect(asked).toHaveLength(1)
        expect(asked[0]).toContain('hours=48')
        expect(asked[0]).not.toContain('hours=24')

        const read = detailModal().props.read as { data: typeof DETAIL_OK; error: string | null }
        expect(read.error).toBeNull()
        expect(read.data.window_hours).toBe(48)
        // 聚合行那句与弹窗那句必须是同一个 48：一个读聚合、一个读明细，任一处取了默认值都会错开
        expect(pageText()).toContain('最近 48 小时 · 共 6 次')
        expect(detailSummary(read.data, read.error)).toBe('最近 48 小时共 6 次')
        const html = renderToStaticMarkup(
            <FailureDetailModal reason="数据源超时" show read={{ data: read.data, error: read.error }} onClose={() => undefined} />
        )
        expect(html).toContain('最近 48 小时共 6 次')
        expect(html).not.toContain('最近 24 小时共 6 次')
    })
})

describe('失败明细弹窗：真渲染出来的元素与文案', () => {
    const render = (props: { show: boolean; read: { data: typeof DETAIL_OK | null; error: string | null } | null }) =>
        renderToStaticMarkup(
            <FailureDetailModal
                reason="数据源超时"
                show={props.show}
                read={props.read}
                onClose={() => undefined}
            />
        )

    it('关着的时候整块不渲染', () => {
        expect(render({ show: false, read: null })).toBe('')
    })

    it('整个弹窗只有一个 role=dialog：语义由 Modal 给，声明 aria-modal 的那一层装着关闭按钮与页脚', () => {
        const html = render({ show: true, read: { data: DETAIL_OK, error: null } })
        const dialogs = html.match(/<div[^>]*role="dialog"[^>]*>/g) ?? []
        expect(dialogs).toHaveLength(1)
        // 说得上「外面都不可访问」的必须是遮罩那层：头（含关闭按钮）、体、脚都在它里面
        expect(dialogs[0]).toContain('modal-mask')
        expect(dialogs[0]).toContain('aria-modal="true"')
        expect(html.match(/aria-modal/g)).toHaveLength(1)
        const at = html.indexOf(dialogs[0])
        expect(html.indexOf('aria-label="关闭"')).toBeGreaterThan(at)
        expect(html.indexOf('modal-foot')).toBeGreaterThan(at)
        // 标题走 Modal 的标题位：弹窗体里不再自己写一个标题元素
        expect(html.match(/class="modal-title"/g)).toHaveLength(1)
        expect(html.match(/<h3/g)).toHaveLength(1)
        expect(html).toContain('失败明细：数据源超时')
    })

    it('开着的时候带 role=dialog，含 6 次、error 原文与用户标识', () => {
        const html = render({ show: true, read: { data: DETAIL_OK, error: null } })
        expect(html).toContain('role="dialog"')
        expect(html).toContain('最近 24 小时共 6 次')
        expect(html).toContain('数据源超时：read timed out')
        expect(html).toContain('dropper@example.com')
        expect(html).toContain('U-GHOST')
        expect(html).toContain('失败原文')
        expect(html).toContain('明细仅运营端可见，含用户标识；聚合不含。')
    })

    it('总数是窗口内的真实次数，不是扫到的条数：截断时先说真实总数，再说显示了几条', () => {
        const items = Array.from({ length: DETAIL_OK.limit }, () => DETAIL_OK.items[0])
        // 明细各行加起来只有 200 次（50 组 × 4 次），`scanned` 也是 200；标题必须说 612 次
        expect(detailSummary({ ...DETAIL_OK, count: 612, scanned: 200, items, truncated: true }, null)).toBe(
            '最近 24 小时共 612 次，仅显示前 50 条（明细只扫到其中 200 次）'
        )
        const html = render({
            show: true,
            read: { data: { ...DETAIL_OK, count: 612, scanned: 200, items, truncated: true }, error: null },
        })
        expect(html).toContain('最近 24 小时共 612 次，仅显示前 50 条')
        expect(html).not.toContain('共 200 次')
        expect(html).not.toContain('共 6 次')
    })

    it('明细被截断：顶部读数补一句「仅显示前 N 条」，不让人以为这一类只有这么多', () => {
        const items = Array.from({ length: DETAIL_OK.limit }, () => DETAIL_OK.items[0])
        const html = render({
            show: true,
            read: { data: { ...DETAIL_OK, count: 612, scanned: 200, items, truncated: true }, error: null },
        })
        expect(html).toContain('最近 24 小时共 612 次，仅显示前 50 条')
        expect(html).toContain('数据源超时：read timed out')
    })

    it('两个方向的截断分开说：扫描上限咬住时点名扫到多少次，组数超 limit 时不带那句', () => {
        const items = Array.from({ length: DETAIL_OK.limit }, () => DETAIL_OK.items[0])
        // 扫到的比真实次数少：明细只是这一类的一部分，光说「仅显示前 50 条」会被读成后面还有行
        expect(detailSummary({ ...DETAIL_OK, count: 612, scanned: 200, items, truncated: true }, null)).toBe(
            '最近 24 小时共 612 次，仅显示前 50 条（明细只扫到其中 200 次）'
        )
        // 扫全了、只是组数多过 limit：这一类已经全扫过，不出现「只扫到」那句
        const full = Array.from({ length: DETAIL_OK.limit }, (_, at) => ({ ...DETAIL_OK.items[0], count: at + 1 }))
        expect(detailSummary({ ...DETAIL_OK, count: 1275, scanned: 1275, items: full, truncated: true }, null)).toBe(
            '最近 24 小时共 1275 次，仅显示前 50 条'
        )
    })

    it('扫描上限先咬住时按真显示的行数说话，不印一个屏幕上没有的数', () => {
        // 真实 3 次、扫描只扫到其中 2 次、归并成 1 组：行数比 `limit` 少得多，读数只能照实说 1 条
        const scannedOnly = { ...DETAIL_OK.items[0], count: 2 }
        const html = render({
            show: true,
            read: { data: { ...DETAIL_OK, count: 3, scanned: 2, items: [scannedOnly], truncated: true }, error: null },
        })
        expect(html).toContain('最近 24 小时共 3 次，仅显示前 1 条（明细只扫到其中 2 次）')
        expect(html).not.toContain('仅显示前 50 条')
    })

    it('无主行的用户标识是破折号而不是空白：None、空串、纯空白都不当账号 ID 展示', () => {
        const orphan = {
            error: '数据源超时：timeout',
            count: 2,
            first_seen: '2026-11-14T21:00:00+00:00',
            last_seen: '2026-11-14T21:30:00+00:00',
            user_id: null,
            user_email: null,
        }
        expect(userMarkOf(orphan)).toBe('—')
        expect(userMarkOf({ ...orphan, user_id: '' })).toBe('—')
        expect(userMarkOf({ ...orphan, user_id: '   ' })).toBe('—')
        const html = render({ show: true, read: { data: { ...DETAIL_OK, count: 2, items: [orphan] }, error: null } })
        // 单元格里必须落一个破折号：留空或留空串都等于把「无主」印成「有个空 ID」
        expect(html).toContain('<span class="mono">—</span>')
    })

    it('两条原文与用户标识都相同的明细行：key 各不相同，React 不会把两行当成一行', () => {
        const items = [
            {
                error: '数据源超时：timeout',
                count: 3,
                first_seen: '2026-11-14T21:00:00+00:00',
                last_seen: '2026-11-14T21:30:00+00:00',
                user_id: null,
                user_email: null,
            },
            {
                error: '数据源超时：timeout',
                count: 2,
                first_seen: '2026-11-14T22:00:00+00:00',
                last_seen: '2026-11-14T22:30:00+00:00',
                user_id: null,
                user_email: null,
            },
        ]
        const tree = FailureDetailModal({
            reason: '数据源超时',
            show: true,
            read: { data: { ...DETAIL_OK, count: 5, items }, error: null },
            onClose: () => undefined,
        })
        // key 挂在元素对象上、不进 HTML，服务端渲染看不见它；而重 key 正是 duplicate key 告警的成因
        const rows = findAll(tree, (el) => el.type === 'tr' && keyOf(el) !== null)
        const keys = rows.map(keyOf)
        expect(keys).toHaveLength(2)
        expect(new Set(keys).size).toBe(2)
        // 两行内容各自正确：组内序号进 key 之后，次数与时序右移或左移一格都会在这里露出来
        expect(textOf(rows[0])).toContain('3 次')
        expect(textOf(rows[0])).toContain('2026-11-14 21:00')
        expect(textOf(rows[1])).toContain('2 次')
        expect(textOf(rows[1])).toContain('2026-11-14 22:00')
    })

    it('用户标识与顶部读数：邮箱优先、只有 ID 用 ID、都没有给破折号；没读回来说读取中', () => {
        expect(userMarkOf(DETAIL_OK.items[0])).toBe('dropper@example.com')
        expect(userMarkOf(DETAIL_OK.items[1])).toBe('U-GHOST')
        expect(userMarkOf({ error: null, count: 1, first_seen: null, last_seen: null, user_id: null, user_email: null })).toBe('—')
        expect(detailSummary(null, null)).toBe('正在读取…')
        expect(detailSummary(null, 'boom')).toBe('读取失败')
        expect(detailSummary(DETAIL_OK, null)).toBe('最近 24 小时共 6 次')
        expect(detailSummary({ ...DETAIL_OK, truncated: true }, null)).toBe('最近 24 小时共 6 次，仅显示前 2 条')
        // 次数是真的、明细一行都没扫到：这时候只说「共 6 次」会被读成「这一类只有这么多」
        expect(detailSummary({ ...DETAIL_OK, truncated: true, items: [] }, null)).toBe('最近 24 小时共 6 次，明细未显示')
    })
})

const OPS_SOURCE = readFileSync(new URL('../../../src/pages/admin/OpsStatus.tsx', import.meta.url), 'utf8')

/** 取出 `export default function Name(…) { … }` 花括号里的文本；跳过字符串与注释，免得括号数错。 */
function componentBody(source: string, name: string): string {
    const head = source.indexOf(`export default function ${name}(`)
    if (head < 0) throw new Error(`源码里找不到 ${name}`)
    const open = source.indexOf('{', head)
    let depth = 0
    let quote: string | null = null
    for (let at = open; at < source.length; at += 1) {
        const char = source[at]
        if (quote) {
            if (char === '\\') at += 1
            else if (char === quote) quote = null
            continue
        }
        if (char === '/' && source[at + 1] === '/') {
            const end = source.indexOf('\n', at)
            at = end < 0 ? source.length : end
            continue
        }
        if (char === '/' && source[at + 1] === '*') {
            const end = source.indexOf('*/', at + 2)
            at = end < 0 ? source.length : end + 1
            continue
        }
        if (char === '"' || char === "'" || char === '`') {
            quote = char
            continue
        }
        if (char === '{') depth += 1
        else if (char === '}') {
            depth -= 1
            if (depth === 0) return source.slice(open + 1, at)
        }
    }
    throw new Error(`${name} 的函数体没有闭合`)
}

const HOOK_CALL = /(?:^|[^.\w])use[A-Z]\w*\s*[<(]/

const stripComments = (text: string) => text.replace(/\/\*[\s\S]*?\*\//g, ' ').replace(/\/\/[^\n]*/g, ' ')

/** 按括号深度切出顶层语句：只在深度 0 处按换行断开，字符串与注释里的括号不算数。 */
function topLevelStatements(body: string): string[] {
    const out: string[] = []
    let depth = 0
    let start = 0
    let quote: string | null = null
    for (let at = 0; at < body.length; at += 1) {
        const char = body[at]
        if (quote) {
            if (char === '\\') at += 1
            else if (char === quote) quote = null
            continue
        }
        if (char === '/' && body[at + 1] === '/') {
            const end = body.indexOf('\n', at)
            at = end < 0 ? body.length : end
            continue
        }
        if (char === '/' && body[at + 1] === '*') {
            const end = body.indexOf('*/', at + 2)
            at = end < 0 ? body.length : end + 1
            continue
        }
        if (char === '"' || char === "'" || char === '`') {
            quote = char
            continue
        }
        if ('([{'.includes(char)) depth += 1
        else if (')]}'.includes(char)) depth -= 1
        else if (char === '\n' && depth === 0) {
            out.push(body.slice(start, at))
            start = at + 1
        }
    }
    out.push(body.slice(start))
    return out
}

/** 第一处「普通语句之后再调 hook」的语句首行；hook 全在顶部时返回 null。 */
function firstHookAfterCode(body: string): string | null {
    let seenCode = false
    for (const statement of topLevelStatements(body)) {
        const code = stripComments(statement).trim()
        if (!code) continue
        if (!HOOK_CALL.test(code)) {
            seenCode = true
            continue
        }
        if (seenCode) return code.split('\n')[0].trim()
    }
    return null
}

describe('运行状态页：hook 全部在组件顶部无条件调用', () => {
    it('所有 use* 调用都排在第一个普通语句之前：中间夹一句早退分支就会红', () => {
        const body = componentBody(OPS_SOURCE, 'AdminOpsStatus')
        // 先把前提钉死：这几处 hook 真被读进了函数体，下面那句「全在顶部」才不是空转
        for (const hook of ['useAdminData(', 'useState<FailureDetailState', 'useRef(0', 'useEffect(']) {
            expect(body).toContain(hook)
        }
        expect(firstHookAfterCode(body)).toBeNull()
    })

    it('这条判据不是空转：把早退分支插到 useState 上面，它点得出后面那个 hook', () => {
        const mutated = [
            '    const page = useAdminData(load, fallback)',
            '    if (!page.data) return null',
            '    const [detail, setDetail] = useState(null)',
            '    const seq = useRef(0)',
            '    return null',
        ].join('\n')
        expect(firstHookAfterCode(mutated)).toBe('const [detail, setDetail] = useState(null)')
    })

    it('hook 先走、普通计算在后是合规写法：不算违规', () => {
        const healthy = ['    const [a, b] = useState(0)', '    useEffect(run, [])', '    const value = a ? b : 0'].join('\n')
        expect(firstHookAfterCode(healthy)).toBeNull()
    })
})
