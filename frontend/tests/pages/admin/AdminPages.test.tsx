import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { readFileSync } from 'node:fs'

/** design-system.css 的原文：几何口径按源码钉住，不跑浏览器也能防回退。 */
const CSS_SOURCE = readFileSync(new URL('../../../src/styles/design-system.css', import.meta.url), 'utf-8')
import { renderToStaticMarkup } from 'react-dom/server'
import { MemoryRouter } from 'react-router-dom'

import AdminChannels from '@/pages/admin/Channels'
import AdminOperators from '@/pages/admin/Operators'
import AdminSysConfig, {
    MODEL_KEY_FIELD,
    configBodyKind,
    showsConfigActions,
    MODEL_PRESETS,
    ModelAccessCard,
    clearKeyNotice,
    clearKeyNoticeWithReadBack,
    collectChanges,
    keyClearOutcome,
    providerSwitchPatch,
    probeTargetLabels,
    nextRememberedBaseUrl,
    rememberCustomBaseUrl,
    seedCustomBaseUrl,
    seedDraft,
    unknownProviderText,
    UNCONFIGURED_PROVIDER,
    writableModelItems,
    withGroupItemReplaced,
} from '@/pages/admin/SysConfig'
import { MODEL_PROVIDER_PRESETS, adminApi } from '@/services/adminApi'
import { ADMIN_TOKEN_KEY, stubAdminStorage } from '../../test/adminStorageStub'
import type { AdminConfigGroup, AdminConfigItem, AdminConfigSaveResult } from '@/services/adminApi'
import { FormDialog, closeWhileBusy } from '@/pages/admin/adminFrames'
import {
    CommissionRulesContent,
    SettingsCard,
    SWITCH_GROUP,
    TIERS_SWITCH_KEY,
    createSwitchReadGate,
    saveThenReadSwitch,
    switchHintFor,
    switchReadBackFailedText,
} from '@/pages/admin/CommissionRules'
import AdminUsers from '@/pages/admin/Users'
import AdminInvites from '@/pages/admin/Invites'
import { LOGIN_CANVAS_CLASS } from '@/pages/Login'
import { createRenderHarness } from '../../test/renderHarness'
import { ActionButton, AdminModal, ErrorState, Kv, Notice, Pager, PermChips, READ_FAILED_LINE, StatusBadge, money, renderReadEmptyState, stamp, type EmptyTexts } from '@/pages/admin/adminUi'

/** 受控 hooks：本包没有 jsdom，页面级用例靠它在 node 里把组件真的挂起来（见 tests/test/renderHarness.ts）。 */
const RENDER = createRenderHarness()

/**
 * 只换掉 react 的五个 hook，模块其余导出（含 react-dom 用的内部字段）原样透传。
 * 转发函数在调用时才取 RENDER —— mock 工厂在 import 阶段就会跑，那时 RENDER 还没赋值。
 * 静态渲染的用例也走这一套：游标只增不减，每次渲染都占新槽位，读数与真 React 一致。
 */
vi.mock('react', async (importOriginal) => {
    const actual = await importOriginal<typeof import('react')>()
    return {
        ...actual,
        useState: (initial: unknown) => RENDER.hooks.useState(initial),
        useMemo: (factory: () => unknown, deps: unknown[]) => RENDER.hooks.useMemo(factory, deps),
        useCallback: (fn: unknown, deps: unknown[]) => RENDER.hooks.useCallback(fn, deps),
        useEffect: (run: () => void | (() => void), deps?: unknown[]) => RENDER.hooks.useEffect(run, deps),
        useRef: (initial: unknown) => RENDER.hooks.useRef(initial),
    }
})

function render(ui: JSX.Element) {
    return renderToStaticMarkup(<MemoryRouter>{ui}</MemoryRouter>)
}

const usersHtml = render(<AdminUsers />)
const operatorsHtml = render(<AdminOperators />)

describe('用户管理页', () => {
    it('keeps the console shell of the static reference', () => {
        for (const className of [
            'layout-sidebar sidebar-admin',
            'layout-topbar topbar-admin',
            'layout-main main-admin',
            'admin-brand',
            'admin-brand-logo',
            'sidebar-nav',
            'sidebar-item active',
            'topbar-crumb',
            'topbar-title-row',
            'page-head',
            'page-head-row',
        ]) {
            expect(usersHtml).toContain(className)
        }
    })

    it('renders the filter bar with the reference labels', () => {
        for (const text of ['邮箱 / 手机号', '状态', '查询', '重置', '导出 CSV', '全部状态', '已禁用', '已删除']) {
            expect(usersHtml).toContain(text)
        }
        expect(usersHtml).toContain('filter-bar')
        expect(usersHtml).toContain('input-wrap fw-lg')
        expect(usersHtml).toContain('select fw-xs')
        expect(usersHtml).toContain('filter-bar-actions')
        expect(usersHtml).toContain('aria-label="清除"')
    })

    it('renders the eight table columns in the reference order', () => {
        const head = usersHtml.slice(usersHtml.indexOf('<thead>'), usersHtml.indexOf('</thead>'))
        const columns = ['邮箱', '手机号', '昵称', '角色', '状态', '注册时间', '订阅状态', '操作']
        let cursor = -1
        for (const column of columns) {
            const at = head.indexOf(`<th>${column}</th>`)
            expect(at).toBeGreaterThan(cursor)
            cursor = at
        }
        expect(usersHtml).toContain('table-scroll')
        expect(usersHtml).toContain('pager-info')
        expect(usersHtml).toContain('colSpan="8"')
    })

    it('shows no demo data and no alert that was removed with the force-logout copy', () => {
        // bdc96a66 删掉了页头那条「强制下线会立即失效…」提示，这里钉住它不会回潮。
        expect(usersHtml).not.toContain('admin-alert')
        expect(usersHtml).not.toContain('强制下线会立即失效该用户全部令牌')
        expect(usersHtml).not.toContain('chen***@example.com')
        expect(usersHtml).not.toContain('回撤控制爱好者')
        expect(usersHtml).not.toContain('4,286')
    })
})

describe('账号管理页', () => {
    it('renders the six table columns and the create entry', () => {
        const head = operatorsHtml.slice(operatorsHtml.indexOf('<thead>'), operatorsHtml.indexOf('</thead>'))
        for (const column of ['账号', '角色', '权限点', '状态', '最后登录', '操作']) {
            expect(head).toContain(`<th>${column}</th>`)
        }
        expect(operatorsHtml).toContain('新增运营')
        expect(operatorsHtml).toContain('colSpan="6"')
        expect(operatorsHtml).toContain('pager-info')
        expect(operatorsHtml).not.toContain('finance***@example.com')
        expect(operatorsHtml).not.toContain('共 4 个账号')
    })

    it('shows the loading placeholder instead of demo rows', () => {
        // 静态渲染拿到的正是「首屏还没读回来」这一态：说读取中，不说账号列表是空的。
        expect(operatorsHtml).toContain('正在读取账号列表')
        expect(operatorsHtml).not.toContain('还没有运营账号')
        expect(operatorsHtml).not.toContain('finance***@example.com')
    })
})

const LIST_TEXTS: EmptyTexts = {
    empty: { title: '没有匹配的账号', message: '调整筛选条件后重新查询。' },
    loading: { title: '正在读取用户列表', message: '接口返回后在这里列出账号、角色与订阅状态。' },
    failedTitle: '用户列表读取失败',
}

describe('三态空态公共件', () => {
    it('读到空数组：只说这一页没有匹配记录', () => {
        const html = renderToStaticMarkup(<>{renderReadEmptyState({ data: [], error: null, texts: LIST_TEXTS })}</>)
        expect(html).toContain('没有匹配的账号')
        expect(html).toContain('调整筛选条件后重新查询。')
        expect(html).not.toContain('正在读取用户列表')
        expect(html).not.toContain(READ_FAILED_LINE)
    })

    it('还没读回来：说读取中，不说没有匹配记录', () => {
        const html = renderToStaticMarkup(<>{renderReadEmptyState({ data: null, error: null, texts: LIST_TEXTS })}</>)
        expect(html).toContain('正在读取用户列表')
        expect(html).not.toContain('没有匹配的账号')
        expect(html).not.toContain(READ_FAILED_LINE)
    })

    it('读失败：只说失败，不说没有匹配记录，也不说读取中', () => {
        const html = renderToStaticMarkup(<>{renderReadEmptyState({ data: null, error: '服务暂时不可用，请稍后重试', texts: LIST_TEXTS })}</>)
        expect(html).toContain('用户列表读取失败')
        expect(html).toContain(READ_FAILED_LINE)
        expect(html).not.toContain('没有匹配的账号')
        expect(html).not.toContain('正在读取用户列表')
    })
})

describe('运营端展示件', () => {
    it('renders the wide dialog with the reference structure', () => {
        const html = renderToStaticMarkup(
            <AdminModal show title="用户详情" icon="user" note="8 个区块" onClose={() => undefined}>
                <Kv label="邮箱">a@b.com</Kv>
            </AdminModal>
        )
        expect(html).toContain('modal-mask show')
        expect(html).toContain('modal-wide')
        expect(html).toContain('modal-head')
        expect(html).toContain('modal-title')
        expect(html).toContain('icon-chip chip-amber')
        expect(html).toContain('modal-note')
        expect(html).toContain('modal-body')
        expect(html).toContain('kv-k')
        expect(html).toContain('kv-v')
    })

    it('renders the row action button with its tooltip copy', () => {
        const html = renderToStaticMarkup(<ActionButton icon="eye" tip="详情" onClick={() => undefined} />)
        expect(html).toContain('icon-btn icon-btn-sm tip')
        expect(html).toContain('data-tip="详情"')
        expect(html).toContain('aria-label="详情"')
    })

    it('keeps the finance pair hint inside the create dialog', () => {
        expect(operatorsHtml).not.toContain('资金相关权限（finance + approve）')
    })

    it('maps status and permission state onto the reference classes', () => {
        expect(renderToStaticMarkup(<StatusBadge status="normal" label="正常" />)).toContain('badge badge-emerald')
        expect(renderToStaticMarkup(<StatusBadge status="disabled" label="已禁用" />)).toContain('badge badge-rose')
        expect(renderToStaticMarkup(<StatusBadge status="deleted" label="已删除" />)).toContain('badge badge-slate')
        const chips = renderToStaticMarkup(
            <PermChips
                items={[
                    { key: 'finance', label: '资金', granted: true },
                    { key: 'approve', label: '审批', granted: false },
                ]}
            />
        )
        expect(chips).toContain('admin-perm')
        expect(chips).toContain('admin-perm off')
    })

    it('formats money from cents and keeps the pager copy', () => {
        expect(money(28640)).toBe('286.40')
        expect(money(128400)).toBe('1,284.00')
        expect(stamp('2026-03-12T09:41:00+00:00')).toBe('2026-03-12 09:41')
        expect(stamp(null)).toBe('—')
        const pager = renderToStaticMarkup(
            <Pager total={4286} page={1} pageSize={20} pages={5} onChange={() => undefined} />
        )
        expect(pager).toContain('共 4286 条 · 每页 20 条')
        expect(pager).toContain('上一页')
        expect(pager).toContain('下一页')
    })
})

describe('财务参数并入系统配置', () => {
    it('keeps 支付渠道 out of the standalone sidebar', () => {
        expect(usersHtml).toContain('系统配置')
        expect(usersHtml).not.toContain('支付渠道')
    })

    it('places 财务参数 right before 功能开关 in the config nav, and 支付渠道 is no longer a nav label', () => {
        const navHtml = render(<AdminSysConfig />)
        const labels = [...navHtml.matchAll(/<div class="admin-settings-item[^"]*">([\s\S]*?)<\/div>/g)].map((hit) =>
            hit[1].replace(/<[^>]*>/g, '').trim()
        )
        const channelsAt = labels.indexOf('财务参数')
        expect(channelsAt).toBeGreaterThan(-1)
        expect(labels[channelsAt + 1]).toBe('功能开关')
        expect(labels.filter((label) => label === '财务参数')).toHaveLength(1)
        // 改名不是新增一个入口：旧标题不许再作为导航项出现
        expect(labels).not.toContain('支付渠道')
    })

    it('mounts the channel page inside the config content area, without a second shell', () => {
        const mounted = render(<AdminChannels />)
        expect(mounted).toContain('支付渠道')
        expect(mounted).not.toContain('渠道安全约定')
        expect(mounted).not.toContain('layout-sidebar')
        expect(mounted).not.toContain('layout-main main-admin')
        // 组件本身不再自带整页外壳：那条分支已随独立路由一起删掉
        const source = readFileSync(new URL('../../../src/pages/admin/Channels.tsx', import.meta.url), 'utf8')
        expect(source).not.toContain('AdminConsole')
        expect(source).not.toContain('embedded')
    })
})

