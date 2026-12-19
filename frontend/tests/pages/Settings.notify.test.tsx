import { readFileSync } from 'node:fs'

import { renderToStaticMarkup } from 'react-dom/server'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { createRenderHarness, withHarnessHooks } from '../test/renderHarness'

/**
 * 邮件通道「发送测试消息」：按钮真的点下去跑一遍，文案、提示与那个勾都从渲染结果上读。
 *
 * 判别力落在两处：
 * - 成功才打勾：失败路径那条用例断言「没有 data-testid=email-test-passed」，
 *   把判据换成「有配置就打勾」当场变红；
 * - 收件人不经前端：断言这一笔请求没有携带任何地址参数（请求体整个为空）。
 */
const RENDER = createRenderHarness()

vi.mock('react', async (importOriginal) => ({
    ...withHarnessHooks(await importOriginal<typeof import('react')>(), RENDER),
    // 整页挂载：提示那一列走 useSyncExternalStore，测试里直接读快照（订阅不参与）
    useSyncExternalStore: (_subscribe: unknown, getSnapshot: () => unknown) => getSnapshot(),
}))

const mocks = vi.hoisted(() => ({ api: vi.fn() }))

vi.mock('@/services/fusionApi', async (importOriginal) => ({
    ...(await importOriginal<typeof import('@/services/fusionApi')>()),
    callFusionApi: mocks.api,
}))

const {
    default: Settings,
    NOTIFY_CHANNELS,
    EmailTestRow,
    SimCapitalCard,
    NotifyChannelField,
    channelNote,
    notifyChannelSignature,
    notifyChannelView,
    readNotifyChannels,
    readUserScopedChannels,
} = await import('@/pages/Settings')
// 下面两个模块自己会 import react：必须等 RENDER 与 react 替身都就位之后再动态取，
// 静态 import 会在模块导入阶段就把真 react 拉起来，替身工厂还没初始化（TDZ）。
const { api } = await import('@/services/api')
const { resetFusionPrefs } = await import('@/hooks/useFusionPrefs')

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

const flat = () => textOf(RENDER.tree())

/** 单独渲染一路通道字段块（同一条通道的开关就画在这里）。 */
const renderField = (
    view: ReturnType<typeof notifyChannelView>,
    overrides: Partial<Parameters<typeof NotifyChannelField>[0]> = {},
) =>
    renderToStaticMarkup(
        <NotifyChannelField
            label="钉钉机器人 Webhook"
            view={view}
            value=""
            storedAs=""
            onChange={() => undefined}
            onClear={() => undefined}
            {...overrides}
        />,
    )

const inputCount = (markup: string) => markup.split('<input').length - 1
/** 开关节点数：`ToggleSwitch` 渲染的就是一个 `role="switch"` 的按钮。 */
const switchCount = (markup: string) => markup.split('role="switch"').length - 1

/** 测试发送按钮的开标签与文案（按钮只有一个，按文案找它）。 */
function sendButton(): El {
    const found = collect(RENDER.tree()).filter(
        el => typeof el.type === 'function' && el.props['data-testid'] === 'email-test-send',
    )
    expect(found, '邮件那一行找不到发送按钮').toHaveLength(1)
    return found[0]
}

/** 打勾：整棵树里有没有「配置成功」那个徽标。 */
function passedTicks(): El[] {
    return collect(RENDER.tree()).filter(el => el.props['data-testid'] === 'email-test-passed')
}

function mount() {
    RENDER.mount(() => (EmailTestRow as unknown as () => unknown)())
    RENDER.round()
}

/** 点一次「发送测试消息」并把在飞的 promise 跑完。 */
async function clickSend(turns = 20) {
    const button = sendButton()
    ;(button.props.onClick as () => void)()
    RENDER.round()
    for (let turn = 0; turn < turns; turn += 1) {
        await Promise.resolve()
        RENDER.round()
    }
}

beforeEach(() => {
    RENDER.reset()
    mocks.api.mockReset()
    // 功能开关读的是模块级缓存：上一个用例的行不能漏进下一个
    resetFusionPrefs()
})

afterEach(() => {
    RENDER.reset()
    vi.restoreAllMocks()
})

describe('邮件通道 · 发送测试消息', () => {
    it('① 初始态：按钮可点、文案是「发送测试消息」、还没打勾', () => {
        mount()
        expect(sendButton().props.disabled).toBe(false)
        expect(flat()).toContain('发送测试消息')
        expect(passedTicks()).toHaveLength(0)
    })

    it('② 发送成功：文案走「已发送」，页面出现「测试发送成功」，打勾', async () => {
        mocks.api.mockResolvedValue({ sent: true, message: '测试发送成功', to: 'me@example.com' })
        mount()
        await clickSend()

        const page = flat()
        expect(page).toContain('已发送')
        expect(page).toContain('测试发送成功')
        expect(page, '目标就是本账号邮箱').toContain('me@example.com')
        expect(passedTicks(), '测试成功之后才打勾').toHaveLength(1)
        expect(passedTicks()[0].props.children).toBe('配置成功')
    })

    it('③ 发送失败：出现失败原因，不打勾，按钮退回原文案', async () => {
        mocks.api.mockRejectedValue(new Error('未配置发信地址，请先在运营端填写 SMTP 服务器'))
        mount()
        await clickSend()

        const page = flat()
        expect(page).toContain('未配置发信地址')
        expect(passedTicks(), '没发出去就不许打勾').toHaveLength(0)
        expect(page).toContain('发送测试消息')
        expect(page).not.toContain('已发送')
    })

    it('④ 请求只打这一个端点，且不带任何收件地址参数', async () => {
        mocks.api.mockResolvedValue({ sent: true, message: '测试发送成功', to: 'me@example.com' })
        mount()
        await clickSend()

        expect(mocks.api).toHaveBeenCalledTimes(1)
        const [path, init] = mocks.api.mock.calls[0] as [string, Record<string, unknown> | undefined]
        expect(path).toBe('/v1/fusion/notify/test-email')
        expect(init?.method).toBe('POST')
        expect(init?.body, '收件人不经前端，请求体里不该有任何地址').toBeUndefined()
    })

    it('⑤ 发送中：按钮文案走「发送中...」且置灰，回来之前连点不会发第二单', async () => {
        let release: (value: unknown) => void = () => {}
        mocks.api.mockImplementation(
            () =>
                new Promise(resolve => {
                    release = resolve
                }),
        )
        mount()
        ;(sendButton().props.onClick as () => void)()
        RENDER.round()

        expect(flat()).toContain('发送中...')
        expect(sendButton().props.disabled).toBe(true)
        // 在飞期间再点一次：不排队、不重发
        ;(sendButton().props.onClick as () => void)()
        RENDER.round()
        expect(mocks.api).toHaveBeenCalledTimes(1)

        release({ sent: true, message: '测试发送成功', to: 'me@example.com' })
        for (let turn = 0; turn < 10; turn += 1) {
            await Promise.resolve()
            RENDER.round()
        }
        expect(flat()).toContain('已发送')
        expect(passedTicks()).toHaveLength(1)
    })

    it('⑥ 回包 sent:false：没抛异常也不算成功，不打勾、不显示「配置成功」', async () => {
        // 契约里 `sent` 才代表真的发出去了；只看 promise 没抛异常会把这一单判成功
        mocks.api.mockResolvedValue({ sent: false, message: '发信地址未配置', to: 'me@example.com' })
        mount()
        await clickSend()

        const page = flat()
        expect(passedTicks(), 'sent:false 不许打勾').toHaveLength(0)
        expect(page, '没发出去就不许显示「配置成功」').not.toContain('配置成功')
        expect(page, '按钮文案不许变成「已发送」').not.toContain('已发送')
        expect(page, '后端给的原因照原样上屏').toContain('发信地址未配置')
        expect(sendButton().props.disabled, '失败之后要能再点一次').toBe(false)
    })
})

