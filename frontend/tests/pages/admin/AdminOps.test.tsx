import { readFileSync } from 'node:fs'

import { afterEach, describe, expect, it, vi } from 'vitest'
import { renderToStaticMarkup } from 'react-dom/server'
import { MemoryRouter } from 'react-router-dom'

import { createRenderHarness, withHarnessHooks } from '../../test/renderHarness'
import { RefreshAction, RefreshButton } from '@/pages/admin/adminUi'
import AdminDashboard from '@/pages/admin/Dashboard'
import AdminLogsAudit, { columnNames, hintOf, logQueryKey } from '@/pages/admin/LogsAudit'
import AdminMaintenance from '@/pages/admin/Maintenance'
import AdminOperators from '@/pages/admin/Operators'
import AdminOpsStatus, { levelBadge, percentOf, uptimeText } from '@/pages/admin/OpsStatus'
import AdminPlatformTasks from '@/pages/admin/PlatformTasks'
import { secondsOf, statusBadge } from '@/pages/admin/useAdminData'

function render(ui: JSX.Element) {
    return renderToStaticMarkup(<MemoryRouter>{ui}</MemoryRouter>)
}

function columnOrder(html: string, columns: string[]) {
    const head = html.slice(html.indexOf('<thead>'), html.indexOf('</thead>'))
    let cursor = -1
    for (const column of columns) {
        const at = head.indexOf(`<th>${column}</th>`)
        expect(at).toBeGreaterThan(cursor)
        cursor = at
    }
}

const SHELL_CLASSES = ['layout-main main-admin', 'page-head', 'page-head-row', 'card mt-16', 'table-scroll']

const tasksHtml = render(<AdminPlatformTasks />)

const opsHtml = render(<AdminOpsStatus />)

const auditHtml = render(<AdminLogsAudit initialView="audit" />)

const maintenanceHtml = render(<AdminMaintenance />)

describe('平台任务页', () => {
    it('renders the six reference columns under the console shell', () => {
        columnOrder(tasksHtml, ['任务名', '时间表', '上次执行时间', '上次结果', '状态', '操作'])
        for (const className of SHELL_CLASSES) {
            expect(tasksHtml).toContain(className)
        }
        expect(tasksHtml).toContain('查看记录')
        expect(tasksHtml).toContain('最近 5 次')
    })

    it('shows no demonstration rows before the interface answers', () => {
        expect(tasksHtml).not.toContain('选股每日')
        expect(tasksHtml).not.toContain('2026-10-26 08:31')
        expect(tasksHtml).toContain('正在读取…')
    })

    it('summarises durations and statuses with the shared helpers', () => {
        expect(secondsOf(42600)).toBe('42.6 秒')
        expect(secondsOf(null)).toBe('—')
        expect(statusBadge('success')).toBe('badge badge-emerald')
        expect(statusBadge('degraded')).toBe('badge badge-amber')
        expect(statusBadge('error')).toBe('badge badge-rose')
        expect(statusBadge('unknown')).toBe('badge badge-slate')
    })
})

describe('运行状态页', () => {
    it('renders the health matrix and alert columns', () => {
        columnOrder(opsHtml, ['任务', '上次执行', '耗时', '下次执行', '状态'])
        expect(opsHtml).toContain('时间</th><th>级别</th><th>类型</th><th>摘要</th>')
        expect(opsHtml).toContain('平台任务健康矩阵')
        expect(opsHtml).toContain('用户级任务失败原因分类')
        expect(opsHtml).toContain('数据库连接池与库体积')
        expect(opsHtml).toContain('告警与登录安全')
        expect(opsHtml).toContain('每 30 秒自动刷新')
    })

    it('renders loading placeholders instead of demonstration numbers', () => {
        expect(opsHtml).not.toContain('116.24.**.*')
        expect(opsHtml).not.toContain('2026-10-25 19:08')
        expect(opsHtml).toContain('正在读取…')
    })

    it('keeps the level badges, percentages and uptime wording in one place', () => {
        expect(levelBadge('ERROR')).toBe('badge badge-rose')
        expect(levelBadge('WARNING')).toBe('badge badge-amber')
        expect(levelBadge('INFO')).toBe('badge badge-slate')
        expect(percentOf(18, 50)).toBe(36)
        expect(percentOf(1, 0)).toBe(0)
        expect(uptimeText(90)).toBe('1 分')
        expect(uptimeText(7200)).toBe('2 小时 0 分')
        expect(uptimeText(90000)).toBe('1 天 1 小时')
    })
})

describe('日志与审计页', () => {
    it('renders the system log columns by default', () => {
        const html = render(<AdminLogsAudit />)
        columnOrder(html, ['时间', '级别', '来源', '消息'])
        for (const className of SHELL_CLASSES) {
            expect(html).toContain(className)
        }
        expect(html).toContain('系统日志')
        expect(html).toContain('操作审计')
        expect(html).toContain('登录日志')
    })

    it('renders the audit columns on the audit tab', () => {
        columnOrder(auditHtml, ['时间', '操作者', '动作', '对象', 'before / after'])
        expect(auditHtml).toContain('导出 CSV')
        expect(auditHtml).toContain('导出 JSON')
    })

    it('renders the login columns on the login tab', () => {
        columnOrder(render(<AdminLogsAudit initialView="login" />), ['时间', '账号', 'IP', '结果'])
    })

    it('keeps the column sets and hints in one place', () => {
        expect(columnNames('system')).toEqual(['时间', '级别', '来源', '消息'])
        expect(columnNames('audit')).toContain('操作者')
        expect(columnNames('login')).toEqual(['时间', '账号', 'IP', '结果'])
        expect(hintOf(null, 'audit')).toBe('正在读取…')
    })

    it('never renders demonstration log rows', () => {
        expect(auditHtml).not.toContain('2026-10-26 10:12:44')
        expect(auditHtml).not.toContain('admin***@example.com')
    })
})

