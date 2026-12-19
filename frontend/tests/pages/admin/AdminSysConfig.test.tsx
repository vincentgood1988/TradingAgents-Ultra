import { readFileSync } from 'node:fs'

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { renderToStaticMarkup } from 'react-dom/server'
import { MemoryRouter } from 'react-router-dom'

import type { AdminConfigCenter, AdminConfigGroup, AdminConfigItem } from '@/services/adminApi'
import { adminApi, adminPath } from '@/services/adminApi'
import { stubAdminStorage } from '../../test/adminStorageStub'

import { FormDialog } from '@/pages/admin/adminFrames'
import { ErrorState } from '@/pages/admin/adminUi'
import AdminSysConfig, {
    BrokerCard,
    FinancePanels,
    GROUP_NAV,
    GroupCard,
    SECTION_NAV,
    configNav,
    MACRO_LEGACY_KEYS,
    HIDDEN_LEGACY_CHAIN_KEYS,
    orderedSectionGroups,
    CHAIN_KEYS,
    ChainSelectField,
    ConfigField,
    DataChainCard,
    MultiSelectField,
    ModelAccessCard,
    NotifyChannelsCard,
    appendChainName,
    formatChainNames,
    moveChainName,
    parseChainNames,
    removeChainName,
    SESSION_BLOCK_HINT,
    TRADE_MODE_LABELS,
    SwitchRow,
    brokerSwitchPatch,
    collectChanges,
    isConfigSection,
    seedDraft,
    type GroupCardProps,
} from '@/pages/admin/SysConfig'
import AdminChannels from '@/pages/admin/Channels'
import { CommissionRulesContent } from '@/pages/admin/CommissionRules'
import { PlansContent } from '@/pages/admin/Plans'
import SessionWindowField, {
    SESSION_PRESETS,
    addWindow,
    commitWindows,
    formatSessionText,
    moveWindow,
    parseSessionText,
    readClock,
    removeWindow,
    replaceWindow,
    sessionWindowProblem,
    writeClock,
} from '@/components/admin/SessionWindowField'
import { createRenderHarness } from '../../test/renderHarness'

/**
 * 受控 hooks：本包没有 jsdom，时段组件的交互与页面级的禁用态靠它在 node 里真的挂起来跑
 * （见 tests/test/renderHarness.ts）。静态渲染的用例也走这一套：游标只增不减，每次渲染都占新槽位。
 * 转发函数在调用时才取 RENDER —— mock 工厂在 import 阶段就会跑，那时 RENDER 还没赋值。
 */
const RENDER = createRenderHarness()

vi.mock('react', async (importOriginal) => {
    const actual = await importOriginal<typeof import('react')>()
    return {
        ...actual,
        useState: (initial: unknown) => RENDER.hooks.useState(initial),
        useRef: (initial: unknown) => RENDER.hooks.useRef(initial),
        useMemo: (factory: () => unknown, deps: unknown[]) => RENDER.hooks.useMemo(factory, deps),
        useCallback: (fn: unknown, deps: unknown[]) => RENDER.hooks.useCallback(fn, deps),
        useEffect: (run: () => void | (() => void), deps?: unknown[]) => RENDER.hooks.useEffect(run, deps),
    }
})

function render(ui: JSX.Element) {
    return renderToStaticMarkup(<MemoryRouter>{ui}</MemoryRouter>)
}

function item(overrides: Partial<AdminConfigItem> & { key: string; label: string }): AdminConfigItem {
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

/**
 * 后端券商枚举：键与默认目录都从 ``fusion/trading/broker.py`` 的 ``BROKERS`` 声明里读。
 * 前端不另抄一份券商名单——抄出来的那份一旦落后，页面就会给出后端不认的选项。
 */
function backendBrokerEnum(): { keys: string[]; defaultBaseUrl: string } {
    const src = readFileSync(new URL('../../../../fusion/trading/broker.py', import.meta.url), 'utf8')
    const block = /BROKERS: Dict\[str, Dict\[str, str\]\] = \{([\s\S]*?)\n\}/.exec(src)
    if (!block) throw new Error('broker.py 里找不到 BROKERS 声明')
    const keys = [...block[1].matchAll(/^ {4}"([a-z0-9_]+)":/gm)].map((found) => found[1])
    if (!keys.length) throw new Error('BROKERS 里一个券商都没读出来')
    const defaultBaseUrl = /^ {8}"base_url": "([^"]*)"/m.exec(block[1])?.[1] ?? ''
    return { keys, defaultBaseUrl }
}

const BROKER_ENUM = backendBrokerEnum()

const BROKER: AdminConfigGroup = {
    key: 'broker',
    label: '券商通道',
    hint: '实盘走哪家券商 · 客户端数据目录',
    kind: 'business',
    items: [
        item({
            key: 'BROKER_NAME',
            label: '券商',
            type: 'select',
            value: BROKER_ENUM.keys[0],
            default: BROKER_ENUM.keys[0],
            options: BROKER_ENUM.keys.map((key) => ({ value: key, label: key })),
        }),
        item({
            key: 'BROKER_BASE_URL',
            label: '客户端数据目录',
            value: BROKER_ENUM.defaultBaseUrl,
            default: BROKER_ENUM.defaultBaseUrl,
        }),
    ],
}

const SWITCHES: AdminConfigGroup = {
    key: 'switches',
    label: '功能开关',
    hint: '运营层总闸 · 出厂默认开启，自动执行出厂关闭',
    kind: 'switches',
    items: [
        item({ key: 'FUSION_ENABLE_PICKER', label: '选股中心', type: 'boolean', value: 'true' }),
        item({ key: 'FUSION_ENABLE_TRADING', label: '实盘交易', type: 'boolean', value: 'true' }),
        item({ key: 'FUSION_AUTO_EXECUTE', label: '自动执行', type: 'boolean', value: 'false', pending: true }),
    ],
}

const DATASOURCE: AdminConfigGroup = {
    key: 'datasource',
    label: '数据源凭据与参数',
    hint: '多源冗余 · 失败自动降级',
    kind: 'credentials',
    items: [
        item({ key: 'FUSION_TUSHARE_TOKEN', label: '行情主源凭据（Tushare）', type: 'password', secret: true, value: '••••••••', configured: true }),
        item({ key: 'FUSION_TDX_ENDPOINT', label: '本地行情加速端点（TDX）', value: 'http://127.0.0.1:7709' }),
        item({ key: 'FUSION_FETCH_TIMEOUT_SEC', label: '单源请求超时（秒）', type: 'integer', value: 15, min: 3, max: 60 }),
        item({ key: 'FUSION_MARKET_ARBR_SYMBOL', label: 'ARBR 标的', value: '510300' }),
        item({ key: 'FUSION_MARKET_INDEX_SYMBOL', label: '大盘指数代码', value: '000001' }),
        item({ key: 'FUSION_SENTIMENT_FLOW_WEIGHT', label: '情绪因子 · 流量规模（%）', type: 'integer', value: 40, min: 0, max: 100 }),
        item({ key: 'FUSION_SENTIMENT_PLATFORM_WEIGHT', label: '情绪因子 · 财经活跃度（%）', type: 'integer', value: 30, min: 0, max: 100 }),
        item({ key: 'FUSION_SENTIMENT_KEYWORD_WEIGHT', label: '情绪因子 · 关键词（%）', type: 'integer', value: 30, min: 0, max: 100 }),
    ],
}

const NOTIFY: AdminConfigGroup = {
    key: 'notify',
    label: '通知通道与告警策略',
    hint: '按告警等级分发',
    kind: 'notify',
    items: [
        // 旧版多选名单只留读兼容：卡片不渲染它，写入只看下面五个逐通道开关。
        item({
            key: 'FUSION_NOTIFY_CHANNELS',
            label: '启用通道',
            type: 'multiselect',
            value: 'sms',
            options: [
                { value: 'email', label: 'email' },
                { value: 'wecom', label: 'wecom' },
                { value: 'dingtalk', label: 'dingtalk' },
                { value: 'feishu', label: 'feishu' },
            ],
        }),
        item({ key: 'FUSION_NOTIFY_EMAIL_ENABLED', label: '邮件推送', type: 'boolean', value: 'false' }),
        item({ key: 'MAIL_HOST', label: 'SMTP 服务器', value: 'smtp.qq.com', aliases: ['MAIL_HOST', 'MAIL_SERVER', 'SMTP_HOST'] }),
        item({ key: 'MAIL_PORT', label: '端口', type: 'integer', value: '465', min: 1, max: 65535 }),
        item({
            key: 'MAIL_SSL',
            label: '加密方式',
            type: 'select',
            value: 'SSL',
            options: [
                { value: 'SSL', label: 'SSL' },
                { value: 'STARTTLS', label: 'STARTTLS' },
                { value: '不加密', label: '不加密' },
            ],
        }),
        item({ key: 'MAIL_FROM', label: '发件邮箱', value: 'noreply@petiqlab.com' }),
        item({ key: 'MAIL_USER', label: '登录账号', value: 'noreply@petiqlab.com' }),
        item({ key: 'MAIL_PASS', label: '登录口令', type: 'password', secret: true, value: '••••••••', configured: true }),
        item({ key: 'FUSION_NOTIFY_WECOM_ENABLED', label: '企业微信推送', type: 'boolean', value: 'false' }),
        item({ key: 'FUSION_NOTIFY_WECOM_WEBHOOK', label: '企业微信 Webhook', type: 'password', secret: true, value: '••••••••', configured: true }),
        item({ key: 'FUSION_NOTIFY_DINGTALK_ENABLED', label: '钉钉机器人', type: 'boolean', value: 'false' }),
        item({ key: 'FUSION_DINGTALK_WEBHOOK', label: '钉钉机器人 Webhook', type: 'password', secret: true, value: '••••••••', configured: true }),
        item({ key: 'FUSION_DINGTALK_KEYWORD', label: '钉钉安全关键词', value: 'alert' }),
        item({ key: 'FUSION_NOTIFY_FEISHU_ENABLED', label: '飞书机器人', type: 'boolean', value: 'false' }),
        item({ key: 'FUSION_FEISHU_WEBHOOK', label: '飞书机器人 Webhook', type: 'password', secret: true, value: '••••••••', configured: true }),
        // 当前开启的是短信：右栏只应渲染这六项参数，另外三路参数不得同时上屏。
        item({ key: 'FUSION_NOTIFY_SMS_ENABLED', label: '短信', type: 'boolean', value: 'true' }),
        item({
            key: 'SMS_PROVIDER',
            label: '服务商',
            type: 'select',
            value: '阿里云',
            options: [{ value: '阿里云', label: '阿里云' }],
            unavailable: true,
            unavailable_reason: '后端尚未接入短信通道',
        }),
        item({ key: 'SMS_ACCESS_KEY_ID', label: 'AccessKey ID', type: 'password', secret: true, value: '••••••••', configured: false, unavailable: true }),
        item({ key: 'SMS_ACCESS_KEY_SECRET', label: 'AccessKey Secret', type: 'password', secret: true, value: '••••••••', configured: false, unavailable: true }),
        item({ key: 'SMS_SIGN_NAME', label: '短信签名', unavailable: true }),
        item({ key: 'SMS_TEMPLATE_CODE', label: '验证码模板 ID', unavailable: true }),
        item({ key: 'SMS_TEMPLATE_ALERT', label: '告警模板 ID', unavailable: true }),
        item({ key: 'FUSION_NOTIFY_TIMEOUT_SEC', label: '推送超时（秒）', type: 'integer', value: 10, min: 1, max: 120 }),
    ],
}

const DRAFT = seedDraft([BROKER, SWITCHES, DATASOURCE, NOTIFY])
function card(group: AdminConfigGroup) {
    return renderToStaticMarkup(
        <GroupCard
            group={group}
            draft={DRAFT}
            editing={{}}
            onDraft={() => undefined}
            onEdit={() => undefined}
            onToggle={() => undefined}
            onReveal={() => undefined}
            revealable={false}
        />
    )
}

const pageHtml = render(<AdminSysConfig />)
const brokerHtml = card(BROKER)
const switchHtml = card(SWITCHES)
const notifyHtml = card(NOTIFY)