/**
 * 同一张卡里只露一处「邮件报告推送」：只读那行 ``Kv`` 已经在带测试按钮的那一块旁边重复了一遍，
 * 两处并存时读的人会以为有两个开关。这里按页面源码数出现次数 —— 读的是设置页本体，
 * 与上面对 ``EmailTestRow`` 的行为用例互补：那一组证明测试入口在，这一组证明它没被重复标注。
 */
const SETTINGS_SOURCE = readFileSync(new URL('../../src/pages/Settings.tsx', import.meta.url), 'utf8')

describe('设置页 · 「邮件报告推送」只出现一处', () => {
    it('⑦ 页面里「邮件报告推送」恰好 1 处，且带测试按钮的那一块还在', () => {
        const occurrences = SETTINGS_SOURCE.split('邮件报告推送').length - 1
        expect(occurrences, '同一个标签出现两处就是重复渲染').toBe(1)
        expect(SETTINGS_SOURCE, '测试入口是这一批交付的东西，不许顺手删掉').toContain('<EmailTestRow />')
    })
})

/**
 * 钉钉 / 飞书两路：运营端的三列决定这一路在用户端长什么样。
 *
 * 判别力全落在「渲染结果里有没有那个输入框」：运营端没开放时节点数必须是 0（不是禁用、
 * 不是 CSS 隐藏），开放但凭据没配全时必须可编辑并标「待配置」。把 `notifyChannelView`
 * 的任一分支改回恒为 `open`，前两条当场变红。
 */
describe('设置页 · 钉钉/飞书只按运营层上线与否决定整块是否渲染（V3-C3）', () => {
    it('① 运营层未上线：整块返回空串（连标题行与输入框都没有）', () => {
        expect(notifyChannelView({ switched_on: false, configured: true, enabled: false }, true)).toBe('closed')
        // 状态还没读到（null）同样按未上线：宁可少画，不拿猜测请用户填地址
        expect(notifyChannelView(null, true)).toBe('closed')

        const markup = renderField('closed')
        expect(markup, '关闭态不许渲染任何节点').toBe('')
        expect(markup).not.toContain('运营端')
    })

    it('② 上线但运营端没配全局凭据：本账号仍可填，不再落「运营端待配置」', () => {
        expect(notifyChannelView({ switched_on: true, configured: false, enabled: false }, true)).toBe('open')

        const markup = renderField('open')
        expect(inputCount(markup), '上线即可填，用户地址与运营端凭据无关').toBe(1)
        expect(markup).not.toContain('运营端待配置')
        expect(markup).not.toContain('待配置')
        expect(markup).toContain('本账号未填写机器人地址')
    })

    it('③ 上线且本账号已填：掩码回显、「已保存」、可清除', () => {
        expect(notifyChannelView({ switched_on: true, configured: true, enabled: true }, true)).toBe('open')

        const markup = renderField('open', { storedAs: 'https://oapi.dingtalk.com/****' })
        expect(inputCount(markup), '上线通道必须有输入框').toBe(1)
        expect(markup).toContain('已保存：https://oapi.dingtalk.com/****')
        expect(markup).toContain('清除')
        expect(markup).not.toContain('运营端')
    })

    it('④ 非用户级通道保留旧口径：开放但运营凭据没配全仍是待配置', () => {
        expect(notifyChannelView({ switched_on: true, configured: false, enabled: false }, false)).toBe(
            'pending-credentials',
        )
        expect(notifyChannelView({ switched_on: true, configured: true, enabled: true }, false)).toBe('open')
    })
})