describe('登录页窄屏内边距', () => {
    /** 取某个断点里 .login-wrap 的内边距（上下 / 左右四个数）。 */
    function paddingAt(breakpoint: number): number[] {
        const pattern = new RegExp(
            `@media \\(max-width:\\s*${breakpoint}px\\)\\s*\\{\\s*\\.login-wrap\\s*\\{([^}]*)\\}`,
            'g'
        )
        const found = [...CSS_SOURCE.matchAll(pattern)].map((hit) => hit[1])
        expect(found.length, `${breakpoint}px 断点里找不到 .login-wrap`).toBeGreaterThan(0)
        const padding = found.map((body) => /padding:\s*([^;]+);/.exec(body)?.[1]).filter(Boolean).pop()
        expect(padding, `${breakpoint}px 断点没有内边距声明`).toBeTruthy()
        return String(padding).split(/\s+/).map((value) => Number(value.replace('px', '')))
    }

    it('never touches the >1024px geometry', () => {
        const wrap = CSS_SOURCE.slice(CSS_SOURCE.indexOf('.login-wrap {'), CSS_SOURCE.indexOf('.login-brand {'))
        expect(wrap).toContain('padding: 40px 72px;')
    })

    it('narrows the side padding below 1024px and again below 640px', () => {
        const [top1024, side1024] = paddingAt(1024)
        expect(side1024).toBeLessThanOrEqual(20)
        expect(top1024).toBeGreaterThan(side1024)

        const [top640, side640] = paddingAt(640)
        expect(side640).toBeLessThanOrEqual(16)
        expect(side640).toBeLessThan(side1024)
        expect(top640).toBeLessThan(top1024)
    })

    it('leaves the login card at least 60% of a 375px viewport', () => {
        const [, side] = paddingAt(640)
        const viewport = 375
        // 登录卡在 .login-panel 里，面板左侧还有 24px；卡片自身 width:100%
        const panelLeft = Number(/\.login-panel \{[^}]*padding: 0 0 0 (\d+)px/.exec(CSS_SOURCE)?.[1] || 0)
        const cardWidth = viewport - side * 2 - panelLeft
        expect(cardWidth).toBeGreaterThanOrEqual(viewport * 0.6)
    })
})

describe('登录页单列不再双倍留白', () => {
    /** 两条基础规则之后的那段：复位必须压在同权重的基础规则后面才生效。 */
    const afterBase = CSS_SOURCE.slice(CSS_SOURCE.indexOf('.login-panel { align-self: stretch'), CSS_SOURCE.indexOf('.login-card {'))

    it('resets both column paddings inside the same 1024px breakpoint', () => {
        expect(afterBase).toContain('@media (max-width: 1024px)')
        expect(afterBase).toContain('.login-brand { padding: 0; }')
        expect(afterBase).toContain('.login-panel { padding: 0; }')
    })

    it('keeps the wide layout padding exactly as it was', () => {
        expect(CSS_SOURCE).toContain('.login-brand { display: flex; flex-direction: column; gap: 18px; justify-content: center; padding: 0 24px 0 0; }')
        expect(CSS_SOURCE).toContain('.login-panel { align-self: stretch; display: flex; align-items: center; padding: 0 0 0 24px; }')
        // 复位块写在基础规则之后：同权重下只有后写的才能压住它
        expect(CSS_SOURCE.indexOf('.login-brand { padding: 0; }')).toBeGreaterThan(
            CSS_SOURCE.indexOf('padding: 0 24px 0 0;')
        )
    })
})

describe('登录页左右两栏几何', () => {
    // 真实几何用 1440×900 浏览器实测（左 72px / 右 72px，差 0；中间 145.92px = 10.13%）；
    // 这里把三条规则的形状钉住，防止有人把居中或内边距改回去。
    it('keeps the container centred with symmetric column padding', () => {
        expect(CSS_SOURCE).toContain('max-width: 1440px;')
        expect(CSS_SOURCE).toContain('margin-inline: auto;')
        const wrap = CSS_SOURCE.slice(CSS_SOURCE.indexOf('.login-wrap {'), CSS_SOURCE.indexOf('.login-brand {'))
        expect(wrap).toContain('padding: 40px 72px;')
        expect(CSS_SOURCE).toContain('.login-brand { display: flex; flex-direction: column; gap: 18px; justify-content: center; padding: 0 24px 0 0; }')
        expect(CSS_SOURCE).toContain('.login-panel { align-self: stretch; display: flex; align-items: center; padding: 0 0 0 24px; }')
        // 断点行为不变：≤1024px 仍是单列。
        expect(CSS_SOURCE).toContain('@media (max-width: 1024px) { .login-wrap { grid-template-columns: minmax(0, 1fr); } }')
    })
})

function configItem(overrides: Partial<AdminConfigItem> & { key: string; label: string }): AdminConfigItem {
    return {
        type: 'text',
        secret: false,
        value: '',
        configured: null,
        description: '',
        options: [],
        min: null,
        max: null,
        pending: false,
        readonly: false,
        unavailable: false,
        unavailable_reason: null,
        aliases: [overrides.key],
        default: '',
        ...overrides,
    }
}

const MODEL_GROUP: AdminConfigGroup = {
    key: 'model',
    label: '平台兜底模型接入',
    hint: '系统兜底模型 · 保存即生效',
    kind: 'model',
    items: [
        configItem({ key: 'TA_LLM_PROVIDER', label: '模型厂商', type: 'select', value: 'openai', options: MODEL_PRESETS.map((p) => ({ value: p.id, label: p.label })) }),
        configItem({ key: 'TA_BASE_URL', label: 'Base URL', value: 'https://api.openai.com/v1', readonly: true }),
        configItem({ key: 'TA_LLM_QUICK', label: '常规模型 · 轻量任务', value: 'gpt-4o-mini' }),
        configItem({ key: 'TA_LLM_DEEP', label: '推理模型 · 复杂任务', value: 'gpt-4o' }),
        configItem({ key: 'TA_API_KEY', label: '模型 Key', type: 'password', secret: true, value: '••••••••', configured: true }),
    ],
}

const MODEL_DRAFT = { ...seedDraft([MODEL_GROUP]) }

function modelCard(group: AdminConfigGroup, draft: Record<string, string>) {
    return renderToStaticMarkup(
        <ModelAccessCard group={group} draft={draft} onDraft={() => undefined} onReload={() => undefined} />
    )
}

const modelHtml = modelCard(MODEL_GROUP, MODEL_DRAFT)