describe('系统配置页', () => {
    it('renders the settings shell and every group entry', () => {
        for (const className of [
            'layout-main main-admin',
            'page-head',
            'page-head-row',
            'admin-settings',
            'admin-settings-nav',
            'admin-settings-item',
            'admin-settings-item active',
            'stack',
        ]) {
            expect(pageHtml).toContain(className)
        }
        for (const section of SECTION_NAV) {
            expect(pageHtml).toContain(section.label)
        }
        // 接口失败时的静态兜底目录里必须有 quota（业务参数下的「免费期配额」子卡）。
        expect(GROUP_NAV.some((group) => group.key === 'quota')).toBe(true)
        expect(GROUP_NAV.find((group) => group.key === 'quota')?.section).toBe('business_params')
        expect(pageHtml).toContain('运营配置中心 · 双层功能开关')
        expect(pageHtml).toContain('保存后 30 秒内下发到所有节点')
    })

    it('broker group keeps only the broker card; SMTP six items live in the notify card', () => {
        for (const label of ['券商', '客户端数据目录']) {
            expect(brokerHtml).toContain(label)
        }
        // 券商组只剩券商一张卡：邮箱六项整块并入通知分组的邮件通道，不再单独占一张卡。
        expect(brokerHtml).toContain('券商通道')
        expect((brokerHtml.match(/card-head/g) ?? []).length).toBe(1)
        for (const label of ['SMTP 服务器', '端口', '加密方式', '发件邮箱', '登录账号', '登录口令']) {
            expect(brokerHtml).not.toContain(label)
        }
        for (const label of ['服务商', 'AccessKey ID', 'AccessKey Secret', '短信签名', '验证码模板 ID', '告警模板 ID']) {
            expect(brokerHtml).not.toContain(label)
        }
        for (const className of ['card', 'card-head', 'card-title', 'icon-chip chip-amber', 'grid-2', 'field-label']) {
            expect(brokerHtml).toContain(className)
        }

        // 短信是当前开启通道时，六项参数只渲染在通道卡右栏；其它四路参数（含邮件六项）不得同时上屏。
        for (const label of ['服务商', 'AccessKey ID', 'AccessKey Secret', '短信签名', '验证码模板 ID', '告警模板 ID']) {
            expect(notifyHtml).toContain(label)
        }
        expect(notifyHtml).toContain('短信参数')
        for (const label of ['企业微信 Webhook', '钉钉机器人 Webhook', '飞书机器人 Webhook', '钉钉安全关键词', 'SMTP 服务器', '加密方式', '发件邮箱', '登录账号', '登录口令']) {
            expect(notifyHtml).not.toContain(label)
        }
        // 收件人整块 UI 已删：通道卡上不再出现「收件人」。
        expect(notifyHtml).not.toContain('收件人')
        expect(notifyHtml).toContain('未接入')

        // 单开互斥：打开企业微信即把短信关掉，同一份草稿里五路只留一路开着。
        RENDER.reset()
        const holder = { draft: { ...seedDraft([NOTIFY]), FUSION_NOTIFY_SMS_ENABLED: 'true' } }
        const write = (key: string, value: string) => {
            holder.draft = { ...holder.draft, [key]: value }
        }
        RENDER.mount(() => NotifyChannelsCard({
            group: NOTIFY,
            fields: {
                draft: holder.draft,
                editing: {},
                onDraft: write,
                onEdit: () => undefined,
                onReveal: () => undefined,
                revealable: false,
            },
        }))
        RENDER.round()
        // 挂载树里给的是元素：函数组件要逐层执行出来，才看得到 SwitchRow 里的宿主 span。
        const collect = (node: unknown, out: El[] = []): El[] => {
            if (Array.isArray(node)) {
                node.forEach((one) => collect(one, out))
                return out
            }
            if (!isEl(node)) return out
            if (typeof node.type === 'function') {
                collect((node.type as (props: Record<string, unknown>) => unknown)(node.props), out)
                return out
            }
            out.push(node)
            Object.values(node.props).forEach((value) => collect(value, out))
            return out
        }
        const switches = collect(RENDER.tree()).filter(
            (el) => el.type === 'span' && el.props.role === 'switch'
        )
        expect(switches.map((el) => String(el.props['aria-label']))).toEqual([
            '邮件推送开关',
            '企业微信推送开关',
            '钉钉机器人开关',
            '飞书机器人开关',
            '短信开关',
        ])
        const wecom = switches.find((el) => el.props['aria-label'] === '企业微信推送开关')!
        ;(wecom.props.onClick as () => void)()
        RENDER.round()
        expect(holder.draft.FUSION_NOTIFY_WECOM_ENABLED).toBe('true')
        expect(holder.draft.FUSION_NOTIFY_EMAIL_ENABLED).toBe('false')
        expect(holder.draft.FUSION_NOTIFY_DINGTALK_ENABLED).toBe('false')
        expect(holder.draft.FUSION_NOTIFY_FEISHU_ENABLED).toBe('false')
        expect(holder.draft.FUSION_NOTIFY_SMS_ENABLED).toBe('false')
        RENDER.reset()
    })

    it('proxy group renders the switch first, then address / key / interval', () => {
        const proxy: AdminConfigGroup = {
            key: 'proxy',
            label: '代理IP配置',
            hint: '东财 / 问财降级时防封 · 关闭即直连',
            kind: 'credentials',
            items: [
                item({ key: 'PROXY_ENABLED', label: '启用代理IP', type: 'boolean', value: 'false' }),
                item({ key: 'PROXY_API_URL', label: '代理服务拉取地址', value: '' }),
                item({ key: 'PROXY_API_KEY', label: '代理服务密钥', type: 'password', secret: true, value: '••••••••' }),
                item({ key: 'PROXY_FETCH_INTERVAL', label: '代理拉取间隔（秒）', value: '300' }),
            ],
        }
        const html = card(proxy)
        expect(html).toContain('代理IP配置')
        expect(html).toContain('东财 / 问财降级时防封 · 关闭即直连')
        for (const label of ['启用代理IP', '代理服务拉取地址', '代理服务密钥', '代理拉取间隔（秒）']) {
            expect(html).toContain(label)
        }
        expect(html.indexOf('启用代理IP')).toBeLessThan(html.indexOf('代理服务拉取地址'))
    })

    it('quota group carries the readonly capabilities list after the five quota items', () => {
        const quota: AdminConfigGroup = {
            key: 'quota',
            label: '免费期配额',
            hint: '注册后 N 天内按日限额 · 配自有 Key 不受限',
            kind: 'quota',
            items: [
                item({ key: 'FUSION_FREE_TRIAL_DAYS', label: '免费期天数', type: 'integer', value: 7 }),
                item({ key: 'FUSION_FREE_ANALYSIS_HOURLY', label: '智能分析每小时次数', type: 'integer', value: 1 }),
                item({ key: 'FUSION_FREE_PICKER_HOURLY', label: '智能选股每小时次数', type: 'integer', value: 1 }),
                item({ key: 'FUSION_FREE_ANALYSIS_DAILY', label: '智能分析每日次数', type: 'integer', value: 5 }),
                item({ key: 'FUSION_FREE_PICKER_DAILY', label: '智能选股每日次数', type: 'integer', value: 5 }),
                item({ key: 'READONLY_DISABLED_CAPABILITIES', label: '订阅到期禁用清单', value: 'dashboard' }),
            ],
        }
        const html = card(quota)
        expect(html).toContain('免费期配额')
        expect(html).toContain('订阅到期禁用清单')
        expect(html.indexOf('智能选股每日次数')).toBeLessThan(html.indexOf('订阅到期禁用清单'))
        expect(html).not.toContain('订阅与配额边界')
        expect(html).not.toContain('券商')
    })

    it('邮件参数严格跟随「邮件推送」开关：关着不渲染，打开才出现六项', () => {
        const renderNotify = (group: AdminConfigGroup) =>
            renderToStaticMarkup(
                <GroupCard
                    group={group}
                    draft={seedDraft([group])}
                    editing={{}}
                    onDraft={() => undefined}
                    onEdit={() => undefined}
                    onToggle={() => undefined}
                    onReveal={() => undefined}
                    revealable={false}
                />
            )
        const withSwitch = (on: boolean): AdminConfigGroup => ({
            ...NOTIFY,
            items: NOTIFY.items.map((one) =>
                one.type === 'boolean' ? { ...one, value: on ? 'true' : 'false' } : one
            ),
        })
        // 邮件开关打开：右栏就是邮件通道，六项 SMTP 参数整块出现。
        const onHtml = renderNotify(withSwitch(true))
        expect(onHtml).toContain('邮件推送参数')
        for (const label of ['SMTP 服务器', '端口', '加密方式', '发件邮箱', '登录账号', '登录口令']) {
            expect(onHtml).toContain(label)
        }
        // 邮件开关关闭：五路全关，右栏只剩「通道参数」，六项一个都不出现。
        const offHtml = renderNotify(withSwitch(false))
        expect(offHtml).toContain('通道参数')
        for (const label of ['SMTP 服务器', '加密方式', '发件邮箱', '登录账号', '登录口令']) {
            expect(offHtml).not.toContain(label)
        }
    })

    it('renders every credential field as a password input with the mask placeholder', () => {
        // 券商两项不是凭据位，SMTP 登录口令已随六项搬到通道卡：券商卡里一个密码框都没有。
        expect(brokerHtml.split('type="password"').length - 1).toBe(0)
        expect(brokerHtml).not.toContain('type="text" value="SK-')
        // 短信的两个密钥字段随六项参数整块搬到通道卡：短信为当前通道时右栏出现两个密码框。
        expect(notifyHtml.split('type="password"').length - 1).toBe(2)
        expect(notifyHtml).toContain('value="••••••••"')
        expect(notifyHtml).toContain('readonly=""')
    })

    it('renders the switch panel of the feature switches group', () => {
        for (const className of ['panel-row', 'panel-row-title', 'panel-row-desc', 'switch on', 'aria-checked="false"']) {
            expect(switchHtml).toContain(className)
        }
        expect(switchHtml).toContain('选股中心')
        expect(switchHtml).toContain('实盘交易')
        expect(switchHtml).toContain('role="switch"')
    })

    it('submits only the fields that actually changed and never the mask', () => {
        const draft = { ...DRAFT, MAIL_HOST: 'smtp.163.com', MAIL_PASS: '••••••••' }
        const changes = collectChanges(NOTIFY.items, draft)
        expect(changes).toEqual({ MAIL_HOST: 'smtp.163.com' })
        const typed = collectChanges(NOTIFY.items, { ...draft, MAIL_PASS: 'Smtp-Pass-2026!' })
        expect(typed.MAIL_PASS).toBe('Smtp-Pass-2026!')
    })

    it('seeds the draft with the current values of every item', () => {
        expect(DRAFT.MAIL_HOST).toBe('smtp.qq.com')
        expect(DRAFT.MAIL_PASS).toBe('••••••••')
        expect(DRAFT.FUSION_ENABLE_PICKER).toBe('true')
    })
})

describe('系统配置页 · 券商固定枚举与目录联动', () => {
    it('券商通道卡还在，下拉的选项数就是后端券商的条数，且没有手填项', () => {
        // 这张卡里只有券商下拉与客户端目录，没有凭据位：标题与提示必须说这一件事
        expect(brokerHtml).toContain('券商通道')
        expect(brokerHtml).toContain('实盘走哪家券商 · 客户端数据目录，留空按客户端默认目录')
        expect(brokerHtml).not.toContain('实盘交易凭据')
        expect(brokerHtml).not.toContain('开关打开前必须配置')
        expect((brokerHtml.match(/class="card"/g) ?? []).length).toBeGreaterThanOrEqual(1)
        const selects = brokerHtml.match(/<select[^>]*>[\s\S]*?<\/select>/g) ?? []
        const brokerSelect = selects.find((html) => html.includes(`value="${BROKER_ENUM.keys[0]}"`))
        expect(brokerSelect).toBeDefined()
        expect((brokerSelect?.match(/<option/g) ?? []).length).toBe(BROKER_ENUM.keys.length)
        expect(brokerSelect).not.toMatch(/其它|手填/)
        // 固定枚举：这一项在卡片里只有一个下拉，没有自由文本框
        expect(brokerHtml).not.toContain('placeholder="BROKER_NAME"')
    })

    it('保存后的券商回显在下拉上，从别的券商切到它就把它默认目录带出来', () => {
        expect(DRAFT.BROKER_NAME).toBe(BROKER_ENUM.keys[0])
        expect(DRAFT.BROKER_BASE_URL).toBe(BROKER_ENUM.defaultBaseUrl)
        // 第三个实参是「改动前下拉框里的那一家」：从别家切到出厂这家，才带出它的默认目录
        expect(brokerSwitchPatch(BROKER_ENUM.keys[0], BROKER.items, 'not-a-broker')).toEqual({
            BROKER_BASE_URL: BROKER_ENUM.defaultBaseUrl,
        })
        expect(brokerSwitchPatch('not-a-broker', BROKER.items, BROKER_ENUM.keys[0])).toEqual({
            BROKER_BASE_URL: '',
        })
    })

    it('重选当前这家券商是无效操作：已经填好的目录一个字都不动', () => {
        const filled = { ...DRAFT, BROKER_BASE_URL: '/opt/miniqmt-custom/userdata_mini' }
        const patch = brokerSwitchPatch(BROKER_ENUM.keys[0], BROKER.items, BROKER_ENUM.keys[0])
        expect(patch).toEqual({})
        expect({ ...filled, ...patch }.BROKER_BASE_URL).toBe('/opt/miniqmt-custom/userdata_mini')
        // 页面传的是「改动前下拉框里的那一家」，不是后端下发的出厂值：两者是两件事。
        // 这一句原先钉的是「当前值 = 草稿否则保存值」，而 BROKER_NAME 从没配过时两者都是空串，
        // 守卫就拿到空串、把运营点一下自己当成切换（见下面整条草稿链的两条用例）。
        // 现在钉的是三级回落这一条形状：草稿 → 保存值 → 出厂券商。
        const source = readFileSync(
            new URL('../../../../frontend/src/pages/admin/SysConfig.tsx', import.meta.url),
            'utf8',
        )
        expect(source).toMatch(/const current = String\(fields\.draft\[BROKER_NAME_KEY\] \?\? ''\) \|\| saved \|\| factory/)
        expect(source).toContain('brokerSwitchPatch(value, group.items, current)')
    })

    it('空选中不是一次切换：空值 / 只剩空白都算不出补丁，已填目录一个字都不动', () => {
        // 这一条只管纯函数自己的前提：真拿到空串就当「一个券商都没选中」，算不出补丁。
        // 下拉把第一项画成「已选中」的那一下，由调用方先把当前值落到看得见的那一项来挡
        // （三级回落，见下面整条草稿链的用例）——不靠这里多开一个「空就不动」的例外。
        const filled = { ...DRAFT, BROKER_NAME: '', BROKER_BASE_URL: '/opt/miniqmt-custom/userdata_mini' }
        expect(filled.BROKER_BASE_URL).toBe('/opt/miniqmt-custom/userdata_mini')
        for (const empty of ['', '  ']) {
            const patch = brokerSwitchPatch(empty, BROKER.items, filled.BROKER_NAME)
            expect(patch).toEqual({})
            expect({ ...filled, ...patch }.BROKER_BASE_URL).toBe('/opt/miniqmt-custom/userdata_mini')
        }
        // 空值守卫没有顺手把正常切换挡掉：从「没选中」切到出厂那家，目录照旧带出来
        expect(brokerSwitchPatch(BROKER_ENUM.keys[0], BROKER.items, '')).toEqual({
            BROKER_BASE_URL: BROKER_ENUM.defaultBaseUrl,
        })
    })

    /**
     * 起一张真的券商卡：草稿是活的，``onDraft`` 直接写回它，下一轮渲染读到的就是写回后的值。
     * 守卫比的是「草稿里的当前值」还是「服务端保存值」，只有走整条草稿链才分得出来。
     */
    function mountBroker(draft: Record<string, string>, group: AdminConfigGroup = BROKER) {
        const holder = { draft: { ...draft } }
        const write = (key: string, value: string) => {
            holder.draft = { ...holder.draft, [key]: value }
        }
        RENDER.mount(() => BrokerCard({
            group,
            fields: {
                draft: holder.draft,
                editing: {},
                onDraft: write,
                onEdit: () => undefined,
                onReveal: () => undefined,
                revealable: false,
            },
        }))
        RENDER.round()
        return holder
    }

    //: 只当「能拿 props 执行一次」用：BrokerCard / FieldGrid / ConfigField 都是函数组件，
    //: 元素树里给的是元素，下拉要一格一格执行出来才看得到。
    type Draw = (props: Record<string, unknown>) => unknown

    /** 券商那张卡里的字段网格：卡片只交元素，网格里那一格要自己执行。 */
    function brokerGrid(): El {
        const found = nodes().filter(
            (el) =>
                Array.isArray(el.props.items) &&
                (el.props.items as AdminConfigItem[]).some((one) => one.key === 'BROKER_NAME')
        )
        expect(found, '券商卡里应当恰有券商那张字段网格').toHaveLength(1)
        return found[0]
    }

    /** 在下拉拉一家：事件走的是真实那一格自己的 ``onChange``，即卡片给的联动回调。 */
    function chooseBroker(holder: { draft: Record<string, string> }, value: string) {
        const grid = brokerGrid()
        const cells = walk((grid.type as Draw)({ ...grid.props, draft: holder.draft })).filter(
            (el) => (el.props.item as AdminConfigItem | undefined)?.key === 'BROKER_NAME'
        )
        expect(cells, '券商那一格应当只有一处').toHaveLength(1)
        const select = walk((cells[0].type as Draw)(cells[0].props)).filter((el) => el.type === 'select')
        expect(select, '券商那一格必须是下拉').toHaveLength(1)
        ;(select[0].props.onChange as (event: { target: { value: string } }) => void)({ target: { value } })
        RENDER.round()
    }

    describe('整条草稿链：改目录 → 切别家 → 切回出厂这家', () => {
        beforeEach(() => RENDER.reset())
        afterEach(() => RENDER.reset())

        it('切回出厂这家时目录被重新带出来，停在它上面重复点它目录一个字都不动', () => {
            const factory = BROKER_ENUM.keys[0]
            const custom = '/opt/miniqmt-custom/userdata_mini'
            const holder = mountBroker({ ...DRAFT, BROKER_NAME: factory, BROKER_BASE_URL: custom })
            // 起点：运营刚把目录改成自己的路径，下拉还停在出厂这家
            expect(holder.draft.BROKER_BASE_URL).toBe(custom)

            // 切到别家：目录被清空，不留上一家客户端的路径
            chooseBroker(holder, 'not-a-broker')
            expect(holder.draft.BROKER_NAME).toBe('not-a-broker')
            expect(holder.draft.BROKER_BASE_URL).toBe('')

            // 再切回出厂这家：目录按这家重新带出来。
            // 守卫若拿服务端保存值当「当前值」，这一步会返回空补丁，目录停在空串。
            chooseBroker(holder, factory)
            expect(holder.draft.BROKER_NAME).toBe(factory)
            expect(holder.draft.BROKER_BASE_URL).toBe(BROKER_ENUM.defaultBaseUrl)

            // 停在出厂这家，运营又改了目录；重复点同一家不是一次切换，目录不许被顶掉
            holder.draft = { ...holder.draft, BROKER_BASE_URL: custom }
            chooseBroker(holder, factory)
            expect(holder.draft.BROKER_BASE_URL).toBe(custom)
        })

        it('切走再切回：目录重新带出出厂默认值（出厂值非空才分得出「带出」与「停在空串」）', () => {
            // 真实后端这一格的出厂值是空串，「带出默认值」与「没带出」同值，上面那条用例分不出来。
            // 这里把出厂目录设成非空：只有真的按出厂值补上，才可能读到这个路径。
            const factory = BROKER_ENUM.keys[0]
            const factoryDir = '/opt/factory-userdata'
            const group: AdminConfigGroup = {
                ...BROKER,
                items: BROKER.items.map((one) => {
                    if (one.key === 'BROKER_NAME') return { ...one, value: factory, default: factory }
                    if (one.key === 'BROKER_BASE_URL') return { ...one, value: '/opt/ops-filled', default: factoryDir }
                    return one
                }),
            }
            const holder = mountBroker(seedDraft([group]), group)
            expect(holder.draft.BROKER_BASE_URL).toBe('/opt/ops-filled')

            chooseBroker(holder, 'not-a-broker')
            expect(holder.draft.BROKER_BASE_URL, '切走要清空上一家的目录').toBe('')

            chooseBroker(holder, factory)
            expect(holder.draft.BROKER_BASE_URL, '切回必须真的按出厂值补上，不许停在空串').toBe(factoryDir)
        })
    })

    /**
     * 这批的现场写作「BROKER_NAME 从没配过时后端给空串」。实测后端不是这样：
     * ``admin/sysconfig.py`` 的 ``_values_from`` 在库值 / 环境变量都拿不到时补的是声明的 ``default``，
     * 空库、库存空串、库存 miniqmt 三种形态下 ``public_item('BROKER_NAME')['value']`` 都是 ``'miniqmt'``。
     * 所以这组用例钉的是前端自己那条契约：``value`` 真给了空串时（老后端 / 部署错版 / 以后 default 变空）
     * 也必须退回出厂券商，「点一下自己」不许被当成切换。真实接口侧的读数在交付说明里。
     */
    describe('整条草稿链：券商从没配过时，选下拉里那张「已选中」的脸不动目录', () => {
        beforeEach(() => RENDER.reset())
        afterEach(() => RENDER.reset())

        const factory = BROKER_ENUM.keys[0]
        const custom = '/opt/miniqmt-custom/userdata_mini'

        /** 服务端从没配过 BROKER_NAME：``value`` 是空串，出厂券商与目录照旧由后端下发。 */
        function unsetBrokerName(): AdminConfigGroup {
            return {
                ...BROKER,
                items: BROKER.items.map((one) => (one.key === 'BROKER_NAME' ? { ...one, value: '' } : one)),
            }
        }

        it('没配过 → 下拉画的是第一项（出厂那家）→ 运营选它，已填目录一个字都不动', () => {
            const group = unsetBrokerName()
            const holder = mountBroker({ ...seedDraft([group]), BROKER_BASE_URL: custom }, group)
            // 起点：库里没有券商，运营已经把目录填成自己的路径
            expect(holder.draft.BROKER_NAME).toBe('')
            expect(holder.draft.BROKER_BASE_URL).toBe(custom)

            // 下拉里那一项显示的就是出厂那家，点一下自己不是一次切换
            chooseBroker(holder, factory)
            expect(holder.draft.BROKER_NAME).toBe(factory)
            expect(holder.draft.BROKER_BASE_URL).toBe(custom)

            // 最后一英里：这一下之后保存，目录要真的进提交体——
            // 被顶成出厂空串的话，collectChanges 会把它当成「没改」直接不发，运营填的路径就静默丢了
            const changes = collectChanges(group.items, holder.draft)
            expect(changes.BROKER_BASE_URL).toBe(custom)
            expect(changes.BROKER_NAME).toBe(factory)
        })

        it('草稿里连这一项都没有（写库造出的空值 / 老草稿）→ 同样退回出厂那家，目录不动', () => {
            const group = unsetBrokerName()
            const draft: Record<string, string> = { ...seedDraft([group]), BROKER_BASE_URL: custom }
            delete draft.BROKER_NAME
            const holder = mountBroker(draft, group)
            chooseBroker(holder, factory)
            expect(holder.draft.BROKER_NAME).toBe(factory)
            expect(holder.draft.BROKER_BASE_URL).toBe(custom)
        })

        it('没配过时选「别家」仍是一次切换：目录照旧清空，不拿空串把正常切换一起挡掉', () => {
            const group = unsetBrokerName()
            const holder = mountBroker({ ...seedDraft([group]), BROKER_BASE_URL: custom }, group)
            chooseBroker(holder, 'not-a-broker')
            expect(holder.draft.BROKER_NAME).toBe('not-a-broker')
            expect(holder.draft.BROKER_BASE_URL).toBe('')
        })
    })
})