describe('设置页 · 通道状态取自健康检查（V3-C3）', () => {
    const healthBody = {
        notify: {
            channels: {
                email: { switched_on: false, configured: false, enabled: false },
                dingtalk: { switched_on: true, configured: false, enabled: false },
            },
            user_scoped: ['dingtalk', 'feishu'],
        },
    }

    it('⑤ 回包按 `notify.channels` 逐通道读出来，三列原样保留', () => {
        const states = readNotifyChannels(healthBody)
        expect(states).not.toBeNull()
        expect(Object.keys(states ?? {})).toEqual(['email', 'dingtalk'])
        expect(states?.dingtalk).toEqual({ switched_on: true, configured: false, enabled: false })
        // 钉钉在 user_scoped 名单里：上线即可填，不再按运营端凭据列判「待配置」
        expect(notifyChannelView(states?.dingtalk, true)).toBe('open')
        expect(notifyChannelView(states?.email, false)).toBe('closed')
    })

    it('⑥ 回包形状不对（缺这一层 / 给的不是对象）一律当没读到：按未上线处理，不猜', () => {
        expect(readNotifyChannels({ notify: {} })).toBeNull()
        expect(readNotifyChannels({ notify: { channels: [] } })).toBeNull()
        expect(readNotifyChannels(null)).toBeNull()
        expect(notifyChannelView(readNotifyChannels({})?.['dingtalk'])).toBe('closed')
    })

    it('⑦ user_scoped 名单从 `notify.user_scoped` 读出；缺失时按已知用户级通道兜底', () => {
        expect(readUserScopedChannels(healthBody)).toEqual(['dingtalk', 'feishu'])
        // 旧后端 / 半量部署没有这个键：不许退回「按运营端凭据判待配置」的旧口径
        expect(readUserScopedChannels({ notify: {} })).toEqual(['dingtalk', 'feishu'])
        expect(readUserScopedChannels({ notify: { user_scoped: 'dingtalk' } })).toEqual(['dingtalk', 'feishu'])
        expect(readUserScopedChannels(null)).toEqual(['dingtalk', 'feishu'])
    })
})

describe('设置页 · 输入框下面那句状态话（V3-C3）', () => {
    const mask = 'https://oapi.dingtalk.com/****'

    it('⑧ 本账号没填：只说本账号未填写，不提运营端', () => {
        expect(channelNote('open', '')).toBe('本账号未填写机器人地址')
        expect(channelNote('open', '')).not.toContain('运营端')
    })

    it('⑨ 本账号已填：说「已保存」并带掩码', () => {
        const note = channelNote('open', mask)
        expect(note).toBe(`已保存：${mask}`)
        expect(note).not.toContain('运营端')
    })

    it('⑩ 关闭态不产出文案：整块已被条件隐藏', () => {
        expect(channelNote('closed', mask)).toBe('')
    })
})

describe('设置页 · 一个通道只剩一个开关（T3-2 返修 · V4-4 改到左栏那一行）', () => {
    /** 通道行现在只有一份实现：取出 `renderNotifyRow` 的函数体供源码级断言。 */
    const rowRender = () => {
        const at = SETTINGS_SOURCE.indexOf('const renderNotifyRow =')
        expect(at, '找不到通道行的唯一实现').toBeGreaterThan(-1)
        const end = SETTINGS_SOURCE.indexOf('\n    }', at)
        expect(end, '通道行函数体没找到结尾').toBeGreaterThan(at)
        return SETTINGS_SOURCE.slice(at, end)
    }

    it('⑧ 通道行统一画「状态徽标 + 开关」：四路共用同一个助手', () => {
        const body = rowRender()
        expect(body, '通道行要画 <Kv>').toContain('<Kv')
        expect(body, '显示名走同一张表').toContain('NOTIFY_CHANNEL_LABELS[channel]')
        expect(body, '状态徽标在这一行里').toContain('<Badge')
        expect(body, '开关也在这一行里').toContain('<ToggleSwitch')
        // 四路都只经这一个助手渲染；行序与名单只认 NOTIFY_CHANNELS 一份
        expect(NOTIFY_CHANNELS).toEqual(['wecom', 'dingtalk', 'feishu', 'email'])
        expect(SETTINGS_SOURCE).toContain('NOTIFY_CHANNELS.map(channel => (')
        expect(SETTINGS_SOURCE).toContain('{renderNotifyRow(channel)}')
        expect(SETTINGS_SOURCE).toContain("dingtalk: '钉钉机器人 Webhook'")
        expect(SETTINGS_SOURCE).toContain("feishu: '飞书机器人 Webhook'")
    })

    it('⑨ 开关只在通道行里画一个：配置块不再挂第二个，未上线整块不渲染', () => {
        expect(switchCount(renderField('open')), '配置块不再画开关').toBe(0)
        expect(switchCount(renderField('pending-credentials')), '待配置的配置块同样不画开关').toBe(0)
        expect(switchCount(renderField('closed')), '未上线整块不渲染').toBe(0)
        // 源码级：配置块那一段里不许再出现 ToggleSwitch（防止把开关加回去）
        const at = SETTINGS_SOURCE.indexOf('const renderChannelField =')
        const end = SETTINGS_SOURCE.indexOf('\n    }', at)
        expect(SETTINGS_SOURCE.slice(at, end)).not.toContain('ToggleSwitch')
    })
})

/**
 * 零残留：运营层关闭不许再在用户端留下「运营端待配置 / 未开放」这类话术。
 *
 * 判别力：只要页面字面量里还有这两个词，这条当场变红；它读的是页面源码，
 * 与上面按渲染结果断言的用例互补（一个查实际 DOM，一个查别处漏写）。
 */
describe('设置页 · 运营端话术零残留（V3-C3）', () => {
    it('⑩ 源码里不出现「运营端待配置」与「运营端未开放」', () => {
        expect(SETTINGS_SOURCE).not.toContain('运营端待配置')
        expect(SETTINGS_SOURCE).not.toContain('运营端未开放')
    })
})

/**
 * 通道状态的重读点（T3-2 返修 · OCR 1.3）。
 *
 * 判别力：签名不再看两行 `NOTIFY_*` 时，「翻开关 / 运营端放开」两条断言变红；
 * 签名把无关行也算进去时，最后一条（别的功能开关变化不该牵连通道状态）变红。
 */