describe('维护模式页', () => {
    it('renders the four reference fields and the notice editor', () => {
        for (const label of ['维护开始时间', '预计恢复时间', '影响范围', '放行白名单']) {
            expect(maintenanceHtml).toContain(label)
        }
        expect(maintenanceHtml).toContain('公告预览（用户端）')
        expect(maintenanceHtml).toContain('0 / 300 字')
        expect(maintenanceHtml).toContain('role="switch"')
        expect(maintenanceHtml).toContain('当前：正常运行')
    })

    it('starts switched off with an explicit empty notice', () => {
        expect(maintenanceHtml).toContain('已关闭')
        expect(maintenanceHtml).not.toContain('今晚 23:00')
    })
})

/* ── 刷新按钮的忙态 ────────────────────────────────────────────── */

const OPS_CSS = readFileSync(new URL('../../../src/styles/design-system.css', import.meta.url), 'utf8')

const okJson = (body: unknown) => ({ ok: true, status: 200, url: 'http://test', headers: { get: () => '' }, json: async () => body })

const PAGES_WITH_REFRESH: Array<[string, () => JSX.Element]> = [
    ['总览看板', () => <AdminDashboard />],
    ['运行状态', () => <AdminOpsStatus />],
    ['平台任务', () => <AdminPlatformTasks />],
    ['维护模式', () => <AdminMaintenance />],
    ['日志与审计', () => <AdminLogsAudit />],
    ['账号管理', () => <AdminOperators />],
]