describe('系统配置页 · 券商下拉显示第一项时点一下自己，目录不进改动集', () => {
    const FACTORY = BROKER_ENUM.keys[0]
    const CUSTOM = '/opt/miniqmt-custom/userdata_mini'

    /** 后端这一次下发的业务组：券商给的是空串（老后端 / 部署错版那种形态），目录是运营已经填好的那份。 */
    function centerWithBroker(): AdminConfigCenter {
        return {
            groups: [
                {
                    key: 'broker',
                    label: '券商通道',
                    hint: '实盘走哪家券商 · 客户端数据目录',
                    kind: 'business',
                    items: [
                        item({
                            key: 'BROKER_NAME',
                            label: '券商',
                            type: 'select',
                            value: '',
                            default: FACTORY,
                            options: BROKER_ENUM.keys.map((key) => ({ value: key, label: key })),
                        }),
                        item({ key: 'BROKER_BASE_URL', label: '客户端数据目录', value: CUSTOM }),
                    ],
                },
            ],
            masked: '',
            echo_enabled: false,
            secret_count: 0,
            updated_at: '2026-11-17 10:00',
            viewer: { email: 'ops@example.com' },
        }
    }

    let server = centerWithBroker()

    async function settle() {
        for (let turn = 0; turn < 40; turn += 1) {
            await Promise.resolve()
            if (RENDER.dirty()) RENDER.round()
        }
    }

    async function mountPage() {
        RENDER.mount(AdminSysConfig as unknown as () => unknown)
        RENDER.round()
        await settle()
    }

    const groupCard = (): El => {
        const found = nodes().filter((el) => el.type === GroupCard)
        expect(found, '页面上没有当前分组的分组卡').toHaveLength(1)
        return found[0]
    }

    const buttonsWith = (label: string) =>
        nodes().filter((el) => el.type === 'button' && textOf(el.props.children).includes(label))

    type Draw = (props: Record<string, unknown>) => unknown

    /** 页面自己的那条链：分组卡 → 券商卡 → 字段网格 → 券商那一格 → 下拉。 */
    function brokerSelect(): El {
        const card = groupCard()
        const brokerCards = walk((card.type as Draw)(card.props)).filter((el) => el.type === BrokerCard)
        expect(brokerCards, '券商组的分组卡里应当恰有一张券商卡').toHaveLength(1)
        const grid = walk((brokerCards[0].type as Draw)(brokerCards[0].props)).filter(
            (el) =>
                Array.isArray(el.props.items) &&
                (el.props.items as AdminConfigItem[]).some((one) => one.key === 'BROKER_NAME')
        )
        expect(grid, '券商卡里应当恰有券商那张字段网格').toHaveLength(1)
        const cell = walk((grid[0].type as Draw)(grid[0].props)).filter(
            (el) => (el.props.item as AdminConfigItem | undefined)?.key === 'BROKER_NAME'
        )
        expect(cell, '券商那一格应当只有一处').toHaveLength(1)
        const select = walk((cell[0].type as Draw)(cell[0].props)).filter((el) => el.type === 'select')
        expect(select, '券商那一格必须是下拉').toHaveLength(1)
        return select[0]
    }

    beforeEach(() => {
        RENDER.reset()
        server = centerWithBroker()
        vi.spyOn(adminApi, 'configCenter').mockImplementation(() => Promise.resolve(server))
        vi.spyOn(console, 'error').mockImplementation(() => {})
    })

    afterEach(() => {
        RENDER.reset()
        vi.restoreAllMocks()
    })

    it('下拉画的是第一项（出厂那家）→ 运营选它 → 保存体里没有目录这一项，已填的值原样留着', async () => {
        const save = vi.spyOn(adminApi, 'saveConfigGroup').mockImplementation(() =>
            Promise.resolve({
                ok: true,
                message: '',
                saved: 1,
                skipped: [],
                group: server.groups[0],
                viewer: { email: 'ops@example.com' },
            })
        )
        await mountPage()

        // 起点：券商那一格的值是空串，下拉照旧把第一项画成「已选中」
        const select = brokerSelect()
        expect(select.props.value).toBe('')

        // 运营点一下这张「已选中」的脸，回到同一家
        ;(select.props.onChange as (event: { target: { value: string } }) => void)({ target: { value: FACTORY } })
        RENDER.round()
        await settle()

        ;(buttonsWith('保存')[0].props.onClick as () => void)()
        await settle()

        expect(save, '选了自己也算一次改动，写请求该发').toHaveBeenCalledTimes(1)
        const [groupKey, values] = save.mock.calls[0]
        expect(groupKey).toBe('broker')
        expect(values.BROKER_NAME).toBe(FACTORY)
        // 关键：被顶成出厂值的话这里会是一条显式空串，落库就把运营填的目录清空了
        expect(values.BROKER_BASE_URL, '已填目录不许被当成一次修改发出去').toBeUndefined()
        expect(screenText()).toContain('已保存')
    })

    it('真换到别家仍然是一次改动：保存体里目录被显式清空', async () => {
        const save = vi.spyOn(adminApi, 'saveConfigGroup').mockImplementation(() =>
            Promise.resolve({
                ok: true,
                message: '',
                saved: 2,
                skipped: [],
                group: server.groups[0],
                viewer: { email: 'ops@example.com' },
            })
        )
        await mountPage()

        ;(brokerSelect().props.onChange as (event: { target: { value: string } }) => void)({
            target: { value: 'not-a-broker' },
        })
        RENDER.round()
        await settle()

        ;(buttonsWith('保存')[0].props.onClick as () => void)()
        await settle()

        const [, values] = save.mock.calls[0]
        expect(values.BROKER_NAME).toBe('not-a-broker')
        expect(values.BROKER_BASE_URL, '换到别家要把上一家的目录清掉，这一条不许被硬化挡掉').toBe('')
    })
})

describe('系统配置页 · 数据源与通知从用户端迁入', () => {
    it('renders every migrated data source field', () => {
        const html = card(DATASOURCE)
        for (const label of ['ARBR 标的', '大盘指数代码', '情绪因子 · 流量规模（%）', '情绪因子 · 财经活跃度（%）', '情绪因子 · 关键词（%）']) {
            expect(html).toContain(label)
        }
        expect(html).toContain('数据源凭据与参数')
    })

    it('submits a value changed in a migrated field', () => {
        const changes = collectChanges(DATASOURCE.items, { ...DRAFT, FUSION_SENTIMENT_FLOW_WEIGHT: '45' })
        expect(changes).toEqual({ FUSION_SENTIMENT_FLOW_WEIGHT: '45' })
    })
})


//: 交易与风控组里 type="number" 的六项：后端 min/max 生效，前端必须同样是数字框。
const TRADING: AdminConfigGroup = {
    key: 'trading',
    label: '交易与风控',
    hint: '运行模式 · 金额与笔数上限',
    kind: 'trading',
    items: [
        item({
            key: 'FUSION_TRADE_MODE',
            label: '运行模式',
            type: 'select',
            value: 'sim',
            options: [
                { value: 'sim', label: 'sim' },
                { value: 'live', label: 'live' },
            ],
        }),
        item({ key: 'FUSION_TRADE_MAX_ORDER', label: '单笔金额上限（元）', type: 'number', value: 10000, min: 1, max: 10000000 }),
        item({ key: 'FUSION_TRADE_MAX_DAILY', label: '日累计金额上限（元）', type: 'number', value: 50000, min: 1, max: 100000000 }),
        item({ key: 'FUSION_AUTO_POSITION_SIZE_PCT_MAX', label: '单标的仓位上限（%）', type: 'number', value: 20, min: 1, max: 100 }),
        item({ key: 'FUSION_AUTO_DAILY_ORDER_LIMIT', label: '日自动下单笔数上限', type: 'integer', value: 10, min: 1, max: 10000 }),
    ],
}

const tradingHtml = card(TRADING)

describe('系统配置页 · number 类型渲染成数字框', () => {
    it('renders every number field as a number input with its bounds', () => {
        const numberInputs = tradingHtml.match(/<input[^>]*type="number"[^>]*>/g) ?? []
        expect(numberInputs.length).toBe(4)
        expect(tradingHtml).toContain('type="number" min="1" max="10000000" step="any" value="10000"')
        expect(tradingHtml).toContain('type="number" min="1" max="100000000" step="any" value="50000"')
        expect(tradingHtml).toContain('type="number" min="1" max="100" step="any" value="20"')
        expect(tradingHtml).not.toContain('type="text" value="10000"')
        expect(tradingHtml).not.toContain('input mono" placeholder="FUSION_TRADE_MAX_ORDER"')
    })

    it('keeps the numeric styling for number fields and steps integers by one', () => {
        expect(tradingHtml).toContain('class="input num" placeholder="FUSION_TRADE_MAX_ORDER" type="number"')
        const integer = tradingHtml.match(/<input[^>]*type="number" min="1" max="10000"[^>]*>/g) ?? []
        expect(integer.length).toBe(1)
        expect(integer[0]).toContain('step="1"')
    })

    it('renders the trade mode as a select with the two declared options', () => {
        expect(tradingHtml).toContain('<select class="select"')
        expect(tradingHtml).toContain('<option value="sim"')
        expect(tradingHtml).toContain('<option value="live"')
        // 选中的 live 是 option 的 value，上屏的是中文「实盘」
        expect(tradingHtml).toContain('>实盘</option>')
    })

    it('renders a locked item as a non-toggleable switch row', () => {
        // 产品里已经没有 readonly 的配置项（④ 号闸那个键已删，闸门展示归交易页），
        // 但 SwitchRow 的锁定位仍由 unavailable 项走到，故用一条合成 fixture 单独兜住渲染。
        const locked = render(
            <SwitchRow
                item={item({
                    key: 'FIXTURE_LOCKED_SWITCH',
                    label: '强制项',
                    type: 'boolean',
                    value: 'true',
                    readonly: true,
                })}
                on
                onToggle={() => undefined}
            />
        )
        expect(locked).toContain('aria-label="强制项开关"')
        expect(locked).toContain('aria-disabled="true"')
        expect(locked).toContain('<span class="tiny muted">强制开启</span>')
        expect(locked).toContain('switch on')
    })
})


//: 写回格式的唯一口径：四位数时分、横杠分段、英文逗号分隔，一个冒号都不许有。
const SESSION_TEXT = /^(\d{4}-\d{4})(,\d{4}-\d{4})*$/

const MONITOR: AdminConfigGroup = {
    key: 'monitor',
    label: '盯盘与择时',
    hint: '分钟级轮询的交易时段窗口',
    kind: 'datasource',
    items: [
        item({
            key: 'FUSION_MONITOR_SESSION',
            label: '交易时段窗口',
            value: '0915-1130,1300-1500',
            description: '逗号分隔的 HHMM-HHMM 时段；时段外盯盘只报休市、不取行情。',
        }),
    ],
}

const sessionHtml = card(MONITOR)
const sessionRows = parseSessionText('0915-1130,1300-1500')

describe('系统配置页 · 运行模式显示中文', () => {
    it('两个 option 上屏「模拟盘 / 实盘」，option 的 value 仍是 sim / live', () => {
        expect(tradingHtml).toContain('<option value="sim"')
        expect(tradingHtml).toContain('<option value="live"')
        expect(tradingHtml).toContain('>模拟盘</option>')
        expect(tradingHtml).toContain('>实盘</option>')
        // 英文值不许再当显示串出现：那正是「下拉显示 sim/live」的原样
        expect(tradingHtml).not.toContain('>sim</option>')
        expect(tradingHtml).not.toContain('>live</option>')
    })

    it('只改运行模式这一项：别的下拉照旧用后端下发的 label', () => {
        const other: AdminConfigGroup = {
            key: 'custom',
            label: '自定义分组',
            hint: '普通字段',
            kind: 'datasource',
            items: [
                item({
                    key: 'FUSION_LOG_OUTPUT',
                    label: '日志详细度',
                    type: 'select',
                    value: 'sim',
                    options: [
                        { value: 'sim', label: 'sim' },
                        { value: 'live', label: 'live' },
                    ],
                }),
            ],
        }
        const html = renderToStaticMarkup(
            <GroupCard
                group={other}
                draft={seedDraft([other])}
                editing={{}}
                onDraft={() => undefined}
                onEdit={() => undefined}
                onToggle={() => undefined}
                onReveal={() => undefined}
                revealable={false}
            />
        )
        expect(html).toContain('>sim</option>')
        expect(html).not.toContain('模拟盘')
    })

    it('中文文案与用户端交易页逐字一致', () => {
        const src = readFileSync(new URL('../../../src/pages/fusion/Trading.tsx', import.meta.url), 'utf8')
        const matched = /mode === 'live' \? '([^']+)' : '([^']+)'/.exec(src)
        expect(matched).not.toBeNull()
        expect(TRADE_MODE_LABELS.live).toBe(matched?.[1])
        expect(TRADE_MODE_LABELS.sim).toBe(matched?.[2])
    })
})