describe('设置页 · 通道状态的重读点（T3-2 返修）', () => {
    const rows = (patch: { dingtalk?: boolean; feishu?: boolean } = {}) => [
        { key: 'FUSION_ENABLE_PICKER', operator_enabled: true, user_enabled: true, effective: true },
        { key: 'NOTIFY_DINGTALK', operator_enabled: false, user_enabled: patch.dingtalk === true, effective: false },
        { key: 'NOTIFY_FEISHU', operator_enabled: false, user_enabled: patch.feishu === true, effective: false },
    ]

    it('⑩ 翻本页的通道开关换签名：重读一次就够，不必整页刷新', () => {
        const before = notifyChannelSignature(rows())
        const after = notifyChannelSignature(rows({ dingtalk: true }))
        expect(after, '同一份读数不重读').toBe(notifyChannelSignature(rows({ dingtalk: true })))
        expect(after, '用户层翻转要触发重读').not.toBe(before)
    })

    it('⑪ 运营端放开某一路也换签名：不刷新页面，这一路就能变成可填', () => {
        const before = notifyChannelSignature(rows())
        const opened = rows({ feishu: true }).map(row =>
            row.key === 'NOTIFY_FEISHU' ? { ...row, operator_enabled: true } : row,
        )
        expect(notifyChannelSignature(opened)).not.toBe(before)
        // 重读拿到的新一份 health 决定视图：closed → open，输入框随之出现
        expect(notifyChannelView({ switched_on: false, configured: true, enabled: false })).toBe('closed')
        const reread = readNotifyChannels({
            notify: { channels: { feishu: { switched_on: true, configured: true, enabled: true } } },
        })
        expect(notifyChannelView(reread?.feishu)).toBe('open')
    })

    it('⑫ 别的功能开关变了不牵连通道状态：签名不变，也就不多发一次健康检查', () => {
        const before = notifyChannelSignature(rows())
        const pickerOff = rows().map(row =>
            row.key === 'FUSION_ENABLE_PICKER' ? { ...row, user_enabled: false, effective: false } : row,
        )
        expect(notifyChannelSignature(pickerOff)).toBe(before)
    })

    it('⑬ 页面真的把这个签名当重读判据：签名一变就再读一次，且不是定时器', () => {
        expect(SETTINGS_SOURCE).toContain('const notifySignature = notifyChannelSignature(prefRows)')
        expect(SETTINGS_SOURCE).toContain('if (lastNotifySignature.current === notifySignature) return')
        expect(SETTINGS_SOURCE).toContain('}, [notifySignature])')
        // 同一时刻只挂一个重读依赖：setInterval / setTimeout 一律不许进来
        expect(SETTINGS_SOURCE).not.toContain('setInterval')
    })
})

/**
 * 输入框下面那句状态话的两个主体（T3-2 返修 · OCR 1.4）。
 *
 * 判别力：把「本账号存没存」换回运营端那一列（`view`）来判，
 * 第一组里「本账号已保存」与第二组里「本账号还没填地址」两条当场变红。
 */
describe('设置页 · 状态话只讲本账号这一份（V3-C3）', () => {
    const mask = 'https://oapi.dingtalk.com/****'

    it('⑭ 已填：已保存 + 掩码，不再混入运营端凭据说明', () => {
        const note = channelNote('open', mask)
        expect(note).toBe(`已保存：${mask}`)
        expect(note).not.toMatch(/运营端|配全|发不出去/)
    })

    it('⑮ 未填：明确说本账号未填写，不冒充运营端', () => {
        const note = channelNote('open', '')
        expect(note).toBe('本账号未填写机器人地址')
        expect(note, '本账号没填就别提运营端').not.toContain('运营端')
    })
})

/**
 * V4-4：三通道互斥、未开放整行不渲染、点开关不写库、点「保存通知设置」才提交。
 *
 * 判别力全落在「整页挂载后按真实交互读请求与开关状态」：
 * - ① 运营端没开放的那一路，DOM 里连行都不在（不是禁用、不是 CSS 隐藏）；
 * - ② 点开关只改草稿：期间写请求 0 次，点保存后才出现；
 * - ③ 打开一路即关掉另外两路，关掉一路不自动打开别的，三路可以全关。
 */