describe('刷新按钮：已有按钮只加忙态，不给没按钮的页面补按钮', () => {
    it('忙时图标带 spin、文案改「刷新中…」并禁用；闲时回到原样', () => {
        const busy = renderToStaticMarkup(<RefreshButton busy onRefresh={() => undefined} />)
        expect(busy).toContain('class="spin"')
        expect(busy).toContain('刷新中…')
        expect(busy).toContain('disabled=""')

        const idle = renderToStaticMarkup(<RefreshButton onRefresh={() => undefined} />)
        expect(idle).not.toContain('spin')
        expect(idle).not.toContain('disabled')
        expect(idle).toContain('刷新')

        const labelled = renderToStaticMarkup(<RefreshButton label="立即刷新" onRefresh={() => undefined} />)
        expect(labelled).toContain('立即刷新')

        // 忙态文案从 label 派生：调用方换了说法，转圈时的说法跟着换，不许两处各写一套
        const labelledBusy = renderToStaticMarkup(<RefreshButton label="立即刷新" busy onRefresh={() => undefined} />)
        expect(labelledBusy).toContain('立即刷新中…')
    })

    it('列表正在做别的操作时只禁用不转圈：disabled 与 busy 是两件事', () => {
        const blocked = renderToStaticMarkup(<RefreshButton disabled onRefresh={() => undefined} />)
        expect(blocked).toContain('disabled=""')
        expect(blocked).toContain('刷新')
        expect(blocked).not.toContain('刷新中…')
        expect(blocked).not.toContain('class="spin"')
    })

    it('页头徽标行把 disabled 原样交给按钮：别的操作在忙只禁用，不转圈也不改文案', () => {
        const blocked = renderToStaticMarkup(
            <RefreshAction badgeClass="badge badge-ok" badge="正常" disabled onRefresh={() => undefined} />,
        )
        expect(blocked).toContain('disabled=""')
        expect(blocked).toContain('刷新')
        expect(blocked).not.toContain('刷新中…')
        expect(blocked).not.toContain('class="spin"')

        const refreshing = renderToStaticMarkup(
            <RefreshAction badgeClass="badge badge-ok" badge="正常" busy onRefresh={() => undefined} />,
        )
        expect(refreshing).toContain('class="spin"')
        expect(refreshing).toContain('刷新中…')
        expect(refreshing).toContain('disabled=""')

        const idle = renderToStaticMarkup(
            <RefreshAction badgeClass="badge badge-ok" badge="正常" onRefresh={() => undefined} />,
        )
        expect(idle).not.toContain('disabled')
        expect(idle).not.toContain('spin')
    })

    it('减少动效时停转：.spin 的自转被 prefers-reduced-motion 段关掉', () => {
        expect(OPS_CSS).toContain('.spin { animation: spin 1s linear infinite; }')
        const blocks = [...OPS_CSS.matchAll(/@media \(prefers-reduced-motion: reduce\) \{([\s\S]*?)\n\}/g)].map((hit) => hit[1])
        expect(blocks.some((block) => /\.spin\s*\{[^}]*animation:\s*none/.test(block))).toBe(true)
    })

    it('六个已有刷新按钮的页面静态渲染都不抛错', () => {
        for (const [name, make] of PAGES_WITH_REFRESH) {
            expect(() => renderToStaticMarkup(<MemoryRouter>{make()}</MemoryRouter>), `${name} 渲染抛错`).not.toThrow()
        }
    })

    it('日志页点刷新：同一帧内「刷新中…」且禁用，promise 落地后回到「刷新」', async () => {
        vi.resetModules()
        const harness = createRenderHarness()
        vi.doMock('react', async (importOriginal) => ({
            ...withHarnessHooks(await importOriginal<typeof import('react')>(), harness),
            useRef: (initial: unknown) => harness.hooks.useRef(initial),
        }))
        vi.doMock('react-router-dom', () => ({ useNavigate: () => null, Link: () => null }))

        // 首次进页正常返回；点刷新后的那一次挂起，用来把「忙态」这一帧按住
        const pending: { resolve: (value: unknown) => void } = { resolve: () => undefined }
        let calls = 0
        const LOGIN_LIST = {
            items: [],
            total: 0,
            page: 1,
            page_size: 20,
            pages: 0,
            results: [],
            viewer: { email: 'ops@example.com' },
        }
        const fetchStub = vi.fn(() => {
            calls += 1
            if (calls === 1) return Promise.resolve(okJson(LOGIN_LIST))
            return new Promise((resolve) => {
                pending.resolve = resolve
            })
        })
        vi.stubGlobal('fetch', fetchStub)

        const walk = (node: unknown, out: Array<{ type: unknown; props: Record<string, unknown> }> = []) => {
            if (Array.isArray(node)) {
                node.forEach((item) => walk(item, out))
                return out
            }
            if (typeof node !== 'object' || node === null || !('$$typeof' in node) || !('props' in node)) return out
            const el = node as { type: unknown; props: Record<string, unknown> }
            out.push(el)
            Object.values(el.props).forEach((value) => walk(value, out))
            return out
        }
        const refreshButton = () => {
            const found = walk(harness.tree()).filter((el) => typeof el.type === 'function' && (el.type as { name?: string }).name === 'RefreshButton')
            expect(found).toHaveLength(1)
            return found[0]
        }
        const refreshHtml = () => renderToStaticMarkup(refreshButton() as JSX.Element)
        const settle = async () => {
            for (let turn = 0; turn < 40; turn += 1) {
                await Promise.resolve()
                if (harness.dirty()) harness.round()
            }
        }

        try {
            const { default: LogsAuditPage } = await import('@/pages/admin/LogsAudit')
            const page = LogsAuditPage as unknown as (props: Record<string, unknown>) => unknown
            harness.mount(() => page({}))
            harness.round()
            await settle()

            expect(refreshHtml()).toContain('刷新')
            expect(refreshHtml()).not.toContain('disabled')
            expect(refreshButton().props.busy).toBe(false)

            ;(refreshButton().props.onRefresh as () => void)()
            harness.round() // 只刷这一帧：fetch 还没回，promise 仍挂着
            expect(refreshHtml()).toContain('刷新中…')
            expect(refreshHtml()).toContain('disabled=""')
            expect(refreshHtml()).toContain('class="spin"')
            expect(refreshButton().props.busy).toBe(true)

            pending.resolve(okJson({ ...LOGIN_LIST, total: 0 }))
            await settle()

            expect(refreshHtml()).toContain('刷新')
            expect(refreshHtml()).not.toContain('刷新中…')
            expect(refreshHtml()).not.toContain('disabled')
            expect(refreshButton().props.busy).toBe(false)
            expect(fetchStub).toHaveBeenCalledTimes(2)
        } finally {
            vi.doUnmock('react')
            vi.doUnmock('react-router-dom')
            vi.unstubAllGlobals()
            harness.reset()
        }
    })
})


describe('日志与审计页 · 一次读取的身份（C-18 ② 的判据基础）', () => {
    it('key 覆盖每一个查询字段：同一份 query 恒定，任一字段变了就是另一次读取', () => {
        const base = {
            view: 'audit',
            level: '',
            actor: '',
            result: '',
            keyword: '',
            date_from: '',
            date_to: '',
            page: 1,
            page_size: 20,
        }
        const baseKey = logQueryKey(base)
        expect(logQueryKey({ ...base }), '同一份 query 每次算出来都一样').toBe(baseKey)
        // 漏掉任一字段，切视图/改筛选就会被判成「本视图答过」，退回 C-18 ② 那个缺陷
        const changed: Array<[string, Record<string, unknown>]> = [
            ['view', { view: 'system' }],
            ['level', { level: 'ERROR' }],
            ['actor', { actor: 'ops@example.com' }],
            ['result', { result: 'fail' }],
            ['keyword', { keyword: '超时' }],
            ['date_from', { date_from: '2026-11-01' }],
            ['date_to', { date_to: '2026-11-02' }],
            ['page', { page: 2 }],
            ['page_size', { page_size: 50 }],
        ]
        for (const [field, patch] of changed) {
            expect(logQueryKey({ ...base, ...patch }), `${field} 必须进 key`).not.toBe(baseKey)
        }
    })
})