describe('系统配置页 · 交易时段改成时间选择器', () => {
    it('挂的是时间选择器：每段两个 time 输入，标注北京时间与三档预置', () => {
        expect(sessionHtml).toContain('北京时间')
        expect((sessionHtml.match(/type="time"/g) ?? []).length).toBe(4)
        expect(sessionHtml).toContain('value="09:15"')
        expect(sessionHtml).toContain('value="11:30"')
        expect(sessionHtml).toContain('value="13:00"')
        expect(sessionHtml).toContain('value="15:00"')
        for (const preset of SESSION_PRESETS) {
            expect(sessionHtml).toContain(preset.label)
        }
        expect(sessionHtml).toContain('添加时段')
        // 原来那个单行文本框必须已经不在
        expect(sessionHtml).not.toContain('type="text" value="0915-1130,1300-1500"')
    })

    it('写回串是四位数时分、英文逗号、一个冒号都没有', () => {
        const text = formatSessionText(sessionRows)
        expect(text).toBe('0915-1130,1300-1500')
        expect(text).toMatch(SESSION_TEXT)
        expect(text).not.toContain(':')
        expect(sessionHtml).toContain('0915-1130,1300-1500')
    })

    it('09:15-11:30 归一为 0915-1130：归一，不报错也不丢段', () => {
        const committed = commitWindows(parseSessionText('09:15-11:30'))
        expect(committed.error).toBe('')
        expect(committed.text).toBe('0915-1130')
        expect(commitWindows(parseSessionText('09:15-11:30，13:00-15:00')).text).toBe('0915-1130,1300-1500')
        // 时分互转只做补零与补冒号，不认的串给空，交给校验去说
        expect(writeClock('09:15')).toBe('0915')
        expect(writeClock('9:15')).toBe('0915')
        expect(writeClock('')).toBe('')
        expect(readClock('0915')).toBe('09:15')
        expect(readClock('')).toBe('')
    })

    it('段序即生效顺序：不排序，上下移只挪位置', () => {
        const reversed = parseSessionText('1300-1500,0915-1130')
        expect(formatSessionText(reversed)).toBe('1300-1500,0915-1130')
        const moved = moveWindow(reversed, 1, -1)
        expect(formatSessionText(moved)).toBe('0915-1130,1300-1500')
        expect(formatSessionText(moveWindow(moved, 0, 1))).toBe('1300-1500,0915-1130')
        // 边界不环回
        expect(formatSessionText(moveWindow(moved, 0, -1))).toBe('0915-1130,1300-1500')
        expect(formatSessionText(moveWindow(moved, 1, 1))).toBe('0915-1130,1300-1500')
    })

    it('三档预置都过校验，写回串与预置文本逐字一致', () => {
        for (const preset of SESSION_PRESETS) {
            const committed = commitWindows(parseSessionText(preset.text))
            expect(committed.error).toBe('')
            expect(committed.text).toBe(preset.text)
            expect(committed.text).toMatch(SESSION_TEXT)
        }
    })

    it('多段增删：加一段不丢原段，删段只删那一段，删空就不给提交', () => {
        const added = addWindow(sessionRows)
        expect(added).toHaveLength(3)
        expect(formatSessionText(removeWindow(added, 2))).toBe('0915-1130,1300-1500')
        expect(formatSessionText(replaceWindow(sessionRows, 0, { start: '0930' }))).toBe('0930-1130,1300-1500')
        const emptied = removeWindow(removeWindow(sessionRows, 0), 0)
        expect(sessionWindowProblem(emptied)).toBe('至少要有一段交易时段')
        expect(commitWindows(emptied).text).toBe('')
    })

    it('倒置 / 时分越界 / 没选全都不提交，并给一句原因', () => {
        const bad: Array<{ rows: Array<{ start: string; end: string }>; why: string }> = [
            { rows: [{ start: '1130', end: '1130' }], why: '结束必须晚于开始' },
            { rows: [{ start: '1130', end: '0915' }], why: '结束必须晚于开始' },
            { rows: [{ start: '2500', end: '2700' }], why: '时分必须在 00:00-23:59 之间' },
            { rows: [{ start: '0960', end: '1130' }], why: '时分必须在 00:00-23:59 之间' },
            { rows: [{ start: '', end: '' }], why: '起止时刻都要选到分钟' },
        ]
        for (const one of bad) {
            const committed = commitWindows(one.rows)
            expect(committed.text).toBe('')
            expect(committed.error).toContain(one.why)
        }
        expect(commitWindows(sessionRows).error).toBe('')
    })

    it('库里写坏的旧值照实说清楚，不冒充可提交', () => {
        const broken = render(<SessionWindowField value="2500-2700" onChange={() => undefined} />)
        expect(broken).toContain('第 1 段')
        expect(broken).toContain('时分必须在 00:00-23:59 之间')
        expect(broken).not.toContain('将写入')
    })

    it('写回只有一个出口，且被 commitWindows 把关', () => {
        const src = readFileSync(
            new URL('../../../src/components/admin/SessionWindowField.tsx', import.meta.url),
            'utf8'
        )
        expect(src.match(/onChange\(/g) ?? []).toHaveLength(1)
        expect(src).toMatch(/const result = commitWindows\(next\)\s*\n\s*if \(!result\.error\) onChange\(result\.text\)/)
    })
})


// ───────────────────────────────────────────────────────────────────────────────
// 这四条口径的用例组：非法草稿必须挡住保存路径、渲染期不写状态、段 id 稳定、
// 校验按后端的「四位时分 + 0000-2359 + 起早于止」三条（返修 3 起不再限制时段范围）、
// 时段分支与 secret / select 互斥。
// 交互用例没有 jsdom，靠 tests/test/renderHarness.ts 把组件真的挂起来：事件直接调元素上的 handler。
// ───────────────────────────────────────────────────────────────────────────────

type El = { type: unknown; props: Record<string, unknown>; key?: string | null }

const isEl = (value: unknown): value is El =>
    typeof value === 'object' && value !== null && '$$typeof' in value && 'props' in value

function textOf(node: unknown): string {
    if (typeof node === 'string') return node
    if (typeof node === 'number') return String(node)
    if (Array.isArray(node)) return node.map(textOf).join('')
    return isEl(node) ? textOf(node.props.children) : ''
}

function walk(node: unknown, out: El[] = []): El[] {
    if (Array.isArray(node)) return node.reduce((acc: El[], one) => walk(one, acc), out)
    if (!isEl(node)) return out
    Object.values(node.props).forEach((value) => walk(value, out))
    out.push(node)
    return out
}

/** 当前这一帧的元素树 / 整屏文字。 */
const nodes = () => walk(RENDER.tree())
const screenText = () => textOf(RENDER.tree())

/** 库里的出厂窗口：两段都合法，是所有用例的起点。 */
const LIBRARY_WINDOW = '0915-1130,1300-1500'

/** 时间输入框按 aria-label 取：整棵树里只有时段组件会画 type="time"。 */
function clockInput(label: string): El {
    const found = nodes().filter(
        (el) => el.type === 'input' && el.props.type === 'time' && el.props['aria-label'] === label
    )
    expect(found, `找不到时间输入框「${label}」`).toHaveLength(1)
    return found[0]
}

function typeClock(label: string, value: string) {
    ;(clockInput(label).props.onChange as (event: { target: { value: string } }) => void)({ target: { value } })
    RENDER.round()
}

function clickLabeled(label: string) {
    const found = nodes().filter((el) => el.type === 'button' && el.props['aria-label'] === label)
    expect(found, `找不到按钮「${label}」`).toHaveLength(1)
    ;(found[0].props.onClick as () => void)()
    RENDER.round()
}

/**
 * 每段在 DOM 上的样子：段 id（元素 key）+ 两个时间框的值。
 * 追踪按 id，不按下标 —— 下标在上下移动后指的就是另一行了。
 */
function rowSnapshot(): Array<{ id: string; times: string[] }> {
    return nodes()
        .filter((el) => el.type === 'div' && el.props.className === 'input-row')
        .map((el) => ({
            id: String(el.key ?? ''),
            times: walk(el.props.children)
                .filter((child) => child.type === 'input' && child.props.type === 'time')
                .map((child) => String(child.props.value)),
        }))
}

/**
 * 挂一段交易时段：父级的两路读数（写回串、合法性）各记一条流水。
 * 两个回调在视图外创建一次，身份稳定 —— 组件里报合法性的 effect 依赖它，每轮换新引用会空转。
 */
function mountField(initial = LIBRARY_WINDOW) {
    const holder = { value: initial }
    const commits: string[] = []
    const validity: boolean[] = []
    const onChange = (next: string) => {
        commits.push(next)
    }
    const onValidityChange = (valid: boolean) => {
        validity.push(valid)
    }
    RENDER.mount(() => SessionWindowField({ value: holder.value, onChange, onValidityChange }))
    RENDER.round()
    return { holder, commits, validity }
}

describe('交易时段组件 · 非法草稿不写回，但必须上抛（H1 / H2）', () => {
    beforeEach(() => {
        RENDER.reset()
    })

    afterEach(() => {
        RENDER.reset()
    })

    it('首段改成 09:15-09:00（起止倒置）：不写回父级，但报「不合法」并给行内原因', () => {
        const { commits, validity } = mountField()
        // 挂载就报一次：父组件一开始就知道这一项是合法的
        expect(validity).toEqual([true])

        typeClock('第 1 段结束时间', '09:00')

        expect(commits, '非法串不许写进父级草稿').toHaveLength(0)
        expect(validity[validity.length - 1], '不写回不等于不上报').toBe(false)
        expect(screenText()).toContain('结束必须晚于开始')
        expect(screenText()).not.toContain('将写入')
    })

    it('再改回 11:30：写回的正是库值，合法性恢复', () => {
        const { commits, validity } = mountField()
        typeClock('第 1 段结束时间', '09:00')
        typeClock('第 1 段结束时间', '11:30')

        expect(commits).toEqual([LIBRARY_WINDOW])
        expect(validity[validity.length - 1]).toBe(true)
        expect(screenText()).not.toContain('结束必须晚于开始')
    })

    it('渲染期不写状态：外部换值由 effect 重铺（M1）', () => {
        const { holder, validity } = mountField()
        typeClock('第 1 段结束时间', '09:00')
        expect(validity[validity.length - 1]).toBe(false)

        holder.value = '0930-1130,1300-1500'
        RENDER.round()

        expect(rowSnapshot()[0].times).toEqual(['09:30', '11:30'])
        expect(validity[validity.length - 1]).toBe(true)
        expect(screenText()).not.toContain('结束必须晚于开始')

        const src = readFileSync(
            new URL('../../../src/components/admin/SessionWindowField.tsx', import.meta.url),
            'utf8'
        )
        // 渲染期直接改状态的旧写法必须已经不在：重铺只发生在 useEffect 里
        expect(src).not.toContain('setSeededValue')
        expect(src).toContain('}, [value])')
    })

    it('上下移动靠段 id 认行：DOM 上的时分值跟着同一个 id 走，不跟下标走（M2）', () => {
        mountField()
        // 把第二段的开始时刻改成 13:10，两段就再也认不错
        typeClock('第 2 段开始时间', '13:10')

        const before = rowSnapshot()
        expect(before).toHaveLength(2)
        expect(new Set(before.map((row) => row.id)).size, '两段的 key 必须互不相同').toBe(2)
        expect(before.map((row) => row.id), 'key 不许是下标').not.toEqual(['0', '1'])
        expect(before[0].times).toEqual(['09:15', '11:30'])
        expect(before[1].times).toEqual(['13:10', '15:00'])

        clickLabeled('上移第 2 段')

        const after = rowSnapshot()
        expect(after.map((row) => row.id)).toEqual([before[1].id, before[0].id])
        expect(after[0].id, '上移的是同一行，id 不跟位置变').toBe(before[1].id)
        expect(after[0].times, '上移后按 id 追到的那一行仍是 13:10-15:00').toEqual(['13:10', '15:00'])
        expect(after[1].times).toEqual(['09:15', '11:30'])
    })

    it('重置（父级换 key 重建实例）后不留残留非法行，界面无红字', () => {
        mountField()
        typeClock('第 1 段结束时间', '09:00')
        expect(rowSnapshot()[0].times).toEqual(['09:15', '09:00'])

        // 重置＝带内部草稿的字段重开实例（页面上由 resetSeq 递增驱动）
        RENDER.reset()
        const rebuilt = mountField()

        expect(rowSnapshot()).toHaveLength(2)
        expect(rowSnapshot()[0].times, '重建后按库值铺行').toEqual(['09:15', '11:30'])
        expect(screenText()).not.toContain('结束必须晚于开始')
        expect(rebuilt.validity).toEqual([true])
    })
})

describe('交易时段 · 重铺判据比「草稿与外部值一不一致」，不只比 value 变没变（G-1C-01）', () => {
    beforeEach(() => {
        RENDER.reset()
    })

    afterEach(() => {
        RENDER.reset()
    })

    it('父级把我们刚写回的串原样回灌：草稿已一致，不重铺，行 id 不动', () => {
        const { holder, commits } = mountField()
        clickLabeled('删除第 2 段')
        expect(commits, '删掉一段的结果合法，照常写回').toEqual(['0915-1130'])
        const afterDelete = rowSnapshot()
        expect(afterDelete).toHaveLength(1)

        // 受控父组件的常态：它把我们刚写回的串原样放回 value（逐字相同的那一轮）
        holder.value = '0915-1130'
        RENDER.round()

        expect(rowSnapshot().map((row) => row.id), '草稿与 value 一致时不许重开行').toEqual(
            afterDelete.map((row) => row.id)
        )
        expect(rowSnapshot()[0].times).toEqual(['09:15', '11:30'])
        expect(commits, '回灌不该再换来一笔写回').toEqual(['0915-1130'])
    })

    it('带尾空段的非法库值：删掉脏行后父级重新下发同一个旧串，界面跟父级走，不停在用户删过的行上', () => {
        // 库里写着带尾空段的非法遗留值：挂载铺出一段合法行 + 一段脏行
        const { holder, commits } = mountField('0915-1130,')
        expect(rowSnapshot()).toHaveLength(2)
        expect(screenText()).toContain('起止时刻都要选到分钟')

        // 用户删掉脏行：结果合法，写回父级；父级手里还没保存，库值仍是那个旧串
        clickLabeled('删除第 2 段')
        expect(commits).toEqual(['0915-1130'])
        expect(rowSnapshot()).toHaveLength(1)

        // 父级重新读配置：先落到我们写回的那一串（草稿与它一致 → 不重铺，行 id 不动）
        holder.value = '0915-1130'
        RENDER.round()
        expect(rowSnapshot()).toHaveLength(1)

        // 再被库里的旧串盖回：草稿 '0915-1130' 与 value '0915-1130,' 已经分叉 → 按外部值重铺
        holder.value = '0915-1130,'
        RENDER.round()

        expect(rowSnapshot(), '重铺后行数与父级的值对得上').toHaveLength(2)
        expect(rowSnapshot()[0].times).toEqual(['09:15', '11:30'])
        expect(screenText(), '把父级那份非法值照实说清楚').toContain('起止时刻都要选到分钟')
    })

    it('正在编辑、外部值没变：effect 不跑，草稿不被打回去', () => {
        const { holder, commits } = mountField('0915-1130')
        // 用户改到一半：合法、已写回父级；这一轮外部 value 仍是原串（外层还没刷新到新值）
        typeClock('第 1 段结束时间', '12:00')
        expect(commits).toEqual(['0915-1200'])
        expect(rowSnapshot()[0].times).toEqual(['09:15', '12:00'])

        // 父级每轮都重渲，但 value 逐字未变：依赖数组是 [value]，这条 effect 根本不会跑
        holder.value = '0915-1130'
        RENDER.round()
        expect(rowSnapshot()[0].times, 'value 没变就不许把草稿打回去').toEqual(['09:15', '12:00'])
    })
})

describe('交易时段 · 校验口径：与后端三条对齐，不限制时段范围（返修 3 裁定）', () => {
    it('只看四位时分 / 0000-2359 / 起早于止：跨午休、早于 0915、晚于 1500 都给绿灯', () => {
        expect(commitWindows(parseSessionText('09:15-09:20')).error).toBe('')
        // 单段跨午休是合理配置（午休不发信号），这里必须给绿灯
        expect(commitWindows(parseSessionText('09:30-13:30')).error).toBe('')
        // 后端照收、前端不许拦：早于集合竞价、晚于收盘、整段躺在午休里
        expect(commitWindows(parseSessionText('0800-0900')).error).toBe('')
        expect(commitWindows(parseSessionText('1000-1600')).error).toBe('')
        expect(sessionWindowProblem([{ start: '1130', end: '1300' }])).toBe('')
        expect(commitWindows(parseSessionText('13:00-15:00')).error).toBe('')
        // 库值本身必须过：打开页面就是一行红字才是真的坏
        expect(sessionWindowProblem(parseSessionText(LIBRARY_WINDOW))).toBe('')
    })
})

describe('系统配置页 · 时段分支与 secret / select 互斥（M4）', () => {
    const asItem = (overrides: Partial<AdminConfigItem>) =>
        item({ key: 'FUSION_MONITOR_SESSION', label: '交易时段窗口', value: LIBRARY_WINDOW, ...overrides })

    it('声明成 secret：走密码框，不挂时间选择器', () => {
        const group: AdminConfigGroup = {
            key: 'monitor',
            label: '盯盘与择时',
            hint: '分钟级轮询的交易时段窗口',
            kind: 'datasource',
            items: [asItem({ type: 'password', secret: true, value: '••••••••', configured: true })],
        }
        const html = card(group)
        expect((html.match(/type="time"/g) ?? []).length, '时段分支不许抢 secret 的活').toBe(0)
        expect((html.match(/type="password"/g) ?? []).length).toBe(1)
    })

    it('声明成 select：走下拉，不挂时间选择器', () => {
        const group: AdminConfigGroup = {
            key: 'monitor',
            label: '盯盘与择时',
            hint: '分钟级轮询的交易时段窗口',
            kind: 'datasource',
            items: [asItem({ type: 'select', options: [{ value: LIBRARY_WINDOW, label: '默认窗口' }] })],
        }
        const html = card(group)
        expect((html.match(/type="time"/g) ?? []).length, '时段分支不许抢 select 的活').toBe(0)
        expect((html.match(/<select /g) ?? []).length).toBe(1)
    })

    it('文本项照旧挂时间选择器：分支互斥不等于一刀切', () => {
        // 两段 × 起止两个时间框
        expect((card(MONITOR).match(/type="time"/g) ?? []).length).toBe(4)
    })

    it('重置序号进了时段组件的 key：序号一变就是另一个实例', () => {
        // ConfigField 不占 hook 槽位，可以直接当函数调，拿到它交给时段组件的那份 props
        const build = (resetSeq: number) => {
            const view = ConfigField({
                item: item({ key: 'FUSION_MONITOR_SESSION', label: '交易时段窗口', value: LIBRARY_WINDOW }),
                draft: { FUSION_MONITOR_SESSION: LIBRARY_WINDOW },
                editing: {},
                onDraft: () => undefined,
                onEdit: () => undefined,
                onReveal: () => undefined,
                revealable: false,
                onValidity: () => undefined,
                resetSeq,
            })
            const found = walk(view).filter((el) => el.type === SessionWindowField)
            expect(found, '文本项的时段字段必须挂 SessionWindowField').toHaveLength(1)
            return found[0]
        }

        expect(String(build(0).key)).toBe('FUSION_MONITOR_SESSION:0')
        const rebuilt = build(1)
        expect(String(rebuilt.key), '序号变了 key 必须跟着变，否则重建的还是同一个实例').toBe('FUSION_MONITOR_SESSION:1')
        // 合法性这一路也一并挂上去：页面靠它禁用保存
        expect(typeof rebuilt.props.onValidityChange).toBe('function')
    })
})

describe('系统配置页 · 时段非法时保存路径被挡住（H1 / H2）', () => {
    const CONFIG_CENTER: AdminConfigCenter = {
        groups: [
            {
                key: 'monitor',
                label: '盯盘与择时',
                hint: '分钟级轮询的交易时段窗口',
                kind: 'datasource',
                items: [item({ key: 'FUSION_MONITOR_SESSION', label: '交易时段窗口', value: LIBRARY_WINDOW })],
            },
        ],
        masked: '',
        echo_enabled: false,
        secret_count: 0,
        updated_at: '2026-11-14 10:00',
        viewer: { email: 'ops@example.com' },
    }

    async function settle() {
        for (let turn = 0; turn < 40; turn += 1) {
            await Promise.resolve()
            if (RENDER.dirty()) RENDER.round()
        }
    }

    async function mountPage() {
        RENDER.mount(AdminSysConfig as unknown as () => unknown)
        RENDER.round()
        await settle()
    }

    /** 分组卡只是元素、不跟着执行：合法性从它收到的 onValidity 报上去，走的是页面自己的那一路状态。 */
    const groupCard = (): El => {
        const found = nodes().filter((el) => el.type === GroupCard)
        expect(found, '页面上没有当前分组的分组卡').toHaveLength(1)
        return found[0]
    }

    const reportValidity = (valid: boolean) => {
        const report = groupCard().props.onValidity as (key: string, valid: boolean) => void
        expect(typeof report, '页面必须把 onValidity 交给分组卡').toBe('function')
        report('FUSION_MONITOR_SESSION', valid)
        RENDER.round()
    }

    const buttonsWith = (label: string) =>
        nodes().filter((el) => el.type === 'button' && textOf(el.props.children).includes(label))

    beforeEach(() => {
        RENDER.reset()
        vi.spyOn(adminApi, 'configCenter').mockResolvedValue(CONFIG_CENTER)
        vi.spyOn(console, 'error').mockImplementation(() => {})
    })

    afterEach(() => {
        RENDER.reset()
        vi.restoreAllMocks()
    })

    it('报不合法：保存按钮禁用、提示上屏，点保存也一个写请求都不发', async () => {
        const save = vi.spyOn(adminApi, 'saveConfigGroup')
        await mountPage()

        expect(buttonsWith('保存')).toHaveLength(1)
        buttonsWith('保存').forEach((el) => expect(el.props.disabled).toBe(false))
        expect(screenText()).not.toContain(SESSION_BLOCK_HINT)

        reportValidity(false)

        buttonsWith('保存').forEach((el) => expect(el.props.disabled, '非法草稿时保存必须点不动').toBe(true))
        expect(screenText()).toContain(SESSION_BLOCK_HINT)

        // 禁用态是给人看的；这里直接调 onClick，证明处理函数自己也会先拦下来
        ;(buttonsWith('保存')[0].props.onClick as () => void)()
        await settle()

        expect(save, '非法草稿不许安静地走完保存路径').not.toHaveBeenCalled()
        expect(screenText()).toContain(SESSION_BLOCK_HINT)
        expect(screenText(), '不许改口成「没有需要保存的修改」').not.toContain('没有需要保存的修改')
    })

    it('改回合法：保存按钮恢复可用，提示撤掉', async () => {
        await mountPage()
        reportValidity(false)
        buttonsWith('保存').forEach((el) => expect(el.props.disabled).toBe(true))

        reportValidity(true)

        buttonsWith('保存').forEach((el) => expect(el.props.disabled).toBe(false))
        expect(screenText()).not.toContain(SESSION_BLOCK_HINT)
    })

    it('重置：时段组件的序号加一（重建实例），不合法那条读数一起清掉', async () => {
        await mountPage()
        // 基线不再是 0：返修 2 起 load() 读回配置也会 bump 一次（字段随库值重建），
        // 所以这条用例盯的是「重置再 +1」，不是绝对序号
        const before = groupCard().props.resetSeq as number
        expect(before).toBeGreaterThanOrEqual(1)
        reportValidity(false)
        buttonsWith('保存').forEach((el) => expect(el.props.disabled).toBe(true))

        ;(buttonsWith('重置')[0].props.onClick as () => void)()
        RENDER.round()
        await settle()

        expect(groupCard().props.resetSeq, '序号不加一，带残留非法行的实例就不会重建').toBe(before + 1)
        buttonsWith('保存').forEach((el) => expect(el.props.disabled).toBe(false))
        expect(screenText()).not.toContain(SESSION_BLOCK_HINT)
    })
})


// ───────────────────────────────────────────────────────────────────────────────
// 返修 2（会话时段）：跨午休放行（裁定变更）、第三档预置恢复、读回配置后不留脏读数 / 字段重建、
// 回调引用每轮都变也不许让合法性上报跟着父渲染跑。
// ───────────────────────────────────────────────────────────────────────────────

describe('返修 2 · 跨午休放行与第三档预置', () => {
    beforeEach(() => {
        RENDER.reset()
    })

    afterEach(() => {
        RENDER.reset()
    })

    it('单段跨午休合法：0930-1500 判过，写回串逐字等于 0930-1500', () => {
        const committed = commitWindows(parseSessionText('0930-1500'))
        expect(committed.error).toBe('')
        expect(committed.text).toBe('0930-1500')
        // 两段的出厂窗口同样合法：这一档本来就是库里现值
        expect(commitWindows(parseSessionText('0915-1130,1300-1500')).error).toBe('')
        // 跨午休不再判红，09:30-13:30 这类也不额外拦
        expect(sessionWindowProblem(parseSessionText('09:30-13:30'))).toBe('')
        // 返修 3：时段范围一律不拦（后端照收 0800-0900 / 1500-1600），只剩时分越界与起止倒置
        expect(commitWindows(parseSessionText('0800-0900')).error).toBe('')
        expect(commitWindows(parseSessionText('1500-1600')).error).toBe('')
        expect(commitWindows(parseSessionText('2500-2700')).error).toContain('时分必须在 00:00-23:59 之间')
        expect(commitWindows(parseSessionText('1500-0930')).error).toContain('结束必须晚于开始')
    })

    it('三档预置的写回串：第三档是一段到底的 0930-1500', () => {
        expect(SESSION_PRESETS.map((preset) => preset.text)).toEqual([
            '0915-1130,1300-1500',
            '0930-1130,1300-1500',
            '0930-1500',
        ])
    })

    it('三个预置按钮点下去都写回、全程无红字：第三档写回值严格等于 0930-1500', () => {
        const { commits, validity } = mountField()
        for (const preset of SESSION_PRESETS) {
            clickLabeled(`预置 ${preset.text}`)
        }

        expect(commits).toEqual(SESSION_PRESETS.map((preset) => preset.text))
        expect(validity.every((one) => one), '三档全绿：父组件的保存按钮不会被挡').toBe(true)
        expect(screenText()).toContain('将写入 0930-1500')
        expect(screenText()).not.toContain('结束必须晚于开始')
        // 第三档是一段到底，不是上午 + 下午两段
        expect(rowSnapshot().map((row) => row.times)).toEqual([['09:30', '15:00']])
    })
})

describe('返修 2 · 回调引用每轮都变，合法性上报不许跟着渲染跑（M1）', () => {
    beforeEach(() => {
        RENDER.reset()
    })

    afterEach(() => {
        RENDER.reset()
    })

    it('父组件连渲 3 次、每轮都传新的内联回调：上报次数停在挂载那一次', () => {
        const reports: boolean[] = []
        let renders = 0
        RENDER.mount(() => {
            renders += 1
            return SessionWindowField({
                value: LIBRARY_WINDOW,
                onChange: () => undefined,
                // 内联箭头：每轮渲染都是新引用，正是页面上 (valid) => onValidity(item.key, valid) 的写法
                onValidityChange: (valid: boolean) => reports.push(valid),
            })
        })
        RENDER.round()
        expect(renders).toBe(1)
        expect(reports, '挂载报一次').toEqual([true])

        for (let n = 0; n < 3; n += 1) RENDER.round()

        expect(renders, '父组件确实重渲了 3 次').toBe(4)
        expect(reports, '回调引用变化只许落进 ref，不许再触发上报 → 父渲染不会反过来再引起上报').toEqual([true])
    })
})

describe('返修 2 · 读回配置后不留脏读数、字段重建（H1 / M2）', () => {
    const WINDOW_KEY = 'FUSION_MONITOR_SESSION'
    const TIMEOUT_KEY = 'FUSION_FETCH_TIMEOUT_SEC'

    function centerWith(monitorWindow: string, timeout = '5'): AdminConfigCenter {
        return {
            groups: [
                {
                    key: 'monitor',
                    label: '盯盘与择时',
                    hint: '分钟级轮询的交易时段窗口',
                    kind: 'datasource',
                    items: [
                        item({ key: WINDOW_KEY, label: '交易时段窗口', value: monitorWindow }),
                        item({ key: TIMEOUT_KEY, label: '拉取超时(秒)', type: 'integer', value: timeout, min: 1, max: 60 }),
                    ],
                },
            ],
            masked: '',
            echo_enabled: false,
            secret_count: 0,
            updated_at: '2026-11-14 10:00',
            viewer: { email: 'ops@example.com' },
        }
    }

    /** 服务端现在是什么：用例随时改，load() 每次都读它。 */
    let server = centerWith(LIBRARY_WINDOW)

    async function settle() {
        for (let turn = 0; turn < 40; turn += 1) {
            await Promise.resolve()
            if (RENDER.dirty()) RENDER.round()
        }
    }

    async function mountPage() {
        RENDER.mount(AdminSysConfig as unknown as () => unknown)
        RENDER.round()
        await settle()
    }

    const groupCard = (): El => {
        const found = nodes().filter((el) => el.type === GroupCard)
        expect(found, '页面上没有当前分组的分组卡').toHaveLength(1)
        return found[0]
    }

    const reportValidity = (valid: boolean) => {
        const report = groupCard().props.onValidity as (key: string, valid: boolean) => void
        expect(typeof report, '页面必须把 onValidity 交给分组卡').toBe('function')
        report(WINDOW_KEY, valid)
        RENDER.round()
    }

    const buttonsWith = (label: string) =>
        nodes().filter((el) => el.type === 'button' && textOf(el.props.children).includes(label))

    /** 页面交给分组卡的草稿与序号，按 ConfigField 的真实用法还原出时段字段那一份 props。 */
    function sessionField(): El {
        const handed = groupCard().props
        const group = handed.group as AdminConfigGroup
        const view = ConfigField({
            item: group.items.find((one) => one.key === WINDOW_KEY) as AdminConfigItem,
            draft: handed.draft as Record<string, string>,
            editing: false,
            onDraft: () => undefined,
            onEdit: () => undefined,
            onReveal: () => undefined,
            revealable: false,
            onValidity: handed.onValidity as (key: string, valid: boolean) => void,
            resetSeq: handed.resetSeq as number,
        })
        const found = walk(view).filter((el) => el.type === SessionWindowField)
        expect(found, '时段分支必须挂 SessionWindowField').toHaveLength(1)
        return found[0]
    }

    /** 导入这条路：点开弹窗、把内容填进 textarea、走 FormDialog 的提交回调。 */
    function submitImportWith(content: string) {
        ;(buttonsWith('导入配置')[0].props.onClick as () => void)()
        RENDER.round()
        const areas = nodes().filter((el) => el.type === 'textarea')
        expect(areas, '导入弹窗里必须有一个 textarea').toHaveLength(1)
        ;(areas[0].props.onChange as (event: { target: { value: string } }) => void)({ target: { value: content } })
        RENDER.round()
        const dialog = nodes().filter((el) => el.type === FormDialog)
        expect(dialog, '导入弹窗必须挂 FormDialog').toHaveLength(1)
        ;(dialog[0].props.onSubmit as () => void)()
    }

    beforeEach(() => {
        RENDER.reset()
        server = centerWith(LIBRARY_WINDOW)
        vi.spyOn(adminApi, 'configCenter').mockImplementation(() => Promise.resolve(server))
        vi.spyOn(console, 'error').mockImplementation(() => {})
    })

    afterEach(() => {
        RENDER.reset()
        vi.restoreAllMocks()
    })

    it('非法 → 禁保存 → 改回合法 → 保存成功：load() 之后保存按钮可用（H1）', async () => {
        const save = vi.spyOn(adminApi, 'saveConfigGroup').mockImplementation(() =>
            Promise.resolve({
                ok: true,
                message: '',
                saved: 1,
                skipped: [],
                group: server.groups[0],
                viewer: { email: 'ops@example.com' },
            })
        )
        await mountPage()

        reportValidity(false)
        buttonsWith('保存').forEach((el) => expect(el.props.disabled, '非法草稿时保存点不动').toBe(true))

        reportValidity(true)
        buttonsWith('保存').forEach((el) => expect(el.props.disabled).toBe(false))

        ;(groupCard().props.onDraft as (key: string, value: string) => void)(TIMEOUT_KEY, '30')
        RENDER.round()
        server = centerWith(LIBRARY_WINDOW, '30')

        ;(buttonsWith('保存')[0].props.onClick as () => void)()
        await settle()

        expect(save, '合法草稿必须真的走到写请求').toHaveBeenCalledTimes(1)
        expect(buttonsWith('保存')).toHaveLength(1)
        buttonsWith('保存').forEach((el) =>
            expect(el.props.disabled, 'save 成功后 load() 重铺草稿，保存按钮不许继续灰着').toBe(false)
        )
        expect(screenText()).not.toContain(SESSION_BLOCK_HINT)
    })

    it('导入配置后字段换实例、读的是新库值，脏的「不合法」读数一并清掉（H1 / M2）', async () => {
        vi.spyOn(adminApi, 'importConfig').mockResolvedValue({
            ok: true,
            message: '',
            saved: 1,
            skipped: [],
            ignored: [],
            groups: [],
            viewer: { email: 'ops@example.com' },
        })
        await mountPage()
        expect(String(sessionField().key), '首次 load() 已经把序号从 0 推到 1').toBe(`${WINDOW_KEY}:1`)

        // 字段报过「当前草稿不合法」，随后库值被导入换掉 —— 这条读数必须跟着旧草稿一起清
        reportValidity(false)
        buttonsWith('保存').forEach((el) => expect(el.props.disabled).toBe(true))

        server = centerWith('0930-1500')
        submitImportWith('{"groups":{"datasource":{"FUSION_MONITOR_SESSION":"0930-1500"}}}')
        await settle()

        const after = sessionField()
        expect(String(after.key), 'load() 必须 bump 序号：只换 value，字段实例还活着就显示旧行').toBe(`${WINDOW_KEY}:2`)
        expect(String(after.props.value), '新库值必须落到草稿上').toBe('0930-1500')
        buttonsWith('保存').forEach((el) =>
            expect(el.props.disabled, '脏读数没清掉，保存会永久禁用').toBe(false)
        )
        expect(screenText()).not.toContain(SESSION_BLOCK_HINT)

        // 拿页面刚交出来的那份 value 真挂一次：行就是新库值，不是上一次的两行
        RENDER.reset()
        RENDER.mount(() => SessionWindowField({ value: String(after.props.value), onChange: () => undefined }))
        RENDER.round()
        expect(rowSnapshot().map((row) => row.times)).toEqual([['09:30', '15:00']])
    })
})

// ───────────────────────────────────────────────────────────────────────────────
// 返修 3（会话时段）：前端校验与后端对齐（不再硬拦 0915-1500）、切导航分组不残留合法性读数、
// 秒级时间戳截断而不是清空。卡面第 3 节六条逐条落成用例。
// ───────────────────────────────────────────────────────────────────────────────

describe('返修 3 · 后端可写的值前端不拦', () => {
    it('1000-1600 / 0900-1130 都判合法且写回串逐字相等', () => {
        const late = commitWindows(parseSessionText('1000-1600'))
        expect(late.error).toBe('')
        expect(late.text).toBe('1000-1600')

        const early = commitWindows(parseSessionText('0900-1130'))
        expect(early.error).toBe('')
        expect(early.text).toBe('0900-1130')

        // 全天边界也照后端放行：证明没有把范围校验换个名字留在前端
        expect(commitWindows(parseSessionText('0000-2359')).error).toBe('')
        expect(commitWindows(parseSessionText('1130-1300')).error).toBe('')
    })
})

describe('返修 3 · 后端拒的值前端也拒', () => {
    it('起止倒置 / 时分越界 / 缺结束：三条都不给写回串，并说清楚是哪一段', () => {
        const reversed = commitWindows(parseSessionText('1100-1000'))
        expect(reversed.text).toBe('')
        expect(reversed.error).toBe('第 1 段：结束必须晚于开始，时段不许跨天')

        const overflow = commitWindows(parseSessionText('2500-2700'))
        expect(overflow.text).toBe('')
        expect(overflow.error).toBe('第 1 段：时分必须在 00:00-23:59 之间：25:00')

        // 缺结束（只有一个 09:15）：解析不出区间，落成空行由校验点出来
        const half = commitWindows(parseSessionText('09:15'))
        expect(half.text).toBe('')
        expect(half.error).toBe('第 1 段：起止时刻都要选到分钟')
    })
})

describe('返修 3 · 秒级时间戳截断而不是清空（M2）', () => {
    beforeEach(() => {
        RENDER.reset()
    })

    afterEach(() => {
        RENDER.reset()
    })

    it("writeClock('09:15:30') 给 '0915'：秒照截，不丢整行", () => {
        expect(writeClock('09:15:30')).toBe('0915')
        // 顺手钉住两种不带秒的写法，别为了容忍秒把原来认得的形状弄坏
        expect(writeClock('09:15')).toBe('0915')
        expect(writeClock('091530')).toBe('0915')
        expect(writeClock('09:1')).toBe('')
    })

    it('浏览器真回 09:15:30 时：该行不是空行，写回串照旧是库值', () => {
        const { commits, validity } = mountField()
        typeClock('第 1 段开始时间', '09:15:30')

        expect(rowSnapshot()[0].times, '整行被清空就是丢用户输入').toEqual(['09:15', '11:30'])
        expect(commits).toEqual([LIBRARY_WINDOW])
        expect(validity[validity.length - 1]).toBe(true)
        expect(screenText()).not.toContain('起止时刻都要选到分钟')
    })
})

describe('返修 3 · 切导航分组不残留合法性读数（M1）', () => {
    const CONFIG_CENTER: AdminConfigCenter = {
        groups: [
            {
                key: 'monitor',
                label: '盯盘与择时',
                hint: '分钟级轮询的交易时段窗口',
                kind: 'datasource',
                items: [item({ key: 'FUSION_MONITOR_SESSION', label: '交易时段窗口', value: LIBRARY_WINDOW })],
            },
        ],
        masked: '',
        echo_enabled: false,
        secret_count: 0,
        updated_at: '2026-11-14 10:00',
        viewer: { email: 'ops@example.com' },
    }

    async function settle() {
        for (let turn = 0; turn < 40; turn += 1) {
            await Promise.resolve()
            if (RENDER.dirty()) RENDER.round()
        }
    }

    async function mountPage() {
        RENDER.mount(AdminSysConfig as unknown as () => unknown)
        RENDER.round()
        await settle()
    }

    const groupCard = (): El => {
        const found = nodes().filter((el) => el.type === GroupCard)
        expect(found, '页面上没有当前分组的分组卡').toHaveLength(1)
        return found[0]
    }

    const reportValidity = (valid: boolean) => {
        const report = groupCard().props.onValidity as (key: string, valid: boolean) => void
        expect(typeof report, '页面必须把 onValidity 交给分组卡').toBe('function')
        report('FUSION_MONITOR_SESSION', valid)
        RENDER.round()
    }

    const navItem = (label: string): El => {
        const found = nodes().filter(
            (el) =>
                el.type === 'div' &&
                String(el.props.className ?? '').includes('admin-settings-item') &&
                textOf(el.props.children).includes(label)
        )
        expect(found, `找不到导航项「${label}」`).toHaveLength(1)
        return found[0]
    }

    const clickNav = (label: string) => {
        ;(navItem(label).props.onClick as () => void)()
        RENDER.round()
    }

    const buttonsWith = (label: string) =>
        nodes().filter((el) => el.type === 'button' && textOf(el.props.children).includes(label))

    beforeEach(() => {
        RENDER.reset()
        vi.spyOn(adminApi, 'configCenter').mockResolvedValue(CONFIG_CENTER)
        vi.spyOn(console, 'error').mockImplementation(() => {})
    })

    afterEach(() => {
        RENDER.reset()
        vi.restoreAllMocks()
    })

    it('改非法 → 切分组 → 切回：保存按钮可用（不是永久灰着）', async () => {
        await mountPage()

        reportValidity(false)
        buttonsWith('保存').forEach((el) => expect(el.props.disabled, '非法草稿时保存点不动').toBe(true))
        expect(screenText()).toContain(SESSION_BLOCK_HINT)

        clickNav('财务参数')
        clickNav('业务参数')

        expect(buttonsWith('保存')).toHaveLength(1)
        buttonsWith('保存').forEach((el) =>
            expect(el.props.disabled, '切组后那条 false 没人改得回来，保存会永久灰着').toBe(false)
        )
        expect(screenText()).not.toContain(SESSION_BLOCK_HINT)
    })

    it('点当前分组不清读数：那个字段还在屏幕上，它的判定还算数', async () => {
        await mountPage()
        reportValidity(false)
        buttonsWith('保存').forEach((el) => expect(el.props.disabled).toBe(true))

        clickNav('业务参数')

        buttonsWith('保存').forEach((el) => expect(el.props.disabled, '原地再点一次不许把红字解锁').toBe(true))
        expect(screenText()).toContain(SESSION_BLOCK_HINT)
    })
})

describe('返修 3 · 三档预置仍可保存', () => {
    beforeEach(() => {
        RENDER.reset()
    })

    afterEach(() => {
        RENDER.reset()
    })

    it('三档逐档点下去都写回、全程无红字，写回串与预置文本逐字相等', () => {
        const { commits, validity } = mountField()
        for (const preset of SESSION_PRESETS) {
            clickLabeled(`预置 ${preset.text}`)
        }
        expect(commits).toEqual(['0915-1130,1300-1500', '0930-1130,1300-1500', '0930-1500'])
        expect(validity.every((one) => one)).toBe(true)
        expect(screenText()).not.toContain('结束必须晚于开始')
        expect(screenText()).toContain('将写入 0930-1500')
    })
})

// ───────────────────────────────────────────────────────────────────────────────
// C-22 ②：模型接入卡的 key 只跟「用户点重置」，不跟数据重读。这张卡里有几项不来自 props、
// 明确设计为跨渲染存活的状态（手填地址、连通性测试结果、清除密钥提示），读一次配置就重挂
// 一次等于无故清空它们；而重置要的恰恰是「把这一屏残留全部丢掉」，那一条不能一起丢掉。
// ───────────────────────────────────────────────────────────────────────────────

describe('C-22 ② · 模型接入卡只跟着「用户点重置」重开实例', () => {
    const PROVIDER_KEY = 'TA_LLM_PROVIDER'
    const BASE_URL_KEY = 'TA_BASE_URL'
    const QUICK_KEY = 'TA_LLM_QUICK'
    const DEEP_KEY = 'TA_LLM_DEEP'
    const KEY_FIELD = 'TA_API_KEY'

    function centerWith(names: { provider?: string; quick?: string } = {}): AdminConfigCenter {
        return {
            groups: [
                {
                    key: 'model',
                    label: '模型接入',
                    hint: '平台兜底模型',
                    kind: 'credentials',
                    items: [
                        item({ key: PROVIDER_KEY, label: '模型厂商', value: names.provider ?? 'openai' }),
                        item({ key: BASE_URL_KEY, label: 'Base URL', value: 'https://api.example.com/v1' }),
                        item({ key: QUICK_KEY, label: '常规模型 · 轻量任务', value: names.quick ?? 'gpt-4.1-mini' }),
                        item({ key: DEEP_KEY, label: '推理模型 · 复杂任务', value: 'gpt-4.1' }),
                        item({ key: KEY_FIELD, label: '模型 Key', type: 'password', secret: true, value: '••••••••', configured: true }),
                    ],
                },
            ],
            masked: '',
            echo_enabled: false,
            secret_count: 1,
            updated_at: '2026-11-18 10:00',
            viewer: { email: 'ops@example.com' },
        }
    }

    /** 服务端现在是什么：用例随时改，load() 每次都读它。 */
    let server = centerWith()

    async function settle() {
        for (let turn = 0; turn < 40; turn += 1) {
            await Promise.resolve()
            if (RENDER.dirty()) RENDER.round()
        }
    }

    async function mountPage() {
        RENDER.mount(AdminSysConfig as unknown as () => unknown)
        RENDER.round()
        await settle()
    }

    const groupCard = (): El => {
        const found = nodes().filter((el) => el.type === GroupCard)
        expect(found, '页面上没有当前分组的分组卡').toHaveLength(1)
        return found[0]
    }

    const buttonsWith = (label: string) =>
        nodes().filter((el) => el.type === 'button' && textOf(el.props.children).includes(label))

    /** 页面交给分组卡的那份 props 原样喂回 GroupCard：拿到的就是真正挂上去的那个元素。 */
    function modelCard(): El {
        const handed = groupCard().props as unknown as GroupCardProps
        const view = GroupCard(handed) as El
        expect(view.type, '模型分组的卡片必须是模型接入卡').toBe(ModelAccessCard)
        return view
    }

    const loadDrivenKey = (): string => `model:${String(groupCard().props.resetSeq)}`

    beforeEach(() => {
        RENDER.reset()
        server = centerWith()
        vi.spyOn(adminApi, 'configCenter').mockImplementation(() => Promise.resolve(server))
        vi.spyOn(adminApi, 'importConfig').mockResolvedValue({
            ok: true,
            message: '',
            saved: 1,
            skipped: [],
            ignored: [],
            groups: [],
            viewer: { email: 'ops@example.com' },
        })
        vi.spyOn(console, 'error').mockImplementation(() => {})
    })

    afterEach(() => {
        RENDER.reset()
        vi.restoreAllMocks()
    })

    it('页面挂载与配置重读都不换实例；只有点「重置」才换', async () => {
        await mountPage()
        const mounted = String(modelCard().key)
        expect(mounted, '挂载时是第一个实例').toBe('model:0')

        // 数据重读（导入一份配置会走 load()）：字段那一路照旧要重建，卡片这一路不许动
        const fieldsBefore = groupCard().props.resetSeq as number
        server = centerWith({ quick: 'gpt-4.1' })
        ;(buttonsWith('导入配置')[0].props.onClick as () => void)()
        RENDER.round()
        const areas = nodes().filter((el) => el.type === 'textarea')
        ;(areas[0].props.onChange as (event: { target: { value: string } }) => void)({
            target: { value: '{"groups":{"model":{"TA_LLM_QUICK":"gpt-4.1"}}}' },
        })
        RENDER.round()
        const dialog = nodes().filter((el) => el.type === FormDialog)
        ;(dialog[0].props.onSubmit as () => void)()
        await settle()

        expect(groupCard().props.resetSeq as number, '字段那一路照旧随库值重建（M2 不回退）').toBe(fieldsBefore + 1)
        expect(String(modelCard().key), '配置重读不许换掉模型接入卡的实例').toBe(mounted)
        // 旧写法拼的就是下面这个数：它跟数据重读一起 bump，读一次配置卡片就重挂一次
        expect(loadDrivenKey(), '旧写法在这一次重读时已经换了实例').not.toBe(mounted)

        // 用户点重置：这一屏残留全部丢掉，卡片照旧要换实例（G-1C-02 不复发）
        ;(buttonsWith('重置')[0].props.onClick as () => void)()
        RENDER.round()
        await settle()
        expect(String(modelCard().key), '重置必须换实例，否则手填地址 / 测试结果会留在屏幕上').toBe('model:1')
        expect(modelCard().props.draft, '重置后草稿回到库值').toMatchObject({ [QUICK_KEY]: 'gpt-4.1' })
    })
})

// ───────────────────────────────────────────────────────────────────────────────
// T6-1：龙虎榜「数据供应商链」由自由文本框改为有序多选（仅枚举候选）。
// 断言的落点：候选只来自后端下发的 options、显示中文名而值是 provider 名、
// 该键渲染出的 input[type="text"] 数为 0、空选择合法（= 出厂默认链）、顺序即存储顺序。
// ───────────────────────────────────────────────────────────────────────────────

describe('系统配置页 · 数据供应商链改有序多选（T6-1）', () => {
    const CHAIN_KEY = CHAIN_KEYS[0]

    /** 后端下发的三个 provider：值与顺序照 `fusion/longhubang/fetch.py` 的注册表，中文名照 `PROVIDER_LABELS`。 */
    const PROVIDERS = [
        { value: 'lhb_akshare', label: 'AKShare' },
        { value: 'lhb_exchange', label: '交易所官方' },
        { value: 'lhb_tushare', label: 'TuShare' },
    ]

    const asItem = (overrides: Partial<AdminConfigItem> = {}): AdminConfigItem =>
        item({ key: CHAIN_KEY, label: '数据供应商链', value: '', options: PROVIDERS, ...overrides })

    const fieldHtml = (overrides: Partial<AdminConfigItem> = {}) => {
        const target = asItem(overrides)
        return renderToStaticMarkup(
            <ConfigField
                item={target}
                draft={{ [CHAIN_KEY]: String(target.value ?? '') }}
                editing={{}}
                onDraft={() => undefined}
                onEdit={() => undefined}
                onReveal={() => undefined}
                revealable={false}
            />
        )
    }

    it('这一项不再落文本框：input[type="text"] 数为 0（空选择与已选两种状态都要数）', () => {
        expect((fieldHtml({ value: '' }).match(/type="text"/g) ?? []).length, '空选择').toBe(0)
        expect(
            (fieldHtml({ value: 'lhb_tushare,lhb_exchange' }).match(/type="text"/g) ?? []).length,
            '已选两项'
        ).toBe(0)
    })

    it('ConfigField 对这个键挂 ChainSelectField，草稿值原样传下去', () => {
        const view = ConfigField({
            item: asItem({ value: 'lhb_tushare' }),
            draft: { [CHAIN_KEY]: 'lhb_tushare' },
            editing: {},
            onDraft: () => undefined,
            onEdit: () => undefined,
            onReveal: () => undefined,
            revealable: false,
        })
        const found = walk(view).filter((el) => el.type === ChainSelectField)
        expect(found, '链键必须挂有序多选').toHaveLength(1)
        expect(found[0].props.value).toBe('lhb_tushare')
        expect(found[0].props.item).toMatchObject({ options: PROVIDERS })
    })

    /**
     * 把 ConfigField 挂起来，并在每次写回后按新值重画一帧：运营连着点三下，页面就跟着走三帧。
     * `field` 是首次挂载交给 ChainSelectField 的那份 props，其余读取器都取最近一帧。
     */
    function mounted(value: string) {
        const received: string[] = []
        let current = value
        const draw = () => {
            const view = ConfigField({
                item: asItem({ value: current }),
                draft: { [CHAIN_KEY]: current },
                editing: {},
                onDraft: (_key: string, next: string) => {
                    received.push(next)
                    current = next
                    frame = draw()
                },
                onEdit: () => undefined,
                onReveal: () => undefined,
                revealable: false,
            })
            const field = walk(view).filter((el) => el.type === ChainSelectField)[0]
            expect(field, '链键必须挂有序多选').toBeTruthy()
            const tree = walk((field.type as Draw)(field.props))
            // 追加的唯一入口：待选下拉自己的 onChange（选完回到占位项，组件不另存状态）
            const select = tree.filter(
                (el) => el.type === 'select' && el.props['aria-label'] === '选择数据供应商…'
            )[0]
            return { field, tree, select }
        }
        let frame = draw()
        const first = frame.field
        const click = (label: string) => {
            const button = frame.tree.filter((el) => el.props['aria-label'] === label)[0]
            expect(button, `找不到按钮「${label}」`).toBeTruthy()
            ;(button.props.onClick as () => void)()
        }
        const pick = (next: string) => {
            expect(frame.select, '找不到待选下拉「选择数据供应商…」').toBeTruthy()
            ;(frame.select!.props.onChange as (event: { target: { value: string } }) => void)({
                target: { value: next },
            })
        }
        // 下拉只列未选项：占位项（value 空串）是提示，不算候选
        const optionValues = () =>
            walk(frame.select!.props.children)
                .filter((el) => el.type === 'option' && el.props.value !== '')
                .map((el) => el.props.value)
        return { field: first, click, pick, optionValues, received }
    }

    it('ConfigField 对这个键挂 ChainSelectField，草稿值原样传下去', () => {
        const { field } = mounted('lhb_tushare')
        expect(field.props.value).toBe('lhb_tushare')
        expect(field.props.item).toMatchObject({ options: PROVIDERS })
    })

    it('候选只能从后端 options 里点：中文名上屏，写库的仍是 provider 名', () => {
        const html = fieldHtml({ value: '' })
        expect(html).toContain('AKShare')
        expect(html).toContain('交易所官方')
        expect(html).toContain('TuShare')
        // 空选择不是错误：写明它表示「按出厂默认链取数」
        expect(html).toContain('出厂默认链')
        // 待选下拉的可访问名固定：用例靠它定位控件，读屏也听到同一句
        expect(html).toContain('aria-label="选择数据供应商…"')

        // 在下拉里选中文名那一项，写回的是 provider 名：中文名只上屏，不进库
        const { pick, received } = mounted('')
        pick('lhb_tushare')
        expect(received).toEqual(['lhb_tushare'])
    })

    it('顺序即生效顺序：第一项在前，下拉追加 / 移除 / 清空都只动顺序这一个事实', () => {
        const html = fieldHtml({ value: 'lhb_tushare,lhb_exchange' })
        const tushare = html.indexOf('TuShare')
        const exchange = html.indexOf('交易所官方')
        expect(tushare).toBeGreaterThan(-1)
        expect(exchange).toBeGreaterThan(-1)
        expect(tushare, '选中顺序就是上屏顺序，不排序').toBeLessThan(exchange)

        const { click, pick, optionValues, received } = mounted('lhb_tushare,lhb_exchange')
        // 已在链上的不再出现在候选里，只剩没选的那个
        expect(optionValues(), '下拉只列未选项').toEqual(['lhb_akshare'])

        pick('lhb_akshare')
        click('移除第 1 项 lhb_tushare')
        click('清空（回到出厂默认链）')
        expect(received).toEqual(['lhb_tushare,lhb_exchange,lhb_akshare', 'lhb_exchange,lhb_akshare', ''])
    })

    it('编排动作都是纯函数：上下移不环回、移除只删一项、重名不重复加、空选择给空串', () => {
        expect(parseChainNames(' lhb_akshare ,, lhb_tushare ')).toEqual(['lhb_akshare', 'lhb_tushare'])
        // 运行期 split_names 本来就去重：旧文本框存过的「同名两遍」不许在页面上铺两行
        expect(parseChainNames('lhb_tushare,lhb_tushare,lhb_exchange')).toEqual(['lhb_tushare', 'lhb_exchange'])
        expect(formatChainNames(parseChainNames('lhb_tushare,lhb_exchange'))).toBe('lhb_tushare,lhb_exchange')
        expect(formatChainNames(parseChainNames('')), '空选择 = 出厂默认链').toBe('')
        expect(moveChainName(['lhb_akshare', 'lhb_exchange', 'lhb_tushare'], 2, -1)).toEqual([
            'lhb_akshare',
            'lhb_tushare',
            'lhb_exchange',
        ])
        expect(moveChainName(['lhb_akshare', 'lhb_exchange'], 0, -1), '到边界原样返回').toEqual([
            'lhb_akshare',
            'lhb_exchange',
        ])
        expect(removeChainName(['lhb_akshare', 'lhb_exchange'], 0)).toEqual(['lhb_exchange'])
        expect(appendChainName(['lhb_akshare'], 'lhb_akshare'), '同一个源跑两遍没有意义').toEqual(['lhb_akshare'])
        expect(appendChainName(['lhb_akshare'], 'lhb_tushare')).toEqual(['lhb_akshare', 'lhb_tushare'])
    })

    it('写得清写回口径：旧的主源 / 降级源链不再独立编辑，由这条链保存时写回', () => {
        // 旧两键已从界面退场，必须说清它们还在、且由链写回，否则运营会以为库里有两套写法
        const html = fieldHtml({ value: '' })
        expect(html).toContain('保存时同步写回「主源」与「降级源链」两个旧键')
        expect(html).toContain('界面不再单独展示它们')
    })

    it('后端没下发 options（旧后端 / 半截响应）时不白屏，按没有候选处理', () => {
        const html = fieldHtml({ value: '', options: [] })
        expect(html).toContain('后端未下发候选供应商')
        expect(html).toContain('出厂默认链')
    })

    it('空选择的文案说清运行期按什么取数：出厂默认链，旧两键仍参与装配', () => {
        const html = fieldHtml({ value: '' })
        expect(html).toContain('留空时按出厂默认链取数')
        expect(html).toContain('旧的主源 / 降级源链仍参与装配')
    })

    it('库值里有候选之外的名字：照样铺出来，但要标「不在候选里」，不假装它合法', () => {
        const html = fieldHtml({ value: 'lhb_tushare,lhb_legacy' })
        expect(html).toContain('lhb_legacy')
        expect(html).toContain('不在候选里')
        // 只在候选之外的那一行标：正常那一行不许挂同一个提示
        expect((html.match(/不在候选里/g) ?? []).length).toBe(1)
        // 后端会拒收它，所以必须留得住「移除」这条出路
        expect(html).toContain('aria-label="移除第 2 项 lhb_legacy"')
    })

    it('分支互斥：这一项被声明成 secret 时走密码框，不抢链多选的活', () => {
        const html = fieldHtml({ type: 'password', secret: true, value: '••••••••', configured: true })
        expect((html.match(/type="password"/g) ?? []).length).toBe(1)
        expect(html).not.toContain('出厂默认链')
    })
})

describe('系统配置页 · 启用通道改多选枚举（V2 条8）', () => {
    const CHANNEL_KEY = 'FUSION_NOTIFY_CHANNELS'

    /** 后端下发的四个通道：值与 `fusion/adapters/notify_router.py` 的 CHANNELS 一致，显示名照注册表。 */
    const CHANNELS = [
        { value: 'email', label: '邮件' },
        { value: 'wecom', label: '企业微信' },
        { value: 'dingtalk', label: '钉钉' },
        { value: 'feishu', label: '飞书' },
    ]

    const asItem = (overrides: Partial<AdminConfigItem> = {}): AdminConfigItem =>
        item({ key: CHANNEL_KEY, label: '启用通道', type: 'multiselect', options: CHANNELS, ...overrides })

    const fieldHtml = (overrides: Partial<AdminConfigItem> = {}) => {
        const target = asItem(overrides)
        return renderToStaticMarkup(
            <ConfigField
                item={target}
                draft={{ [CHANNEL_KEY]: String(target.value ?? '') }}
                editing={{}}
                onDraft={() => undefined}
                onEdit={() => undefined}
                onReveal={() => undefined}
                revealable={false}
            />
        )
    }

    it('这一项不再落文本框：input[type="text"] 数为 0（空选与已选两种状态都要数）', () => {
        expect((fieldHtml({ value: '' }).match(/type="text"/g) ?? []).length, '空选').toBe(0)
        expect((fieldHtml({ value: 'email,wecom' }).match(/type="text"/g) ?? []).length, '已选两项').toBe(0)
    })

    /** 把 ConfigField 挂起来：拿到它交给 MultiSelectField 的那份 props，再执行组件本身拿到按钮。 */
    function mounted(value: string) {
        const received: string[] = []
        const view = ConfigField({
            item: asItem({ value }),
            draft: { [CHANNEL_KEY]: value },
            editing: {},
            onDraft: (_key: string, next: string) => received.push(next),
            onEdit: () => undefined,
            onReveal: () => undefined,
            revealable: false,
        })
        const field = walk(view).filter((el) => el.type === MultiSelectField)[0]
        expect(field, '多选项必须挂 MultiSelectField').toBeTruthy()
        const tree = walk((field.type as Draw)(field.props))
        const click = (label: string) => {
            const button = tree.filter((el) => el.props['aria-label'] === label)[0]
            expect(button, `找不到按钮「${label}」`).toBeTruthy()
            ;(button.props.onClick as () => void)()
        }
        return { field, tree, click, received }
    }

    it('ConfigField 对 multiselect 项挂 MultiSelectField，草稿值原样传下去', () => {
        const { field } = mounted('email')
        expect(field.props.value).toBe('email')
        expect(field.props.item).toMatchObject({ type: 'multiselect', options: CHANNELS })
    })

    it('候选只能从后端 options 里点：中文名上屏，写库的仍是通道名', () => {
        const html = fieldHtml({ value: '' })
        expect(html).toContain('邮件')
        expect(html).toContain('企业微信')
        expect(html).toContain('飞书')

        const { click, received } = mounted('')
        click('选择通道 邮件')
        expect(received).toEqual(['email'])
    })

    it('再点一次取消选中；空选择合法（= 所有通道都不开放）', () => {
        const { click, received } = mounted('email')
        click('取消通道 邮件')
        expect(received).toEqual([''])
    })

    it('已选那一项带 active 标记，未选的不带', () => {
        const html = fieldHtml({ value: 'email' })
        expect((html.match(/tag active/g) ?? []).length).toBe(1)
        expect(fieldHtml({ value: 'email,feishu' }).match(/tag active/g)?.length).toBe(2)
    })

    it('后端没下发候选（旧后端 / 半截响应）时不白屏，给一句提示', () => {
        const html = fieldHtml({ value: '', options: [] })
        expect(html).toContain('后端未下发候选')
    })
})



describe('系统配置页 · 分组按 section 合并（V2 条9 / 条10）', () => {
    type SectionedGroup = AdminConfigGroup & { section?: string; order?: number }
    const group = (key: string, label: string, section: string, order: number): SectionedGroup => ({
        key,
        label,
        hint: '',
        kind: 'datasource',
        section,
        order,
        items: [],
    })

    const GROUPS: SectionedGroup[] = [
        group('monitor', '盯盘与择时', 'business_params', 70),
        group('macro', '宏观周期', 'suppliers', 30),
        group('quota', '免费期配额', 'business_params', 40),
        group('model', '平台兜底模型接入', 'system', 10),
        group('longhubang', '龙虎榜', 'suppliers', 10),
        group('broker', '券商通道', 'system', 40),
        group('datasource', '数据源凭据与参数', 'system', 20),
        group('proxy', '代理IP配置', 'system', 30),
        group('notify', '通知通道与告警策略', 'business_params', 30),
        group('sector', '板块轮动', 'suppliers', 20),
        group('site', '站点与链接', 'business_params', 20),
        group('polling', '采集与轮询参数', 'business_params', 50),
        group('trading', '交易与风控', 'business_params', 60),
        group('switches', '功能开关', 'switches', 10),
    ]

    it('系统参数的页内顺序：模型接入 → 数据源凭据 → 代理IP配置 → 券商通道', () => {
        expect(orderedSectionGroups(GROUPS, 'system').map((row) => row.key)).toEqual([
            'model',
            'datasource',
            'proxy',
            'broker',
        ])
    })

    it('业务参数的页内顺序：站点与链接 → 通知 → 配额 → 轮询 → 交易 → 盯盘', () => {
        expect(orderedSectionGroups(GROUPS, 'business_params').map((row) => row.key)).toEqual([
            'site',
            'notify',
            'quota',
            'polling',
            'trading',
            'monitor',
        ])
    })

    it('数据供应商链三块顺序不变：龙虎榜 → 板块轮动 → 宏观周期', () => {
        expect(orderedSectionGroups(GROUPS, 'suppliers').map((row) => row.key)).toEqual([
            'longhubang',
            'sector',
            'macro',
        ])
    })

    it('左侧导航四个分区（系统参数 → 业务参数 → 数据供应商链 → 功能开关），财务参数仍插在功能开关之前', () => {
        expect(SECTION_NAV.map((row) => row.key)).toEqual(['system', 'business_params', 'suppliers', 'switches'])
        expect(SECTION_NAV.map((row) => row.label)).not.toContain('日志与审计')
        expect(pageHtml).toContain('系统参数')
        expect(pageHtml).toContain('业务参数')
        expect(pageHtml).toContain('数据供应商链')
        expect(pageHtml).toContain('财务参数')
        // 改名后旧标题不再作为导航项出现
        expect(pageHtml).not.toContain('运营业务参数')
        expect(pageHtml).not.toContain('支付渠道')
    })

    it('有序链键只保留龙虎榜整链与宏观链（旧主备两键不再独立编辑）', () => {
        expect(CHAIN_KEYS).toEqual([
            'FUSION_LONGHUBANG_CHAIN',
            'FUSION_MACRO_CHAIN',
            'FUSION_DATA_CHAIN',
        ])
        expect(HIDDEN_LEGACY_CHAIN_KEYS).toEqual([
            'FUSION_MACRO_PRIMARY',
            'FUSION_MACRO_FALLBACKS',
            'FUSION_LONGHUBANG_PRIMARY',
            'FUSION_LONGHUBANG_FALLBACKS',
        ])
    })

    it('宏观旧两键不上屏：只渲一条有序链与新鲜度', () => {
        const macro: SectionedGroup = {
            key: 'macro',
            label: '宏观周期',
            hint: '主源与降级链 · 宏观数据新鲜度',
            kind: 'datasource',
            section: 'suppliers',
            order: 30,
            items: [
                item({
                    key: 'FUSION_MACRO_CHAIN',
                    label: '数据供应商链',
                    type: 'multiselect',
                    options: [
                        { value: 'macro_official', label: 'macro_official' },
                        { value: 'nbs', label: 'nbs' },
                    ],
                }),
                item({ key: 'FUSION_MACRO_PRIMARY', label: '主源', value: 'macro_official' }),
                item({ key: 'FUSION_MACRO_FALLBACKS', label: '降级源链', value: 'akshare,nbs' }),
                item({ key: 'FUSION_MACRO_STALE_DAYS', label: '数据过期天数', type: 'integer', value: 30 }),
            ],
        }
        expect(MACRO_LEGACY_KEYS).toEqual(['FUSION_MACRO_PRIMARY', 'FUSION_MACRO_FALLBACKS'])
        const html = card(macro)
        expect(html).toContain('数据供应商链')
        expect(html).toContain('数据过期天数')
        // 旧两键若上屏会是两个文本框；可见项里只有一条多选 + 一个数字框。
        expect(html.split('type="text"').length - 1).toBe(0)
    })
})

describe('系统配置页 · 数据源降级链卡（卡U1）', () => {
    const CHAIN = item({
        key: 'FUSION_DATA_CHAIN',
        label: '数据供应商总优先序',
        type: 'multiselect',
        value: 'lhb_exchange,akshare',
        options: [
            { value: 'lhb_exchange', label: '交易所官方' },
            { value: 'akshare', label: 'AKShare' },
            { value: 'tushare', label: 'TuShare' },
        ],
    })
    const GROUP: AdminConfigGroup = {
        key: 'data_chain',
        label: '数据源降级链',
        hint: '全项目唯一链入口：各字段只取自己支持的源，按本表顺序尝试',
        kind: 'datasource',
        items: [CHAIN],
    }
    const FIELDS = {
        draft: { FUSION_DATA_CHAIN: 'lhb_exchange,akshare' },
        editing: {},
        onDraft: () => undefined,
        onEdit: () => undefined,
        onReveal: () => undefined,
        revealable: false,
    }
    const PARAMS = [
        {
            item: item({
                key: 'FUSION_LONGHUBANG_TOP_N',
                label: '取数条数',
                type: 'integer',
                value: 20,
                min: 1,
                max: 100,
                description: '单次取回的席位条目数，上限 100。',
            }),
            groupLabel: '龙虎榜',
        },
        {
            item: item({
                key: 'FUSION_SECTOR_TOP_N',
                label: '取数条数',
                type: 'integer',
                value: 20,
                min: 1,
                max: 60,
                description: '单次取回的板块条目数，上限 60。',
            }),
            groupLabel: '板块轮动',
        },
        {
            item: item({
                key: 'FUSION_MACRO_STALE_DAYS',
                label: '数据过期天数',
                type: 'integer',
                value: 30,
                min: 1,
                max: 365,
                description: '数据所属期落后超过此天数即视为过期。',
            }),
            groupLabel: '宏观周期',
        },
    ]
    const html = renderToStaticMarkup(<DataChainCard group={GROUP} fields={FIELDS} params={PARAMS} />)

    it('总链用 chip + × + 待选下拉，不是标签云', () => {
        expect(html).toContain('chain-chip')
        expect(html).toContain('chain-chip-x')
        expect(html).toContain('aria-label="选择数据供应商…"')
        expect(html).toContain('交易所官方')
        expect((html.match(/type="text"/g) ?? []).length).toBe(0)
    })

    it('三个业务参数在右侧同一张卡：标签与上限说明完整，输入框可写', () => {
        for (const label of ['龙虎榜 · 取数条数', '板块轮动 · 取数条数', '宏观周期 · 数据过期天数']) {
            expect(html).toContain(label)
        }
        expect(html).toContain('单次取回的席位条目数，上限 100。')
        expect(html).toContain('单次取回的板块条目数，上限 60。')
        expect(html).toContain('数据所属期落后超过此天数即视为过期。')
        expect((html.match(/type="number"/g) ?? []).length).toBe(3)
        expect(html).toContain('supplier-chain-layout')
        expect(html).toContain('supplier-param-row')
    })
})

describe('系统配置 · 运营账号入口（走查 V4 条8）', () => {
    const CENTER: AdminConfigCenter = {
        groups: [],
        masked: '',
        echo_enabled: false,
        secret_count: 0,
        updated_at: null,
        viewer: { email: 'ops@example.com' },
    }

    /** 按真实挂载取「配置分组」那一块：角色由 /me 读数决定。 */
    async function mountAsSuperAdmin() {
        RENDER.reset()
        stubAdminStorage('admin-token')
        vi.spyOn(adminApi, 'configCenter').mockResolvedValue(CENTER)
        vi.spyOn(adminApi, 'me').mockResolvedValue({ role: 'super_admin', permissions: [] } as never)
        vi.spyOn(console, 'error').mockImplementation(() => {})
        RENDER.mount(AdminSysConfig as unknown as () => unknown)
        RENDER.round()
        for (let turn = 0; turn < 40; turn += 1) {
            await Promise.resolve()
            if (RENDER.dirty()) RENDER.round()
        }
        return nodes().find((el) => el.props.className === 'admin-settings-nav')
    }

    afterEach(() => {
        RENDER.reset()
        vi.unstubAllGlobals()
        vi.restoreAllMocks()
    })

    it('超管登录：配置分组里「运营账号」排在「财务参数」之前，财务参数仍在功能开关之前', async () => {
        const navBox = await mountAsSuperAdmin()

        expect(navBox, '页面上没有「配置分组」那一块').toBeTruthy()
        expect(textOf(navBox?.props.children)).toBe('系统参数业务参数数据供应商链运营账号财务参数功能开关')
        // 运营账号是配置分组里的嵌入项，不是外链：导航项是带 onClick 的 div，页面上不再有指向 /admin/operators 的 Link
        const navItems = nodes().filter(
            (el) => typeof el.props.className === 'string' && String(el.props.className).startsWith('admin-settings-item')
        )
        const operatorsItem = navItems.filter((el) => textOf(el.props.children) === '运营账号')
        expect(operatorsItem, '运营账号不在配置分组里').toHaveLength(1)
        expect(operatorsItem[0].props.to).toBeUndefined()
        expect(typeof operatorsItem[0].props.onClick).toBe('function')
        const links = nodes().filter((el) => typeof el.props.to === 'string')
        expect(links.map((el) => el.props.to)).not.toContain(`/${adminPath()}/operators`)
    })

    it('运营账号只给超管：非超管收起，首屏还没读回角色时也收起', () => {
        expect(configNav(SECTION_NAV, true).map((row) => row.key)).toEqual([
            'system',
            'business_params',
            'suppliers',
            'operators',
            'channels',
            'switches',
        ])
        expect(configNav(SECTION_NAV, false).map((row) => row.key)).toEqual([
            'system',
            'business_params',
            'suppliers',
            'channels',
            'switches',
        ])
    })

    it('两项各只出现一次，插在哪个位置都对每个分区只插一份', () => {
        const keys = configNav(SECTION_NAV, true).map((row) => row.key)
        expect(keys.filter((key) => key === 'operators')).toHaveLength(1)
        expect(keys.filter((key) => key === 'channels')).toHaveLength(1)
    })

    it('运营账号与财务参数都不算后端配置分区，业务分区照旧', () => {
        expect(isConfigSection({ key: 'system' })).toBe(true)
        expect(isConfigSection({ key: 'suppliers' })).toBe(true)
        expect(isConfigSection({ key: 'operators' })).toBe(false)
        expect(isConfigSection({ key: 'channels' })).toBe(false)
    })
})

describe('系统配置 · 页面始终只有一层外壳（走查 V4 条8 的落地口径）', () => {
    it('配置分组里点运营账号不会在内容区再套一套侧栏 / 顶栏：整页只有一个 layout-sidebar', () => {
        const navHtml = render(<AdminSysConfig />)
        const shells = navHtml.match(/layout-sidebar sidebar-admin/g) || []
        expect(shells).toHaveLength(1)
        // 入口是链接而不是内嵌组件：正文里不出现运营账号页的列表骨架
        expect(navHtml).not.toContain('还没有运营账号')
    })
})

describe('系统配置 · 运营账号入口按角色收显（走查 V4 条8）', () => {
    const CENTER: AdminConfigCenter = {
        groups: [],
        masked: '',
        echo_enabled: false,
        secret_count: 0,
        updated_at: null,
        viewer: { email: 'ops@example.com' },
    }

    /** 带着给定令牌挂起整页：角色的读取由用例自己给答案（null 表示压根没有令牌）。 */
    async function mountWith(me: (() => Promise<unknown>) | null, token: string | null = 'admin-token') {
        RENDER.reset()
        stubAdminStorage(token)
        vi.spyOn(adminApi, 'configCenter').mockResolvedValue(CENTER)
        const meSpy = vi.spyOn(adminApi, 'me')
        if (me) meSpy.mockImplementation(me as never)
        vi.spyOn(console, 'error').mockImplementation(() => {})
        RENDER.mount(AdminSysConfig as unknown as () => unknown)
        RENDER.round()
        for (let turn = 0; turn < 40; turn += 1) {
            await Promise.resolve()
            if (RENDER.dirty()) RENDER.round()
        }
        return meSpy
    }

    afterEach(() => {
        RENDER.reset()
        vi.unstubAllGlobals()
        vi.restoreAllMocks()
    })

    it('读回超管：配置分组里有运营账号', async () => {
        await mountWith(() => Promise.resolve({ role: 'super_admin', permissions: [] }))
        expect(screenText()).toContain('运营账号')
    })

    it('读回普通运营：收起这一项，不给点进去就 403 的入口', async () => {
        await mountWith(() => Promise.resolve({ role: 'operator', permissions: [] }))
        expect(screenText()).not.toContain('运营账号')
    })

    it('角色读失败：同样收起（fail-closed），不把「读不到」当成超管', async () => {
        await mountWith(() => Promise.reject(new Error('网络没有回来')))
        expect(screenText()).not.toContain('运营账号')
    })

    it('没有令牌：不读了，也不留入口（这页马上会被带去登录）', async () => {
        const meSpy = await mountWith(null, null)
        expect(meSpy).not.toHaveBeenCalled()
        expect(screenText()).not.toContain('运营账号')
    })
})

// ───────────────────────────────────────────────────────────────────────────────
// 走查 V4 条10：财务参数一页平铺三块（支付渠道 → 佣金规则 → 套餐管理）。
// 三块各自取数、各自报错，整块按权限收显；配置中心读失败不许把这一屏打掉。
// ───────────────────────────────────────────────────────────────────────────────

describe('系统配置 · 财务参数一页平铺三块（走查 V4 条10）', () => {
    const CENTER: AdminConfigCenter = {
        groups: [],
        masked: '',
        echo_enabled: false,
        secret_count: 0,
        updated_at: null,
        viewer: { email: 'ops@example.com' },
    }

    /** 三块内容组件的出现顺序：只认这一屏实际挂上去的那三个元素。 */
    function panelOrder(tree: El[]) {
        const wanted: unknown[] = [AdminChannels, CommissionRulesContent, PlansContent]
        return tree.filter((el) => wanted.includes(el.type)).map((el) => el.type)
    }

    /** 直接挂三块内容：权限由用例给定的 me 决定，页面那一层不参与。 */
    function mountPanels(permissions: string[]) {
        RENDER.reset()
        RENDER.mount(() => FinancePanels({ me: { role: 'operator', permissions } as never }))
        RENDER.round()
        return nodes()
    }

    /** 挂起整页（账号读数由用例给答案），再点开「财务参数」：返回这一帧的元素树。 */
    async function openFinanceWith(
        me: () => Promise<unknown>,
        configCenter: () => Promise<unknown> = () => Promise.resolve(CENTER)
    ) {
        RENDER.reset()
        stubAdminStorage('admin-token')
        vi.spyOn(adminApi, 'configCenter').mockImplementation(configCenter as never)
        vi.spyOn(adminApi, 'me').mockImplementation(me as never)
        vi.spyOn(console, 'error').mockImplementation(() => {})
        RENDER.mount(AdminSysConfig as unknown as () => unknown)
        RENDER.round()
        for (let turn = 0; turn < 40; turn += 1) {
            await Promise.resolve()
            if (RENDER.dirty()) RENDER.round()
        }
        const item = nodes().find(
            (el) =>
                String(el.props.className ?? '').includes('admin-settings-item') &&
                textOf(el.props.children).includes('财务参数')
        )
        expect(item, '找不到导航项「财务参数」').toBeTruthy()
        ;(item?.props.onClick as () => void)()
        RENDER.round()
        return nodes()
    }

    /** 权限点固定的常规情形：账号读数成功。 */
    function openFinance(permissions: string[], configCenter: () => Promise<unknown> = () => Promise.resolve(CENTER)) {
        return openFinanceWith(() => Promise.resolve({ role: 'operator', permissions }), configCenter)
    }

    /** 把挂起的 promise 轮完：重试之后重新渲染到稳定态。 */
    async function drain() {
        for (let turn = 0; turn < 40; turn += 1) {
            await Promise.resolve()
            if (RENDER.dirty()) RENDER.round()
        }
    }

    afterEach(() => {
        RENDER.reset()
        vi.unstubAllGlobals()
        vi.restoreAllMocks()
    })

    it('按「支付渠道 → 佣金规则 → 套餐管理」平铺三块', () => {
        const tree = mountPanels(['finance', 'approve', 'sys_config'])
        expect(panelOrder(tree)).toEqual([AdminChannels, CommissionRulesContent, PlansContent])
    })

    it('三块各自按权限收显：缺 finance + approve 时支付渠道与佣金规则整块不出，套餐照旧', () => {
        const tree = mountPanels(['sys_config'])
        expect(panelOrder(tree)).toEqual([PlansContent])
    })

    it('资金两块都要 finance + approve（只有其中一个不够）', () => {
        expect(panelOrder(mountPanels(['finance']))).toEqual([])
        expect(panelOrder(mountPanels(['approve']))).toEqual([])
    })

    it('一个权限点都没有：三块整块不渲染，不留空壳', () => {
        expect(panelOrder(mountPanels([]))).toEqual([])
    })

    it('配置中心读失败不许把这一屏打掉：页面照样把三块挂上，权限由 /me 读数传下去', async () => {
        const tree = await openFinance(['finance', 'approve', 'sys_config'], () => Promise.reject(new Error('配置读取失败')))
        const panels = tree.filter((el) => el.type === FinancePanels)
        expect(panels, '配置中心失败时财务参数一屏被打掉了').toHaveLength(1)
        expect(panels[0].props.me).toMatchObject({ permissions: ['finance', 'approve', 'sys_config'] })
        // 错误没有被藏起来：顶上有一条带重试的告警
        expect(textOf(RENDER.tree())).toContain('配置分组读取失败')
    })

    it('账号权限还没读回：三块先不挂，页面明说在读权限（不许未知先放行）', async () => {
        const tree = await openFinanceWith(() => new Promise(() => undefined))

        // 页面只把「已读回」的账号交给 FinancePanels：未读回时这个元素根本不该出现
        expect(tree.filter((el) => el.type === FinancePanels)).toHaveLength(0)
        expect(textOf(RENDER.tree())).toContain('正在读取账号权限')
    })

    it('/me 读失败：三块整块不挂、错误上屏并可重试；重试成功后按权限交下去', async () => {
        let calls = 0
        const gated = () => {
            calls += 1
            return calls === 1
                ? Promise.reject(new Error('网络没有回来'))
                : Promise.resolve({ role: 'operator', permissions: ['finance', 'approve', 'sys_config'] })
        }
        const tree = await openFinanceWith(gated)

        expect(tree.filter((el) => el.type === FinancePanels)).toHaveLength(0)
        const errors = tree.filter((el) => el.type === ErrorState)
        expect(errors, '账号权限读失败没有上屏').toHaveLength(1)
        expect(String(errors[0].props.message)).toContain('网络没有回来')

        ;(errors[0].props.onRetry as () => void)()
        RENDER.round()
        await drain()

        expect(calls, '/me 重试没有重新发起读取').toBe(2)
        const panels = nodes().filter((el) => el.type === FinancePanels)
        expect(panels, '重试成功后三块没有交下去').toHaveLength(1)
        expect(panels[0].props.me).toMatchObject({ permissions: ['finance', 'approve', 'sys_config'] })
    })

    it('渲染顺序就是源码里的书写顺序（不是靠 CSS 排序）', () => {
        const source = readFileSync(new URL('../../../src/pages/admin/SysConfig.tsx', import.meta.url), 'utf8')
        const channelsAt = source.indexOf('<AdminChannels />')
        const rulesAt = source.indexOf('<CommissionRulesContent />')
        const plansAt = source.indexOf('<PlansContent />')
        expect(channelsAt).toBeGreaterThan(0)
        expect(rulesAt).toBeGreaterThan(channelsAt)
        expect(plansAt).toBeGreaterThan(rulesAt)
    })
})