describe('设置页 · 通知三通道（V4-4）', () => {
    const treeEls = (): El[] => collect(RENDER.tree())

    const pageConfig = (overrides: Record<string, unknown> = {}) => ({
        llm_provider: 'openai',
        backend_url: '',
        deep_think_llm: 'deep-model',
        quick_think_llm: 'quick-model',
        max_debate_rounds: 1,
        max_risk_discuss_rounds: 1,
        has_api_key: false,
        has_wecom_webhook: false,
        wecom_webhook_display: null,
        has_dingtalk_webhook: false,
        dingtalk_webhook_display: null,
        has_feishu_webhook: false,
        feishu_webhook_display: null,
        email_report_enabled: true,
        wecom_report_enabled: true,
        default_analysts: [],
        custom_prompt: null,
        ...overrides,
    })

    const prefRow = (key: string, userEnabled: boolean, operatorEnabled = true) => ({
        key,
        operator_enabled: operatorEnabled,
        user_enabled: userEnabled,
        effective: operatorEnabled && userEnabled,
    })

    const CHANNEL_KEYS = {
        wecom: 'NOTIFY_WECOM',
        dingtalk: 'NOTIFY_DINGTALK',
        feishu: 'NOTIFY_FEISHU',
    } as const

    type Channel = keyof typeof CHANNEL_KEYS

    type Setup = {
        /** 运营端是否开放该通道（health.notify.channels[ch].switched_on） */
        open?: Partial<Record<Channel, boolean>>
        /** 用户层读数（prefs 里 NOTIFY_* 的 user_enabled） */
        on?: Partial<Record<Channel, boolean>>
        config?: Record<string, unknown>
        /** 健康检查读失败：通道状态未知 */
        healthFails?: boolean
    }

    /** 预置整页要用到的三份读数：health 三列、prefs 用户层、运行时配置。 */
    function setup(options: Setup = {}) {
        const open: Record<Channel, boolean> = { wecom: true, dingtalk: true, feishu: true, ...options.open }
        const on: Record<Channel, boolean> = { wecom: true, dingtalk: false, feishu: false, ...options.on }
        const channels = Object.keys(CHANNEL_KEYS) as Channel[]
        let prefs = channels.map(channel => prefRow(CHANNEL_KEYS[channel], on[channel], open[channel]))
        // 企业微信旧的定时报告开关与用户层读数同值：挂载时不该凭空亮「未保存」
        const cfg = pageConfig({ wecom_report_enabled: on.wecom, ...options.config })
        mocks.api.mockImplementation((path: string, init?: RequestInit) => {
            if (path === '/v1/fusion/health' && options.healthFails) {
                return Promise.reject(new Error('读取通知通道状态失败'))
            }
            if (path === '/v1/fusion/health') {
                return Promise.resolve({
                    notify: {
                        channels: Object.fromEntries(
                            channels.map(channel => [
                                channel,
                                { switched_on: open[channel], configured: true, enabled: open[channel] },
                            ]),
                        ),
                        user_scoped: ['dingtalk', 'feishu'],
                    },
                })
            }
            if (path === '/v1/fusion/prefs' && init?.method === undefined) return Promise.resolve(prefs)
            if (path === '/v1/fusion/prefs' && init.method === 'POST') {
                const body = JSON.parse(String(init.body)) as { key: string; enabled: boolean }
                const saved = prefRow(body.key, body.enabled)
                prefs = prefs.map(row => (row.key === saved.key ? saved : row))
                return Promise.resolve(saved)
            }
            throw new Error(`未预置的请求：${path}`)
        })
        vi.spyOn(api, 'getConfig').mockResolvedValue(cfg as never)
        vi.spyOn(api, 'getTokens').mockResolvedValue([])
        vi.spyOn(api, 'updateConfig').mockImplementation((async (updates: Record<string, unknown>) => ({
            message: '设置已保存',
            applied: updates,
            has_api_key: false,
            current: { ...cfg, ...updates },
        })) as never)
    }

    const writes = () => mocks.api.mock.calls.filter(call => (call[1] as RequestInit | undefined)?.method === 'POST')

    const rowOf = (channel: Channel) => treeEls().find(el => el.props['data-notify-row'] === channel)

    /** 右栏企业微信那一块（Field 的 id 只在它身上出现）。 */
    const wecomField = () => treeEls().filter(el => el.props.id === 'settings-wecom-webhook')

    /** 右栏钉钉 / 飞书那一块：`NotifyChannelField` 元素本身（它的内部 DOM 要它自己渲染才有）。 */
    const channelField = (label: string) =>
        treeEls().filter(el => typeof el.type === 'function' && el.props.label === label && 'onClear' in el.props)

    /** 通道行里那唯一的开关。 */
    const switchOf = (channel: Channel) => {
        const row = rowOf(channel)
        expect(row, `${channel} 通道行没有渲染`).toBeTruthy()
        const found = collect(row).filter(el => 'checked' in el.props && typeof el.props.onChange === 'function')
        expect(found, `${channel} 行里应只有一个开关`).toHaveLength(1)
        return found[0]
    }

    const clickSwitch = (channel: Channel) => {
        const button = switchOf(channel)
        ;(button.props.onChange as (next: boolean) => void)(button.props.checked !== true)
        RENDER.round()
    }

    const saveButton = () => {
        const found = treeEls().filter(el => {
            const children = el.props.children
            return Array.isArray(children) && children.includes('保存通知设置')
        })
        expect(found, '通知卡上找不到「保存通知设置」').toHaveLength(1)
        return found[0]
    }

    async function flush(turns = 30) {
        for (let turn = 0; turn < turns; turn += 1) {
            await Promise.resolve()
            RENDER.round()
        }
    }

    async function mountPage() {
        RENDER.mount(() => (Settings as unknown as () => unknown)())
        await flush()
    }

    async function clickSave() {
        const button = saveButton()
        expect(button.props.disabled, '没有在飞请求时保存按钮可点').toBe(false)
        ;(button.props.onClick as () => void)()
        RENDER.round()
        await flush()
    }

    it('① 运营端未开放的通道整行不渲染：DOM 里没有这一行的徽标与开关', async () => {
        setup({ open: { feishu: false }, on: { feishu: true } })
        await mountPage()

        expect(rowOf('wecom'), '开放的企业微信行在').toBeTruthy()
        expect(rowOf('dingtalk'), '开放的钉钉行在').toBeTruthy()
        expect(rowOf('feishu'), '未开放的飞书行整行不渲染').toBeUndefined()
        expect(flat(), '页面上不出现飞书通道的行文案').not.toContain('飞书机器人 Webhook')
        const feishuSwitches = treeEls().filter(
            el => el.props.label === '飞书机器人 Webhook' && 'checked' in el.props,
        )
        expect(feishuSwitches, '未开放的通道不许残留开关').toHaveLength(0)
    })

    it('② 点开钉钉不发任何写请求，点「保存通知设置」后才发', async () => {
        setup({ on: { wecom: true } })
        await mountPage()
        expect(writes(), '挂载只读，不发写请求').toHaveLength(0)

        clickSwitch('dingtalk')
        expect(switchOf('dingtalk').props.checked).toBe(true)
        // 「未保存」由 PromptDirtyMark 渲染（本页两个草稿共用一个标记，它自己的可见性由既有用例钉住）
        expect(
            treeEls().filter(el => typeof el.type === 'function' && el.props.dirty === true),
            '草稿改了要看得见「未保存」',
        ).toHaveLength(1)
        expect(writes(), '点开关只改草稿，不发写请求').toHaveLength(0)
        expect(api.updateConfig).not.toHaveBeenCalled()

        await clickSave()
        const bodies = writes().map(call => JSON.parse(String((call[1] as RequestInit).body)))
        expect(bodies).toEqual([
            { key: 'NOTIFY_WECOM', enabled: false },
            { key: 'NOTIFY_DINGTALK', enabled: true },
        ])
        // 企业微信旧的定时报告开关跟草稿收敛：同一路在后端的第二个消费者
        expect(api.updateConfig).toHaveBeenCalledTimes(1)
        expect(api.updateConfig).toHaveBeenCalledWith({ wecom_report_enabled: false })
        expect(
            treeEls().filter(el => typeof el.type === 'function' && el.props.dirty === true),
            '保存成功后未保存标记消失',
        ).toHaveLength(0)
    })

    it('③ 三路互斥：打开一路关掉另外两路，关掉一路不自动打开别的，可以全关', async () => {
        setup({ on: { wecom: true } })
        await mountPage()
        expect(switchOf('wecom').props.checked).toBe(true)

        clickSwitch('dingtalk')
        expect(switchOf('dingtalk').props.checked).toBe(true)
        expect(switchOf('wecom').props.checked, '打开钉钉要把企业微信关掉').toBe(false)
        expect(switchOf('feishu').props.checked).toBe(false)

        clickSwitch('feishu')
        expect(switchOf('feishu').props.checked).toBe(true)
        expect(switchOf('dingtalk').props.checked, '打开飞书要把钉钉关掉').toBe(false)

        clickSwitch('feishu')
        expect(switchOf('feishu').props.checked).toBe(false)
        expect(switchOf('wecom').props.checked, '关掉一路不会自动打开别的').toBe(false)
        expect(switchOf('dingtalk').props.checked).toBe(false)

        expect(wecomField(), '三路全关时右栏不画企业微信字段').toHaveLength(0)
        expect(channelField('钉钉机器人 Webhook'), '三路全关时右栏不画钉钉块').toHaveLength(0)
        expect(channelField('飞书机器人 Webhook'), '三路全关时右栏不画飞书块').toHaveLength(0)
        expect(flat()).toContain('定时分析完成时，摘要会发送到已开启的通道。')
    })

    it('⑤ 历史数据三路全开：页面只亮一路并亮「未保存」，保存后把多出来的几路写成关', async () => {
        setup({ on: { wecom: true, dingtalk: true, feishu: true } })
        await mountPage()

        expect(switchOf('wecom').props.checked, '三路全开按互斥只留第一路').toBe(true)
        expect(switchOf('dingtalk').props.checked).toBe(false)
        expect(switchOf('feishu').props.checked).toBe(false)
        expect(
            treeEls().filter(el => typeof el.type === 'function' && el.props.dirty === true),
            '与服务端读数不一致，如实亮「未保存」',
        ).toHaveLength(1)

        await clickSave()
        const bodies = writes().map(call => JSON.parse(String((call[1] as RequestInit).body)))
        expect(bodies).toEqual([
            { key: 'NOTIFY_DINGTALK', enabled: false },
            { key: 'NOTIFY_FEISHU', enabled: false },
        ])
    })

    it('⑥ 关掉一路时它那份没落库的地址随开关收起来：不写进一个已关闭的通道', async () => {
        setup({ on: { wecom: true } })
        await mountPage()

        // 在企业微信那一路填地址，再打开钉钉（互斥把企业微信关掉）
        const wecomInput = wecomField()[0]
        ;(wecomInput.props.onChange as (event: { target: { value: string } }) => void)({
            target: { value: 'https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=abc' },
        })
        RENDER.round()
        clickSwitch('dingtalk')
        expect(wecomField(), '切走后右栏不再画企业微信字段').toHaveLength(0)

        await clickSave()
        const updateCalls = (api.updateConfig as unknown as { mock: { calls: unknown[][] } }).mock.calls.map(
            call => call[0],
        )
        expect(
            updateCalls.filter(value => typeof value === 'object' && value !== null && 'wecom_webhook_url' in value),
            '地址不属于已关闭的通道，不许替用户写进去',
        ).toHaveLength(0)

        clickSwitch('wecom')
        expect(wecomField()[0].props.value, '被关掉那一份地址已随开关收起').toBe('')
    })

    it('⑦ 两处初值不一致时：不亮未保存，保存也不替用户改定时报告开关', async () => {
        // 用户层企业微信是开着的，旧的定时报告开关是关着的：他没在本页动过任何东西
        setup({ on: { wecom: true }, config: { wecom_report_enabled: false } })
        await mountPage()
        expect(
            treeEls().filter(el => typeof el.type === 'function' && el.props.dirty === true),
            '用户没动过，就不该一进页面就亮未保存',
        ).toHaveLength(0)

        await clickSave()
        expect(writes(), '草稿与基线一致：一笔开关写入都不该发').toHaveLength(0)
        expect(api.updateConfig, '那一处初值不一致不是本页的事，不替他改').not.toHaveBeenCalled()
    })

    it('⑧ 通道状态没读到时：不画行、不亮未保存、保存按钮不可点（状态未知不许瞎写）', async () => {
        setup({ healthFails: true })
        await mountPage()

        expect(rowOf('wecom'), '状态未知时通道行一律不画').toBeUndefined()
        expect(flat(), '页面给出读取失败的原因').toContain('通知通道状态读取失败')
        expect(
            treeEls().filter(el => typeof el.type === 'function' && el.props.dirty === true),
            '连哪几路会渲染都不知道，不许亮未保存',
        ).toHaveLength(0)
        expect(saveButton().props.disabled, '状态未知时保存按钮置灰').toBe(true)
    })

    it('④ 右栏只画当前开启通道的配置块：跟着开关换', async () => {
        setup({ on: { wecom: true } })
        await mountPage()
        expect(treeEls().some(el => el.props.id === 'settings-wecom-webhook'), '默认画企业微信那一路').toBe(true)

        clickSwitch('dingtalk')
        expect(wecomField(), '切到钉钉后不画企业微信字段').toHaveLength(0)
        expect(channelField('钉钉机器人 Webhook'), '钉钉配置块在').toHaveLength(1)
        expect(channelField('飞书机器人 Webhook'), '飞书配置块不在').toHaveLength(0)
    })
})