describe('日志与审计页 · 刷新判据看「本视图答过没有」，不看上一份结果的行数（C-18 ②）', () => {
    it('切到新视图 / 改筛选的那次读取还在飞时刷新不被挡；同一份 query 再读一次才挡', async () => {
        vi.resetModules()
        const harness = createRenderHarness()
        vi.doMock('react', async (importOriginal) => ({
            ...withHarnessHooks(await importOriginal<typeof import('react')>(), harness),
            useRef: (initial: unknown) => harness.hooks.useRef(initial),
        }))
        vi.doMock('react-router-dom', () => ({ useNavigate: () => null, Link: () => null }))

        const SYSTEM_LIST = {
            items: [{ id: 1, created_at: '2026-11-18T01:00:00Z', level: 'ERROR', source: 'datasource', message: '连接超时' }],
            total: 1,
            page: 1,
            page_size: 20,
            pages: 1,
            summary: { ERROR: 1 },
            levels: ['ERROR'],
            viewer: { email: 'ops@example.com' },
        }
        // 审计那一份故意非空：切过去之后表里其实是有数据的，旧判据（rows.length）在这一步就会挡住刷新
        const AUDIT_LIST = {
            items: [{ id: 9, created_at: '2026-11-18T02:00:00Z', actor: 'ops@example.com', action: 'update', target: 'plan', before: null, after: { price: 1 } }],
            total: 1,
            page: 1,
            page_size: 20,
            pages: 1,
            viewer: { email: 'ops@example.com' },
        }

        // 首屏那一次立刻答；之后每一次都挂住，用来把「读取在飞」这一帧按住
        const pending: Array<(value: unknown) => void> = []
        let calls = 0
        const fetchStub = vi.fn(() => {
            calls += 1
            if (calls === 1) return Promise.resolve(okJson(SYSTEM_LIST))
            return new Promise((resolve) => {
                pending.push(resolve as (value: unknown) => void)
            })
        })
        vi.stubGlobal('fetch', fetchStub)

        const walk = (node: unknown, out: Array<{ type: unknown; props: Record<string, unknown> }> = []) => {
            if (Array.isArray(node)) {
                node.forEach((item) => walk(item, out))
                return out
            }
            if (typeof node !== 'object' || node === null || !('$$typeof' in node) || !('props' in node)) return out
            const el = node as { type: unknown; props: Record<string, unknown> }
            out.push(el)
            Object.values(el.props).forEach((value) => walk(value, out))
            return out
        }
        const refreshButton = () => {
            const found = walk(harness.tree()).filter((el) => typeof el.type === 'function' && (el.type as { name?: string }).name === 'RefreshButton')
            expect(found).toHaveLength(1)
            return found[0]
        }
        const refreshHtml = () => renderToStaticMarkup(refreshButton() as JSX.Element)
        const segItem = (label: string) => {
            const found = walk(harness.tree()).filter((el) => el.props.children === label && typeof el.props.onClick === 'function')
            expect(found, `找不到「${label}」这个视图切换入口`).toHaveLength(1)
            return found[0]
        }
        const settle = async () => {
            for (let turn = 0; turn < 40; turn += 1) {
                await Promise.resolve()
                if (harness.dirty()) harness.round()
            }
        }

        try {
            const { default: LogsAuditPage } = await import('@/pages/admin/LogsAudit')
            const page = LogsAuditPage as unknown as (props: Record<string, unknown>) => unknown
            harness.mount(() => page({}))
            harness.round()
            await settle()

            // 首屏：本视图还没答过，刷新不挡
            expect(refreshButton().props.disabled, '首屏还没答过：不挡').toBe(false)
            // 表里已经有系统日志这一份数据了（直接读传给 DataTable 的 rows：
            // 整棵树交给 renderToStaticMarkup 会把 AdminConsole 的 effect 注册进这一套受控 hooks，
            // 下一轮 round 就会替它跑那个 effect，读的不是本卡要验的东西）
            const table = () =>
                walk(harness.tree()).filter((el) => typeof el.type === 'function' && (el.type as { name?: string }).name === 'DataTable')
            expect(table()[0].props.rows, '系统日志那一份已经在表里').toHaveLength(1)

            // 切到「操作审计」：新读立刻发出，而 list 里留着的仍是系统日志那一份（行数非零）
            segItem('操作审计').props.onClick()
            harness.round()
            expect(fetchStub.mock.calls.length, '切视图要立刻发一次新读').toBe(2)
            // 本卡核心：被挡住的窗口恰恰是旧结果已经过期的这个窗口 —— 旧判据（rows.length > 0）在这里为真
            expect(refreshButton().props.disabled, '本视图还没答过：旧结果过期不该挡刷新').toBe(false)
            expect(refreshHtml()).not.toContain('disabled')

            // 新视图答过之后：没有在飞，照旧可点
            pending[0](okJson(AUDIT_LIST))
            await settle()
            expect(refreshButton().props.disabled, '答过、没有在飞：可点').toBe(false)

            // 同一份 query 再读一次（再点同一个视图）：这时才挡
            segItem('操作审计').props.onClick()
            harness.round()
            expect(fetchStub.mock.calls.length, '同一份 query 又发了一次读取').toBe(3)
            expect(refreshButton().props.disabled, '本视图答过之后再插一次读取会挡住').toBe(true)
            expect(refreshHtml()).toContain('disabled=""')

            // 改筛选也一样：新条件那次读取在飞时不许被上一份结果挡住
            pending[1](okJson(AUDIT_LIST))
            await settle()
            expect(refreshButton().props.disabled, '这一次答过、没有在飞：可点').toBe(false)
            const filterPanel = () =>
                walk(harness.tree()).filter((el) => typeof el.type === 'function' && (el.type as { name?: string }).name === 'FilterPanel')
            ;(filterPanel()[0].props.patch as (key: string, value: string) => void)('keyword', '超时')
            harness.round()
            ;(filterPanel()[0].props.onSearch as () => void)()
            harness.round()
            expect(fetchStub.mock.calls.length, '改筛选立刻发一次新读').toBe(4)
            expect(refreshButton().props.disabled, '新条件还没答过：不挡').toBe(false)
            expect(fetchStub.mock.calls[3][0], '新读带上了新条件').toContain('keyword=')
        } finally {
            vi.doUnmock('react')
            vi.doUnmock('react-router-dom')
            vi.unstubAllGlobals()
            harness.reset()
        }
    })
})