describe('系统配置 · 分组卡只做分发', () => {
    it('dispatches by group key without calling any hook, so no hook can sit after the early return', () => {
        const source = readFileSync(new URL('../../../src/pages/admin/SysConfig.tsx', import.meta.url), 'utf8')
        const start = source.indexOf('export function GroupCard(')
        const end = source.indexOf('export function BrokerCard(')
        expect(start, 'GroupCard 不在位').toBeGreaterThan(0)
        expect(end).toBeGreaterThan(start)
        const body = source.slice(start, end)
        // 同一条判据的反面：分发器里一旦出现 hook，提前 return 就会踩到 hooks 顺序
        expect(body).not.toMatch(/\buse(State|Effect|Memo|Callback|Ref|Reducer|Context|LayoutEffect)\s*\(/)
        // 分发器只有四条分支：模型接入卡 / 券商卡 / 通知卡 / 通用卡
        expect(body).toContain('group.key === MODEL_GROUP_KEY')
        expect(body).toContain("group.key === 'broker'")
    })
})

describe('系统配置 · 错误态不留保存入口', () => {
    it('keeps the save and reset entries out while the config center is in its error state', () => {
        expect(showsConfigActions('error')).toBe(false)
        for (const kind of ['channels', 'group', 'loading', 'empty'] as const) {
            expect(showsConfigActions(kind), `${kind} 不该被判成错误态`).toBe(true)
        }
    })

    it('drives both the head actions and the bottom row from that one judgement', () => {
        const source = readFileSync(new URL('../../../src/pages/admin/SysConfig.tsx', import.meta.url), 'utf8')
        expect(source.match(/showsConfigActions\(bodyKind\)/g) ?? []).toHaveLength(2)
        // 错误卡本身仍在（错误态优先于一切），只是下面那排按钮不出
        const errorAt = source.indexOf("bodyKind === 'error'")
        expect(source.slice(errorAt, errorAt + 200)).toContain('ErrorState')
    })
})

describe('系统配置 · 换分组就换实例', () => {
    it('mounts the group card with the group key, so card state cannot survive a switch', () => {
        const source = readFileSync(new URL('../../../src/pages/admin/SysConfig.tsx', import.meta.url), 'utf8')
        const at = source.indexOf('<GroupCard')
        expect(at).toBeGreaterThan(0)
        const mount = source.slice(at, source.indexOf('/>', at))
        expect(mount).toContain('key={group.key}')
    })
})

describe('系统配置 · 内容区三态与错误态', () => {
    it('keeps the finance tab independent of the config-center error, while the group tabs still go to error', () => {
        // 财务参数自带三块、各自取数：配置中心读失败不许把三块一起打掉
        expect(configBodyKind({ error: '配置读取失败', showChannels: true, hasGroup: false, loaded: false })).toBe('channels')
        expect(configBodyKind({ error: '配置读取失败', showChannels: false, hasGroup: true, loaded: true })).toBe('error')
    })

    it('picks the finance section and the group card on the happy paths', () => {
        expect(configBodyKind({ error: null, showChannels: true, hasGroup: false, loaded: true })).toBe('channels')
        expect(configBodyKind({ error: null, showChannels: false, hasGroup: true, loaded: true })).toBe('group')
    })

    it('does not stay on 正在读取配置 when the backend sent no groups at all', () => {
        // current 为 null 的两条路径分开说：还没读回来才是「读取中」，读回来没分组是一句实话
        expect(configBodyKind({ error: null, showChannels: false, hasGroup: false, loaded: true })).toBe('empty')
        expect(configBodyKind({ error: null, showChannels: false, hasGroup: false, loaded: false })).toBe('loading')
    })

    it('renders the error branch before the channels branch, and the channels branch is the three-block finance section', () => {
        const source = readFileSync(new URL('../../../src/pages/admin/SysConfig.tsx', import.meta.url), 'utf8')
        const errorAt = source.indexOf("bodyKind === 'error'")
        const channelsAt = source.indexOf("bodyKind === 'channels'")
        expect(errorAt).toBeGreaterThan(0)
        expect(channelsAt).toBeGreaterThan(errorAt)
        const channelsBranch = source.slice(channelsAt, source.indexOf("bodyKind === 'group'", channelsAt))
        expect(channelsBranch).toContain('<FinancePanels me={session.me} />')
        // 配置分组读失败在这一屏不能被藏掉：顶上留一条带重试的告警
        expect(channelsBranch).toContain('配置分组读取失败')
        expect(channelsBranch).toContain('重试读取配置')
        expect(source).toContain('后端没有下发可编辑的配置分组')
    })
})

describe('系统配置 · 模型接入卡', () => {
    it('keeps the user-side field order and grid', () => {
        const order = ['模型厂商', '接入协议', 'Base URL', '常规模型 · 轻量任务', '推理模型 · 复杂任务', '模型 Key', '清除密钥', '连通性测试', '测试连接']
        let cursor = -1
        for (const label of order) {
            const at = modelHtml.indexOf(label)
            expect(at, `${label} 不在卡片里`).toBeGreaterThan(cursor)
            cursor = at
        }
        expect(modelHtml).toContain('grid-2 mt-16')
        // 跨列不再靠内联样式：DOM 上 style 属性一个都没有，语义 class 生效
        expect(modelHtml).toContain('card-span')
        expect(modelHtml).not.toContain('style="')
        expect(modelHtml).toContain('type="password"')
        expect(modelHtml).toContain('card card-soft')
    })

    it('renders the nine provider presets and the read-only protocol line', () => {
        expect(MODEL_PRESETS).toHaveLength(9)
        expect(MODEL_PRESETS[8].id).toBe('custom-openai')
        for (const preset of MODEL_PRESETS) {
            expect(modelHtml).toContain(`<option value="${preset.id}"`)
        }
        expect(modelHtml).toContain('接入协议')
        expect(modelHtml).toContain('>OpenAI<')
    })

    it('declares editableBaseUrl on every preset row as a real boolean, not an optional field', () => {
        // 收窄到必填：以前八项都不写这个键，卡片里 `preset.editableBaseUrl` 就是 boolean | undefined，
        // 传给只收 boolean 的函数就得靠 as any 或 @ts-ignore——两样都不许用，所以把来源类型补全
        for (const preset of MODEL_PRESETS) {
            expect(typeof preset.editableBaseUrl, `${preset.id} 缺 editableBaseUrl`).toBe('boolean')
        }
        expect(MODEL_PRESETS.filter((preset) => preset.editableBaseUrl).map((preset) => preset.id)).toEqual(['custom-openai'])
    })

    it('locks the Base URL of a preset and opens it only for 自定义 OpenAI 兼容', () => {
        const locked = modelHtml.slice(modelHtml.indexOf('id="admin-model-base-url"'), modelHtml.indexOf('id="admin-model-base-url"') + 220)
        expect(locked).toContain('disabled=""')
        expect(locked).toContain('value="https://api.openai.com/v1"')
        const custom = modelCard(
            MODEL_GROUP,
            { ...MODEL_DRAFT, TA_LLM_PROVIDER: 'custom-openai', TA_BASE_URL: 'https://gateway.example.com/v1' }
        )
        const opened = custom.slice(custom.indexOf('id="admin-model-base-url"'), custom.indexOf('id="admin-model-base-url"') + 220)
        expect(opened).not.toContain('disabled=""')
        expect(opened).toContain('value="https://gateway.example.com/v1"')
    })

    it('shows the key state in the card head and the saved-key placeholder', () => {
        expect(modelHtml).toContain('Key 已保存 · ••••••••')
        expect(modelHtml).toContain('placeholder="已保存，留空则保持不变"')
        expect(modelHtml).not.toContain('value="••••••••"')
        const unsaved = modelCard(
            MODEL_GROUP,
            { ...MODEL_DRAFT, TA_API_KEY: '' }
        ).replace('Key 已保存 · ••••••••', '')
        expect(unsaved).not.toContain('Key 已保存')
    })

    it('keeps 清除密钥 and 测试连接 as buttons next to the key field', () => {
        const keyBlock = modelHtml.slice(modelHtml.indexOf('id="admin-model-key"'), modelHtml.indexOf('连通性测试'))
        expect(keyBlock).toContain('清除密钥')
        expect(modelHtml).toContain('测试连接')
        expect(modelHtml).toContain('用当前表单配置各发一条测试消息，不会保存设置。')
    })
})

describe('系统配置 · Base URL 被判未配置时把原因贴到输入框旁', () => {
    const BACKEND_REASON = '库里存的「Base URL」不合法，已按未配置处理：「Base URL」必须是 http(s):// 开头的合法地址'
    const CUSTOM_DRAFT = { ...MODEL_DRAFT, TA_LLM_PROVIDER: 'custom-openai', TA_BASE_URL: '' }

    /** 只改 Base URL 那一项：原因按后端给的原样塞进去，值/可写判定跟着它走。 */
    function groupWithBaseUrl(problem: string | null, value = ''): AdminConfigGroup {
        return {
            ...MODEL_GROUP,
            items: MODEL_GROUP.items.map((item) => {
                if (item.key === 'TA_LLM_PROVIDER') return { ...item, value: 'custom-openai' }
                if (item.key !== 'TA_BASE_URL') return item
                return { ...item, value, configured: problem ? false : item.configured, readonly: false, base_url_problem: problem }
            }),
        }
    }

    /** 原因块的出现次数：0 就是「一个字都没上屏」，也包括没有留一个空 <p>。 */
    function reasonBlocks(html: string): string[] {
        return html.match(/<p class="modal-warn mt-8">[\s\S]*?<\/p>/g) ?? []
    }

    it("shows the backend's own wording and nothing else", () => {
        const html = modelCard(groupWithBaseUrl(BACKEND_REASON), CUSTOM_DRAFT)
        const blocks = reasonBlocks(html)
        expect(blocks).toHaveLength(1)
        // 原文逐字上屏：不另编解释、不加前缀后缀
        expect(blocks[0]).toBe(`<p class="modal-warn mt-8">${BACKEND_REASON}</p>`)
    })

    it('sits right under the base URL box and stays a separate line from the existing hint', () => {
        const html = modelCard(groupWithBaseUrl(BACKEND_REASON), CUSTOM_DRAFT)
        const inputAt = html.indexOf('id="admin-model-base-url"')
        const reasonAt = html.indexOf(BACKEND_REASON)
        const hintAt = html.indexOf('自定义 OpenAI 兼容服务需要自行填写 Base URL')
        expect(reasonAt).toBeGreaterThan(inputAt)
        expect(hintAt).toBeGreaterThan(reasonAt)
        // 两句是两块：提示语那块里不许夹带原因，原因那块里也不许夹带提示语
        const hintBlock = html.slice(hintAt - 40, html.indexOf('</p>', hintAt))
        expect(hintBlock).toContain('tiny muted mt-8')
        expect(hintBlock).not.toContain(BACKEND_REASON)
    })

    it('renders nothing at all when the backend says there is no problem', () => {
        for (const problem of [null, '']) {
            const html = modelCard(groupWithBaseUrl(problem), CUSTOM_DRAFT)
            expect(reasonBlocks(html), `problem=${String(problem)}`).toHaveLength(0)
            expect(html).not.toContain('库里存的')
        }
    })

    it('keeps a legal address free of any reason line', () => {
        const html = modelCard(groupWithBaseUrl(null, 'https://gateway.example.com/v1'), {
            ...MODEL_DRAFT,
            TA_LLM_PROVIDER: 'custom-openai',
            TA_BASE_URL: 'https://gateway.example.com/v1',
        })
        expect(reasonBlocks(html)).toHaveLength(0)
        expect(html).toContain('value="https://gateway.example.com/v1"')
    })

    it('leaves the 值空 + 未配置 combination exactly as it was', () => {
        // 既有口径不变：非法地址仍然是「一个空框 + 自行填写合法地址」，不是「放行 + 警告」
        const html = modelCard(groupWithBaseUrl(null), CUSTOM_DRAFT)
        const box = html.slice(html.indexOf('id="admin-model-base-url"'), html.indexOf('id="admin-model-base-url"') + 200)
        expect(box).toContain('value=""')
        expect(box).not.toContain('disabled=""')
        expect(html).toContain('自定义 OpenAI 兼容服务需要自行填写 Base URL，必须是 http(s):// 合法地址。')
        expect(reasonBlocks(html)).toHaveLength(0)
    })

    it('reads that field in one place and only behind a truthiness guard', () => {
        const source = readFileSync(new URL('../../../src/pages/admin/SysConfig.tsx', import.meta.url), 'utf8')
        expect(source.match(/base_url_problem/g) ?? []).toHaveLength(1)
        expect(source).toContain('{baseUrlProblem ? <p className="modal-warn mt-8">{baseUrlProblem}</p> : null}')
    })
})

describe('系统配置 · 模型接入卡片不再用内联样式', () => {
    const source = readFileSync(new URL('../../../src/pages/admin/SysConfig.tsx', import.meta.url), 'utf8')

    it('leaves no bare style={} in the model card', () => {
        expect(source).not.toContain('style={{')
        // 卡片渲染出来的 DOM 上也没有 style 属性
        expect(modelHtml).not.toContain('style="')
    })

    it('carries the semantic classes the design system defines', () => {
        for (const className of ['card-span', 'row-tight', 'card-pad', 'card-pad-sm', 'note-snug', 'note-gap', 'pre-wrap']) {
            expect(source, `页面没用上 ${className}`).toContain(className)
        }
        for (const selector of ['.card-span { grid-column: 1 / -1; }', '.row-tight { gap: 8px; }', '.card-pad { padding: 12px; }', '.card-pad-sm { padding: 10px; }', '.note-snug { margin: 4px 0 0; }', '.note-gap { margin: 8px 0 0; }', '.pre-wrap { white-space: pre-wrap; word-break: break-word; margin: 8px 0 0; }']) {
            expect(CSS_SOURCE, `设计系统里缺 ${selector}`).toContain(selector)
        }
    })

    it('keeps the values those classes replace exactly as they were', () => {
        // 语义 class 的数值与原内联样式一一对应：这里钉住「一行不改」的判据
        const pairs: Array<[string, string]> = [
            ['.card-span', 'grid-column: 1 / -1;'],
            ['.card-pad', 'padding: 12px;'],
            ['.card-pad-sm', 'padding: 10px;'],
            ['.note-snug', 'margin: 4px 0 0;'],
            ['.note-gap', 'margin: 8px 0 0;'],
            ['.pre-wrap', 'white-space: pre-wrap; word-break: break-word; margin: 8px 0 0;'],
        ]
        for (const [selector, declaration] of pairs) {
            const at = CSS_SOURCE.indexOf(`${selector} {`)
            expect(at, `${selector} 不在设计系统里`).toBeGreaterThan(-1)
            const body = CSS_SOURCE.slice(at, CSS_SOURCE.indexOf('}', at))
            expect(body).toContain(declaration)
        }
    })
})

describe('系统配置 · 清除密钥只说真话', () => {
    function saveResult(overrides: Partial<AdminConfigSaveResult> = {}): AdminConfigSaveResult {
        return {
            ok: true,
            message: '已保存 1 项',
            saved: 1,
            skipped: [],
            group: {
                ...MODEL_GROUP,
                items: MODEL_GROUP.items.map((item) =>
                    item.key === MODEL_KEY_FIELD ? { ...item, configured: false, value: '' } : item
                ),
            },
            viewer: { email: 'ops@example.com' },
            ...overrides,
        }
    }

    it('says the key is cleared only when the backend really dropped it', () => {
        const outcome = keyClearOutcome(saveResult())
        expect(outcome.cleared).toBe(true)
        expect(clearKeyNotice(outcome)).toEqual({ tone: 'info', text: '密钥已清除；没有库值时会回落到 .env' })
    })

    it('reports 「后端未清除」 with the backend text when the field was skipped', () => {
        const outcome = keyClearOutcome(saveResult({ skipped: [MODEL_KEY_FIELD], message: '已保存 0 项' }))
        expect(outcome.cleared).toBe(false)
        const notice = clearKeyNotice(outcome)
        expect(notice.tone).toBe('danger')
        expect(notice.text).toContain('后端未清除')
        expect(notice.text).toContain('该字段被后端跳过')
        expect(notice.text).toContain('已保存 0 项')
        expect(notice.text).not.toContain('密钥已清除')
    })

    it('treats a still-configured key as not cleared even on a 200', () => {
        const kept = saveResult({
            group: {
                ...MODEL_GROUP,
                items: MODEL_GROUP.items.map((item) =>
                    item.key === MODEL_KEY_FIELD ? { ...item, configured: true, value: '••••••••' } : item
                ),
            },
        })
        const notice = clearKeyNotice(keyClearOutcome(kept))
        expect(notice.tone).toBe('danger')
        expect(notice.text).toContain('库内回读仍是已配置')
        expect(notice.text).not.toContain('密钥已清除')
    })
})

describe('系统配置 · 换厂商时 Base URL 跟着预设走', () => {
    /** 库里存的是自定义厂商：Base URL 那一项在页面上可编辑（readonly=false），值是运营手填的网关地址。 */
    const CUSTOM_GATEWAY = 'https://gateway.example.com/v1'
    const customGroup: AdminConfigGroup = {
        ...MODEL_GROUP,
        items: MODEL_GROUP.items.map((item) => {
            if (item.key === 'TA_BASE_URL') return { ...item, value: CUSTOM_GATEWAY, readonly: false }
            if (item.key === 'TA_LLM_PROVIDER') return { ...item, value: 'custom-openai' }
            return item
        }),
    }
    const customDraft = seedDraft([customGroup])
    /** 运营在自定义厂商下手填、且已被记下的地址。 */
    const patched_remembered = 'https://my-own-gateway.example.com/v1'

    it('rewrites the draft Base URL only when switching to a preset provider', () => {
        expect(providerSwitchPatch(MODEL_PRESETS[0], 'custom-openai', null)).toEqual({
            TA_LLM_PROVIDER: 'openai',
            TA_BASE_URL: 'https://api.openai.com/v1',
        })
        const custom = MODEL_PRESETS.find((preset) => preset.id === 'custom-openai')!
        const typed = 'https://my-own-gateway.example.com/v1'
        // 切到自定义厂商：还回记下的手填地址
        expect(providerSwitchPatch(custom, 'openai', typed)).toEqual({ TA_LLM_PROVIDER: 'custom-openai', TA_BASE_URL: typed })
        // 没记下就显式清空框，不把上一个厂商的地址留在里面充数
        expect(providerSwitchPatch(custom, 'openai', null)).toEqual({ TA_LLM_PROVIDER: 'custom-openai', TA_BASE_URL: '' })
        // 重选同一个厂商是空补丁：已经填好的地址不该被这一步动到
        expect(providerSwitchPatch(MODEL_PRESETS[0], 'openai', typed)).toEqual({})
    })

    it('leaves a hand-typed custom endpoint untouched when the custom preset stays selected', () => {
        const typed = { ...customDraft, TA_BASE_URL: 'https://my-own-gateway.example.com/v1' }
        const patched = { ...typed, ...providerSwitchPatch(MODEL_PRESETS[8], 'custom-openai', patched_remembered) }
        expect(patched.TA_BASE_URL).toBe('https://my-own-gateway.example.com/v1')
    })

    it('stops carrying the old custom gateway into a preset save', () => {
        expect(collectChanges(customGroup.items, customDraft)).toEqual({})

        const switched = { ...customDraft, ...providerSwitchPatch(MODEL_PRESETS[0], 'custom-openai', null) }
        const changes = collectChanges(customGroup.items, switched)
        expect(changes.TA_LLM_PROVIDER).toBe('openai')
        // 提交体里的 Base URL 只能是新预设的地址：旧的自定义网关一旦带上，后端按「预设只读」判红
        expect(changes.TA_BASE_URL).toBe(MODEL_PRESETS[0].baseUrl)
        expect(changes.TA_BASE_URL).not.toBe(CUSTOM_GATEWAY)
    })

    it('treats a missing or unknown vendor value as 「变了」, never as 「没变」', () => {
        const custom = MODEL_PRESETS.find((preset) => preset.id === 'custom-openai')!
        const typedUrl = 'https://my-own-gateway.example.com/v1'
        // 配置里没有厂商值：currentId 空串，切到自定义厂商必须按「变了」处理，补丁要真的写草稿
        expect(providerSwitchPatch(custom, '', typedUrl)).toEqual({ TA_LLM_PROVIDER: custom.id, TA_BASE_URL: typedUrl })
        // 配置里的厂商不在预设表里：同样不是同一个厂商，照样要换
        expect(providerSwitchPatch(MODEL_PRESETS[0], 'acme-llm', null)).toEqual({
            TA_LLM_PROVIDER: MODEL_PRESETS[0].id,
            TA_BASE_URL: MODEL_PRESETS[0].baseUrl,
        })
        // 同一个真实厂商仍是空补丁：判等只对真实存在的值生效
        expect(providerSwitchPatch(MODEL_PRESETS[0], 'openai', typedUrl)).toEqual({})
    })

    it('wires the provider select to that helper instead of dropping the Base URL on the floor', () => {
        const source = readFileSync(new URL('../../../src/pages/admin/SysConfig.tsx', import.meta.url), 'utf8')
        // 判等的入参是「预设表里真实存在的那个 id」，不是可能被兜底过的 providerId
        expect(source).toContain("const patch = providerSwitchPatch(next, matched?.id ?? '', rememberedUrl)")
        expect(source).toContain('Object.entries(patch).forEach(([key, value]) => onDraft(key, value))')
    })
})

describe('系统配置 · Base URL 的可写判定按将要保存的厂商算', () => {
    const custom = MODEL_PRESETS.find((preset) => preset.id === 'custom-openai')!
    const deepseek = MODEL_PRESETS.find((preset) => preset.id === 'deepseek')!
    const typed = 'https://my-own-gateway.example.com/v1'
    /** 库里的厂商是 deepseek：接口回来的 Base URL 那一项 readonly=true（描述的是读数那一刻）。 */
    const storedGroup: AdminConfigGroup = {
        ...MODEL_GROUP,
        items: MODEL_GROUP.items.map((item) => {
            if (item.key === 'TA_LLM_PROVIDER') return { ...item, value: deepseek.id }
            if (item.key === 'TA_BASE_URL') return { ...item, value: deepseek.baseUrl, readonly: true }
            return item
        }),
    }
    /** 运营刚在下拉里切到自定义厂商、并且已经填了地址（还没保存）。 */
    const switchedDraft = {
        ...seedDraft([storedGroup]),
        TA_LLM_PROVIDER: custom.id,
        TA_BASE_URL: typed,
    }

    it('reproduces the stale lock: the interface flag drops the field from the submit body', () => {
        // 接口那一项说的是「库里是 deepseek」，照它判可写 ⇒ 这一项被跳过，地址根本没提交
        expect(collectChanges(storedGroup.items, switchedDraft)).toEqual({ TA_LLM_PROVIDER: custom.id })
    })

    it('judges by the vendor that will be saved, so the typed address is submitted', () => {
        const items = writableModelItems(storedGroup.items, switchedDraft, MODEL_PRESETS)
        expect(collectChanges(items, switchedDraft)).toEqual({ TA_LLM_PROVIDER: custom.id, TA_BASE_URL: typed })
        // 输入框本身在这一刻也是可编辑的（用例：从 deepseek 切到 custom-openai 的那一刻能改）
        const html = modelCard(storedGroup, switchedDraft)
        const field = html.slice(html.indexOf('id="admin-model-base-url"'), html.indexOf('id="admin-model-base-url"') + 220)
        expect(field).not.toContain('disabled=""')
        expect(field).toContain(`value="${typed}"`)
    })

    it('keeps the lock when the vendor that will be saved is a preset', () => {
        // 切到预设厂商：接口的 readonly 与「将要保存的厂商」一致，不放开、也不提交这一项
        const presetDraft = { ...seedDraft([storedGroup]), TA_LLM_PROVIDER: 'openai', TA_BASE_URL: MODEL_PRESETS[0].baseUrl }
        const items = writableModelItems(storedGroup.items, presetDraft, MODEL_PRESETS)
        expect(items.find((item) => item.key === 'TA_BASE_URL')?.readonly).toBe(true)
        expect(collectChanges(items, presetDraft)).toEqual({ TA_LLM_PROVIDER: 'openai' })
    })

    it('lets the page wire that judgement into the submit body', () => {
        const source = readFileSync(new URL('../../../src/pages/admin/SysConfig.tsx', import.meta.url), 'utf8')
        expect(source).toContain('writableModelItems(group.items, draft, center?.model_presets)')
        expect(source).toContain('const values = collectChanges(items, draft)')
    })
})

describe('系统配置 · 厂商预设只有一份', () => {
    it('renders the presets the config API sends, so a backend BaseURL change shows up here', () => {
        const changed = MODEL_PROVIDER_PRESETS.map((preset) =>
            preset.id === 'openai' ? { ...preset, baseUrl: 'https://gateway.example.com/v1' } : preset
        )
        const html = renderToStaticMarkup(
            <ModelAccessCard
                group={MODEL_GROUP}
                draft={{ ...MODEL_DRAFT, TA_LLM_PROVIDER: 'openai' }}
                onDraft={() => undefined}
                presets={changed}
            />
        )
        expect(html).toContain('value="https://gateway.example.com/v1"')
        expect(html).not.toContain('value="https://api.openai.com/v1"')
    })

    it('keeps one shared nine-item table for both pages', () => {
        expect(MODEL_PRESETS).toBe(MODEL_PROVIDER_PRESETS)
        expect(MODEL_PRESETS).toHaveLength(9)

        const settings = readFileSync(new URL('../../../src/pages/Settings.tsx', import.meta.url), 'utf8')
        const sysConfig = readFileSync(new URL('../../../src/pages/admin/SysConfig.tsx', import.meta.url), 'utf8')
        for (const source of [settings, sysConfig]) {
            expect(source).toContain('MODEL_PROVIDER_PRESETS')
            expect(source).not.toContain("id: 'custom-openai'")
        }
    })
})

describe('运营端容器 · 卡片与弹窗外壳只有一处实现', () => {
    const source = (name: string) => readFileSync(new URL(`../../../src/pages/admin/${name}`, import.meta.url), 'utf8')

    it('keeps the card and dialog frames in one module, pages only reference them', () => {
        const frames = source('adminFrames.tsx')
        expect(frames).toContain('export function PanelCard')
        expect(frames).toContain('export function FormDialog')
        // 页面骨架（侧边导航外壳 + 页头）也只有一个实现：两页都不再自己拼 AdminConsole + PageHead。
        // SysConfig 仍是整页；Operators 按走查 V5 条14 抽成可嵌入内容块，只剩无页头的 OperatorsPanel 与落到配置页的薄壳。
        expect(frames).toContain('export function AdminPage')
        expect(source('SysConfig.tsx')).toContain('<AdminPage meta={PAGE}')
        expect(source('Operators.tsx')).not.toContain('<AdminPage meta={PAGE}')
        expect(source('Operators.tsx')).toContain('export function OperatorsPanel')
        for (const name of ['SysConfig.tsx', 'Operators.tsx']) {
            expect(source(name)).not.toContain('<PageHead')
        }
        for (const name of ['SysConfig.tsx', 'Operators.tsx']) {
            expect(source(name), `${name} 应引用容器模块`).toContain("from './adminFrames'")
        }
        // 卡片头与「取消 + 主按钮」页脚不再各页手写一遍
        expect(source('SysConfig.tsx')).not.toContain('<CardTitle icon="key"')
        expect(source('Operators.tsx')).not.toContain('footer={')
    })
})

describe('系统配置 · 测试连接走统一请求层', () => {

    type Stubbed = {
        ok: boolean
        status: number
        url: string
        headers: { get: () => string }
        json: () => Promise<unknown>
    }

    function stubFetch(answer: Stubbed) {
        const stub = vi.fn(() => Promise.resolve(answer))
        vi.stubGlobal('fetch', stub)
        return stub
    }

    const jsonResponse = (body: unknown, status = 200): Stubbed => ({
        ok: status < 400,
        status,
        url: 'http://test/admin/api/config/model/test',
        headers: { get: () => '' },
        json: async () => body,
    })

    afterEach(() => {
        vi.unstubAllGlobals()
    })

    it('posts the current form values to /config/model/test with the admin token', async () => {
        stubAdminStorage('admin-token-1')
        const fetchStub = stubFetch(jsonResponse({ ok: true, results: [{ model: 'quick' }] }))

        const body = await adminApi.testModelConfig({ TA_LLM_QUICK: 'form-quick' }, '你好')

        expect(body.results).toHaveLength(1)
        const [url, init] = fetchStub.mock.calls[0] as unknown as [string, RequestInit]
        expect(url).toBe('/admin/api/config/model/test')
        expect(init.method).toBe('POST')
        expect(JSON.parse(String(init.body))).toEqual({ values: { TA_LLM_QUICK: 'form-quick' }, prompt: '你好' })
        expect((init.headers as Record<string, string>).Authorization).toBe('Bearer admin-token-1')
        expect(init.credentials).toBe('include')
    })

    it('drops the stale token on 401 and shows the detail message, not [object Object]', async () => {
        const store = stubAdminStorage('admin-token-2')
        stubFetch(jsonResponse({ detail: '运营端登录状态已失效' }, 401))
        await expect(adminApi.testModelConfig({})).rejects.toThrow('运营端登录状态已失效')
        expect(store.has(ADMIN_TOKEN_KEY)).toBe(false)

        stubAdminStorage(null)
        stubFetch(jsonResponse({ detail: { message: '模型名不能为空' } }, 400))
        await expect(adminApi.testModelConfig({})).rejects.toThrow('模型名不能为空')
    })

    it('declares the fields the probe endpoint actually returns', () => {
        const source = readFileSync(new URL('../../../src/services/adminApi.ts', import.meta.url), 'utf8')
        const at = source.indexOf('export interface AdminModelProbeResult')
        expect(at).toBeGreaterThan(0)
        const block = source.slice(at, source.indexOf('}', source.indexOf('viewer', at)))
        // 后端 probe_model 的返回体：prompt / preset / protocol / provider / base_url / api_key_source / results
        for (const field of ['prompt', 'preset', 'protocol', 'provider', 'base_url', 'api_key_source', 'results']) {
            expect(block, `缺少后端真有的字段 ${field}`).toContain(field)
        }
        // 这两个字段后端从来没返回过：声明里不许再出现
        expect(block).not.toContain('quick_think_llm')
        expect(block).not.toContain('deep_think_llm')
        expect(block).not.toContain('llm_provider')

        // 逐模型读数只有一份类型声明：页面引用 services 里的
        expect(source).toContain('export interface AdminModelProbeItem')
        expect(readFileSync(new URL('../../../src/pages/admin/SysConfig.tsx', import.meta.url), 'utf8')).toContain(
            'export type ModelProbeResult = AdminModelProbeItem'
        )
    })

    it('leaves no bare fetch in the page: the probe goes through adminApi', () => {
        const source = readFileSync(new URL('../../../src/pages/admin/SysConfig.tsx', import.meta.url), 'utf8')
        expect(source).not.toContain('fetch(')
        expect(source).toContain('adminApi.testModelConfig(')
    })
})


describe('系统配置 · 清除密钥只重载那一个字段', () => {
    it('replaces one item inside one group and leaves everything else untouched', () => {
        const other: AdminConfigGroup = {
            key: 'switches',
            label: '功能开关',
            hint: '运营层决定上线',
            kind: 'switches',
            items: [configItem({ key: 'FUSION_ENABLE_SECTOR', label: '板块轮动', type: 'boolean', value: 'true' })],
        }
        const center = {
            groups: [MODEL_GROUP, other],
            masked: '••••••••',
            echo_enabled: false,
            secret_count: 1,
            updated_at: null,
            viewer: { email: 'ops@example.com' },
        }
        const cleared = configItem({ key: MODEL_KEY_FIELD, label: '模型 Key', type: 'password', secret: true, value: '', configured: false })
        const next = withGroupItemReplaced(center, 'model', cleared)

        const keyItem = next.groups[0].items.find((row) => row.key === MODEL_KEY_FIELD)
        expect(keyItem).toBe(cleared)
        // 同组其它项按引用原样留着：没被重建，更没被种子稿覆盖
        for (const row of MODEL_GROUP.items.filter((item) => item.key !== MODEL_KEY_FIELD)) {
            expect(next.groups[0].items.find((item) => item.key === row.key)).toBe(row)
        }
        // 别的分组一个对象都没换
        expect(next.groups[1]).toBe(other)
        expect(next).not.toBe(center)
    })

    it('wires 清除密钥 to that targeted reload instead of the full page load', () => {
        const source = readFileSync(new URL('../../../src/pages/admin/SysConfig.tsx', import.meta.url), 'utf8')
        // 页面把模型组卡片的 onReload 接到定点重载，而不是整页 load()
        expect(source).toContain('onReload={reloadModelKey}')
        expect(source).not.toContain('onReload={load}')
        // 定点重载只读模型这一个分组，且不碰草稿
        const at = source.indexOf('const reloadModelKey')
        expect(at).toBeGreaterThan(0)
        const body = source.slice(at, source.indexOf('}, [])', at))
        expect(body).toContain('adminApi.configGroup(MODEL_GROUP_KEY)')
        expect(body).toContain('withGroupItemReplaced(prev, MODEL_GROUP_KEY, item)')
        expect(body).not.toContain('setDraft')
        expect(body).not.toContain('seedDraft')
    })
})


describe('运营端容器 · 提交在途时弹窗关不掉', () => {
    const frames = () => readFileSync(new URL('../../../src/pages/admin/adminFrames.tsx', import.meta.url), 'utf8')

    it('swallows every close request while the submit is in flight', () => {
        const calls: string[] = []
        closeWhileBusy(true, () => calls.push('closed'))()
        expect(calls).toEqual([])
        closeWhileBusy(false, () => calls.push('closed'))()
        expect(calls).toEqual(['closed'])
    })

    it('routes the mask, the × and 取消 through that one guard', () => {
        const dialog = renderToStaticMarkup(
            <FormDialog
                meta={{ icon: 'upload', title: '导入配置' }}
                show
                busy
                submitLabel="开始导入"
                onClose={() => undefined}
                onSubmit={() => undefined}
            >
                <span>内容</span>
            </FormDialog>
        )
        const foot = dialog.slice(dialog.indexOf('modal-foot'))
        expect(dialog).toContain('aria-label="关闭"')
        // 取消按钮与主按钮同语义：在途时都不可点
        expect(foot).toMatch(/<button class="btn btn-ghost" type="button" disabled="">\s*取消/)
        expect(foot).toContain('disabled="">开始导入')

        const source = frames()
        expect(source).toContain('const requestClose = closeWhileBusy(busy, onClose)')
        // 遮罩与 × 走的是 AdminModal 的 onClose：接到守卫上才算关不掉
        expect(source).toContain('onClose={requestClose}')
    })
})


describe('系统配置 · 逐模型读数缺字段不白屏', () => {
    it('renders an empty label instead of throwing when targets is missing', () => {
        expect(probeTargetLabels({ targets: ['常规模型 · 轻量任务'] })).toEqual(['常规模型 · 轻量任务'])
        // 后端少带 targets（老接口 / 半截响应）：按空数组处理，join 不会抛
        const partial = { model: 'gpt-4o-mini' } as unknown as Pick<ModelProbeResult, 'targets'>
        expect(probeTargetLabels(partial)).toEqual([])
        expect(probeTargetLabels(partial).join(' / ')).toBe('')
    })

    it('keeps no bare targets.join in the page', () => {
        const source = readFileSync(new URL('../../../src/pages/admin/SysConfig.tsx', import.meta.url), 'utf8')
        expect(source).not.toContain('item.targets.join')
        expect(source).toContain('probeTargetLabels(item).join')
    })
})


describe('佣金规则 · 开关并发：守卫、回读与重试同源', () => {
    const source = readFileSync(new URL('../../../src/pages/admin/CommissionRules.tsx', import.meta.url), 'utf8')

    it('serializes read-backs instead of letting the later response overwrite the earlier one', async () => {
        const gate = createSwitchReadGate()
        const order: string[] = []
        let release: (() => void) | null = null
        const first = gate.issue(async (fresh) => {
            order.push('start-1')
            await new Promise<void>((resolve) => {
                release = resolve
            })
            order.push(`end-1:${fresh()}`)
        })
        const second = gate.issue(async (fresh) => {
            order.push(`start-2:${fresh()}`)
        })
        await Promise.resolve()
        await Promise.resolve()
        // 串行：第一路还没回来，第二路的请求根本不会发出去
        expect(order).toEqual(['start-1'])
        release?.()
        await Promise.all([first, second])
        // 第一路在第二路发起之后已过期（结果不许写回页面），第二路才是「最后一次写入」的写照
        expect(order).toEqual(['start-1', 'end-1:false', 'start-2:true'])
    })

    it('lets the next read-back run even when the previous one failed', async () => {
        const gate = createSwitchReadGate()
        const seen: string[] = []
        const failing = gate.issue(async () => {
            throw new Error('接口 502')
        })
        const after = gate.issue(async (fresh) => {
            seen.push(`after:${fresh()}`)
        })
        await expect(failing).rejects.toThrow('接口 502')
        await after
        expect(seen).toEqual(['after:true'])
    })

    it('has one writer for the busy state, so the guard and the render cannot disagree', () => {
        const at = source.indexOf('function markSwitchBusy(busy: boolean)')
        expect(at, '忙态没有唯一写入口').toBeGreaterThan(0)
        const body = source.slice(at, source.indexOf('}', at))
        // 守卫读的同步锁与渲染用的 state 由同一个函数一起改
        expect(body).toContain('switchBusyRef.current = busy')
        expect(body).toContain('setSwitchBusy(busy)')
        expect(source.match(/switchBusyRef\.current\s*=/g) ?? [], '同步锁不许有第二处直接赋值').toHaveLength(1)
        expect(source.match(/setSwitchBusy\(/g) ?? [], '渲染态不许有第二处直接赋值').toHaveLength(1)
    })

    it('routes every switch read through the one guarded entry', () => {
        // 回读只有一个实现：整页加载、切换、规则保存后的回读都走 readSwitch
        expect(source.match(/configGroup\(SWITCH_GROUP\)/g) ?? []).toHaveLength(1)
        expect(source).toContain('return switchReadGate.current.issue(')
        expect(source).toContain('void readSwitch().catch(() => undefined)')
        expect(source).toContain('readSwitch().catch((err: unknown) =>')
    })

    it('retries only the read that failed', () => {
        // 旧写法：load() 被挂载 effect 与 ErrorState 各自捕获，重试连开关一起重拉
        expect(source).not.toContain('const load = () =>')
        expect(source).not.toContain('onRetry={load}')
        expect(source).toContain('onRetry={retryRules}')
        const at = source.indexOf('function retryRules()')
        expect(at).toBeGreaterThan(0)
        const body = source.slice(at, source.indexOf('}', at))
        expect(body).toContain('loadRules()')
        expect(body).not.toContain('readSwitch')
    })

    it('收掉过期那一路的拒绝，只把没过期的那一路抛给调用方', () => {
        const at = source.indexOf('const readSwitch = useCallback(')
        const body = source.slice(at, source.indexOf('两个开关共用', at))
        // 成功与失败两路都先判过期：过期就不写页面，也不往下抛
        expect(body.match(/if \(!fresh\(\)\) return/g) ?? []).toHaveLength(2)
        // 未过期那一路的「抛给调用方」一个字没动，且排在过期判定之后
        expect(body).toContain('throw err')
        const catchAt = body.indexOf('.catch(')
        expect(body.indexOf('if (!fresh()) return', catchAt)).toBeGreaterThan(catchAt)
        expect(body.indexOf('if (!fresh()) return', catchAt)).toBeLessThan(body.indexOf('throw err'))
    })

    it('开关的重试入口只重读开关：走 readSwitch 同一个受守卫入口', () => {
        const at = source.indexOf('function retrySwitch(')
        expect(at, '开关没有重试入口').toBeGreaterThan(0)
        const body = source.slice(at, source.indexOf('两个开关共用', at))
        // 复用同一个受守卫入口，不另起读取路径
        expect(body).toContain('readSwitch()')
        expect(body).not.toContain('configGroup')
        // 只重读开关：规则侧的读取一个字都不碰
        expect(body).not.toContain('loadRules')
        expect(body).not.toContain('commissionRules')
        // 忙态判据仍是同步锁，写忙态仍只有 markSwitchBusy 一处
        expect(body).toContain('if (switchBusyRef.current) return')
        expect(body).toContain('markSwitchBusy(true)')
        expect(body).toContain('markSwitchBusy(false)')
        // 入口在告警条里（上屏位置不动），点它才触发
        const noticeAt = source.indexOf('<Notice tone="danger">')
        const buttonAt = source.indexOf('onClick={retrySwitch}')
        expect(buttonAt).toBeGreaterThan(noticeAt)
        expect(buttonAt).toBeLessThan(source.indexOf('</Notice>', noticeAt))
    })
})

describe('佣金规则 · 开关失败要冒到页面上', () => {
    it('keeps the missing-key note separate from a real failure', () => {
        expect(switchHintFor(true)).toBeNull()
        expect(switchHintFor(false)).toContain(TIERS_SWITCH_KEY)
        // 缺键只是提示：文案说清开关仍按关闭显示
        expect(String(switchHintFor(false))).toContain('按关闭处理')
    })

    it('renders the switch failure as a page-level danger notice, not inside the 规则已读到 branch', () => {
        const source = readFileSync(new URL('../../../src/pages/admin/CommissionRules.tsx', import.meta.url), 'utf8')
        // 告警条走 Notice（danger），不是 tiny muted 正文；里面装的就是 switchError 那句原文
        const noticeAt = source.indexOf('<Notice tone="danger">')
        expect(noticeAt, '开关失败没有走页面级告警条').toBeGreaterThan(-1)
        expect(source.slice(noticeAt, source.indexOf('</Notice>', noticeAt))).toContain('{switchError}')
        expect(source).not.toContain('<p className="tiny muted">{switchError}</p>')
        // 挂载点在网格之外：左侧规则读失败时这条也在
        const gridEnd = source.indexOf('</div>', source.indexOf('<div className="grid-2 mt-16">'))
        expect(noticeAt).toBeGreaterThan(gridEnd)
        // 缺键提示留在开关旁边那一列：在 SettingsCard 里，且排在分档开关那行之后。
        // 不再拿整份源码里「规则块之前/之后」比位置——两张卡现在各自是独立组件，文件内先后与页面布局无关。
        const cardAt = source.indexOf('export function SettingsCard(')
        const card = source.slice(cardAt, source.indexOf('export function', cardAt + 1))
        expect(card).toContain('{switchHint ? <p className="tiny muted mt-8">{switchHint}</p> : null}')
        expect(card.indexOf('{switchHint ?')).toBeGreaterThan(card.indexOf('启用分档规则'))
        expect(gridEnd).toBeGreaterThan(0)
    })

    it('keeps readSwitch reporting through state so the outer catch stays the save-failure path', () => {
        const source = readFileSync(new URL('../../../src/pages/admin/CommissionRules.tsx', import.meta.url), 'utf8')
        const at = source.indexOf('const readSwitch = useCallback(')
        expect(at, '回读不是 memo 化后的那一份实现').toBeGreaterThan(0)
        const body = source.slice(at, source.indexOf('function toggleTiers', at))
        // 读失败就地写 switchError（渲染由页面级告警条负责）之后，再把拒绝抛给调用方
        expect(body).toContain('setSwitchError(err instanceof Error ? err.message')
        expect(body).toContain('setSwitchHint(switchHintFor(found))')
        expect(body).toContain('throw err')
    })

    it('lets neither a save nor a read-back failure pass for success', async () => {
        const order: string[] = []
        const readBackFailure = await saveThenReadSwitch(
            async () => {
                order.push('save')
            },
            async () => {
                order.push('read')
                throw new Error('接口 502')
            },
        )
        // 写在前、读在后，回读真的发生了
        expect(order).toEqual(['save', 'read'])
        // 回读失败有明确文案，绝不是「当成保存成功」的 null
        expect(readBackFailure).not.toBeNull()
        expect(String(readBackFailure)).toContain('开关已保存')
        expect(String(readBackFailure)).toContain('回读失败')
        expect(String(readBackFailure)).toContain('接口 502')
        // 回读成功才是 null
        expect(await saveThenReadSwitch(async () => undefined, async () => undefined)).toBeNull()
        // 写失败原样抛出去，调用方仍用自己的「保存失败」文案
        await expect(
            saveThenReadSwitch(async () => {
                throw new Error('保存 500')
            }, async () => undefined),
        ).rejects.toThrow('保存 500')
        // 没有原因原文时不留一对空括号
        expect(switchReadBackFailedText('   ')).not.toContain('（）')
    })

    it('has every readSwitch caller handle the rejection it now throws', () => {
        const source = readFileSync(new URL('../../../src/pages/admin/CommissionRules.tsx', import.meta.url), 'utf8')
        // 旧写法：回读失败被吞在 .catch 里，调用方的 .then 永远等不到失败
        expect(source).not.toContain('.then(() => readSwitch())')
        // 三个调用点各自处置：整页加载收掉拒绝、切换走 saveThenReadSwitch、规则保存挂 catch
        expect(source).toContain('void readSwitch().catch(() => undefined)')
        expect(source).toContain('saveThenReadSwitch(')
        expect(source).toContain('readSwitch().catch((err: unknown) =>')
    })
})


describe('登录页背景铺满视口', () => {
    const wrap = () =>
        CSS_SOURCE.slice(CSS_SOURCE.indexOf('.login-wrap {'), CSS_SOURCE.indexOf('.login-brand {'))
    const LOGIN_SOURCE = readFileSync(new URL('../../../src/pages/Login.tsx', import.meta.url), 'utf8')

    it('puts the gradient on the outer carrier and off the capped container', () => {
        // 背景不再挂在限宽容器上（宽屏时会被裁成中间一条）
        expect(wrap()).not.toContain('background:')
        expect(CSS_SOURCE).toContain(`body.${LOGIN_CANVAS_CLASS} { background: var(--bg-main-grad); }`)
    })

    /** 去掉注释后的样式正文：注释里写「为什么不用 :has()」是解释，不算依赖。 */
    const CSS_CODE = CSS_SOURCE.replace(/\/\*[\s\S]*?\*\//g, '')

    it('does not depend on :has(): a browser without it would drop the whole rule', () => {
        expect(CSS_CODE).not.toContain(':has(')
        // 承载类由登录页自己挂到 body 上，离场时摘掉
        expect(LOGIN_SOURCE).toContain("export const LOGIN_CANVAS_CLASS = 'login-canvas'")
        expect(LOGIN_SOURCE).toContain('document.body.classList.add(LOGIN_CANVAS_CLASS)')
        expect(LOGIN_SOURCE).toContain('document.body.classList.remove(LOGIN_CANVAS_CLASS)')
        // 页面结构不作为选择器依据：CSS 里不再按 .login-wrap 是否存在切换背景
        expect(CSS_CODE).not.toContain('body:has')
    })

    it('leaves every ≤1440px geometry declaration exactly as it was', () => {
        expect(wrap()).toContain('min-height: 100vh;')
        expect(wrap()).toContain('max-width: 1440px;')
        expect(wrap()).toContain('margin-inline: auto;')
        expect(wrap()).toContain('padding: 40px 72px;')
        expect(wrap()).toContain('grid-template-columns: 1.12fr .88fr;')
        expect(wrap()).toContain('gap: 28px;')
        // 断点仍然只改列数与内边距
        expect(CSS_SOURCE).toContain('@media (max-width: 1024px) { .login-wrap { grid-template-columns: minmax(0, 1fr); } }')
        expect(CSS_SOURCE).toContain('@media (max-width: 1024px) { .login-wrap { padding: 32px 20px; } }')
        expect(CSS_SOURCE).toContain('@media (max-width: 640px) { .login-wrap { padding: 24px 16px; } }')
    })
})


describe('系统配置 · 清除密钥的回读失败不许被说成「已保存」', () => {
    const cleared = clearKeyNotice({ cleared: true, reason: '' })
    const kept = clearKeyNotice({ cleared: false, reason: '该字段被后端跳过；返回原文：已保存 0 项' })
    const okReadBack = { ok: true, reason: '' }
    const failedReadBack = { ok: false, reason: '接口 502' }

    it('leaves the success notice alone when the read-back succeeds', () => {
        expect(clearKeyNoticeWithReadBack(cleared, okReadBack)).toEqual(cleared)
        // 没有 onReload 的调用点（读了 undefined）不算回读失败
        expect(clearKeyNoticeWithReadBack(cleared, undefined)).toEqual(cleared)
    })

    it('says both things when the write landed but the read-back failed', () => {
        const notice = clearKeyNoticeWithReadBack(cleared, failedReadBack)
        expect(notice.tone).toBe('danger')
        expect(notice.text).toContain('密钥已清除')
        expect(notice.text).toContain('回读失败')
        // 回读失败的原因带在同一个句子里，不另开一条告警
        expect(notice.text).toContain('接口 502')
        // 不能把「写成功、读失败」说成「清除失败」
        expect(notice.text).not.toContain('清除失败')
    })

    it('never flips a real 后端未清除 into a success when the read-back also fails', () => {
        const notice = clearKeyNoticeWithReadBack(kept, failedReadBack)
        expect(notice.tone).toBe('danger')
        expect(notice.text).toContain('后端未清除')
        expect(notice.text).not.toContain('密钥已清除')
    })

    it('returns the read-back outcome instead of throwing, and never writes a second warning', () => {
        const source = readFileSync(new URL('../../../src/pages/admin/SysConfig.tsx', import.meta.url), 'utf8')
        expect(source).toContain('const reloadModelKey = useCallback(async (): Promise<KeyReadBack> => {')
        // 单一来源：回读失败不再自己 setMessage（那会和卡片里的 notice 各写一条）
        const at = source.indexOf('const reloadModelKey')
        const body = source.slice(at, source.indexOf('}, [])', at))
        expect(body).not.toContain('setMessage')
        expect(body).not.toContain('密钥状态回读失败')
        expect(body).toContain("return { ok: false, reason: '回读没有带回「模型 Key」这一项' }")
        // 先按写入结果上屏，再回读：回读的成败由 clearKeyNoticeWithReadBack 决定最终那条文案
        const clearedAt = source.indexOf('const cleared = clearKeyNotice(outcome)')
        const readBackAt = source.indexOf('const readBack = await onReload?.()')
        const finalAt = source.indexOf('setNotice(clearKeyNoticeWithReadBack(cleared, readBack))')
        expect(clearedAt).toBeGreaterThan(-1)
        expect(readBackAt).toBeGreaterThan(clearedAt)
        expect(finalAt).toBeGreaterThan(readBackAt)
        // 卡片不再「先报成功、直接把回读的异常交给外层 catch 改口成清除失败」
        expect(source).not.toContain('setNotice(clearKeyNotice(outcome))\n            await onReload?.()')
    })

    it('keeps one notice per clear: success after a failure drops the stale error', () => {
        // 上一次回读失败留下的错误，第二次成功时由同一条 notice 覆盖掉（不会两条并存）
        const afterFailure = clearKeyNoticeWithReadBack(cleared, failedReadBack)
        const afterSuccess = clearKeyNoticeWithReadBack(cleared, okReadBack)
        expect(afterFailure.tone).toBe('danger')
        expect(afterSuccess).toEqual(cleared)
        expect(afterSuccess.text).not.toContain('回读失败')
    })
})


describe('系统配置 · 键入了还没保存的新 Key 时不许清除', () => {
    const typed = modelCard(MODEL_GROUP, { ...MODEL_DRAFT, [MODEL_KEY_FIELD]: 'sk-just-typed' })
    const untouched = modelCard(MODEL_GROUP, MODEL_DRAFT)

    it('disables 清除密钥 while the key field holds an unsaved value', () => {
        const at = typed.indexOf('清除密钥')
        const button = typed.slice(typed.lastIndexOf('<button', at), at)
        expect(button).toContain('disabled=""')
    })

    it('keeps the button clickable when the field is empty or holds spaces only', () => {
        const blank = modelCard(MODEL_GROUP, { ...MODEL_DRAFT, [MODEL_KEY_FIELD]: '   ' })
        for (const html of [untouched, blank]) {
            const at = html.indexOf('清除密钥')
            const button = html.slice(html.lastIndexOf('<button', at), at)
            expect(button).not.toContain('disabled=""')
        }
    })

    it('says in one line why the button is off, so the typed key is not lost silently', () => {
        expect(typed).toContain('清除会把它一起丢掉')
        expect(untouched).not.toContain('清除会把它一起丢掉')
    })
})


describe('系统配置 · 手填地址这一条数据流：怎么起、怎么更、怎么回读、怎么回落', () => {
    const custom = MODEL_PRESETS.find((preset) => preset.id === 'custom-openai')!
    const openai = MODEL_PRESETS.find((preset) => preset.id === 'openai')!
    const anthropic = MODEL_PRESETS.find((preset) => preset.id === 'anthropic')!
    const typed = 'https://my-gw.example.com/v1'

    it('seeds no memory at all for a preset provider, empty baseUrl included', () => {
        // 挂载时厂商是预设：配置里那条地址不是运营手填的，记忆就该是「没有」，不是空串
        expect(seedCustomBaseUrl(openai, 'https://api.openai.com/v1')).toBeNull()
        // anthropic / google 的预设地址本身就是空串：空串更不该被当成一条可还的地址
        expect(seedCustomBaseUrl(anthropic, '')).toBeNull()
        expect(seedCustomBaseUrl(anthropic, 'https://whatever/v1')).toBeNull()
        // 厂商是自定义：配置里那条才是他的手填地址
        expect(seedCustomBaseUrl(custom, typed)).toBe(typed)
        // 空 / 纯空白等于没填
        expect(seedCustomBaseUrl(custom, '   ')).toBeNull()
    })

    it('remembers the typed endpoint only while the custom preset is selected', () => {
        expect(rememberCustomBaseUrl(true, typed, null)).toBe(typed)
        // 预设厂商下框是只读的：这一份记忆原样留着，不被预设地址顶掉
        expect(rememberCustomBaseUrl(false, openai.baseUrl, typed)).toBe(typed)
        // 填了又清空等于没记住：不留空串，免得下次「还回」把框清掉还说成是他的地址
        expect(rememberCustomBaseUrl(true, '  ', typed)).toBeNull()
    })

    it('keeps the memory across a preset detour instead of freezing it at mount', () => {
        // 挂载时就是自定义厂商：初值等于配置里那条地址
        let remembered = seedCustomBaseUrl(custom, 'https://old-gateway.example.com/v1')
        // 手填了新地址（框里的值变了，记忆跟着更新）
        remembered = rememberCustomBaseUrl(true, typed, remembered)
        // 切到预设：记忆原样保留
        remembered = rememberCustomBaseUrl(false, openai.baseUrl, remembered)
        // 切回自定义：还回来的就是刚填的那份，不是挂载时的旧值
        expect(remembered).toBe(typed)
        expect(providerSwitchPatch(custom, openai.id, remembered)).toEqual({
            TA_LLM_PROVIDER: custom.id,
            TA_BASE_URL: typed,
        })
    })

    it('clears the custom field when nothing was ever remembered, instead of showing another vendor address', () => {
        const draftAfterSwitch = { ...MODEL_DRAFT, TA_LLM_PROVIDER: openai.id, TA_BASE_URL: openai.baseUrl }
        const restored = { ...draftAfterSwitch, ...providerSwitchPatch(custom, openai.id, null) }
        expect(restored.TA_BASE_URL).toBe('')
        const html = modelCard(MODEL_GROUP, { ...restored, TA_LLM_PROVIDER: custom.id })
        const field = html.slice(html.indexOf('id="admin-model-base-url"'), html.indexOf('id="admin-model-base-url"') + 220)
        expect(field).not.toContain('disabled=""')
        expect(field).not.toContain('https://api.openai.com/v1')
        expect(field).toContain('value=""')
    })

    it('says so and stays read-only when the configured provider id is not in the preset table', () => {
        const unknownGroup: AdminConfigGroup = {
            ...MODEL_GROUP,
            items: MODEL_GROUP.items.map((item) =>
                item.key === 'TA_LLM_PROVIDER' ? { ...item, value: 'acme-llm' } : item
            ),
        }
        const html = modelCard(unknownGroup, { ...MODEL_DRAFT, TA_LLM_PROVIDER: 'acme-llm', TA_BASE_URL: typed })
        // 不静默回落到第一项：页面明说这个 id 不在预设表里
        expect(html).toContain('不在预设表里')
        expect(html).toContain('<option value="acme-llm" selected="">')
        expect(html).toContain('未知（不在预设表里）')
        // Base URL 按配置原值只读显示，不冒充 openai 的地址、也不放开手改
        const field = html.slice(html.indexOf('id="admin-model-base-url"'), html.indexOf('id="admin-model-base-url"') + 220)
        expect(field).toContain(`value="${typed}"`)
        expect(field).toContain('disabled=""')
        expect(field).not.toContain('https://api.openai.com/v1')
    })

    it('only two events move the memory: typing in the field, and the saved value coming back', () => {
        // 挂载时库里就是自定义厂商 + A
        const savedA = 'https://gateway-a.example.com/v1'
        let remembered = seedCustomBaseUrl(custom, savedA)
        expect(remembered).toBe(savedA)
        // 切到预设厂商：没有事件，记忆原样留着（旧写法在这里会把预设地址记成他的手填地址）
        expect(seedCustomBaseUrl(openai, openai.baseUrl)).toBeNull()
        // 切回自定义：还回来的就是他存的那份 A
        expect(providerSwitchPatch(custom, openai.id, remembered)).toEqual({ TA_LLM_PROVIDER: custom.id, TA_BASE_URL: savedA })
        // 手填 B：只有「打字」事件改它
        const typedB = 'https://gateway-b.example.com/v1'
        remembered = nextRememberedBaseUrl(remembered, { type: 'typed', editable: true, value: typedB })
        expect(remembered).toBe(typedB)
        // 保存成功后按库里生效值刷新：库里是 B，记忆还是 B（不是更早的 A）
        remembered = nextRememberedBaseUrl(remembered, { type: 'read-back', seed: seedCustomBaseUrl(custom, typedB) })
        expect(remembered).toBe(typedB)
        // 把「切到预设」这次保存下来：库里生效值是预设厂商，记忆跟着变成「没有可还的地址」
        remembered = nextRememberedBaseUrl(remembered, { type: 'read-back', seed: seedCustomBaseUrl(openai, openai.baseUrl) })
        expect(remembered).toBeNull()
    })

    it('wires the field and the read-back to that one transition, and nothing else', () => {
        const source = readFileSync(new URL('../../../src/pages/admin/SysConfig.tsx', import.meta.url), 'utf8')
        const card = source.slice(source.indexOf('export function ModelAccessCard('), source.indexOf('export type GroupCardProps'))
        expect(card).toContain("const patch = providerSwitchPatch(next, matched?.id ?? '', rememberedUrl)")
        expect(card).toContain('Object.entries(patch).forEach(([key, value]) => onDraft(key, value))')
        // 记忆初值只认当前厂商那一项；不在预设表时传 null，不许拿第一项顶上
        expect(card).toContain('useState<RememberedBaseUrl>(() => seedCustomBaseUrl(matched, rawBaseUrl))')
        // 旧写法：跟着草稿走 —— 切厂商的中途会把预设地址记成运营手填的地址
        expect(card).not.toContain('rememberCustomBaseUrl(baseUrlEditable, rawBaseUrl, prev)')
        expect(card).not.toContain('[baseUrlEditable, rawBaseUrl]')
        // ① 打字 ② 回读，两条都用同一个状态转移
        expect(card).toContain("nextRememberedBaseUrl(prev, { type: 'typed', editable: baseUrlEditable, value: event.target.value })")
        expect(card).toContain("nextRememberedBaseUrl(prev, { type: 'read-back', seed: savedSeed })")
        expect(card).toContain('}, [savedSeed])')
        // 记忆只在这两处写：卡片里没有第二处 setRememberedUrl
        expect(card.match(/setRememberedUrl\(/g) ?? []).toHaveLength(2)
        expect(source).not.toContain('customUrlRef')
        expect(source).not.toContain('customBaseUrlToRestore')
    })
})

describe('系统配置 · 配置里没有厂商值时按未配置显示', () => {
    /** 库里压根没有 TA_LLM_PROVIDER：接口回的 value 是空串，草稿里也是空串。 */
    const missingGroup: AdminConfigGroup = {
        ...MODEL_GROUP,
        items: MODEL_GROUP.items.map((item) =>
            item.key === 'TA_LLM_PROVIDER' || item.key === 'TA_BASE_URL' ? { ...item, value: '' } : item
        ),
    }
    const missingDraft = { ...MODEL_DRAFT, TA_LLM_PROVIDER: '', TA_BASE_URL: '' }
    const html = modelCard(missingGroup, missingDraft)
    const select = () => html.slice(html.indexOf('id="admin-model-provider"'), html.indexOf('</select>'))

    it('shows 未配置 instead of one of the nine presets', () => {
        // 空值那一项排在最前且被选中：页面停在「未配置」，不是任何一家预设
        expect(select()).toContain(`<option value="" selected="">${UNCONFIGURED_PROVIDER}</option>`)
        expect(html).toContain('配置里没有「模型厂商」这一项')
        expect(html).toContain(unknownProviderText(''))
        expect(unknownProviderText('')).toBe('未知（未配置）')
        // 不兜底成第一项：九项预设一个都没被选中
        for (const preset of MODEL_PRESETS) {
            expect(select()).not.toContain(`<option value="${preset.id}" selected`)
        }
    })

    it('keeps every field read-only at that state: no address is opened for typing', () => {
        const field = html.slice(html.indexOf('id="admin-model-base-url"'), html.indexOf('id="admin-model-base-url"') + 220)
        expect(field).toContain('disabled=""')
        // 框里也不冒充某一家的地址
        for (const preset of MODEL_PRESETS) {
            if (!preset.baseUrl) continue
            expect(field).not.toContain(`value="${preset.baseUrl}"`)
        }
    })

    it('leaves both fallbacks out of the page source', () => {
        const source = readFileSync(new URL('../../../src/pages/admin/SysConfig.tsx', import.meta.url), 'utf8')
        // 旧写法：缺值兜底成 table[0].id、选中表里没有的值时兜底成 table[0]
        expect(source).not.toContain('?? table[0].id')
        expect(source).not.toContain('|| table[0]\n')
        expect(source).toContain("String(draft.TA_LLM_PROVIDER ?? items.TA_LLM_PROVIDER?.value ?? '')")
        expect(source).toContain('const next = table.find((item) => item.id === event.target.value)')
        // 表里没有这个值就原地不动，不替运营换厂商
        expect(source).toContain('if (!next) return')
    })
})

describe('系统配置 · 厂商 id 不在预设表里，不许被顶成第一项', () => {
    const custom = MODEL_PRESETS.find((preset) => preset.id === 'custom-openai')!
    const typed = 'https://other-gw.example.com/v1'
    // 表里第一项可编辑：这正是「matched 为 null 就退回 table[0]」会改变结果的那种表
    const editableFirst = [custom, ...MODEL_PRESETS.filter((preset) => preset.id !== custom.id)]
    const unknownGroup: AdminConfigGroup = {
        ...MODEL_GROUP,
        items: MODEL_GROUP.items.map((item) =>
            item.key === 'TA_LLM_PROVIDER' ? { ...item, value: 'acme-llm' } : item
        ),
    }
    const html = renderToStaticMarkup(
        <ModelAccessCard
            group={unknownGroup}
            draft={{ ...MODEL_DRAFT, TA_LLM_PROVIDER: 'acme-llm', TA_BASE_URL: typed }}
            onDraft={() => undefined}
            onReload={() => undefined}
            presets={editableFirst}
        />
    )

    it('treats an unknown vendor id as no preset at all, so no address can be handed back', () => {
        // 不在预设表里就没有那个厂商的预设可依：记忆初值必须是「没有」，不是第一项的地址
        expect(seedCustomBaseUrl(null, typed)).toBeNull()
        // 退回 table[0] 的旧写法下，这里会拿到 typed，把库里的地址冒充成运营手填的网关
        expect(providerSwitchPatch(custom, 'acme-llm', seedCustomBaseUrl(null, typed))).toEqual({
            TA_LLM_PROVIDER: custom.id,
            TA_BASE_URL: '',
        })
    })

    it('shows the stored vendor id and the stored address, read-only, instead of the first preset', () => {
        expect(html).toContain('<option value="acme-llm" selected="">')
        expect(html).toContain('不在预设表里')
        expect(html).toContain('未知（不在预设表里）')
        const field = html.slice(html.indexOf('id="admin-model-base-url"'), html.indexOf('id="admin-model-base-url"') + 220)
        expect(field).toContain(`value="${typed}"`)
        expect(field).toContain('disabled=""')
        // 第一项是自定义厂商也照样不被顶上来：下拉里排在前面的是库里那个原始 id
        const select = html.slice(html.indexOf('id="admin-model-provider"'), html.indexOf('</select>'))
        expect(select.indexOf('<option value="acme-llm"')).toBeGreaterThan(-1)
        expect(select.indexOf('<option value="acme-llm"')).toBeLessThan(select.indexOf(`<option value="${custom.id}"`))
    })
})

describe('佣金规则 · 挂载只读一次，重渲染不重读', () => {
    type El = { type: unknown; props: Record<string, unknown> }

    const isEl = (value: unknown): value is El =>
        typeof value === 'object' && value !== null && '$$typeof' in value && 'props' in value

    function textOf(node: unknown): string {
        if (typeof node === 'string') return node
        if (typeof node === 'number') return String(node)
        if (Array.isArray(node)) return node.map(textOf).join('')
        return isEl(node) ? textOf(node.props.children) : ''
    }

    function collect(node: unknown, out: El[] = []): El[] {
        if (Array.isArray(node)) {
            node.forEach((item) => collect(item, out))
            return out
        }
        if (!isEl(node)) return out
        out.push(node)
        Object.values(node.props).forEach((value) => collect(value, out))
        return out
    }

    const nodes = () => collect(RENDER.tree())

    async function settle() {
        for (let turn = 0; turn < 40; turn += 1) {
            await Promise.resolve()
            if (RENDER.dirty()) RENDER.round()
        }
    }

    /** 只挂这一页的内容：子树里的容器与展示件只是元素，不跟着执行，读数只落在本页的两次请求上。 */
    async function mountPage() {
        RENDER.mount(CommissionRulesContent as unknown as () => unknown)
        RENDER.round()
        await settle()
    }

    function clickByText(label: string) {
        const found = nodes().filter((el) => el.type === 'button' && textOf(el.props.children).includes(label))
        expect(found, `页面上找不到「${label}」按钮`).toHaveLength(1)
        ;(found[0].props.onClick as () => void)()
        RENDER.round()
    }

    /** 按整字精确取一个按钮：「保存」与「保存档位」按包含关系会撞在一起。 */
    function clickButton(label: string) {
        const found = nodes().filter((el) => el.type === 'button' && textOf(el.props.children).trim() === label)
        expect(found, `页面上找不到「${label}」按钮`).toHaveLength(1)
        return found[0]
    }

    /** 点一次并重渲染；同一帧里要连点的用例自己拿 clickButton 的返回值调用两次。 */
    function clickExact(label: string) {
        ;(clickButton(label).props.onClick as () => void)()
        RENDER.round()
    }

    /** 页面挂的是 SettingsCard 元素：子组件不跟着执行，开关从它收到的 props 上点。 */
    function settingsCard() {
        const found = nodes().filter((el) => el.type === SettingsCard)
        expect(found, '页面上找不到结算设置卡').toHaveLength(1)
        return found[0]
    }

    function clickSwitch() {
        const toggle = settingsCard().props.onToggle
        expect(typeof toggle, '读到值后开关必须能切换').toBe('function')
        ;(toggle as () => void)()
        RENDER.round()
    }

    /** 页面上的危险告警条：开关的读 / 写失败都只走这一条。 */
    function dangerNotices() {
        return nodes().filter((el) => el.type === Notice && el.props.tone === 'danger')
    }

    /** 整页文字：断言「某个原文一个字都没上屏」时比逐个元素翻更可靠。 */
    function pageText() {
        return textOf(RENDER.tree())
    }

    /** 手动控制落点的 promise：用例自己决定每一次 configGroup 什么时候回来。 */
    function deferred<T>() {
        let resolve!: (value: T) => void
        let reject!: (reason?: unknown) => void
        const promise = new Promise<T>((go, bad) => {
            resolve = go
            reject = bad
        })
        return { promise, resolve, reject }
    }

    const RULES = {
        tiers: [
            { tier: 1, min_invitee: 0, max_invitee: 0, ratio_bp: 0, ratio_percent: '0.00' },
            { tier: 2, min_invitee: 1, max_invitee: 9, ratio_bp: 2000, ratio_percent: '20.00' },
        ],
        unlock_days: 7,
        updated_at: '2026-11-07 21:00',
        updated_by: 'ops@example.com',
        settings: {
            unlock_days: 7,
            trial_counted: false,
            refund_revokes: true,
            settle_batch: '每日 03:00',
            min_withdraw_cents: 10000,
            max_withdraw_cents: 500000,
            large_threshold_cents: 100000,
        },
        viewer: { email: 'ops@example.com' },
    }

    const SWITCH_GROUP_PAYLOAD = {
        group: { key: SWITCH_GROUP, title: '功能开关', items: [{ key: TIERS_SWITCH_KEY, value: 'true' }] },
        viewer: { email: 'ops@example.com' },
    }

    function stubReads() {
        return {
            rules: vi.spyOn(adminApi, 'commissionRules').mockResolvedValue(RULES),
            group: vi.spyOn(adminApi, 'configGroup').mockResolvedValue(SWITCH_GROUP_PAYLOAD as never),
        }
    }

    beforeEach(() => {
        RENDER.reset()
        vi.spyOn(console, 'error').mockImplementation(() => {})
    })

    afterEach(() => {
        RENDER.reset()
        vi.restoreAllMocks()
    })

    it('挂载 effect 的依赖写实了：两个 loader 都是 memo 化的一份实现，靠 memo 而不是抑制指令', () => {
        const source = readFileSync(new URL('../../../src/pages/admin/CommissionRules.tsx', import.meta.url), 'utf8')
        // ① 两个 loader 都是 useCallback 收口的那一份，没有并存的第二份实现
        expect(source).toContain('const loadRules = useCallback(')
        expect(source).toContain('const readSwitch = useCallback(')
        expect(source).not.toContain('function loadRules(')
        expect(source).not.toContain('function readSwitch(')
        expect(source.match(/\.commissionRules\(/g) ?? [], '读规则只留一个入口').toHaveLength(1)
        // ② 挂载 effect 的依赖数组就是这两个 memo 化后的函数
        expect(source).toContain('}, [loadRules, readSwitch])')
        // ③ 依赖问题从根上收掉，不是按掉：文件里没有抑制指令
        expect(source).not.toContain('eslint-disable')
    })

    it('挂载一次只读一次：规则与开关各读一次', async () => {
        const { rules, group } = stubReads()

        await mountPage()

        expect(rules).toHaveBeenCalledTimes(1)
        expect(group).toHaveBeenCalledTimes(1)
        // 开关只读开关那一个分组，不拉整个配置中心
        expect(group).toHaveBeenCalledWith(SWITCH_GROUP)
    })

    it('重渲染不重读：再画一遍，两个读数都不动', async () => {
        const { rules, group } = stubReads()
        await mountPage()

        // 纯重渲染：依赖是 useCallback 收口后的稳定引用，effect 不该再跑一次
        RENDER.round()
        await settle()
        expect(rules).toHaveBeenCalledTimes(1)
        expect(group).toHaveBeenCalledTimes(1)

        // 带状态变化的重渲染（重置为默认会改 drafts）：读数还是 1
        clickByText('重置为默认')
        await settle()
        expect(rules).toHaveBeenCalledTimes(1)
        expect(group).toHaveBeenCalledTimes(1)
    })

    it('错误态重试只重读失败的那一项：onRetry 只调 loadRules', async () => {
        const rules = vi.spyOn(adminApi, 'commissionRules').mockRejectedValue(new Error('接口 502'))
        const group = vi.spyOn(adminApi, 'configGroup').mockResolvedValue(SWITCH_GROUP_PAYLOAD as never)
        await mountPage()
        expect(rules).toHaveBeenCalledTimes(1)

        // 规则读失败就进错误态，重试按钮的 onRetry 指向 retryRules
        const failure = nodes().filter((el) => el.type === ErrorState)
        expect(failure, '规则读失败没有渲染错误态').toHaveLength(1)
        expect(failure[0].props.message).toBe('接口 502')

        rules.mockResolvedValue(RULES)
        ;(failure[0].props.onRetry as () => void)()
        RENDER.round()
        await settle()

        expect(rules).toHaveBeenCalledTimes(2)
        expect(group, '重试不该连带重读开关').toHaveBeenCalledTimes(1)
        // 重读成功就离开错误态
        expect(nodes().filter((el) => el.type === ErrorState)).toHaveLength(0)
    })

    it('readSwitch 失败仍可被调用方感知：那条告警照旧上屏', async () => {
        vi.spyOn(adminApi, 'commissionRules').mockResolvedValue(RULES)
        vi.spyOn(adminApi, 'configGroup').mockRejectedValue(new Error('开关接口 502'))

        await mountPage()

        // 回读失败不吞成「读成功」：页面级告警条拿到的是接口原文
        const notice = nodes().filter((el) => el.type === Notice && el.props.tone === 'danger')
        expect(notice).toHaveLength(1)
        expect(textOf(notice[0].props.children)).toContain('开关接口 502')
        // 规则本身读到了：错误态不该出现
        expect(nodes().filter((el) => el.type === ErrorState)).toHaveLength(0)
    })

    describe('开关读失败后运营能自助重试（不刷新整页）', () => {
        it('告警条里出现重试入口，点它只发一次 configGroup，不碰规则', async () => {
            const rules = vi.spyOn(adminApi, 'commissionRules').mockResolvedValue(RULES)
            const group = vi
                .spyOn(adminApi, 'configGroup')
                .mockRejectedValueOnce(new Error('开关接口 502'))
                .mockResolvedValue(SWITCH_GROUP_PAYLOAD as never)

            await mountPage()
            expect(group).toHaveBeenCalledTimes(1)
            expect(dangerNotices(), '读失败没有上屏').toHaveLength(1)

            clickExact('重试读取开关')
            await settle()

            // 只重读开关那一个键
            expect(group).toHaveBeenCalledTimes(2)
            expect(group).toHaveBeenLastCalledWith(SWITCH_GROUP)
            // 规则一次都不重读：两条读取各重试各的
            expect(rules, '重试开关不该连带重读规则').toHaveBeenCalledTimes(1)
            // 读回来了：告警条与入口一起收掉，开关按接口返回的值显示
            expect(dangerNotices()).toHaveLength(0)
            expect(nodes().filter((el) => el.type === 'button' && textOf(el.props.children).includes('重试读取开关'))).toHaveLength(0)
            expect(settingsCard().props.tiersEnabled).toBe(true)
        })

        it('重试期间连点两次只发一次请求', async () => {
            vi.spyOn(adminApi, 'commissionRules').mockResolvedValue(RULES)
            const group = vi.spyOn(adminApi, 'configGroup').mockRejectedValueOnce(new Error('开关接口 502'))
            await mountPage()
            expect(group).toHaveBeenCalledTimes(1)

            // 第一次重试先挂着不回来；同一帧里再点一次，忙态判据（同步锁）必须挡住它
            const slow = deferred<typeof SWITCH_GROUP_PAYLOAD>()
            group.mockImplementationOnce(() => slow.promise as never)
            const retry = clickButton('重试读取开关')
            ;(retry.props.onClick as () => void)()
            ;(retry.props.onClick as () => void)()
            await settle()
            expect(group, '连点两次只准发一次').toHaveBeenCalledTimes(2)

            slow.resolve(SWITCH_GROUP_PAYLOAD)
            await settle()
            expect(dangerNotices()).toHaveLength(0)
        })
    })

    describe('过期读的拒绝就地收掉', () => {
        it('后发起的那次读已经把开关读回来时，先前那次失败不再污染调用方', async () => {
            vi.spyOn(adminApi, 'commissionRules').mockResolvedValue(RULES)
            vi.spyOn(adminApi, 'saveCommissionRules').mockResolvedValue({ ok: true, message: '规则已保存', rules: RULES } as never)
            vi.spyOn(adminApi, 'saveConfigGroup').mockResolvedValue({ ok: true, message: '开关已保存' } as never)
            const queue: Array<ReturnType<typeof deferred<typeof SWITCH_GROUP_PAYLOAD>>> = []
            const group = vi.spyOn(adminApi, 'configGroup').mockImplementation(() => {
                const slot = deferred<typeof SWITCH_GROUP_PAYLOAD>()
                queue.push(slot)
                return slot.promise as never
            })

            await mountPage()
            expect(group).toHaveBeenCalledTimes(1)
            queue[0].resolve(SWITCH_GROUP_PAYLOAD)
            await settle()
            expect(settingsCard().props.tiersEnabled, '挂载那次读没有落到页面上').toBe(true)

            // 同一帧里连发两次读：慢读先发起（规则保存成功后的回读），快读后发起（切换开关后的回读）
            clickButton('保存').props.onClick?.()
            clickSwitch()
            await settle()
            expect(queue, '慢读没有发出去').toHaveLength(2)

            // 慢读这时才失败：它已经过期（后发起的那次拿到了号），调用方不该收到这条拒绝
            queue[1].reject(new Error('开关接口 502'))
            await settle()
            expect(pageText()).not.toContain('回读失败')
            expect(pageText()).not.toContain('开关接口 502')
            expect(dangerNotices(), '过期读的失败被当成了当前真相').toHaveLength(0)

            // 快读照旧写回页面：它才是当前真相
            expect(queue, '后发起的那次读没有接着跑').toHaveLength(3)
            queue[2].resolve(SWITCH_GROUP_PAYLOAD)
            await settle()
            expect(settingsCard().props.tiersEnabled).toBe(true)
            expect(dangerNotices()).toHaveLength(0)
        })

        it('没有后发起的读接手时，失败照样抛给调用方', async () => {
            vi.spyOn(adminApi, 'commissionRules').mockResolvedValue(RULES)
            vi.spyOn(adminApi, 'saveConfigGroup').mockResolvedValue({ ok: true, message: '开关已保存' } as never)
            const group = vi
                .spyOn(adminApi, 'configGroup')
                .mockResolvedValueOnce(SWITCH_GROUP_PAYLOAD as never)
                .mockRejectedValueOnce(new Error('开关接口 502'))

            await mountPage()
            expect(group).toHaveBeenCalledTimes(1)

            // 唯一在飞的那一次读失败：调用方必须收到拒绝
            clickSwitch()
            await settle()

            expect(group).toHaveBeenCalledTimes(2)
            const notice = dangerNotices()
            expect(notice, '读回失败没有上屏').toHaveLength(1)
            expect(textOf(notice[0].props.children)).toContain('回读失败')
            expect(textOf(notice[0].props.children)).toContain('开关接口 502')
            // 写成功只补一句「没读回来」，不许冒充保存失败
            expect(pageText()).not.toContain('开关保存失败')
        })
    })
})

describe('邀请关系页 · 绑定时间筛选已移除（条7）', () => {
    it('筛选栏只剩推广人与被推广人，页面不再渲染绑定时间范围', () => {
        const html = render(<AdminInvites />)
        expect(html).toContain('推广人（邮箱）')
        expect(html).toContain('被推广人（邮箱）')
        expect(html).not.toContain('绑定时间范围')
    })
})