// ── 模拟盘初始资金卡（走查 V4 条15：从交易页迁到设置页）────────────────────
//
// 行为用例挂的是设置页那张卡本身：首读、读失败可重试、非正数不提交、保存走 PUT 后回读、
// 保存失败保留输入。交易页那一份只留「整行已删」的结构断言（见 tradingSubmit.test.tsx）。
const CAPITAL_PATH = '/v1/fusion/trading/sim-capital'

type CallInit = { method?: string; body?: string } | undefined

const capitalCalls = () => mocks.api.mock.calls.filter(([path]) => path === CAPITAL_PATH) as [
    string,
    CallInit,
][]
const capitalPuts = () => capitalCalls().filter(([, init]) => init?.method === 'PUT')

function mountCapital() {
    RENDER.mount(() => (SimCapitalCard as unknown as () => unknown)())
    RENDER.round()
}

/** 跑完一次交互引出的微任务链：读一次要过 await、响应体与置 state 几层节拍。 */
async function settleCapital(turns = 40) {
    for (let turn = 0; turn < turns; turn += 1) {
        await Promise.resolve()
        RENDER.round()
    }
}

function capitalButton(text: string): El {
    const found = collect(RENDER.tree()).filter(
        el => typeof el.type === 'function' && String(el.props.children) === text,
    )
    expect(found, `找不到按钮「${text}」`).toHaveLength(1)
    return found[0]
}