describe('列表读取的存活标记：StrictMode 的 mount → cleanup → mount 之后照样能落地', () => {
    it('同一个实例第二轮 effect 之后发出（并回）的响应仍写入 list', async () => {
        vi.resetModules()
        const harness = createRenderHarness()
        /**
         * StrictMode 的第二轮挂载：真 React 对同一组件实例先跑 cleanup、再跑一次 effect，ref 不动。
         * 这里的受控 hooks 按 deps 判是否重跑，所以给每个 deps 追加一个只在本用例里递增的记号，
         * 让 effect 走一遍「cleanup → 再 run」，组件实例与 ref 都留着——正是 StrictMode 的语义。
         */
        let epoch = 0
        vi.doMock('react', async (importOriginal) => {
            const injected = withHarnessHooks(await importOriginal<typeof import('react')>(), harness)
            return {
                ...injected,
                useRef: (initial: unknown) => harness.hooks.useRef(initial),
                useEffect: (run: () => (() => void) | void, deps?: unknown[]) =>
                    harness.hooks.useEffect(run, deps ? [...deps, epoch] : deps),
            }
        })
        vi.doMock('react-router-dom', () => ({ useNavigate: () => null, Link: () => null }))

        const handed: Array<(value: { items: string[] }) => void> = []
        const fetcher = () => new Promise<{ items: string[] }>((resolve) => {
            handed.push(resolve)
        })
        const flush = async () => {
            for (let turn = 0; turn < 20; turn += 1) {
                await Promise.resolve()
                if (harness.dirty()) harness.round()
            }
        }

        try {
            const { useListPage } = await import('@/pages/admin/useListPage')
            let page: { list: { items: string[] } | null; loading: boolean } | null = null
            harness.mount(() => {
                page = useListPage<Record<string, string>, { items: string[] }, { page?: number }>(fetcher, {}, '读取失败', () => ({})) as unknown as {
                    list: { items: string[] } | null
                    loading: boolean
                }
                return null
            })
            harness.round()
            expect(handed).toHaveLength(1)

            // 第二轮 effect：卸载那一轮先跑 cleanup，再照旧发一次读取
            epoch += 1
            harness.round()
            await flush()
            expect(handed).toHaveLength(2)

            // 先挂的那一轮的响应已经过期，落地也只能被丢掉
            handed[0]({ items: ['先挂的那一轮'] })
            await flush()
            expect(page!.list).toBeNull()

            // 第二次挂载后发出的这一次必须真的写进 list
            handed[1]({ items: ['第二次挂载后读回来的'] })
            await flush()
            expect(page!.list).toEqual({ items: ['第二次挂载后读回来的'] })
            // 重新挂载之后 loading 也要能收尾，不许停在首屏那个 true 上
            expect(page!.loading).toBe(false)
        } finally {
            vi.doUnmock('react')
            vi.doUnmock('react-router-dom')
            harness.reset()
        }
    })
})


/* ── C-19：本轮修复自己引入的两条 ─────────────────────────────── */

describe('日志与审计页 · 「本视图答过没有」跟着回包走，不从 loading 跳变反推（C-19 ③）', () => {
    it('判据回放：把 loading 跳变与当轮渲染的 key 拼起来，会给一份从没答过的 query 记上答案', () => {
        /**
         * 旧判据（HEAD c93de4d76）的输入只有两样：这一帧的 loading、这一帧的 query key。
         * 它记答案的条件是「loading 由真转假」，记的内容是「这一帧的 key」——两者不是同一次读取的读数。
         * 下面这串是它当初的真实输入（某一帧里读取收尾，而 query 已经换成了新的那份）：
         */
        const oldRule = (frames: Array<[boolean, string]>) => {
            let was = frames[0]?.[0] ?? false
            let answered: string | null = null
            for (const [loading, key] of frames) {
                const previous = was
                was = loading
                if (previous && !loading) answered = key
            }
            return answered
        }
        expect(oldRule([[true, 'K1'], [false, 'K2']]), '旧判据：K1 收尾，却记成 K2 答过').toBe('K2')

        /**
         * 新判据的输入是「哪一份 query 的回包真的落地了」（页面里 fetchLogged 在取数处记），
         * 与渲染无关，且只有最新那一次发出的读取算数（`mine === fetchSeq.current`）：
         */
        const newRule = (settles: Array<{ key: string; newest: boolean }>) => {
            let answered: string | null = null
            for (const settle of settles) if (settle.newest) answered = settle.key
            return answered
        }
        expect(newRule([{ key: 'K1', newest: true }]), '谁的回包落地就记谁的 key').toBe('K1')
        expect(newRule([{ key: 'K1', newest: true }, { key: 'K1', newest: true }]), '同一份 query 答过两次：仍是它').toBe('K1')
        expect(newRule([{ key: 'K1', newest: false }]), '过期回包落地：一个字都不记').toBe(null)
        expect(newRule([{ key: 'K2', newest: true }, { key: 'K1', newest: false }]), '过期回包不能把已记的 key 顶掉').toBe('K2')
        expect(newRule([{ key: 'K1', newest: true }, { key: 'K2', newest: true }]), 'K2 的回包落地之后才换成 K2').toBe('K2')
    })

    it('记录点在取数处：页面里不再用「loading 由真转假 + 当轮 key」反推', () => {
        const source = readFileSync(new URL('../../../src/pages/admin/LogsAudit.tsx', import.meta.url), 'utf8')
        expect(source).not.toContain('wasLoading')
        expect(source).not.toContain('if (previous && !page.loading)')
        expect(source).toContain('if (mine === fetchSeq.current) setAnsweredKey(key)')
    })

    it('页面：最新那份先收尾、旧回包后到 —— 旧回包不许把已记的 key 顶掉', async () => {
        vi.resetModules()
        const harness = createRenderHarness()
        vi.doMock('react', async (importOriginal) => ({
            ...withHarnessHooks(await importOriginal<typeof import('react')>(), harness),
            useRef: (initial: unknown) => harness.hooks.useRef(initial),
        }))
        vi.doMock('react-router-dom', () => ({ useNavigate: () => null, Link: () => null }))

        const SYSTEM_LIST = {
            items: [{ id: 1, created_at: '2026-11-18T01:00:00Z', level: 'ERROR', source: 'datasource', message: '连接超时' }],
            total: 1,
            page: 1,
            page_size: 20,
            pages: 1,
            summary: { ERROR: 1 },
            levels: ['ERROR'],
            viewer: { email: 'ops@example.com' },
        }
        const AUDIT_LIST = {
            items: [{ id: 9, created_at: '2026-11-18T02:00:00Z', actor: 'ops@example.com', action: 'update', target: 'plan', before: null, after: { price: 1 } }],
            total: 1,
            page: 1,
            page_size: 20,
            pages: 1,
            viewer: { email: 'ops@example.com' },
        }
        const pending: Array<(value: unknown) => void> = []
        let calls = 0
        const fetchStub = vi.fn(() => {
            calls += 1
            if (calls === 1) return Promise.resolve(okJson(SYSTEM_LIST))
            return new Promise((resolve) => {
                pending.push(resolve as (value: unknown) => void)
            })
        })
        vi.stubGlobal('fetch', fetchStub)

        const walk = (node: unknown, out: Array<{ type: unknown; props: Record<string, unknown> }> = []) => {
            if (Array.isArray(node)) {
                node.forEach((item) => walk(item, out))
                return out
            }
            if (typeof node !== 'object' || node === null || !('$$typeof' in node) || !('props' in node)) return out
            const el = node as { type: unknown; props: Record<string, unknown> }
            out.push(el)
            Object.values(el.props).forEach((value) => walk(value, out))
            return out
        }
        const refreshButton = () => {
            const found = walk(harness.tree()).filter((el) => typeof el.type === 'function' && (el.type as { name?: string }).name === 'RefreshButton')
            expect(found).toHaveLength(1)
            return found[0]
        }
        const segItem = (label: string) => {
            const found = walk(harness.tree()).filter((el) => el.props.children === label && typeof el.props.onClick === 'function')
            expect(found, `找不到「${label}」这个视图切换入口`).toHaveLength(1)
            return found[0]
        }
        const settle = async () => {
            for (let turn = 0; turn < 40; turn += 1) {
                await Promise.resolve()
                if (harness.dirty()) harness.round()
            }
        }

        try {
            const { default: LogsAuditPage } = await import('@/pages/admin/LogsAudit')
            const page = LogsAuditPage as unknown as (props: Record<string, unknown>) => unknown
            harness.mount(() => page({}))
            harness.round()
            await settle()

            // 切到审计（读取挂住），再切回系统日志（又一份读取挂住）：最新那份是系统日志
            segItem('操作审计').props.onClick()
            harness.round()
            segItem('系统日志').props.onClick()
            harness.round()
            expect(fetchStub.mock.calls.length).toBe(3)

            // 最新那份先落地：本视图（系统日志）答过
            pending[1](okJson(SYSTEM_LIST))
            await settle()
            // 旧回包（审计）后到：它是过期的那一份，不许把已记的 key 顶掉
            pending[0](okJson(AUDIT_LIST))
            await settle()

            // 判据：此时再给本视图插一次读取，刷新必须被挡住 —— 答过的仍是系统日志这一份。
            // 若旧回包把 answeredKey 覆盖成了审计那份，这里就会是「没答过、不挡」。
            segItem('系统日志').props.onClick()
            harness.round()
            expect(refreshButton().props.disabled, '旧回包不许顶掉已记的 key').toBe(true)
        } finally {
            vi.doUnmock('react')
            vi.doUnmock('react-router-dom')
            vi.unstubAllGlobals()
            harness.reset()
        }
    })

    it('页面：晚到的旧回包不给当前视图记答案；最新那次收尾之后才挡', async () => {
        vi.resetModules()
        const harness = createRenderHarness()
        vi.doMock('react', async (importOriginal) => ({
            ...withHarnessHooks(await importOriginal<typeof import('react')>(), harness),
            useRef: (initial: unknown) => harness.hooks.useRef(initial),
        }))
        vi.doMock('react-router-dom', () => ({ useNavigate: () => null, Link: () => null }))

        const SYSTEM_LIST = {
            items: [{ id: 1, created_at: '2026-11-18T01:00:00Z', level: 'ERROR', source: 'datasource', message: '连接超时' }],
            total: 1,
            page: 1,
            page_size: 20,
            pages: 1,
            summary: { ERROR: 1 },
            levels: ['ERROR'],
            viewer: { email: 'ops@example.com' },
        }
        const AUDIT_LIST = {
            items: [{ id: 9, created_at: '2026-11-18T02:00:00Z', actor: 'ops@example.com', action: 'update', target: 'plan', before: null, after: { price: 1 } }],
            total: 1,
            page: 1,
            page_size: 20,
            pages: 1,
            viewer: { email: 'ops@example.com' },
        }
        // 首屏立刻答；之后每一份都挂住，用来安排「旧回包晚到」这个顺序
        const pending: Array<(value: unknown) => void> = []
        let calls = 0
        const fetchStub = vi.fn(() => {
            calls += 1
            if (calls === 1) return Promise.resolve(okJson(SYSTEM_LIST))
            return new Promise((resolve) => {
                pending.push(resolve as (value: unknown) => void)
            })
        })
        vi.stubGlobal('fetch', fetchStub)

        const walk = (node: unknown, out: Array<{ type: unknown; props: Record<string, unknown> }> = []) => {
            if (Array.isArray(node)) {
                node.forEach((item) => walk(item, out))
                return out
            }
            if (typeof node !== 'object' || node === null || !('$$typeof' in node) || !('props' in node)) return out
            const el = node as { type: unknown; props: Record<string, unknown> }
            out.push(el)
            Object.values(el.props).forEach((value) => walk(value, out))
            return out
        }
        const refreshButton = () => {
            const found = walk(harness.tree()).filter((el) => typeof el.type === 'function' && (el.type as { name?: string }).name === 'RefreshButton')
            expect(found).toHaveLength(1)
            return found[0]
        }
        const segItem = (label: string) => {
            const found = walk(harness.tree()).filter((el) => el.props.children === label && typeof el.props.onClick === 'function')
            expect(found, `找不到「${label}」这个视图切换入口`).toHaveLength(1)
            return found[0]
        }
        const settle = async () => {
            for (let turn = 0; turn < 40; turn += 1) {
                await Promise.resolve()
                if (harness.dirty()) harness.round()
            }
        }

        try {
            const { default: LogsAuditPage } = await import('@/pages/admin/LogsAudit')
            const page = LogsAuditPage as unknown as (props: Record<string, unknown>) => unknown
            harness.mount(() => page({}))
            harness.round()
            await settle()
            expect(refreshButton().props.disabled, '首屏答过、没有在飞：可点').toBe(false)

            // 切到审计（读取挂住），再切回系统日志（又一份读取挂住）：现在有两份在飞，最新那一份是系统日志
            segItem('操作审计').props.onClick()
            harness.round()
            segItem('系统日志').props.onClick()
            harness.round()
            expect(fetchStub.mock.calls.length, '两次切视图各发一次读取').toBe(3)

            // 旧的那一份（审计）晚到：它是过期回包，不许把「答过」记到任何视图上
            pending[0](okJson(AUDIT_LIST))
            await settle()
            expect(refreshButton().props.disabled, '旧回包收尾不算答过：不挡').toBe(false)

            // 最新那一份（系统日志）收尾：这才是本视图的答案
            pending[1](okJson(SYSTEM_LIST))
            await settle()
            expect(refreshButton().props.disabled, '答过、没有在飞：仍可点').toBe(false)

            // 同一份 query 再插一次读取（点同一个视图）：这时才挡
            segItem('系统日志').props.onClick()
            harness.round()
            expect(refreshButton().props.disabled, '本视图答过之后再插一次读取：挡').toBe(true)
        } finally {
            vi.doUnmock('react')
            vi.doUnmock('react-router-dom')
            vi.unstubAllGlobals()
            harness.reset()
        }
    })
})