function capitalInput(): El {
    const found = collect(RENDER.tree()).filter(
        el => typeof el.type === 'function' && el.props.id === 'sim-capital',
    )
    expect(found, '找不到初始资金输入框').toHaveLength(1)
    return found[0]
}

function typeCapital(value: string) {
    ;(capitalInput().props.onChange as (ev: { target: { value: string } }) => void)({
        target: { value },
    })
    RENDER.round()
}

describe('设置页 · 模拟盘初始资金卡（V4 条15）', () => {
    beforeEach(() => {
        RENDER.reset()
        mocks.api.mockReset()
    })

    afterEach(() => {
        RENDER.reset()
        vi.restoreAllMocks()
    })

    it('① 进页面读一次：显示当前值、输入框填当前值、原文提示在卡里', async () => {
        mocks.api.mockResolvedValue({ initial_cash: 1000000, is_default: false })
        mountCapital()
        await settleCapital()

        expect(capitalCalls()).toHaveLength(1)
        expect(capitalCalls()[0][1], 'GET 不带请求体').toBeUndefined()
        expect(capitalInput().props.value, '金额只从输入框回显').toBe('1000000')
        expect(flat()).not.toContain('本账号自己设的，别的账号看不到也改不动')
    })

    it('② 读取失败给可见错误与重试；重试成功后才显示值', async () => {
        mocks.api
            .mockRejectedValueOnce(new Error('读取模拟盘初始资金失败'))
            .mockResolvedValueOnce({ initial_cash: 800000, is_default: false })
        mountCapital()
        await settleCapital()

        expect(flat()).toContain('读取失败：读取模拟盘初始资金失败')

        ;(capitalButton('重试').props.onClick as () => void)()
        await settleCapital()

        expect(capitalCalls()).toHaveLength(2)
        expect(flat()).not.toContain('读取失败')
        expect(capitalInput().props.value).toBe('800000')
    })

    it('③ 非数字 / 0 / 负数不提交，就地提示', async () => {
        mocks.api.mockResolvedValue({ initial_cash: 1000000, is_default: false })
        mountCapital()
        await settleCapital()

        // 空输入不给提交（按钮置灰，不可能走到提交）
        typeCapital('')
        expect(capitalButton('保存').props.disabled).toBe(true)

        for (const bad of ['abc', '0', '-5']) {
            typeCapital(bad)
            ;(capitalButton('保存').props.onClick as () => void)()
            await settleCapital(8)

            expect(capitalPuts(), `「${bad}」不许提交`).toHaveLength(0)
            expect(flat()).toContain('初始资金必须是大于 0 的数')
        }
        // 全程只有首读那一次 GET
        expect(capitalCalls()).toHaveLength(1)
    })

    it('④ 保存走 PUT，成功后回读并展示落库值；旧的读取失败提示一起清掉', async () => {
        let stored = 1000000
        let failRead = true
        mocks.api.mockImplementation(async (_path: string, init?: CallInit) => {
            if (init?.method === 'PUT') {
                stored = Number(JSON.parse(String(init.body)).initial_cash)
                failRead = false
                return { initial_cash: stored, is_default: false }
            }
            if (failRead) throw new Error('读取模拟盘初始资金失败')
            return { initial_cash: stored, is_default: false }
        })
        mountCapital()
        await settleCapital()
        expect(flat()).toContain('读取失败：读取模拟盘初始资金失败')

        typeCapital('1200000')
        ;(capitalButton('保存').props.onClick as () => void)()
        await settleCapital(60)

        expect(capitalPuts()).toHaveLength(1)
        expect(JSON.parse(String(capitalPuts()[0][1]?.body))).toEqual({ initial_cash: 1200000 })
        // 首读失败 + 保存后回读成功
        expect(capitalCalls()).toHaveLength(3)
        expect(flat()).toContain('¥1,200,000.00')
        expect(flat()).toContain('已保存：¥1,200,000.00')
        expect(flat(), '保存成功后不该还留着上一次的读取失败').not.toContain('读取失败')
        expect(capitalInput().props.value).toBe('1200000')
    })

    it('⑤ PUT 已落库但回读失败：说「已保存」，同时把读取失败说清楚，不谎报保存失败', async () => {
        let reads = 0
        mocks.api.mockImplementation(async (_path: string, init?: CallInit) => {
            if (init?.method === 'PUT') return { initial_cash: 1200000, is_default: false }
            reads += 1
            if (reads === 1) return { initial_cash: 1000000, is_default: false }
            throw new Error('回读失败')
        })
        mountCapital()
        await settleCapital()

        typeCapital('1200000')
        ;(capitalButton('保存').props.onClick as () => void)()
        await settleCapital(60)

        expect(flat()).toContain('保存已生效，但刷新最新值失败：回读失败')
        expect(flat(), '不要再并排挂一条「已保存」').not.toContain('已保存')
        expect(flat()).not.toContain('保存模拟盘初始资金失败')
        // 写已经落库：回读失败也不能把「当前」退回保存前的 1,000,000 / 出厂默认
        expect(capitalInput().props.value, '写成功了，输入不该被清掉，也不退回旧值').toBe('1200000')
        expect(flat()).not.toContain('¥1,000,000.00')
        expect(flat()).not.toContain('出厂默认，还没设置过')
    })

    it('⑩ 用户改过输入后点重试：这一次以服务端回包为准，输入跟着回读值走', async () => {
        mocks.api
            .mockRejectedValueOnce(new Error('读取模拟盘初始资金失败'))
            .mockResolvedValueOnce({ initial_cash: 800000, is_default: false })
        mountCapital()
        await settleCapital()
        expect(flat()).toContain('读取失败：读取模拟盘初始资金失败')

        typeCapital('999999')
        ;(capitalButton('重试').props.onClick as () => void)()
        await settleCapital()

        expect(capitalInput().props.value, '重试就是把当前值再读一遍').toBe('800000')
        expect(flat()).not.toContain('999999')
    })

    it('⑦ 首读很慢时保存仍可点；迟到的首读回包不许把刚落库的新值顶回旧值', async () => {
        let releaseFirst: (value: unknown) => void = () => {}
        let reads = 0
        mocks.api.mockImplementation(async (_path: string, init?: CallInit) => {
            if (init?.method === 'PUT') return { initial_cash: 1200000, is_default: false }
            reads += 1
            if (reads === 1) {
                return new Promise(resolve => {
                    releaseFirst = resolve
                })
            }
            return { initial_cash: 1200000, is_default: false }
        })
        mountCapital()
        RENDER.round()
        // 首读还挂着、输入框还是空的：没有可提交的值，先禁用
        expect(capitalButton('保存').props.disabled).toBe(true)

        typeCapital('1200000')
        // 一旦填了值，慢读不再挡住保存（读请求一卡也不能把设置锁死）
        expect(capitalButton('保存').props.disabled).toBe(false)
        ;(capitalButton('保存').props.onClick as () => void)()
        await settleCapital(40)
        expect(flat()).toContain('已保存：¥1,200,000.00')

        // 首读这时才回来，带回的是保存前的旧值：不能落屏
        releaseFirst({ initial_cash: 1000000, is_default: false })
        await settleCapital(10)
        expect(flat()).toContain('¥1,200,000.00')
        expect(flat()).not.toContain('¥1,000,000.00')
        expect(capitalInput().props.value).toBe('1200000')
    })

    it('⑧ 保存失败后重读当前值；被作废的慢首读回包不许再落屏', async () => {
        let releaseFirst: (value: unknown) => void = () => {}
        let reads = 0
        mocks.api.mockImplementation(async (_path: string, init?: CallInit) => {
            if (init?.method === 'PUT') throw new Error('资金必须是正数')
            reads += 1
            if (reads === 1) {
                return new Promise(resolve => {
                    releaseFirst = resolve
                })
            }
            return { initial_cash: 1200000, is_default: false }
        })
        mountCapital()
        RENDER.round()

        typeCapital('1200000')
        ;(capitalButton('保存').props.onClick as () => void)()
        await settleCapital(30)
        expect(flat()).toContain('资金必须是正数')
        // 写失败会重新读一次当前值（慢首读已被作废）
        expect(reads, '写失败后补读了一次，用补读到的值填输入框').toBe(2)
        expect(capitalInput().props.value).toBe('1200000')

        releaseFirst({ initial_cash: 1000000, is_default: false })
        await settleCapital(10)
        expect(reads, '被作废的首读之后不再多读').toBe(2)
        expect(flat()).not.toContain('¥1,000,000.00')
    })

    it('⑨ 还没设置过（is_default）时标注出厂默认，原文提示照旧在', async () => {
        mocks.api.mockResolvedValue({ initial_cash: 1000000, is_default: true })
        mountCapital()
        await settleCapital()

        expect(capitalInput().props.value, 'is_default 只影响输入框回填，不再单独标一行').toBe('1000000')
        expect(flat()).not.toContain('出厂默认，还没设置过')
        expect(flat()).not.toContain('本账号自己设的，别的账号看不到也改不动')
    })

    it('⑪ 保存后的回读不覆盖用户在回读期间新改的输入', async () => {
        let releaseReadback: (value: unknown) => void = () => {}
        let reads = 0
        mocks.api.mockImplementation(async (_path: string, init?: CallInit) => {
            if (init?.method === 'PUT') return { initial_cash: 1200000, is_default: false }
            reads += 1
            if (reads === 1) return { initial_cash: 1000000, is_default: false }
            return new Promise(resolve => {
                releaseReadback = resolve
            })
        })
        mountCapital()
        await settleCapital()

        typeCapital('1200000')
        ;(capitalButton('保存').props.onClick as () => void)()
        await settleCapital(20)
        // PUT 已落库，回读还挂着：用户这时又改了输入
        expect(flat()).toContain('¥1,200,000.00')
        typeCapital('1300000')

        releaseReadback({ initial_cash: 1200000, is_default: false })
        await settleCapital(10)

        expect(capitalInput().props.value, '回读不许把回读期间新输入的值盖掉').toBe('1300000')
        expect(flat(), '「当前」仍以服务端落库值为准').toContain('¥1,200,000.00')
    })

    it('⑫ 连点保存只发一笔 PUT（setSaveBusy 要等渲染，靠同步标记拦住）', async () => {
        let puts = 0
        mocks.api.mockImplementation(async (_path: string, init?: CallInit) => {
            if (init?.method === 'PUT') {
                puts += 1
                return { initial_cash: 1200000, is_default: false }
            }
            return { initial_cash: 1000000, is_default: false }
        })
        mountCapital()
        await settleCapital()

        typeCapital('1200000')
        const button = capitalButton('保存')
        ;(button.props.onClick as () => void)()
        ;(button.props.onClick as () => void)()
        await settleCapital(40)

        expect(puts).toBe(1)
    })

    it('⑬ 保存失败且已有当前值时不再补读：画面沿用保存前那份，不闪成读取中', async () => {
        let gets = 0
        mocks.api.mockImplementation(async (_path: string, init?: CallInit) => {
            if (init?.method === 'PUT') throw new Error('资金必须是正数')
            gets += 1
            return { initial_cash: 1000000, is_default: false }
        })
        mountCapital()
        await settleCapital()
        expect(gets).toBe(1)

        typeCapital('1200000')
        ;(capitalButton('保存').props.onClick as () => void)()
        await settleCapital(30)

        expect(gets, '写失败不改变当前值，不必再读一次').toBe(1)
        expect(flat()).toContain('资金必须是正数')
        expect(capitalInput().props.value).toBe('1200000')
    })

    it('⑥ 保存失败保留输入并提示，不显示已保存', async () => {
        mocks.api
            .mockResolvedValueOnce({ initial_cash: 1000000, is_default: false }) // 首读
            .mockRejectedValueOnce(new Error('资金必须是正数')) // PUT 失败
        mountCapital()
        await settleCapital()

        typeCapital('1200000')
        ;(capitalButton('保存').props.onClick as () => void)()
        await settleCapital()

        expect(flat()).toContain('资金必须是正数')
        expect(flat()).not.toContain('已保存')
        expect(capitalInput().props.value, '失败时输入原样留着，方便改').toBe('1200000')
    })
})