describe('维护模式页 · 刷新按钮只接刷新态，保存后的重读走 disabled（C-19 ④）', () => {
    it('保存成功触发的那次重读：禁用但不转圈；手点刷新才转圈', async () => {
        vi.resetModules()
        const harness = createRenderHarness()
        vi.doMock('react', async (importOriginal) => ({
            ...withHarnessHooks(await importOriginal<typeof import('react')>(), harness),
            useRef: (initial: unknown) => harness.hooks.useRef(initial),
        }))
        vi.doMock('react-router-dom', () => ({ useNavigate: () => null, Link: () => null }))

        const STATE = {
            enabled: false,
            started_at: null,
            expected_end: null,
            scope: 'all',
            scope_label: '用户端业务接口（全部）',
            scopes: [{ value: 'all', label: '用户端业务接口（全部）' }],
            allow_list: [],
            allow_count: 0,
            notice: '',
            max_notice: 300,
            default_notice: '系统维护中',
            updated_at: '2026-11-18T01:00:00Z',
            updated_by: 'ops@example.com',
            can_edit: true,
            viewer: { email: 'ops@example.com' },
        }
        const held: Array<(value: unknown) => void> = []
        let reads = 0
        const fetchStub = vi.fn((_url: string, init?: { method?: string }) => {
            const method = (init?.method || 'GET').toUpperCase()
            if (method === 'PUT') {
                return Promise.resolve(okJson({ ok: true, message: '维护设置已保存', maintenance: STATE }))
            }
            reads += 1
            if (reads === 1) return Promise.resolve(okJson(STATE))
            // 之后每一次读都挂住：正是「保存成功之后那次重读还在飞」的那一帧
            return new Promise((resolve) => {
                held.push(resolve as (value: unknown) => void)
            })
        })
        vi.stubGlobal('fetch', fetchStub)

        const walk = (node: unknown, out: Array<{ type: unknown; props: Record<string, unknown> }> = []) => {
            if (Array.isArray(node)) {
                node.forEach((item) => walk(item, out))
                return out
            }
            if (typeof node !== 'object' || node === null || !('$$typeof' in node) || !('props' in node)) return out
            const el = node as { type: unknown; props: Record<string, unknown> }
            out.push(el)
            Object.values(el.props).forEach((value) => walk(value, out))
            return out
        }
        const refreshButton = () => {
            const found = walk(harness.tree()).filter((el) => typeof el.type === 'function' && (el.type as { name?: string }).name === 'RefreshButton')
            expect(found).toHaveLength(1)
            return found[0]
        }
        const refreshHtml = () => renderToStaticMarkup(refreshButton() as JSX.Element)
        const textOf = (el: { props: Record<string, unknown> }) => {
            const parts: string[] = []
            const dig = (node: unknown) => {
                if (typeof node === 'string') parts.push(node)
                else if (Array.isArray(node)) node.forEach(dig)
                else if (node && typeof node === 'object' && 'props' in node) dig((node as { props: Record<string, unknown> }).props.children)
            }
            dig(el.props.children)
            return parts.join('')
        }
        const button = (label: string) => {
            const found = walk(harness.tree()).filter((el) => el.type === 'button' && typeof el.props.onClick === 'function' && textOf(el).includes(label))
            expect(found, `找不到「${label}」按钮`).toHaveLength(1)
            return found[0]
        }
        const settle = async () => {
            for (let turn = 0; turn < 40; turn += 1) {
                await Promise.resolve()
                if (harness.dirty()) harness.round()
            }
        }

        try {
            const { default: MaintenancePage } = await import('@/pages/admin/Maintenance')
            const page = MaintenancePage as unknown as (props: Record<string, unknown>) => unknown
            harness.mount(() => page({}))
            harness.round()
            await settle()
            expect(refreshButton().props.busy, '首屏：没有刷新').toBe(false)
            expect(refreshButton().props.disabled, '首屏：没有别的操作').toBe(false)

            // 保存：PUT 成功 → onSuccess 触发一次重读（挂住）
            button('保存').props.onClick()
            await settle()
            expect(fetchStub.mock.calls.some((call) => ((call as unknown[])[1] as { method?: string } | undefined)?.method === 'PUT'), '保存真的发出去了').toBe(true)
            expect(held.length, '保存成功后触发了一次重读，且还挂着').toBe(1)

            // 本卡核心：这一帧里数据确实在重读，但用户刚刚做的是「保存」
            expect(refreshButton().props.busy, '保存后的重读：不许当成刷新态').toBe(false)
            expect(refreshButton().props.disabled, '保存后的重读：只禁用').toBe(true)
            expect(refreshHtml()).not.toContain('刷新中…')
            expect(refreshHtml()).not.toContain('class="spin"')
            expect(refreshHtml()).toContain('disabled=""')

            // 同一帧的另一面：保存这件事确实还在进行中（保存按钮被禁用），
            // 所以这里的「只禁用不转圈」不是碰巧没有操作，而是把两件事分开了
            expect(button('保存').props.disabled, '这一帧保存仍在进行').toBe(true)

            // 重读落地：回到可点
            held[0](okJson(STATE))
            await settle()
            expect(refreshButton().props.disabled, '重读落地：可点').toBe(false)

            // 手点刷新：这一次真的是刷新态
            refreshButton().props.onRefresh()
            harness.round()
            expect(refreshButton().props.busy, '手点刷新：转圈').toBe(true)
            expect(refreshHtml()).toContain('刷新中…')
            held[1](okJson(STATE))
            await settle()
            expect(refreshButton().props.busy, '刷新落地：回到原样').toBe(false)
            expect(refreshHtml()).not.toContain('刷新中…')
        } finally {
            vi.doUnmock('react')
            vi.doUnmock('react-router-dom')
            vi.unstubAllGlobals()
            harness.reset()
        }
    })
})


afterEach(() => {
    vi.restoreAllMocks()
})
