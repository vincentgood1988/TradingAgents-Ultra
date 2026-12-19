import { Fragment, useCallback, useState, useEffect, useMemo, useRef, useSyncExternalStore } from 'react'
import { Save, Database, Loader2, Trash2, Link2, Bell, Flame, Send, Webhook, Sparkles, ToggleRight, Wallet } from 'lucide-react'
import { api } from '@/services/api'
import { MODEL_PROVIDER_PRESETS, type ModelProviderPreset } from '@/services/adminApi'
import { callFusionApi } from '@/services/fusionApi'
import { FEATURE_SWITCH_ROWS } from '@/services/fusionPrefs'
import type { RuntimeConfig, RuntimeConfigUpdate, RuntimeWarmupResult, UserToken } from '@/types'
import Badge from '@/components/ui/Badge'
import Btn from '@/components/ui/Btn'
import Card from '@/components/ui/Card'
import Divider from '@/components/ui/Divider'
import EmptyState from '@/components/ui/EmptyState'
import Field from '@/components/ui/Field'
import Modal from '@/components/ui/Modal'
import Kv from '@/components/ui/Kv'
import FusionSecurityCard from '@/components/settings/FusionSecurityCard'
import { MASK_PLACEHOLDER } from '@/components/settings/types'
import { useFusionPrefs } from '@/hooks/useFusionPrefs'

type ProviderPreset = ModelProviderPreset

/**
 * 自定义分析提示已经由 `GET/PATCH /v1/config` 落库收发；公共类型 `RuntimeConfig` 里还没有这一列，
 * 这里把读写要用到的那一列就地扩出来，不另立一套配置类型。
 */
type RuntimeConfigWithPrompt = RuntimeConfig & { custom_prompt?: string | null }
export type RuntimeConfigUpdateWithPrompt = RuntimeConfigUpdate & { custom_prompt?: string }

/**
 * 用户级钉钉 / 飞书机器人 webhook：底座 `PATCH /v1/config` 早就收这两列
 * （`dingtalk_webhook_url` / `feishu_webhook_url` 与两个 clear 开关，含官方域名校验与掩码回显），
 * 公共类型 `RuntimeConfig` / `RuntimeConfigUpdate` 里还没有它们。与上面 `custom_prompt` 同一做法
 * 就地扩出来，不为两列地址另立一套配置类型。
 */
type RuntimeConfigWithChannels = RuntimeConfigWithPrompt & {
    has_dingtalk_webhook?: boolean
    dingtalk_webhook_display?: string | null
    has_feishu_webhook?: boolean
    feishu_webhook_display?: string | null
}
export type RuntimeConfigUpdateWithChannels = RuntimeConfigUpdateWithPrompt & {
    dingtalk_webhook_url?: string
    feishu_webhook_url?: string
    clear_dingtalk_webhook?: boolean
    clear_feishu_webhook?: boolean
}

/**
 * 一个通知通道的三列（运营是否开放 / 凭据是否配全 / 两者同时成立才算启用）。
 * 取自 `GET /v1/fusion/health` 的 `notify.channels`，与后端 `NotificationRouter.channel_states()`
 * 同一份读法：前端不再自己推「运营 and 凭据」。
 */
export type NotifyChannelState = { switched_on: boolean; configured: boolean; enabled: boolean }
export type NotifyChannelStates = Record<string, NotifyChannelState>

/** 用户级通知开关：与 9 个功能键同表不同组，写值走同一个 `POST /v1/fusion/prefs`。 */
const NOTIFY_CHANNEL_KEYS = {
    wecom: 'NOTIFY_WECOM',
    dingtalk: 'NOTIFY_DINGTALK',
    feishu: 'NOTIFY_FEISHU',
    email: 'NOTIFY_EMAIL',
} as const

export type NotifyChannel = keyof typeof NOTIFY_CHANNEL_KEYS

/** 左栏四行的显示顺序：也是多路同时开着（历史数据）时右侧取哪一路的顺序。 */
export const NOTIFY_CHANNELS: readonly NotifyChannel[] = ['wecom', 'dingtalk', 'feishu', 'email']

/** 地址按用户走的通道；企业微信仍用运营端那份地址，不在名单里。 */
const USER_SCOPED_CHANNELS: readonly string[] = ['dingtalk', 'feishu']

/** 四路通道的显示名：行、配置块与状态话共用一份，避免两处各写一遍。 */
const NOTIFY_CHANNEL_LABELS: Record<NotifyChannel, string> = {
    wecom: '企业微信 Webhook',
    dingtalk: '钉钉机器人 Webhook',
    feishu: '飞书机器人 Webhook',
    email: '邮件报告推送',
}

export type NotifyChannelView = 'closed' | 'pending-credentials' | 'open'

/**
 * 通道在用户端该怎么画：运营层只决定「上不上线」，地址一律看本账号自己那一份。
 *
 * - `switched_on` 为假（运营没上线）→ `closed`，这一路对用户**整块不存在**，连标题都不画；
 * - 用户级通道（钉钉 / 飞书，`userScoped=true`）上线即可填：本账号填没填地址由页面自己的
 *   `storedAs` 决定，运营端有没有全局凭据不再是这一块的前提，故永远不会落到
 *   `pending-credentials`；
 * - 非用户级通道保留旧口径：开放但运营端凭据没配全 → `pending-credentials`。
 *
 * 通道状态还没读到（或读失败）一律按 `closed` 处理：与功能开关「未取到数据按未开放」同一口径。
 */
export function notifyChannelView(
    state?: NotifyChannelState | null,
    userScoped = false,
): NotifyChannelView {
    if (!state || state.switched_on !== true) return 'closed'
    if (userScoped) return 'open'
    return state.configured === true ? 'open' : 'pending-credentials'
}

/**
 * 健康检查回包 → 通道三列表。形状不对（没这一层、给的不是对象）一律当「没读到」返回 `null`，
 * 由调用方按未开放处理：拿半截结构去渲染只会把某一路画成「已开放」。
 */
export function readNotifyChannels(body: unknown): NotifyChannelStates | null {
    const channels = (body as { notify?: { channels?: unknown } } | null | undefined)?.notify?.channels
    // 数组也是 object：它是「一串东西」，不是「通道 → 三列」的表，按没读到处理
    if (!channels || typeof channels !== 'object' || Array.isArray(channels)) return null
    return channels as NotifyChannelStates
}

/**
 * 健康检查回包 → 地址按用户走的通道名单（钉钉 / 飞书）。
 *
 * 后端放在 `notify.user_scoped`（通道级标记）而不是塞进每通道字典：三列形状是既有契约，
 * 多一列会改掉所有历史消费者的读数。
 *
 * 该键缺失或形状不对时按**已知的用户级通道**兜底，而不是空名单：旧后端 / 半量部署下
 * 空名单会把钉钉 / 飞书退回「按运营端凭据判待配置」的旧口径，正是要移除的路径。
 */
export function readUserScopedChannels(body: unknown): string[] {
    const list = (body as { notify?: { user_scoped?: unknown } } | null | undefined)?.notify?.user_scoped
    if (!Array.isArray(list)) return [...USER_SCOPED_CHANNELS]
    return list.filter((item): item is string => typeof item === 'string')
}

/** 通道草稿：true = 打算开启。点开关只改这里，点「保存通知设置」才落库。 */
export type NotifyDraft = Record<NotifyChannel, boolean>

export function sameNotifyDraft(a: NotifyDraft, b: NotifyDraft): boolean {
    return NOTIFY_CHANNELS.every(channel => a[channel] === b[channel])
}

/** 草稿三位的紧凑写法：给 effect 当 deps，避免每轮渲染都是新对象。 */
function notifyDraftKey(draft: NotifyDraft): string {
    return NOTIFY_CHANNELS.map(channel => (draft[channel] ? '1' : '0')).join('')
}

/** 失败提示统一取错误信息；拿不到 Error 时用调用方给的兜底文案。 */
function errorMessage(err: unknown, fallback: string): string {
    return err instanceof Error ? err.message : fallback
}

/**
 * 点一下开关之后的草稿：通道互斥。
 *
 * 打开一路就把另外几路关掉（只改草稿）；关掉一路不自动打开别的；四路可以全关。
 * 写成纯函数是为了让「互斥」只有一处实现，渲染层与用例都读同一份结果。
 */
export function toggleNotifyDraft(draft: NotifyDraft, channel: NotifyChannel, next: boolean): NotifyDraft {
    if (!next) return { ...draft, [channel]: false }
    const out: NotifyDraft = { ...draft, [channel]: true }
    for (const other of NOTIFY_CHANNELS) {
        if (other !== channel) out[other] = false
    }
    return out
}

/** 右侧画哪一路的配置 / 草稿里究竟哪一路算「当前」：取显示顺序第一个开着的那路。 */
export function notifyActiveChannel(draft: NotifyDraft): NotifyChannel | null {
    return NOTIFY_CHANNELS.find(channel => draft[channel]) ?? null
}

/**
 * 互斥收敛：最多留一路开着（取显示顺序第一个）。
 *
 * 服务端历史数据可能多路全开（旧版没有互斥，也没有迁移）。界面按互斥规则只认一路，
 * 草稿因此与基线不同、如实亮「未保存」；点一次保存就把多余的那几路写成关。
 */
export function exclusiveNotifyDraft(draft: NotifyDraft): NotifyDraft {
    const active = notifyActiveChannel(draft)
    const out = {} as NotifyDraft
    for (const channel of NOTIFY_CHANNELS) out[channel] = channel === active
    return out
}

/**
 * 草稿的服务端基线：只认运营端已开放的通道。
 *
 * 未开放的通道整行都不渲染，用户不可能把它打开，草稿恒为关——基线也按关算，
 * 否则「保存」会替用户往一条看不见的通道里写 enabled=true（后端 403）。
 */
export function notifyStoredDraft(
    rows: ReadonlyArray<{ key: string; user_enabled?: boolean }> | null,
    visible: Record<NotifyChannel, boolean>,
): NotifyDraft {
    const pick = (channel: NotifyChannel): boolean =>
        visible[channel] === true &&
        rows?.find(row => row.key === NOTIFY_CHANNEL_KEYS[channel])?.user_enabled === true
    const out = {} as NotifyDraft
    for (const channel of NOTIFY_CHANNELS) out[channel] = pick(channel)
    return out
}

/**
 * 这张卡有没有未落库的改动：开关草稿与基线不一致，或右栏那一份地址有内容。
 *
 * 企业微信旧的定时报告开关不参与这里：它只在「企业微信这一路真的被改动」时随保存收敛，
 * 两处初值不一致（例如用户从没在这里动过）不该让页面一进来就亮「未保存」。
 */
export function isNotifyUnsaved(input: {
    draft: NotifyDraft
    stored: NotifyDraft
    addressDirty: boolean
}): boolean {
    if (!sameNotifyDraft(input.draft, input.stored)) return true
    return input.addressDirty
}

/**
 * 通道状态的重读依据：四行 `NOTIFY_*`（企业微信 / 钉钉 / 飞书 / 邮件）的用户层与运营层读数拼成的一份签名。
 *
 * 「运营端开没开这一路」在 prefs 与健康检查里各有一份（后端同一个判定：`_notify_operator_enabled`
 * 与 `channel_switched_on`）。只在挂载时读一次健康检查会停在旧值 —— 运营端中途放开某一路、
 * 或用户在本页翻过开关之后，`channelView` 仍是 `closed`，输入框永远不出现，只能整页刷新。
 * 这里只给「什么时候该重读」一个判据：签名变了才读，不做轮询（轮询会拿一份几乎不变的读数
 * 换掉整页的请求预算）。
 */
export function notifyChannelSignature(
    rows: ReadonlyArray<{ key: string; user_enabled?: boolean; operator_enabled?: boolean }> | null,
): string {
    return Object.values(NOTIFY_CHANNEL_KEYS)
        .map(key => {
            const row = rows?.find(item => item.key === key)
            const operator = row?.operator_enabled === true ? '1' : '0'
            const user = row?.user_enabled === true ? '1' : '0'
            return `${key}:${operator}${user}`
        })
        .join('|')
}

/** 两个模型名都空时给用户看的提示：与后端 400 的文案逐字一致，前端这里只是先拦一次。 */
export const MODEL_NAMES_MISSING_MESSAGE = '请先在设置里填写常规模型与推理模型'

/**
 * 保存前的模型名检查：常规与推理两个输入框都空 → 返回提示文案，否则 `null`。
 *
 * 只判「两个都空」：只填一个时后端按交叉互补补全，与前端口径一致；
 * 真正的最终防线仍是发起分析时的后端 400。
 */
export function modelNamesProblem(quickThinkLlm: string, deepThinkLlm: string): string | null {
    if (quickThinkLlm.trim() || deepThinkLlm.trim()) return null
    return MODEL_NAMES_MISSING_MESSAGE
}

/**
 * 运行时配置载荷的入参：除页面状态外只多一项 `customPromptLoaded`——「提示这一列读到过没有」。
 * 它与 `customPrompt` 的取值是两件事：读到过且用户清空，要能发空串；没读到过，字段整个不出现。
 */
type RuntimeConfigPayloadInput = {
    llmProvider: string
    backendUrl?: string
    deepThinkLlm: string
    quickThinkLlm: string
    maxDebateRounds: number
    maxRiskRounds: number
    apiKey?: string
    defaultAnalysts: string[]
    includeEmail: boolean
    includeWecom: boolean
    wecomWebhook?: string
    wecomReportEnabled: boolean
    emailReportEnabled: boolean
    customPromptLoaded: boolean
    customPrompt: string
    /** 钉钉 / 飞书机器人地址：页面上填了新值才随这份载荷上送，留空表示「不改动已存的那份」 */
    dingtalkWebhook?: string
    feishuWebhook?: string
}

/**
 * 运行时配置载荷。这一份同时被「保存配置」「预热」等入口用，所以 `custom_prompt` 的出现与否
 * 必须按「提示这一列读到过没有」判，不能按「提示是不是空」判：
 *
 * - 读配置失败或还没回来时输入框里是空串，无条件带上这一列，点一下保存就把已存的提示清成 NULL，
 *   而用户什么都没干；
 * - 反过来「提示为空就不发」也不行：那样用户永远清不掉自己的提示。
 */
export function buildRuntimeConfigUpdate(input: RuntimeConfigPayloadInput): RuntimeConfigUpdateWithChannels {
    return {
        llm_provider: input.llmProvider,
        backend_url: input.backendUrl || undefined,
        deep_think_llm: input.deepThinkLlm,
        quick_think_llm: input.quickThinkLlm,
        max_debate_rounds: input.maxDebateRounds,
        max_risk_discuss_rounds: input.maxRiskRounds,
        api_key: input.apiKey || undefined,
        ...(input.includeWecom ? {
            wecom_webhook_url: input.wecomWebhook?.trim() || undefined,
            wecom_report_enabled: input.wecomReportEnabled,
        } : {}),
        ...(input.includeEmail ? { email_report_enabled: input.emailReportEnabled } : {}),
        // 两列地址只在这一笔真的填了东西时出现：留空表示「不动已存的那份」，
        // 无条件带上空串等于替用户清掉已保存的地址（与 custom_prompt 同一类毛病）。
        ...(input.dingtalkWebhook?.trim() ? { dingtalk_webhook_url: input.dingtalkWebhook.trim() } : {}),
        ...(input.feishuWebhook?.trim() ? { feishu_webhook_url: input.feishuWebhook.trim() } : {}),
        default_analysts: input.defaultAnalysts,
        ...(input.customPromptLoaded ? { custom_prompt: input.customPrompt } : {}),
    }
}

/**
 * 分析师数组的同步镜像：事件里读到的永远是用户最后一次操作的结果。
 * 这里只声明形状，好让取值动作能被用例直接钉住，不必去模拟 React 的重渲染时序。
 */
export type AnalystMirror = { current: string[] }

/**
 * 保存链路要用的分析师清单：只认同步镜像。
 *
 * `applyAnalystChange` 是先改镜像、再 `setDefaultAnalysts`，而 React 的状态更新是异步的：
 * 用户点完开关紧接着点「保存配置」，渲染闭包里那一位还是改之前的值，拿它上送就把刚点的开关覆盖回去。
 * 镜像在事件里同步生效，所以无论重渲染有没有来得及，发出去的都是最后一次操作的结果。
 */
export function analystsForSave(mirror: AnalystMirror): string[] {
    return mirror.current
}

/**
 * 分析师开关请求要发的那一份数组：轮到这一笔真正发送时才从同步镜像取。
 *
 * 服务端按整体覆盖写分析师数组，两笔开关请求并发时后到的那份会把先到的那份整个换掉，
 * 于是先点的开关在服务端丢了、界面上却两个都亮着。载荷改成「发送这一刻取镜像」，
 * 再配上 `createSerialChannel` 排队，后一笔就一定带着前一笔的结果。
 */
export function analystTogglePayload(mirror: AnalystMirror): string[] {
    return [...mirror.current]
}

/**
 * 串行通道：一次只放一笔请求出去，下一笔排到队尾，等上一笔落地（成败都算）再开始。
 * 载荷在任务内部取，所以真正发送时看到的是上一笔之后的状态，不会出现两份都从同一份旧快照算起。
 */
export function createSerialChannel() {
    let tail: Promise<void> = Promise.resolve()
    return {
        run<T>(task: () => Promise<T>): Promise<T> {
            const result = tail.then(task)
            // 队列自身不带着失败往下走：前一笔的失败由它自己的调用方处理，不挡住后一笔
            tail = result.then(() => undefined, () => undefined)
            return result
        },
    }
}

/**
 * 输入框内容与服务端最近确认的值不一致，就是「有未落库的修改」。
 * 比较口径与回读一致：服务端写库时去掉了首尾空白，回读也去掉，所以这里两边同样去掉再比。
 * 不这么比的话，用户敲了带尾空格的「盯住毛利率 」，服务端存成「盯住毛利率」，
 * 保存成功之后输入框与基线永远差一个空格，「未保存」标记就再也消不掉。
 */
export function isPromptDirty(draft: string, stored: string): boolean {
    return draft.trim() !== stored.trim()
}

/**
 * 界面上「这段提示还没落库」这件事成不成立。
 *
 * 只看草稿与基线比出不来：这一列还没读到时基线也是空的，用户手里的内容与它一比就相等，
 * 于是有未落库内容却一条提示都没有。没读到就代表「服务端眼下是什么不知道」，
 * 此时草稿有内容本身就是待落地的东西；读到之后才回到「草稿与基线不一致」这一个口径。
 */
export function isPromptUnsaved(snapshot: PromptSnapshot): boolean {
    if (!snapshot.loaded) return snapshot.draft.trim() !== ''
    return isPromptDirty(snapshot.draft, snapshot.stored)
}

/**
 * 保存成功后要回填到输入框的提示：取服务端回读值。
 * 服务端会把纯空白规整成空值，回读也就得按回读结果如实显示，不能拿用户输入的那份空白顶着。
 * 入参只声明这一列：公共配置类型里还没有它，服务端回的当前配置里已经有。
 */
export function readBackPrompt(current: { custom_prompt?: string | null } | null | undefined): string {
    const value = current?.custom_prompt
    // 服务端写库时已经 strip 过（纯空白落成空值），所以这里再去掉首尾空白不会丢掉它保留过的任何字符
    return typeof value === 'string' ? value.trim() : ''
}

/**
 * 回包里到底有没有提示这一列：`readBackPrompt` 把「这一列为空」与「这一列没回来」都读成空串，
 * 那两种情况的后果完全不同——后者拿去改基线，下一次保存就会把空串写上去，替用户清掉已存的提示。
 * 显式的 null 是服务端「这一列没有值」的读数，算拿到；undefined / 缺键说明这一列不在回包里。
 */
export function hasPromptColumn(current: { custom_prompt?: string | null } | null | undefined): boolean {
    if (!current || !('custom_prompt' in current)) return false
    return typeof current.custom_prompt === 'string' || current.custom_prompt === null
}

/**
 * 提示的未保存标记：用界面状态本身表达，不写解释保存方式的说明文案。
 * 只做「有没有」这一件事，读数因此可以直接落在渲染结果上。
 *
 * 作用域是设置页自己的草稿：自定义提示那一格与「通知与推送」卡共用同一份样式与文案。
 * `未保存` 是写在这里的页面文案，没有可配置入口，所以它不是通用 UI 原语：
 * 别的页面要用，得先把它参数化，而不是直接 import 过来当公共组件。
 *
 * 测试直接渲染这个组件是刻意的：要守的行为就是「脏就出现、不脏就什么都不渲染，且不带说明文案」，
 * 在这一层验才看得住；换成整页渲染，`未保存` 可能来自页面别处，判别力反而下降。
 */
export function PromptDirtyMark({ dirty }: { dirty: boolean }) {
    if (!dirty) return null
    return <Badge tone="amber" data-unsaved="true">未保存</Badge>
}

/**
 * 保存回包要不要把服务端值铺回输入框：只有「发出请求那一刻的草稿」现在还在，才铺回去。
 * 等待期间用户又敲了字，铺回去就等于把新输入删掉。
 */
export function shouldAdoptReadBack(sentDraft: string, draftNow: string): boolean {
    return sentDraft === draftNow
}

/**
 * 提示这一列的单一真相：三项（读到过没有 / 当前草稿 / 服务端基线）同一份快照一起进出。
 *
 * 从前这三项各走一条路——「读到过没有」是 state、「草稿」是 ref、「基线」又是 state，
 * 于是同一个问题换四个位置冒：预热读了 state 里那份旧的「读到过没有」把这一列整个漏掉、
 * 读取失败留着上一次的成功标志、回包刚写进草稿而载荷读到的是另一时刻的值、
 * 第二次读取拿的是处理函数创建时的基线。合并成一个同步可读的源之后，
 * 事件处理器与载荷构造读到的都是「此刻」这一份，没有哪一处能读到过期值。
 */
export type PromptSnapshot = {
    /** 这一列读到过没有：只有真的拿到服务端值才置真，读失败要回落到假 */
    loaded: boolean
    /** 用户当前输入（草稿）：事件里同步推进，不等重渲染 */
    draft: string
    /** 服务端最近一次确认过的值：输入框与它不一致就是「有未落库的修改」 */
    stored: string
}

/**
 * 异步回包出发时领的票：`draft` 是发出那一刻的草稿，`seq` 是这一笔的发出序号。
 * 回包回来时按这两项判「有没有被更晚的操作抢先」，与渲染闭包里的旧值无关。
 */
export type PromptTicket = { draft: string; seq: number }

export type PromptSource = {
    /** 同步读：任何时刻读到的都是当下这一份，不需要等重渲染 */
    read(): PromptSnapshot
    subscribe(listener: () => void): () => void
    /** 发请求这一刻领票：回包据此判先后 */
    ticket(): PromptTicket
    /** 用户输入：草稿同步推进，基线与「读到过没有」不动 */
    type(next: string): void
    /** 回包带回服务端值：期间草稿没变就整份采纳，变过只换基线 */
    acceptServer(value: string, ticket: PromptTicket): 'adopted' | 'baseline-only' | 'stale'
    /** 只换基线：手上有未落库的草稿时用，输入框一个字都不动 */
    acceptBaseline(value: string, ticket: PromptTicket): 'baselined' | 'stale'
    /** 本地旧版残留抬成草稿：草稿是本地那份、基线是服务端那份，页面因此报「未保存」 */
    promoteLegacy(draft: string, stored: string, ticket: PromptTicket): 'promoted' | 'stale'
    /**
     * 读取失败：回到「未读到」，此后的载荷不再带这一列。
     * 失败也是一种异步结果，同样按发出序号判先后——更晚落地的服务端值不许被一次早先的失败抹掉。
     */
    markUnloaded(ticket: PromptTicket): 'unloaded' | 'stale'
}

/**
 * 提示这一列的容器：三项只有一个写入点，读写都走这里。
 *
 * 先后顺序按「发出序号」判：回包只在自己不比已落地的那份更旧时才动状态，
 * 所以「第一次读取的回包比第二次迟」「保存回包比配置回读迟」这类交错都不会把新值写回旧值。
 * 草稿在请求发出之后被改过时（判据沿用 `shouldAdoptReadBack`），回包只换基线、不碰草稿。
 */
export function createPromptSource(): PromptSource {
    let snapshot: PromptSnapshot = { loaded: false, draft: '', stored: '' }
    // 发出去的票序号，与已落地那一笔的序号：后者用来挡「更旧的回包」
    let sentSeq = 0
    let adoptedSeq = 0
    const listeners = new Set<() => void>()

    const commit = (next: PromptSnapshot) => {
        snapshot = next
        for (const listener of [...listeners]) listener()
    }
    // 被更晚的采纳抢先：这份回包比手上那份旧，一个字都不许改
    const preempted = (ticket: PromptTicket): boolean => ticket.seq < adoptedSeq
    const land = (ticket: PromptTicket) => {
        adoptedSeq = ticket.seq
    }

    return {
        read: () => snapshot,
        subscribe(listener) {
            listeners.add(listener)
            return () => {
                listeners.delete(listener)
            }
        },
        ticket() {
            sentSeq += 1
            return { draft: snapshot.draft, seq: sentSeq }
        },
        type(next) {
            commit({ ...snapshot, draft: next })
        },
        acceptServer(value, ticket) {
            if (preempted(ticket)) return 'stale'
            land(ticket)
            if (!shouldAdoptReadBack(ticket.draft, snapshot.draft)) {
                // 等待期间又敲了字：回包只换基线，新输入留着，「未保存」标记照旧亮着
                commit({ ...snapshot, loaded: true, stored: value })
                return 'baseline-only'
            }
            commit({ loaded: true, draft: value, stored: value })
            return 'adopted'
        },
        acceptBaseline(value, ticket) {
            if (preempted(ticket)) return 'stale'
            land(ticket)
            commit({ ...snapshot, loaded: true, stored: value })
            return 'baselined'
        },
        promoteLegacy(draft, stored, ticket) {
            if (preempted(ticket)) return 'stale'
            land(ticket)
            commit({ loaded: true, draft, stored })
            return 'promoted'
        },
        markUnloaded(ticket) {
            // 这次失败之前已经有更晚的采纳落地：手上那份比它新，失败不许把它抹掉
            if (preempted(ticket)) return 'stale'
            // 序号照常推进再判状态：不推进的话，比这次失败更早发出的回包会被当成「没被抢先」，
            // 一次迟到的旧读取反而能盖掉这次失败的结论（或反过来把更新的值判成过期）。
            land(ticket)
            // 已经是「未读到」时快照不用改：省一次重渲染，也不把快照对象换新
            if (!snapshot.loaded) return 'unloaded'
            // 草稿与基线不动：一次读取失败不代表用户手里的草稿要没，也不代表基线该归零
            commit({ ...snapshot, loaded: false })
            return 'unloaded'
        },
    }
}

/**
 * 载荷里提示那两项只从这一个快照取：读到过没有 + 草稿。
 * 两项出自同一份快照，所以「读的是不是更新过的那一份」在构造载荷这一刻就已经定死。
 */
export function promptPayloadFields(snapshot: PromptSnapshot): { customPromptLoaded: boolean; customPrompt: string } {
    return { customPromptLoaded: snapshot.loaded, customPrompt: snapshot.draft }
}

/**
 * 保存反馈的文案：只说这一次真正落库的那部分。
 * 提示还有未落库的修改（或这一列根本没读到）时，反馈不能顺带把提示说成已保存。
 */
export function saveFeedback(message: string, promptSettled: boolean): string {
    return promptSettled ? message : `${message}（提示未保存）`
}

/**
 * 旧版把自定义提示缓存在浏览器本地（`ta-custom-prompt`）。这份残留只能在读到服务端值之后处置：
 * 服务端已有内容时它不是唯一一份，可以清掉；服务端为空时它就是用户唯一的一份，要抬成可见草稿，
 * 并在保存成功之前一直留在本地——先删后读、或读之前就删，都会把用户那段提示永久弄丢。
 */
export function legacyPromptDisposition(serverPrompt: string, legacyPrompt: string): 'drop-local' | 'keep-as-draft' {
    if (legacyPrompt.trim() === '') return 'drop-local'
    return serverPrompt.trim() === '' ? 'keep-as-draft' : 'drop-local'
}

/**
 * 保存成功后本地旧版残留的去处：只看这一次真正发生过的事，不看渲染闭包里的标志位。
 *
 * 渲染闭包里那份「读到过没有」是这一轮渲染的值，拿它判「这一笔有没有把提示送上去」
 * 读到的是上一次的结果；判据只认这一笔的载荷与这一笔的回包。
 *
 * - 这一笔的载荷里带了提示：服务端刚接下这份内容，本地那份不再是唯一一份，清掉；
 * - 回包里没有这一列：服务端现在是什么都不知道，本地这份不动；
 * - 这一笔没带、回包里服务端已有内容：本地那份也是旧的，清掉；
 * - 这一笔没带、服务端仍是空值：本地那份还是唯一一份（配置没读到就点了保存就走到这里），
 *   这时清掉等于删掉用户唯一一份提示，而页面显示「未加载」，用户根本没看见过它。
 */
export function legacyDropAfterSave(input: {
    carriedPrompt: boolean
    responseHasPrompt: boolean
    serverPrompt: string
    legacyPrompt: string
}): boolean {
    if (input.legacyPrompt.trim() === '') return true
    // 这一笔把提示送上去了：服务端刚收下这份内容，本地那份不再是唯一一份。
    // 判据是「内容已经安全落到服务端」，与回包有没有回显这一列无关——回包不带这一列只说明
    // 读不到服务端当前值，不能说明这一笔没存进去。
    if (input.carriedPrompt) return true
    // 这一笔没带、回包也没这一列：服务端现在是什么都不知道，本地这份不动
    if (!input.responseHasPrompt) return false
    return input.serverPrompt.trim() !== ''
}

/**
 * 取旧版残留：唯一读点，调用方必须先拿到服务端值（见 `legacyPromptDisposition`）。
 * 设置页与聊天面板共用这一份：面板也要承担一次迁移（没进过设置页的用户那里这份是唯一一份）。
 */
export function readLegacyPrompt(): string {
    try {
        return localStorage.getItem('ta-custom-prompt') || ''
    } catch {
        return ''
    }
}

/** 清掉旧版残留：只在该清或本来没有它的时候调用（拿到服务端状态之后，见面板里的迁移）。 */
export function dropLegacyPrompt(): void {
    try {
        localStorage.removeItem('ta-custom-prompt')
    } catch {
        // 本地存储不可用（隐私模式等）：没有可清的键，页面其余流程不受影响
    }
}

/**
 * 分析师开关的在飞台账：按分析师记账，不按单个布尔记账。
 *
 * 单布尔守卫的后果是「一个开关在飞，其余开关点了没反应」；而把守卫写成读页面 state 的
 * `if (analystSaving) return`，快速连点两下还会因为是闭包里的旧值而漏进两个请求——
 * 所以记账必须在事件里同步生效，且只挡被点的那一格。
 */
export function createAnalystToggleLedger() {
    const pending = new Set<string>()
    return {
        /** 收下这一格并记账；同一个分析师还在飞时返回 false，调用方因此不发请求。 */
        begin(analyst: string): boolean {
            if (pending.has(analyst)) return false
            pending.add(analyst)
            return true
        },
        /** 这一格的请求收尾（成败都算）：只撤掉自己，别的开关全程不受影响。 */
        end(analyst: string): void {
            pending.delete(analyst)
        },
        /** 当前在飞的开关清单：界面据此给正在保存的那一格显示进行中状态。 */
        inFlight(): string[] {
            return [...pending]
        },
    }
}

/**
 * 开关失败之后要不要退回这一格：只看「服务端确认过的数组里有没有我这次要的那个值」。
 *
 * `confirmed` 是服务端事实的读数：任何一次写入（开关自己、或整份保存）真的落地都会把它换成
 * 服务端那一份（见 `submitConfig` / `toggleAnalyst` 的成功分支）。拿它判，三种情形自然就分开了：
 * - 整份保存失败、开关自己再失败：服务端一次都没被写过 → 退回（C-18 ① 要的就是这一条）；
 * - 整份保存先落地、把这一格的乐观值一起带走了：服务端已经有这个值 → 不退回，
 *   退回反而让界面与服务端反着走；
 * - 期间还有更晚的写入：与这一格的成败无关，仍旧按服务端事实判 —— 有就留、没有就退。
 *
 * 旧判据「我这一笔的号是不是最新的」把这三件事压成一个序号：只要后面还排着别的写入就不回滚，
 * 可那一笔要是自己失败了（或它写下去的是一份更早的载荷），这一格就永远停在从未落库的值上，
 * 既没人重发也不报错（C-19 ①）。
 *
 * 还没有任何服务端读数（首次读配置之前，`confirmed` 为 null）时退回：此时服务端是什么不知道，
 * 退回至少不会在界面上多留一个未落库的开关。
 */
export function shouldRollbackAnalyst(input: { analyst: string; wasOn: boolean; confirmed: string[] | null }): boolean {
    if (input.confirmed === null) return true
    // 我要的是「与 wasOn 相反的那个状态」；服务端确认过的那份里正好是这个状态才算已落库
    const intendedOn = !input.wasOn
    return input.confirmed.includes(input.analyst) !== intendedOn
}

/**
 * 这一笔回包能不能当作「分析师写入已落地」记账：两个条件缺一不可。
 *
 * - `carriedAnalysts`：这一笔载荷里**真的带了** `default_analysts`。判据只认载荷本身，不认回包
 *   里有没有这一列 —— 服务端 PATCH 的语义是「字段缺省即不改」，回包里那一列是服务端**当前值**，
 *   与这一笔发了什么无关。只动一列的配置写（清除密钥 / 清除 Webhook 直接调 `api.updateConfig`，
 *   今天没走 `submitConfig`）若哪天改走它，回包里同样会带着这一列：没有这条判据，那一笔就会被
 *   当成一次分析师写入，把服务端当前值写进 `analystConfirmed` 与本地缓存，失败回滚与冷启动
 *   从此读到一份没人写过的事实（C-23 ③）。
 * - `workAtRequest === workNow`：发出之后用户又点了开关，这份回包就旧了，记下来会把后来那笔的
 *   结论顶回去（C-22 ②）。
 */
export function shouldRecordConfirmedAnalysts(input: {
    carriedAnalysts: boolean
    workAtRequest: number
    workNow: number
}): boolean {
    return input.carriedAnalysts && input.workAtRequest === input.workNow
}

/**
 * 串行通道这一层的拒绝：内层的 catch 只兜住请求本身，通道自己拒绝时没人接管，
 * 而所有调用点都是 `void toggleAnalyst(...)`——逃出去就是未处理的 promise 拒绝，界面上也没有错误。
 * 处置与请求失败一致：按同一份判据（见 `shouldRollbackAnalyst`）决定退不退，并给出可见的错误。
 */
export function handleAnalystChannelRejection(
    err: unknown,
    state: { analyst: string; wasOn: boolean; confirmed: string[] | null },
    hooks: { rollback: (analyst: string, on: boolean) => void; report: (message: string) => void },
): void {
    if (shouldRollbackAnalyst(state)) hooks.rollback(state.analyst, state.wasOn)
    hooks.report(err instanceof Error ? err.message : '分析师开关保存失败')
}

/** 九项预设不再在页面里另抄一份：与运营端共用 services 里的同一张表（真源在后端 registry）。 */
const PROVIDER_PRESETS: ProviderPreset[] = MODEL_PROVIDER_PRESETS

function inferPreset(llmProvider: string, backendUrl: string): string {
    const normalizedProvider = (llmProvider || '').toLowerCase()
    const normalizedUrl = (backendUrl || '').replace(/\/$/, '')
    const matched = PROVIDER_PRESETS.find((preset) => {
        if (preset.provider !== normalizedProvider) return false
        if (!preset.baseUrl && preset.id !== 'custom-openai') return true
        return preset.baseUrl.replace(/\/$/, '') === normalizedUrl
    })
    if (matched) return matched.id
    if (normalizedProvider === 'openai') return 'custom-openai'
    return normalizedProvider || 'openai'
}

/** 模拟盘初始资金：`is_default` 为真表示还没设置过，当前值只是出厂默认 */
type SimCapitalBody = { initial_cash: number; is_default: boolean }

const SIM_CAPITAL_PATH = '/v1/fusion/trading/sim-capital'

/** 模拟盘金额按「元」显示；非有限值给破折号，不把读不到的金额显示成 ¥NaN */
function yuanText(value: number): string {
    if (!Number.isFinite(value)) return '—'
    return `¥${value.toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`
}

/**
 * 模拟盘初始资金：每用户一份，端点是 `/v1/fusion/trading/sim-capital`（GET 读 / PUT 写）。
 *
 * 这块设置只影响本账号的模拟盘，所以放在设置页；交易页不再画它，也不传任何身份参数
 * （user_id 由登录态决定）。金额后端按「元」收发，这里不做分/元换算。
 */
export function SimCapitalCard() {
    const [capital, setCapital] = useState<SimCapitalBody | null>(null)
    const [loadError, setLoadError] = useState('')
    const [draft, setDraft] = useState('')
    const [saveBusy, setSaveBusy] = useState(false)
    const [saveError, setSaveError] = useState('')
    const [savedNote, setSavedNote] = useState('')
    /** 用户改过输入框之后，迟到的首读回包不许把手里这份草稿盖掉 */
    const draftTouched = useRef(false)
    /**
     * 每次读/写都领一个新序号，回包只在「自己还是最新那次操作」时落屏：
     * 慢的首次 GET 不会把刚存的新值顶回旧值，连点里的上一笔也不会盖住下一笔。
     */
    const opSeq = useRef(0)
    /** 卸载后回包一律不落屏（同 Portfolio / Subscription 的写法） */
    const mountedRef = useRef(true)
    /** 保存请求在飞的同步标记：setSaveBusy 要等下一次渲染才生效，连点两下会发两笔 */
    const savingRef = useRef(false)

    useEffect(() => {
        mountedRef.current = true
        return () => {
            mountedRef.current = false
        }
    }, [])

    /** 读一次当前值：失败就把读到的那份一并清掉，旧数字不再冒充当前值 */
    const load = useCallback(async () => {
        const token = (opSeq.current += 1)
        setLoadError('')
        try {
            const body = await callFusionApi<SimCapitalBody>(SIM_CAPITAL_PATH)
            if (!mountedRef.current || opSeq.current !== token) return
            setCapital(body)
            if (!draftTouched.current) setDraft(String(body.initial_cash))
        } catch (exc) {
            if (!mountedRef.current || opSeq.current !== token) return
            setCapital(null)
            setLoadError(`读取失败：${exc instanceof Error ? exc.message : '读取模拟盘初始资金失败'}`)
        }
    }, [])

    useEffect(() => {
        void load()
    }, [load])

    /**
     * 先本地拦一道「大于 0 的数」，再由后端判 422（口径以后端为准）。
     *
     * 上屏只认服务端那一份：PUT 回包本身已是落库后回读的值，先用它，再 GET 一遍复核。
     * 写失败时输入原样留着；写出去了但回读失败，只说清「保存已生效、刷新失败」，不退回旧值。
     */
    const save = async () => {
        if (savingRef.current) return
        const value = Number(draft)
        if (!draft.trim() || !Number.isFinite(value) || value <= 0) {
            setSaveError('初始资金必须是大于 0 的数')
            return
        }
        savingRef.current = true
        // 这一笔写接管序号：之前发出的读（含首读、重试）从此不再落屏
        const token = (opSeq.current += 1)
        setSaveBusy(true)
        setSaveError('')
        setSavedNote('')
        setLoadError('')
        let saved: SimCapitalBody
        try {
            saved = await callFusionApi<SimCapitalBody>(SIM_CAPITAL_PATH, {
                method: 'PUT',
                body: JSON.stringify({ initial_cash: value }),
            })
        } catch (exc) {
            // 写没落库：输入原样留着，方便改完再存
            savingRef.current = false
            if (!mountedRef.current) return
            setSaveBusy(false)
            setSaveError(exc instanceof Error ? exc.message : '保存模拟盘初始资金失败')
            // 当前值本来就是保存前那份（写没落库）；只有还空着、且没有更晚的读接管时才补读一次
            if (opSeq.current === token && !capital) void load()
            return
        }
        if (!mountedRef.current) {
            savingRef.current = false
            return
        }
        if (opSeq.current !== token) {
            // 保存途中被更晚的操作接管了（例如点了重试）：这一笔的回包不再落屏
            savingRef.current = false
            setSaveBusy(false)
            return
        }
        // 先按 PUT 回包（服务端落库后的那一份）上屏：回读失败时展示的也不会是保存前的旧值
        setCapital(saved)
        setDraft(String(saved.initial_cash))
        setSavedNote(`已保存：${yuanText(saved.initial_cash)}`)
        // 这一笔是用户刚确认的写入：回读再回来时允许它同步输入框，除非用户在回读期间又改了
        draftTouched.current = false
        try {
            const body = await callFusionApi<SimCapitalBody>(SIM_CAPITAL_PATH)
            if (!mountedRef.current || opSeq.current !== token) return
            setCapital(body)
            if (!draftTouched.current) setDraft(String(body.initial_cash))
            setSavedNote(`已保存：${yuanText(body.initial_cash)}`)
            setLoadError('')
        } catch (exc) {
            if (!mountedRef.current || opSeq.current !== token) return
            // 已经落库了：回读失败只影响这一屏的刷新，不能说成「保存失败」，也不能退回旧值。
            // 只留一条说清的提示，不把「已保存」和「读取失败」并排挂着。
            setSavedNote('')
            setLoadError(
                `保存已生效，但刷新最新值失败：${exc instanceof Error ? exc.message : '读取失败'}`,
            )
        } finally {
            savingRef.current = false
            if (mountedRef.current) setSaveBusy(false)
        }
    }

    return (
        <Card
            className="mt-16"
            title="模拟盘初始资金"
            icon={<span className="icon-chip chip-emerald"><Wallet /></span>}
            hint="每个账号一份"
        >
            <Field
                id="sim-capital"
                className="num"
                label="初始资金（元）"
                type="number"
                step="0.01"
                placeholder="大于 0 的数，例如 1000000"
                value={draft}
                aria-invalid={saveError ? 'true' : 'false'}
                inline
                onChange={(ev) => {
                    draftTouched.current = true
                    setDraft(ev.target.value)
                    setSaveError('')
                    setSavedNote('')
                }}
            >
                <Btn
                    variant="primary"
                    size="sm"
                    disabled={saveBusy || draft === ''}
                    onClick={() => void save()}
                >
                    {saveBusy ? '保存中...' : '保存'}
                </Btn>
            </Field>
            <p className="tiny muted mt-8">
                保存后可用资金按「初始资金 - 已成交买入 + 已成交卖出」重算；已成交的委托不会被回滚。
            </p>
            {loadError ? (
                <p className="tiny" role="alert" style={{ color: 'var(--rose-500)' }}>
                    {loadError}
                    <Btn
                        variant="ghost"
                        size="sm"
                        onClick={() => {
                            // 重试是「把当前值再读一遍」：这一次让输入框跟服务端回包走
                            draftTouched.current = false
                            void load()
                        }}
                    >
                        重试
                    </Btn>
                </p>
            ) : null}
            {saveError ? (
                <p className="tiny" role="alert" style={{ color: 'var(--rose-500)' }}>{saveError}</p>
            ) : null}
            {savedNote ? <p className="tiny" style={{ color: 'var(--emerald-500)' }}>{savedNote}</p> : null}
        </Card>
    )
}

export default function Settings() {
    const [defaultAnalysts, setDefaultAnalysts] = useState(['market', 'social', 'news', 'fundamentals', 'macro', 'smart_money', 'volume_price'])
    const [llmApiKey, setLlmApiKey] = useState('')
    const [hasStoredApiKey, setHasStoredApiKey] = useState(false)
    const [wecomWebhook, setWecomWebhook] = useState('')
    const [hasStoredWebhook, setHasStoredWebhook] = useState(false)
    const [storedWebhookDisplay, setStoredWebhookDisplay] = useState('')
    // 钉钉 / 飞书两路：地址只存在本账号（底座加密落库、回显掩码），草稿留空 = 不动已存的那份
    const [dingtalkWebhook, setDingtalkWebhook] = useState('')
    const [hasDingtalkWebhook, setHasDingtalkWebhook] = useState(false)
    const [dingtalkWebhookDisplay, setDingtalkWebhookDisplay] = useState('')
    const [feishuWebhook, setFeishuWebhook] = useState('')
    const [hasFeishuWebhook, setHasFeishuWebhook] = useState(false)
    const [feishuWebhookDisplay, setFeishuWebhookDisplay] = useState('')
    // 运营端四个通道的三列状态：读不到就按「未上线」处理，见 notifyChannelView
    const [notifyChannels, setNotifyChannels] = useState<NotifyChannelStates | null>(null)
    // 地址按用户走的通道名单（钉钉 / 飞书）：这些通道上线即可填，不看运营端凭据那一列
    const [notifyUserScoped, setNotifyUserScoped] = useState<string[]>([])
    const [notifyChannelsError, setNotifyChannelsError] = useState<string | null>(null)

    const [providerPreset, setProviderPreset] = useState('openai')
    const [customBaseUrl, setCustomBaseUrl] = useState('')
    const [deepThinkLlm, setDeepThinkLlm] = useState('')
    const [quickThinkLlm, setQuickThinkLlm] = useState('')
    const [maxDebateRounds, setMaxDebateRounds] = useState(1)
    const [maxRiskRounds, setMaxRiskRounds] = useState(1)
    const [emailReportEnabled, setEmailReportEnabled] = useState(true)
    const [wecomReportEnabled, setWecomReportEnabled] = useState(true)
    const [configLoading, setConfigLoading] = useState(false)
    // 配置读到过没有：读回来之前界面上的分析师还是本地硬编码那份（见 markConfigRead）
    const [configRead, setConfigRead] = useState(false)
    const [saving, setSaving] = useState(false)
    const [saveAllSaving, setSaveAllSaving] = useState(false)
    const [warmingUp, setWarmingUp] = useState(false)
    const [saved, setSaved] = useState(false)
    const [saveMessage, setSaveMessage] = useState('设置已保存')
    const [configError, setConfigError] = useState<string | null>(null)
    const [analystSavingKeys, setAnalystSavingKeys] = useState<string[]>([])
    // 在飞台账与分析师数组都用 ref 存一份同步值：守卫与下一次取值不能读渲染闭包里的旧值
    const analystLedger = useRef(createAnalystToggleLedger())
    const defaultAnalystsMirror = useRef(defaultAnalysts)
    // 开关请求的串行通道：同一时刻只放一笔出去，载荷在轮到这一笔时才取（见 analystTogglePayload）
    const analystChannel = useRef(createSerialChannel())
    // 累计的用户开关编辑次数：配置回读据此判断「这份回包是不是比用户的最后一次操作还旧」
    const analystEditSeq = useRef(0)
    // 累计的写入工作序号：开关点击与整份保存都推进它。它只回答一件事——这一笔回包是不是最新那份
    // （成功时据此决定采不采纳服务端回显）。要不要回滚、本地缓存写哪份，都按下面那一份服务端读数判，
    // 不按序号推：序号只能说明「有没有更晚的写入」，说不清「服务端到底有没有我这个值」（见 shouldRollbackAnalyst）。
    const analystWorkSeq = useRef(0)
    // 服务端最近一次确认过的分析师数组：任何一次写入真的落地才换（开关成功、整份保存成功、读配置采纳）。
    // 失败回滚与本地缓存都只认它 —— 它代表「服务端现在是什么」，而镜像里可能还含着没上送的乐观值。
    const analystConfirmed = useRef<string[] | null>(null)
    // 配置读到过没有的同步读数：开关处理器据此决定发不发，不等重渲染
    const configReadRef = useRef(false)
    // 提示这一列的单一真相：读到过没有 / 当前草稿 / 服务端基线三项同进同退（见 createPromptSource）
    const [promptSource] = useState(createPromptSource)
    // 渲染取的就是这一份快照：源一变就重渲染，没有第二条把值推进界面的路径
    const prompt = useSyncExternalStore(promptSource.subscribe, promptSource.read, promptSource.read)
    const [analystError, setAnalystError] = useState<string | null>(null)
    const [warmupResults, setWarmupResults] = useState<RuntimeWarmupResult[]>([])
    const [warmupError, setWarmupError] = useState<string | null>(null)
    const [wecomWarmingUp, setWecomWarmingUp] = useState(false)
    const [wecomWarmupMessage, setWecomWarmupMessage] = useState<string | null>(null)
    const [wecomWarmupError, setWecomWarmupError] = useState<string | null>(null)

    // 功能开关（开关双层模型）：只读运营端上线范围，用户开关只写自己那一层
    const {
        rows: prefRows,
        loading: prefsLoading,
        error: prefsError,
        setEnabled: setPrefEnabled,
    } = useFusionPrefs()
    const [prefBusy, setPrefBusy] = useState<string | null>(null)

    // API Token states
    const [tokens, setTokens] = useState<UserToken[]>([])
    const [tokensLoading, setTokensLoading] = useState(false)
    const [newTokenName, setNewTokenName] = useState('')
    const [tokenBusy, setTokenBusy] = useState(false)
    const [issuedToken, setIssuedToken] = useState('')
    /** 待确认吊销的令牌：非空即弹窗打开；取消只清这一位，不发请求 */
    const [pendingRevokeId, setPendingRevokeId] = useState<string | null>(null)
    /** 只描述吊销请求本身：弹窗按钮不跟着创建令牌的 tokenBusy 一起变灰 */
    const [revokeBusy, setRevokeBusy] = useState(false)
    /** 弹窗打开期间连点「确定」的防重闸 */
    const revokeInFlightRef = useRef(false)

    // 有未落库的内容就算未保存：读到过按「草稿与基线不一致」判，没读到按「草稿非空」判（见 isPromptUnsaved）
    const promptDirty = isPromptUnsaved(prompt)
    // 提示这一列在界面上只有三种状态：还没读到 / 有未落库的修改 / 与服务端一致
    const promptState: 'unloaded' | 'dirty' | 'saved' = !prompt.loaded
        ? 'unloaded'
        : (promptDirty ? 'dirty' : 'saved')

    /**
     * 分析师数组的唯一推进口：界面状态与同步镜像一起改。
     *
     * 这里不再有「渲染后把渲染态写回镜像」的 effect：那个 effect 在每次渲染后都跑，
     * 一次迟到的旧状态提交（比如初始配置这时才回来）就把镜像倒退回旧数组，
     * 紧接着的开关或保存拿旧值上送。镜像只由事件处理器与配置回读推进。
     */
    const adoptAnalysts = (next: string[]) => {
        defaultAnalystsMirror.current = next
        setDefaultAnalysts(next)
    }

    /**
     * 配置读到之后才允许写分析师开关。
     *
     * 读到之前镜像里是本地硬编码的那 7 项：这一刻点开关就把它 PATCH 上去，服务端真实配置被整份覆盖。
     * 所以两者一起翻：同步那一份给事件处理器当守卫，渲染那一份给开关的禁用态。
     */
    const markConfigRead = () => {
        configReadRef.current = true
        setConfigRead(true)
    }

    /**
     * 读取失败要把「配置已读到」一并打回未读到。
     *
     * 成功那一支置真之后，重试再失败时这一位若还是真，页面一边显示「当前显示本地默认值」，
     * 一边允许点开关：点的就是镜像里那份陈旧数组，PATCH 上去把服务端真实配置整份盖掉。
     * 两者一起翻——同步那一份给事件处理器当守卫，渲染那一份给开关的禁用态。
     * 重试走的是同一个 loadConfig，成功路径会重新开门。
     */
    const markConfigUnread = () => {
        configReadRef.current = false
        setConfigRead(false)
    }

    /**
     * 读一次运行时配置。首次进页面与「读失败后重试」走同一个函数：
     * 失败时页面上给出重试入口，不会被永久卡在「提示改不了」的状态。
     */
    const loadConfig = async () => {
        // 发请求这一刻的编辑次数：回包只在这一位没变时才把分析师数组铺回去
        const editSeqAtRequest = analystEditSeq.current
        // 发请求这一刻领的票：提示的回包按它判「有没有被更晚的操作抢先」
        const promptTicket = promptSource.ticket()
        setConfigLoading(true)
        setConfigError(null)
        try {
            const cfg = await api.getConfig()
            setProviderPreset(inferPreset(cfg.llm_provider, cfg.backend_url))
            setCustomBaseUrl(cfg.backend_url || '')
            setDeepThinkLlm(cfg.deep_think_llm)
            setQuickThinkLlm(cfg.quick_think_llm)
            setMaxDebateRounds(cfg.max_debate_rounds)
            setMaxRiskRounds(cfg.max_risk_discuss_rounds)
            setHasStoredApiKey(!!cfg.has_api_key)
            setHasStoredWebhook(!!cfg.has_wecom_webhook)
            setStoredWebhookDisplay(cfg.wecom_webhook_display || '')
            const cfgChannels = cfg as RuntimeConfigWithChannels
            setHasDingtalkWebhook(!!cfgChannels.has_dingtalk_webhook)
            setDingtalkWebhookDisplay(cfgChannels.dingtalk_webhook_display || '')
            setHasFeishuWebhook(!!cfgChannels.has_feishu_webhook)
            setFeishuWebhookDisplay(cfgChannels.feishu_webhook_display || '')
            setEmailReportEnabled(cfg.email_report_enabled !== false)
            setWecomReportEnabled(cfg.wecom_report_enabled !== false)
            // 空数组是「全部取消」这个合法状态，不能再当成「没读到」回落 7 项
            if (Array.isArray(cfg.default_analysts)) {
                // 这一次 GET 发出去之后用户又动过开关：回包里那份比那次操作旧，不许倒回去。
                // 请求之前动过的不算——那次改动已经写进服务端，回读到的就是它的结果。
                if (analystEditSeq.current === editSeqAtRequest) {
                    adoptAnalysts(cfg.default_analysts)
                    // 采纳的这一份同时是「服务端确认过的那份」：失败回滚与本地缓存从这里起步。
                    // 不采纳时不记：这份回包比手上那份旧，记下来会把更晚的写入结论顶回去。
                    analystConfirmed.current = cfg.default_analysts
                }
            }
            const configWithPrompt = cfg as RuntimeConfigWithPrompt
            // 「这一列在回包里」才算读到：服务端对没存过提示返回的是 null（字段在、值为 null），
            // 那是「读到了、内容为空」，不是「没读到」——只认字符串会把新用户永久卡在未读到。
            // 反过来，真的缺这一列时仍旧算没读到（读不到就不许改基线，见 hasPromptColumn）。
            if (hasPromptColumn(configWithPrompt)) {
                const readBack = readBackPrompt(configWithPrompt)
                // 旧版残留这时候才处置：服务端已有内容就按服务端走并把它清掉；
                // 服务端为空、本地有内容时它是唯一一份，抬成草稿且本地先留着（保存成功前删掉就找不回来）。
                const legacyPrompt = readLegacyPrompt()
                // 判据只读这一个源：回包回来这一刻的草稿与基线，不是这份处理函数创建时的那份。
                // 第二次读取（重试）因此对着当下的基线判脏，不会拿创建时那份去比。
                const promptNow = promptSource.read()
                // 有草稿与没草稿两条路径，本地那份都要有明确落点，不许留成没人管的状态。
                // 重试入口只在读失败时出现（那时输入框是禁用的，通常没有草稿），
                // 但「读失败发生在读成功之后」这种半路状态存在，口径与保存回包保持一致。
                if (isPromptDirty(promptNow.draft, promptNow.stored)) {
                    // 用户手上有未落库的草稿：输入框一个字都不动，只把基线换成回读值。
                    // 本地那份就地清掉——它比草稿旧，留着只会在下一次读到配置时被抬进输入框，
                    // 顶掉用户手里这份更新的草稿。
                    dropLegacyPrompt()
                    promptSource.acceptBaseline(readBack, promptTicket)
                } else if (legacyPromptDisposition(readBack, legacyPrompt) === 'keep-as-draft') {
                    // 抬成草稿：基线仍是服务端的空值，所以页面显示「未保存」，用户看得见这段内容也能接着改
                    promptSource.promoteLegacy(legacyPrompt, readBack, promptTicket)
                } else {
                    // 服务端已有内容（或本地本来就没有）：以服务端为准，本地残留照常清掉
                    dropLegacyPrompt()
                    promptSource.acceptServer(readBack, promptTicket)
                }
            } else {
                // 回包里没有这一列：这一列就是没读到，界面回到「未加载」，载荷也不再带它
                promptSource.markUnloaded(promptTicket)
            }
            // 整份配置都铺进页面之后才开门：中途抛出说明这份回包没接住，镜像里仍是本地那份
            markConfigRead()
        } catch (err) {
            setConfigError(err instanceof Error ? err.message : '无法连接到后端')
            // 失败同时把「配置已读到」打回未读到：开关跟着重新不可写，重试成功再开门。
            markConfigUnread()
            // 读取失败不污染：回到「未读到」，此后的保存不会拿上一次的成功标志带着过期内容上送。
            // 这次失败同样带上票：比它更晚落地的服务端值不受影响（见 markUnloaded）。
            promptSource.markUnloaded(promptTicket)
        } finally {
            setConfigLoading(false)
        }
    }

    const selectedPreset = useMemo(
        () => PROVIDER_PRESETS.find((item) => item.id === providerPreset) || PROVIDER_PRESETS[0],
        [providerPreset],
    )

    const effectiveProvider = selectedPreset.provider
    const effectiveBaseUrl = selectedPreset.editableBaseUrl ? customBaseUrl.trim() : selectedPreset.baseUrl
    useEffect(() => {
        setWarmupResults([])
        setWarmupError(null)
    }, [providerPreset, customBaseUrl, deepThinkLlm, quickThinkLlm, llmApiKey])

    useEffect(() => {
        setWecomWarmupMessage(null)
        setWecomWarmupError(null)
    }, [wecomWebhook])

    useEffect(() => {
        try {
            const stored = localStorage.getItem('tradingagents-settings')
            if (stored) {
                const s = JSON.parse(stored) as Record<string, unknown> & {
                    defaultAnalysts?: string[]
                }
                if ('apiUrl' in s || 'customPrompt' in s) {
                    // 旧版把 apiUrl 与自定义提示一起缓存在这里：提示改由服务端落库，本地这份要清掉
                    delete s.apiUrl
                    delete s.customPrompt
                    localStorage.setItem('tradingagents-settings', JSON.stringify(s))
                }
                // 提示的旧版残留（ta-custom-prompt）不在这里动：这时还没读到服务端有没有内容，
                // 删了就等于替用户丢掉唯一一份，处置放在 loadConfig 读到回读值之后
                if (Array.isArray(s.defaultAnalysts)) adoptAnalysts(s.defaultAnalysts)
            }
        } catch {}
    }, [])

    /**
     * 读一次四个通知通道的三列状态（`GET /v1/fusion/health` 的 `notify.channels`）。
     *
     * 只读不写、只判「这一路对用户存不存在」：运营端没开放的通道连输入框都不渲染，
     * 开放了但凭据没配全的照常可填并标「待配置」——两种故障压成一个布尔就分不出来。
     */
    const loadNotifyChannels = async () => {
        try {
            const body = await callFusionApi<unknown>('/v1/fusion/health')
            setNotifyChannels(readNotifyChannels(body))
            setNotifyUserScoped(readUserScopedChannels(body))
            setNotifyChannelsError(null)
        } catch (err) {
            // 读不到就当「一个通道都没上线」：少画输入框，不拿猜测请用户填凭据
            setNotifyChannels(null)
            setNotifyUserScoped([])
            setNotifyChannelsError(err instanceof Error ? err.message : '读取通知通道状态失败')
        }
    }

    /**
     * 通道状态的重读点：两行 `NOTIFY_*` 的读数变了才再读一次（见 `notifyChannelSignature`）。
     *
     * 挂载那一次仍由下面的 mount 效应发：这里的 `lastNotifySignature` 记的是首帧那份签名，
     * 首轮比不出差异就直接返回，不把「打开页面」变成两次 `/v1/fusion/health`。
     */
    const notifySignature = notifyChannelSignature(prefRows)
    const lastNotifySignature = useRef(notifySignature)
    useEffect(() => {
        if (lastNotifySignature.current === notifySignature) return
        lastNotifySignature.current = notifySignature
        void loadNotifyChannels()
    }, [notifySignature])

    useEffect(() => {
        void loadConfig()
        void loadNotifyChannels()

        // Fetch tokens
        fetchTokens()
    }, [])

    const fetchTokens = async () => {
        setTokensLoading(true)
        try {
            const data = await api.getTokens()
            setTokens(data)
        } catch (err) {
            console.error('Failed to fetch tokens:', err)
        } finally {
            setTokensLoading(false)
        }
    }

    const handleCreateToken = async () => {
        const name = newTokenName.trim()
        if (!name || tokenBusy) return
        setTokenBusy(true)
        try {
            const created = await api.createToken({ name })
            setNewTokenName('')
            setIssuedToken(created.token || '')
            await fetchTokens()
        } catch (err) {
            alert(err instanceof Error ? err.message : '创建 Token 失败')
        } finally {
            setTokenBusy(false)
        }
    }

    const handleDeleteToken = (tokenId: string) => {
        if (revokeInFlightRef.current) return
        setPendingRevokeId(tokenId)
    }

    const confirmRevokeToken = async () => {
        const tokenId = pendingRevokeId
        if (!tokenId || revokeInFlightRef.current) return
        revokeInFlightRef.current = true
        setRevokeBusy(true)
        try {
            await api.deleteToken(tokenId)
            await fetchTokens()
        } catch (err) {
            alert(err instanceof Error ? err.message : '吊销 Token 失败')
        } finally {
            revokeInFlightRef.current = false
            setRevokeBusy(false)
            setPendingRevokeId(null)
        }
    }

    const closeRevokeDialog = () => {
        if (revokeInFlightRef.current) return
        setPendingRevokeId(null)
    }

    // 本地只缓存分析师选择（首屏先按它渲染，接口回来再覆盖）；自定义提示只认服务端落库值
    const persistLocalSettings = (analysts: string[]) => {
        localStorage.setItem('tradingagents-settings', JSON.stringify({
            defaultAnalysts: analysts,
        }))
    }

    const buildRuntimeConfigPayload = (options?: { includeEmail?: boolean; includeWecom?: boolean }): RuntimeConfigUpdateWithPrompt => {
        // 提示那两项在这一刻从源里同步取：保存、预热、开关几条入口读到的是同一份最新值，
        // 不会出现「值是新写的、标志位还是上一轮渲染的」这种错位
        const promptNow = promptSource.read()
        return buildRuntimeConfigUpdate({
            llmProvider: effectiveProvider,
            backendUrl: effectiveBaseUrl,
            deepThinkLlm,
            quickThinkLlm,
            maxDebateRounds,
            maxRiskRounds,
            apiKey: llmApiKey,
            defaultAnalysts: analystsForSave(defaultAnalystsMirror),
            includeEmail: options?.includeEmail === true,
            includeWecom: options?.includeWecom === true,
            wecomWebhook,
            wecomReportEnabled,
            emailReportEnabled,
            dingtalkWebhook,
            feishuWebhook,
            ...promptPayloadFields(promptNow),
        })
    }

    const showSavedMessage = (message: string) => {
        setSaveMessage(message)
        setSaved(true)
        setTimeout(() => setSaved(false), 2000)
    }

    const submitConfig = async (options?: { forceWarmup?: boolean; successMessage?: string; includeEmail?: boolean; includeWecom?: boolean }) => {
        const { forceWarmup = false, successMessage = '设置已保存', includeEmail = true, includeWecom = false } = options || {}
        // 两个模型名都空：这一笔不发出去，先在页面上给出与后端一致的提示（后端 400 仍是最终防线）
        const modelProblem = modelNamesProblem(quickThinkLlm, deepThinkLlm)
        if (modelProblem) {
            throw new Error(modelProblem)
        }
        // 发出请求这一刻的票：回包里那份服务端值只按它判「是不是比手上这份新」（见下面回读处）
        const promptTicket = promptSource.ticket()
        // 发请求这一刻的工作序号：回包里那份分析师数组只在这一位没变时才采纳（见下面采纳处）
        const workAtRequest = analystWorkSeq.current
        const payload = buildRuntimeConfigPayload({ includeEmail, includeWecom })
        // 这一笔真正发出去的分析师数组：与上面构造载荷是同一段同步代码，镜像没机会变，
        // 取到的就是载荷里那一份（后面回包没带这一列时，服务端落地的那份就是它）。
        const sentAnalysts = analystsForSave(defaultAnalystsMirror)
        // 这一笔到底有没有把提示送上去：只认这份载荷本身，不认渲染闭包里的「读到过没有」——
        // 闭包里那一位是本处理函数创建时的值，与这一笔真正发出去的内容本来就不是一回事。
        const carriedPrompt = 'custom_prompt' in payload
        // 这一笔到底有没有把分析师数组送上去：同样只认载荷本身。
        // 回包里那一列是服务端当前值（PATCH 缺省即不改），拿它判会把「没碰分析师的那一笔」也算成写入。
        const carriedAnalysts = 'default_analysts' in payload
        const response = await api.updateConfig({
            ...payload,
            warmup: true,
            force_warmup: forceWarmup,
        })
        // 服务端可能对取值做裁剪或重排：回包里真带回这一列就整份采纳，缓存也跟着写采纳后的那份。
        // 缺这一列时一个字不改，不凭空造。
        // 只在「这一位没变」时采纳：发出去之后用户又点了开关，这份回包就比手上这份旧，
        // 拿它盖镜像会把后来那笔的乐观改动抹掉（那一笔再把抹掉后的状态发出去就真丢了）。
        const echoedAnalysts = Array.isArray(response.current?.default_analysts) ? response.current.default_analysts : null
        if (workAtRequest === analystWorkSeq.current && echoedAnalysts) {
            adoptAnalysts(echoedAnalysts)
        }
        // 这一笔真的落地了：服务端现在就是回包里这一份（回包没带这一列时，就是这一笔发出去的那份）。
        // 本地缓存与失败回滚的判据都从这里取，不读镜像 —— 镜像里可能还含着没上送的乐观值。
        // 记账要同时满足两条：这一笔真的带了分析师写入（判据看载荷，不看回包），且期间没有更晚的写入
        // —— 后者是「这份回包已经旧了」，记下来会把后来那笔的结论顶回去，失败回滚与下次冷启动
        // 都会读到一份早已过期的数组（见 shouldRecordConfirmedAnalysts）。
        if (shouldRecordConfirmedAnalysts({ carriedAnalysts, workAtRequest, workNow: analystWorkSeq.current })) {
            const confirmedAnalysts = echoedAnalysts ?? sentAnalysts
            analystConfirmed.current = confirmedAnalysts
            persistLocalSettings(confirmedAnalysts)
        }
        setHasStoredApiKey(!!response.has_api_key)
        setHasStoredWebhook(!!response.current.has_wecom_webhook)
        setStoredWebhookDisplay(response.current.wecom_webhook_display || '')
        const savedChannels = response.current as RuntimeConfigWithChannels
        setHasDingtalkWebhook(!!savedChannels.has_dingtalk_webhook)
        setDingtalkWebhookDisplay(savedChannels.dingtalk_webhook_display || '')
        setHasFeishuWebhook(!!savedChannels.has_feishu_webhook)
        setFeishuWebhookDisplay(savedChannels.feishu_webhook_display || '')
        setWecomReportEnabled(response.current.wecom_report_enabled !== false)
        // 提示按服务端回读值刷新：服务端会把纯空白规整成空值，不刷新就等于界面在撒谎。
        // 回包里真有这一列才动：没回来时基线保持原值、也不置「已加载」，
        // 否则基线被当成空、下一次保存就会拿空串替用户清掉已存的提示。
        const readBackCurrent = response.current as RuntimeConfigWithPrompt
        const responseHasPrompt = hasPromptColumn(readBackCurrent)
        if (responseHasPrompt) {
            // 回包落地只走这一个入口：期间没新输入就整份采纳（草稿与基线一起换、算读到过），
            // 又敲了字就只换基线，「未保存」标记照旧亮着；被更晚的回包抢先时一个字都不改。
            promptSource.acceptServer(readBackPrompt(readBackCurrent), promptTicket)
        }
        // 本地旧版残留的去处只看这一次真正发生的事（载荷带没带、回包有没有这一列、服务端现在是什么）。
        // 这一段不与「回包带没带这一列」绑在一起：挂在分支里，别的路径就永远到不了清理点，
        // 用户保存后又把提示清空，下次进页面还会从本地把旧内容抬回来。
        if (legacyDropAfterSave({
            carriedPrompt,
            responseHasPrompt,
            serverPrompt: readBackPrompt(readBackCurrent),
            legacyPrompt: readLegacyPrompt(),
        })) {
            dropLegacyPrompt()
        }
        setLlmApiKey('')
        setWecomWebhook('')
        // 两路地址清空草稿：值已经落库，输入框留空即「已保存，留空则保持不变」
        setDingtalkWebhook('')
        setFeishuWebhook('')
        showSavedMessage(response.warmup?.message || successMessage)
        return response
    }

    const handleSaveAll = async () => {
        // 整份保存也把分析师数组一起发上去了，所以它算一次写入工作：回包比不比手上这份旧，看这个号。
        // 推进放在保存真的成功之后，且期间没有更晚的写入才认这个位置（一进来就推进的话，
        // 保存失败时它照样会把「我更晚」这个结论留给那几笔在飞开关，它们的旧回包就不该采纳了）。
        // 只借这个号判「回显该不该采纳」，开关任务不因此排队（整份保存不走 analystChannel）；
        // 那一格要不要回滚不看这个号，改看服务端确认过的数组有没有它的值（见 shouldRollbackAnalyst）——
        // 保存真的落地时 submitConfig 已经把这份数组换成了服务端那一份，那几笔据此不回滚。
        const workAtSave = analystWorkSeq.current
        setSaveAllSaving(true)
        try {
            await submitConfig({ includeEmail: true, includeWecom: true, successMessage: '设置已保存' })
            // 期间起了更晚的写入（用户又点了一个开关）就不认这一笔的位置：那一笔不在这次载荷里，
            // 会自己发一笔、自己收尾，不能被这次保存顶掉。
            if (analystWorkSeq.current === workAtSave) analystWorkSeq.current += 1
            showSavedMessage('设置已保存')
        } catch (err) {
            alert(err instanceof Error ? err.message : '保存设置失败')
        } finally {
            setSaveAllSaving(false)
        }
    }

    /**
     * 通知卡自己的保存：只提交这张卡上的草稿。
     *
     * - 四通道用户级开关走既有 `POST /v1/fusion/prefs`，每个键各发一次，只发与基线不一致的；
     * - 企业微信这一路同时把旧的 `wecom_report_enabled` 收敛到草稿：定时报告读的是它，
     *   只写 prefs 会让「关掉企业微信」之后照旧收到定时推送（同一路两个消费者，字段与接口都是既有的）；
     * - 右栏当前通道的地址走既有 `PATCH /v1/config`。
     *
     * 每一笔独立收错：某一笔失败不挡住其它笔，失败原因按通道列出来，未落库的部分继续亮「未保存」。
     */
    const handleSaveNotify = async () => {
        setNotifySaving(true)
        setNotifyError(null)
        // 点下保存这一刻的读数快照：prefs 写入会就地刷新共享缓存，这里一律按快照算要发哪几笔
        const draftAtSave = notifyDraft
        const storedAtSave = notifyStored
        // 企业微信旧报告开关只在「这一路开关本身被改动」时才收敛：两处初值本来就不一致时
        // 不替用户改它（否则一次保存会悄悄动到他从没在这里碰过的东西）
        const wecomSwitchedAtSave = channelOpen('wecom') && draftAtSave.wecom !== storedAtSave.wecom
        const activeAtSave = activeOf(draftAtSave)
        const addressAtSave = activeAtSave ? notifyAddressDraft(activeAtSave).trim() : ''
        const failures: string[] = []
        try {
            // 各通道开关互不依赖：并发发出，各自收错（串行等于让保存多等几次往返）
            await Promise.all(
                NOTIFY_CHANNELS.filter(
                    channel => notifyVisible[channel] && draftAtSave[channel] !== storedAtSave[channel],
                ).map(
                    async channel => {
                        try {
                            await setPrefEnabled(NOTIFY_CHANNEL_KEYS[channel], draftAtSave[channel])
                        } catch (err) {
                            failures.push(`${NOTIFY_CHANNEL_LABELS[channel]}开关：${errorMessage(err, '保存失败')}`)
                        }
                    },
                ),
            )
            if (wecomSwitchedAtSave) {
                try {
                    const response = await api.updateConfig({ wecom_report_enabled: draftAtSave.wecom })
                    setWecomReportEnabled(response.current.wecom_report_enabled !== false)
                } catch (err) {
                    failures.push(`企业微信定时推送：${errorMessage(err, '保存失败')}`)
                }
            }
            // 地址只提交右栏当前那一路：关掉一路时它那份没落库的地址已经随开关清掉（见 toggleNotifyRow）
            if (activeAtSave && addressAtSave) {
                try {
                    await saveNotifyAddress(activeAtSave, addressAtSave)
                } catch (err) {
                    failures.push(`${NOTIFY_CHANNEL_LABELS[activeAtSave]}地址：${errorMessage(err, '保存失败')}`)
                }
            }
        } catch (err) {
            // 兜底：任何一笔意外抛出都要落成可见的失败，绝不能在异常之后报「已保存」
            failures.push(errorMessage(err, '保存失败'))
        } finally {
            setNotifySaving(false)
        }
        if (failures.length) {
            setNotifyError(failures.join('；'))
            return
        }
        // 全部落地：草稿就是服务端现在那一份，回到「跟着服务端读数走」
        notifyDraftTouched.current = false
        showSavedMessage('通知设置已保存')
    }

    /** 一路通道的地址：只在真的填了新值时才发；留空表示「不改动已存的那份」。 */
    const saveNotifyAddress = async (channel: NotifyChannel, url: string) => {
        if (channel === 'wecom') {
            const response = await api.updateConfig({ wecom_webhook_url: url })
            setHasStoredWebhook(!!response.current.has_wecom_webhook)
            setStoredWebhookDisplay(response.current.wecom_webhook_display || '')
            setWecomWebhook('')
            return
        }
        // 两列地址在公共类型里还没有，用页面顶上扩出来的那两份子类型（与保存整份配置同一做法）
        const payload: RuntimeConfigUpdateWithChannels =
            channel === 'dingtalk' ? { dingtalk_webhook_url: url } : { feishu_webhook_url: url }
        const response = await api.updateConfig(payload)
        const current = response.current as RuntimeConfigWithChannels
        if (channel === 'dingtalk') {
            setHasDingtalkWebhook(!!current.has_dingtalk_webhook)
            setDingtalkWebhookDisplay(current.dingtalk_webhook_display || '')
            setDingtalkWebhook('')
        } else {
            setHasFeishuWebhook(!!current.has_feishu_webhook)
            setFeishuWebhookDisplay(current.feishu_webhook_display || '')
            setFeishuWebhook('')
        }
    }

    const handleWarmup = async () => {
        setWarmingUp(true)
        setWarmupError(null)
        setWarmupResults([])
        try {
            const response = await api.warmupConfig({
                ...buildRuntimeConfigPayload(),
                prompt: '你好',
            })
            setWarmupResults(response.results || [])
        } catch (err) {
            setWarmupError(err instanceof Error ? err.message : 'Warmup 触发失败')
        } finally {
            setWarmingUp(false)
        }
    }
    const handleClearApiKey = async () => {
        if (!hasStoredApiKey) return
        setSaving(true)
        try {
            const response = await api.updateConfig({ clear_api_key: true })
            setHasStoredApiKey(!!response.has_api_key)
            setLlmApiKey('')
            setSaved(true)
            setTimeout(() => setSaved(false), 2000)
        } catch (err) {
            alert(err instanceof Error ? err.message : '清除密钥失败')
        } finally {
            setSaving(false)
        }
    }

    const handleClearWebhook = async () => {
        if (!hasStoredWebhook) return
        setSaving(true)
        try {
            const response = await api.updateConfig({ clear_wecom_webhook: true })
            setHasStoredWebhook(!!response.current.has_wecom_webhook)
            setStoredWebhookDisplay(response.current.wecom_webhook_display || '')
            setWecomWebhook('')
            setWecomWarmupMessage(null)
            setWecomWarmupError(null)
            showSavedMessage('企业微信机器人已清除')
        } catch (err) {
            alert(err instanceof Error ? err.message : '清除企业微信机器人失败')
        } finally {
            setSaving(false)
        }
    }

    /**
     * 清掉一路已存的机器人地址：写值用的是底座 `PATCH /v1/config` 早就有的 clear 开关，
     * 回读同样以回包为准（清完 `has_*` 为假、掩码为空），不在前端自己假设清成功了。
     */
    const handleClearChannelWebhook = async (channel: keyof typeof NOTIFY_CHANNEL_KEYS) => {
        setSaving(true)
        try {
            const payload: RuntimeConfigUpdateWithChannels =
                channel === 'dingtalk'
                    ? { clear_dingtalk_webhook: true }
                    : { clear_feishu_webhook: true }
            const response = await api.updateConfig(payload)
            const current = response.current as RuntimeConfigWithChannels
            if (channel === 'dingtalk') {
                setHasDingtalkWebhook(!!current.has_dingtalk_webhook)
                setDingtalkWebhookDisplay(current.dingtalk_webhook_display || '')
                setDingtalkWebhook('')
            } else {
                setHasFeishuWebhook(!!current.has_feishu_webhook)
                setFeishuWebhookDisplay(current.feishu_webhook_display || '')
                setFeishuWebhook('')
            }
            showSavedMessage(channel === 'dingtalk' ? '钉钉机器人已清除' : '飞书机器人已清除')
        } catch (err) {
            alert(err instanceof Error ? err.message : '清除机器人地址失败')
        } finally {
            setSaving(false)
        }
    }

    const handleWecomWarmup = async () => {
        setWecomWarmingUp(true)
        setWecomWarmupMessage(null)
        setWecomWarmupError(null)
        try {
            const response = await api.warmupWecom({
                wecom_webhook_url: wecomWebhook.trim() || undefined,
            })
            setWecomWarmupMessage(
                response.webhook_display
                    ? `${response.message}，目标：${response.webhook_display}`
                    : response.message
            )
        } catch (err) {
            setWecomWarmupError(err instanceof Error ? err.message : 'Webhook 测试发送失败')
        } finally {
            setWecomWarmingUp(false)
        }
    }

    const isAnalystOn = (key: string) => defaultAnalysts.includes(key)
    const isAnalystSaving = (key: string) => analystSavingKeys.includes(key)

    /** 只改一个分析师的开/关，按同步镜像算下一次：并发切换时不会互相覆盖。 */
    const applyAnalystChange = (analyst: string, on: boolean): string[] => {
        const current = defaultAnalystsMirror.current
        if (current.includes(analyst) === on) return current
        const next = on ? [...current, analyst] : current.filter(a => a !== analyst)
        // 事件里同步改镜像，并记一次编辑：迟到的配置回读据此不再把数组倒回去
        analystEditSeq.current += 1
        adoptAnalysts(next)
        return next
    }

    /**
     * 分析师开关切换即保存：先本地置灰，再写服务端；写失败就退回这一格并留一条失败提示。
     * 不另设第二个保存入口 —— 页面顶上的「保存配置」仍是唯一按钮。
     *
     * 并发口径一：在飞台账按分析师记、且同步生效（不是渲染闭包里的 state），所以
     * 别的开关照常可点可存；同一格连点第二下在第一次回来之前一律不发。
     * 并发口径二：请求走串行通道，载荷在轮到这一笔时才从镜像取。服务端按整体覆盖写，
     * 两笔并发时后到的会把先到的换掉；串起来之后后一笔一定带着前一笔的结果，两个开关都能落地。
     */
    const toggleAnalyst = async (analyst: string) => {
        // 配置没读到就不发：这一笔的载荷会用本地默认数组覆盖掉服务端真实配置（见 markConfigRead）
        if (!configReadRef.current) return
        if (!analystLedger.current.begin(analyst)) return
        const myWork = analystWorkSeq.current + 1
        analystWorkSeq.current = myWork
        setAnalystSavingKeys(analystLedger.current.inFlight())
        const wasOn = defaultAnalystsMirror.current.includes(analyst)
        applyAnalystChange(analyst, !wasOn)
        setAnalystError(null)
        try {
            await analystChannel.current.run(async () => {
                try {
                    const next = analystTogglePayload(defaultAnalystsMirror)
                    const res = await api.updateConfig({ default_analysts: next, warmup: false, force_warmup: false })
                    // 服务端可能对取值做裁剪或重排：回包里真带回这一列就整份采纳（只走唯一推进口）。
                    // 缺这一列时保持原样，不凭空造。
                    // 只在「我仍是最后一次写入」时采纳：后面还排着别的写入时这份回包已经旧了，
                    // 拿它盖镜像会把后来那笔的乐观改动抹掉（那一笔再把抹掉后的状态发出去就真丢了）。
                    const echoed = Array.isArray(res.current?.default_analysts) ? res.current.default_analysts : null
                    if (myWork === analystWorkSeq.current && echoed) {
                        adoptAnalysts(echoed)
                    }
                    // 这一笔真的落地了，服务端现在就是这一份：带回了回显就按回显（服务端可能裁剪/重排），
                    // 没带回就是这一笔真正发出去的 next。缓存与失败回滚的判据都只认这一份，
                    // 不读镜像（镜像里还有别笔没上送的乐观值，那份没人确认过）。
                    const confirmedAnalysts = echoed ?? next
                    analystConfirmed.current = confirmedAnalysts
                    persistLocalSettings(confirmedAnalysts)
                } catch (err) {
                    // 只回滚自己这一格：另一个开关同时在飞时，两边的成败互不覆盖。
                    // 判据是「服务端确认过的数组里有没有我这次要的值」，不是「我是不是最后一次写入」：
                    // 后者在「更晚那一笔自己也失败 / 它写下去的是一份更早的载荷」时会漏掉回滚，
                    // 界面上留下一个从未落库的开关（C-19 ①）。
                    if (shouldRollbackAnalyst({ analyst, wasOn, confirmed: analystConfirmed.current })) {
                        applyAnalystChange(analyst, wasOn)
                    }
                    setAnalystError(err instanceof Error ? err.message : '分析师开关保存失败')
                }
            })
        } catch (err) {
            // 通道自己拒绝（任务挂在一个已拒绝的链尾上，或内层 catch 之外还有别的抛出）：
            // 内层的 catch 没跑过，这里接手，处置与请求失败一致——退回这一格并给出可见的错误。
            handleAnalystChannelRejection(
                err,
                { analyst, wasOn, confirmed: analystConfirmed.current },
                { rollback: applyAnalystChange, report: setAnalystError },
            )
        } finally {
            analystLedger.current.end(analyst)
            setAnalystSavingKeys(analystLedger.current.inFlight())
        }
    }

    // 运营端未上线的功能整条不渲染：这里只做过滤，不推导生效值
    const visibleSwitchRows = FEATURE_SWITCH_ROWS.filter(
        row => (prefRows ?? []).find(item => item.key === row.key)?.operator_enabled === true
    )

    const prefRowOf = (key: string) => (prefRows ?? []).find(item => item.key === key) ?? null

    const toggleFeatureSwitch = async (key: string, next: boolean) => {
        setPrefBusy(key)
        try {
            await setPrefEnabled(key, next)
        } catch {
            // 拒绝原因（运营端未开启等）已由 useFusionPrefs 记到 error，上面统一展示
        } finally {
            setPrefBusy(null)
        }
    }

    // 四路通道的三档视图只算这一份：行是否渲染、右栏字段视图、保存时的可见性都读它
    const notifyViews = useMemo<Record<NotifyChannel, NotifyChannelView>>(() => {
        const out = {} as Record<NotifyChannel, NotifyChannelView>
        for (const channel of NOTIFY_CHANNELS) {
            out[channel] = notifyChannelView(notifyChannels?.[channel], notifyUserScoped.includes(channel))
        }
        return out
    }, [notifyChannels, notifyUserScoped])
    const channelView = (channel: NotifyChannel): NotifyChannelView => notifyViews[channel]
    const channelOpen = (channel: NotifyChannel): boolean => notifyViews[channel] !== 'closed'

    /**
     * 本账号有没有存过这一路的地址：只读这一份掩码回显，不看运营端。
     *
     * 邮件没有本账号地址（收件地址固定取登录邮箱）：这一路的「已配置」就是运营端发信通道
     * 是否就绪，与同一行的三列状态是同一份读数。
     */
    const channelStored = (channel: NotifyChannel): boolean => {
        if (channel === 'email') return notifyChannels?.email?.configured === true
        return ({
            wecom: hasStoredWebhook,
            dingtalk: hasDingtalkWebhook,
            feishu: hasFeishuWebhook,
        })[channel]
    }

    // 哪几路真的会渲染：只由上面那一份视图决定
    const notifyVisible = useMemo<Record<NotifyChannel, boolean>>(() => {
        const out = {} as Record<NotifyChannel, boolean>
        for (const channel of NOTIFY_CHANNELS) out[channel] = notifyViews[channel] !== 'closed'
        return out
    }, [notifyViews])

    // 服务端读数（未开放的通道按关算，见 notifyStoredDraft）：既要当草稿的基线，也要当「未保存」的比较对象
    const notifyStored = useMemo(() => notifyStoredDraft(prefRows, notifyVisible), [prefRows, notifyVisible])
    const lastNotifyStored = useRef(notifyStored)
    // 草稿初值按互斥收敛：历史数据多路全开时界面也只亮一路，多出来的那几路由保存写成关
    const [notifyDraft, setNotifyDraft] = useState<NotifyDraft>(() => exclusiveNotifyDraft(notifyStored))
    const [notifySaving, setNotifySaving] = useState(false)
    const [notifyError, setNotifyError] = useState<string | null>(null)
    // 用户点过开关没有：点过就保留草稿，没点过才跟着服务端读数走（保守住用户手里的改动）
    const notifyDraftTouched = useRef(false)
    // 服务端读数变了（首次读到 / 保存后回读 / 别的页面改了）：用户没动过草稿就跟过去并按互斥收敛。
    // 依赖只有 memo 过的那一份读数；「用户动过没有」只在用户动作处维护（见 toggleNotifyRow），
    // 不在这个 effect 里顺手改，免得标记跟着渲染时序走。
    useEffect(() => {
        const before = lastNotifyStored.current
        if (notifyDraftKey(before) === notifyDraftKey(notifyStored)) return
        lastNotifyStored.current = notifyStored
        if (notifyDraftTouched.current) return
        setNotifyDraft(exclusiveNotifyDraft(notifyStored))
    }, [notifyStored])

    /** 右栏画哪一路：草稿里开着、且这一路真的会渲染（运营端开放）的那一路；否则右栏不画配置块。 */
    const activeOf = (draft: NotifyDraft): NotifyChannel | null =>
        NOTIFY_CHANNELS.find(channel => draft[channel] && notifyVisible[channel]) ?? null
    const notifyActive = activeOf(notifyDraft)
    /** 右栏当前那一路的地址草稿（右栏只画一路，另外几路的地址在关掉时已清空）。 */
    const notifyAddressDraft = (channel: NotifyChannel): string => {
        if (channel === 'wecom') return wecomWebhook
        if (channel === 'dingtalk') return dingtalkWebhook
        if (channel === 'feishu') return feishuWebhook
        // 邮件没有地址输入框：收件人固定取登录邮箱
        return ''
    }
    const notifyAddressDirty = notifyActive !== null && notifyAddressDraft(notifyActive).trim() !== ''
    // 看不见的通道（运营端关掉 / 状态没读到）既不渲染也没有可操作的入口：不参与「未保存」判断，
    // 否则它们会让标记永远亮着、而用户已经没有任何地方能把它关掉
    const notifyVisibleDraft = (draft: NotifyDraft): NotifyDraft => {
        const out = {} as NotifyDraft
        for (const channel of NOTIFY_CHANNELS) out[channel] = draft[channel] && notifyVisible[channel]
        return out
    }
    const notifyUnsaved = isNotifyUnsaved({
        draft: notifyVisibleDraft(notifyDraft),
        stored: notifyStored,
        addressDirty: notifyAddressDirty,
    })

    /** 清掉某一路的地址草稿：通道被关掉时它那一份没落库的地址一并收起。 */
    const clearNotifyAddress = (channel: NotifyChannel) => {
        if (channel === 'wecom') setWecomWebhook('')
        if (channel === 'dingtalk') setDingtalkWebhook('')
        if (channel === 'feishu') setFeishuWebhook('')
        // 邮件没有地址输入框，没有要收起的东西
    }

    /**
     * 通道行开关：只改草稿，并按互斥收口。
     *
     * 被这一下关掉的那几路（含本路关掉、以及打开别的路时被挤掉的那一路）把右栏那份没落库的
     * 地址一起清掉：地址只提交当前那一路，留着就再也送不出去，也会让「未保存」永远清不掉。
     */
    const toggleNotifyRow = (channel: NotifyChannel, next: boolean) => {
        const before = notifyDraft
        const after = toggleNotifyDraft(before, channel, next)
        for (const other of NOTIFY_CHANNELS) {
            if (before[other] && !after[other]) clearNotifyAddress(other)
        }
        // 改回服务端那一份（例如点开又点回去）就不算「用户手里还有未落库的东西」，
        // 之后运营端放开 / 别的页面写入仍能同步进来；否则一律按「用户动过」保留草稿
        notifyDraftTouched.current = !sameNotifyDraft(after, notifyStored)
        setNotifyDraft(after)
    }

    /** 左栏一行：状态徽标 + 开关。四路形状完全相同；运营端没开通的通道整行不渲染。 */
    const renderNotifyRow = (channel: NotifyChannel) => {
        if (!channelOpen(channel)) return null
        const stored = channelStored(channel)
        return (
            <Kv
                label={NOTIFY_CHANNEL_LABELS[channel]}
                value={
                    <span className="row" style={{ gap: 10 }} data-notify-row={channel}>
                        <Badge tone={stored ? 'emerald' : 'slate'}>{stored ? '已配置' : '未配置'}</Badge>
                        <ToggleSwitch
                            label={NOTIFY_CHANNEL_LABELS[channel]}
                            checked={notifyDraft[channel]}
                            // 与地址框同一口径：任何一份保存在飞时都不许再动开关
                            // （切开关会清掉被关掉那一路的地址草稿）
                            disabled={configLoading || saving || saveAllSaving || notifySaving}
                            onChange={next => toggleNotifyRow(channel, next)}
                        />
                    </span>
                }
            />
        )
    }

    /** 右栏企业微信那一路的配置块：地址 + 发送测试 + 清除。未开放的整块不渲染。 */
    const renderWecomField = () => {
        if (!channelOpen('wecom')) return null
        return (
            <>
                <Field
                    id="settings-wecom-webhook"
                    label={NOTIFY_CHANNEL_LABELS.wecom}
                    type="text"
                    value={wecomWebhook}
                    onChange={e => setWecomWebhook(e.target.value)}
                    className="mono"
                    placeholder={hasStoredWebhook ? '已保存，留空则保持不变' : '填写企业微信群机器人 Webhook 地址'}
                    // 与钉钉 / 飞书那两路同一口径：保存期间不许再改地址（保存成功会清空输入框）
                    disabled={configLoading || saving || saveAllSaving || notifySaving}
                    hint={storedWebhookDisplay ? `已保存：${storedWebhookDisplay}` : '已保存，留空则保持不变。'}
                />
                <div className="row mt-8" style={{ gap: 8 }}>
                    <Btn
                        variant="secondary"
                        size="sm"
                        onClick={() => { void handleWecomWarmup() }}
                        disabled={configLoading || saving || saveAllSaving || notifySaving || wecomWarmingUp || (!wecomWebhook.trim() && !hasStoredWebhook)}
                    >
                        {wecomWarmingUp ? <Loader2 className="animate-spin" /> : <Flame />}
                        {wecomWarmingUp ? '发送中...' : '发送测试消息'}
                    </Btn>
                    {hasStoredWebhook ? (
                        <Btn
                            variant="ghost"
                            size="sm"
                            onClick={() => { void handleClearWebhook() }}
                            disabled={saving || saveAllSaving || notifySaving}
                        >
                            <Webhook />
                            清除
                        </Btn>
                    ) : null}
                </div>
                {wecomWarmupMessage ? (
                    <p style={{ margin: '8px 0 0' }}>
                        <Badge tone="emerald">{wecomWarmupMessage}</Badge>
                    </p>
                ) : null}
                {wecomWarmupError ? <div className="modal-warn">{wecomWarmupError}</div> : null}
            </>
        )
    }

    /** 右栏钉钉 / 飞书那一路的地址块：只画当前开启的那一路；未开放的整块不渲染。 */
    const renderChannelField = (channel: NotifyChannel) => {
        if (!channelOpen(channel)) return null
        const draft =
            channel === 'dingtalk'
                ? {
                      value: dingtalkWebhook,
                      storedAs: hasDingtalkWebhook ? dingtalkWebhookDisplay : '',
                      onChange: setDingtalkWebhook,
                  }
                : {
                      value: feishuWebhook,
                      storedAs: hasFeishuWebhook ? feishuWebhookDisplay : '',
                      onChange: setFeishuWebhook,
                  }
        return (
            <NotifyChannelField
                label={NOTIFY_CHANNEL_LABELS[channel]}
                view={channelView(channel)}
                value={draft.value}
                storedAs={draft.storedAs}
                onChange={draft.onChange}
                onClear={() => { void handleClearChannelWebhook(channel) }}
                disabled={configLoading || saving || saveAllSaving || notifySaving}
            />
        )
    }

    return (
        <div>
            <div className="page-head">
                <div className="page-head-row">
                    <div>
                        <h1>设置</h1>
                        <p>模型接入、分析默认值、访问令牌与通知推送集中在本页配置，凭据一律以掩码显示。</p>
                    </div>
                    <div className="row">
                        {saved ? (
                            <Badge tone="emerald" data-prompt-settled={promptState === 'saved' ? 'true' : 'false'}>
                                已保存 · {saveFeedback(saveMessage, promptState === 'saved')}
                            </Badge>
                        ) : null}
                        <Btn
                            variant="primary"
                            size="sm"
                            onClick={() => { void handleSaveAll() }}
                            disabled={saveAllSaving || notifySaving}
                            data-pending-save={promptDirty ? 'true' : 'false'}
                            style={promptDirty ? { boxShadow: '0 0 0 2px var(--amber-400)' } : undefined}
                        >
                            {saveAllSaving ? <Loader2 className="animate-spin" /> : <Save />}
                            保存配置
                        </Btn>
                    </div>
                </div>
            </div>

            <Card
                className="mt-16"
                title="模型接入"
                icon={<span className="icon-chip chip-violet"><Database /></span>}
                hint={hasStoredApiKey ? `Key 已保存 · ${MASK_PLACEHOLDER}` : 'Key 未保存'}
            >
                {configError ? (
                    <div className="modal-warn">
                        <span>{configError}（当前页面显示本地默认值）</span>
                        <Btn
                            variant="ghost"
                            size="sm"
                            onClick={() => { void loadConfig() }}
                            disabled={configLoading}
                        >
                            重试
                        </Btn>
                    </div>
                ) : null}

                <div className="grid-2 mt-16">
                    <div>
                        <label className="field-label" htmlFor="settings-provider">模型厂商</label>
                        <select
                            id="settings-provider"
                            value={providerPreset}
                            onChange={e => setProviderPreset(e.target.value)}
                            className="select"
                            disabled={configLoading}
                        >
                            {PROVIDER_PRESETS.map((preset) => (
                                <option key={preset.id} value={preset.id}>{preset.label}</option>
                            ))}
                        </select>
                    </div>

                    <div>
                        <span className="field-label">接入协议</span>
                        <div className="input row" style={{ gap: 8 }}>
                            <Link2 style={{ width: 14, height: 14 }} className="muted" />
                            <span className="muted">{selectedPreset.protocol}</span>
                        </div>
                    </div>

                    <div style={{ gridColumn: '1 / -1' }}>
                        <Field
                            id="settings-base-url"
                            label="Base URL"
                            type="text"
                            value={selectedPreset.editableBaseUrl ? customBaseUrl : selectedPreset.baseUrl}
                            onChange={e => setCustomBaseUrl(e.target.value)}
                            className="mono"
                            disabled={configLoading || !selectedPreset.editableBaseUrl}
                            placeholder="https://your-openai-compatible-endpoint/v1"
                            hint={
                                selectedPreset.editableBaseUrl
                                    ? '自定义 OpenAI 兼容服务需要自行填写 Base URL。'
                                    : '该厂商默认通过预设的 OpenAI 兼容地址接入，通常只需填写模型名和 API Key。'
                            }
                        />
                    </div>

                    <Field
                        id="settings-quick-model"
                        label="常规模型 · 轻量任务"
                        type="text"
                        value={quickThinkLlm}
                        onChange={e => setQuickThinkLlm(e.target.value)}
                        className="mono"
                        placeholder="例如：gpt-4.1-mini / deepseek-chat / moonshot-v1-8k"
                        disabled={configLoading}
                        hint="用于意图识别、JSON 提取等轻量任务。"
                    />

                    <Field
                        id="settings-deep-model"
                        label="推理模型 · 复杂任务"
                        type="text"
                        value={deepThinkLlm}
                        onChange={e => setDeepThinkLlm(e.target.value)}
                        className="mono"
                        placeholder="例如：gpt-4.1 / deepseek-reasoner / kimi-k2-0905-preview"
                        disabled={configLoading}
                        hint="用于深度分析、辩论等复杂任务。"
                    />

                    <div style={{ gridColumn: '1 / -1' }}>
                        <Field
                            id="settings-api-key"
                            label="用户模型 Key"
                            type="password"
                            value={llmApiKey}
                            onChange={e => setLlmApiKey(e.target.value)}
                            className="mono"
                            placeholder={hasStoredApiKey ? '已保存，留空则保持不变' : '输入你的模型 API Key'}
                            disabled={configLoading}
                        />
                        <div className="row-between mt-8">
                            <span className="tiny muted">未填写个人 Key 时将使用平台默认模型。</span>
                            {hasStoredApiKey ? (
                                <Btn
                                    variant="ghost"
                                    size="sm"
                                    onClick={() => { void handleClearApiKey() }}
                                    disabled={saving || saveAllSaving}
                                >
                                    <Trash2 />
                                    清除密钥
                                </Btn>
                            ) : null}
                        </div>
                    </div>

                    <div className="card-soft" style={{ gridColumn: '1 / -1', padding: 12 }}>
                        <div className="row-between">
                            <div>
                                <div className="small strong">连通性测试</div>
                                <p className="tiny muted" style={{ margin: '4px 0 0' }}>
                                    使用当前表单配置向模型发送一条测试消息，不会自动保存设置。
                                </p>
                            </div>
                            <Btn
                                variant="secondary"
                                size="sm"
                                onClick={() => { void handleWarmup() }}
                                disabled={saving || saveAllSaving || warmingUp || configLoading}
                            >
                                {warmingUp ? <Loader2 className="animate-spin" /> : <Flame />}
                                {warmingUp ? '测试中...' : '测试连接'}
                            </Btn>
                        </div>

                        {warmupError ? <div className="modal-warn">{warmupError}</div> : null}

                        {warmupResults.length > 0 ? (
                            <div className="stack mt-12" style={{ gap: 8 }}>
                                {warmupResults.map((item, index) => (
                                    <div
                                        key={`${item.model}-${index}`}
                                        className="card-soft"
                                        style={{ padding: 10 }}
                                    >
                                        <div className="row tiny muted" style={{ gap: 8 }}>
                                            <span className="strong">{item.targets.join(' / ')}</span>
                                            <span className="mono">{item.model}</span>
                                        </div>
                                        {item.content ? (
                                            <pre
                                                className="small"
                                                style={{ whiteSpace: 'pre-wrap', wordBreak: 'break-word', margin: '8px 0 0' }}
                                            >
                                                {item.content}
                                            </pre>
                                        ) : null}
                                        {item.error ? (
                                            <p className="small" style={{ margin: '8px 0 0' }}>
                                                <Badge tone="rose">{item.error}</Badge>
                                            </p>
                                        ) : null}
                                    </div>
                                ))}
                            </div>
                        ) : null}

                        {warmupResults.length === 0 && !warmupError && !warmingUp ? (
                            <EmptyState
                                state="empty"
                                title="还没有测试结果"
                                description="点「测试连接」后会逐个模型返回响应摘要或错误原因。"
                            />
                        ) : null}
                    </div>
                </div>
            </Card>

            <Card
                className="mt-16"
                title="默认分析配置"
                icon={<span className="icon-chip chip-blue"><Sparkles /></span>}
                hint="新任务生效"
            >
                <span className="field-label">默认启用分析师</span>
                {/* 7 个分析师 = tradingagents/graph/setup.py `_load_agent_factories()` L22-28 的 7 个分析类 Agent */}
                <div className="seg" role="group" aria-label="默认启用分析师">
                    <button type="button" aria-pressed={isAnalystOn('market')} aria-busy={isAnalystSaving('market')}
                        onClick={() => { void toggleAnalyst('market') }}
                        disabled={isAnalystSaving('market') || !configRead}
                        className={isAnalystOn('market') ? 'seg-item active' : 'seg-item'}>
                        {isAnalystSaving('market') ? <Loader2 className="animate-spin" /> : null}市场分析</button>
                    <button type="button" aria-pressed={isAnalystOn('social')} aria-busy={isAnalystSaving('social')}
                        onClick={() => { void toggleAnalyst('social') }}
                        disabled={isAnalystSaving('social') || !configRead}
                        className={isAnalystOn('social') ? 'seg-item active' : 'seg-item'}>
                        {isAnalystSaving('social') ? <Loader2 className="animate-spin" /> : null}舆情分析</button>
                    <button type="button" aria-pressed={isAnalystOn('news')} aria-busy={isAnalystSaving('news')}
                        onClick={() => { void toggleAnalyst('news') }}
                        disabled={isAnalystSaving('news') || !configRead}
                        className={isAnalystOn('news') ? 'seg-item active' : 'seg-item'}>
                        {isAnalystSaving('news') ? <Loader2 className="animate-spin" /> : null}新闻分析</button>
                    <button type="button" aria-pressed={isAnalystOn('fundamentals')} aria-busy={isAnalystSaving('fundamentals')}
                        onClick={() => { void toggleAnalyst('fundamentals') }}
                        disabled={isAnalystSaving('fundamentals') || !configRead}
                        className={isAnalystOn('fundamentals') ? 'seg-item active' : 'seg-item'}>
                        {isAnalystSaving('fundamentals') ? <Loader2 className="animate-spin" /> : null}基本面</button>
                    <button type="button" aria-pressed={isAnalystOn('macro')} aria-busy={isAnalystSaving('macro')}
                        onClick={() => { void toggleAnalyst('macro') }}
                        disabled={isAnalystSaving('macro') || !configRead}
                        className={isAnalystOn('macro') ? 'seg-item active' : 'seg-item'}>
                        {isAnalystSaving('macro') ? <Loader2 className="animate-spin" /> : null}宏观板块</button>
                    <button type="button" aria-pressed={isAnalystOn('smart_money')} aria-busy={isAnalystSaving('smart_money')}
                        onClick={() => { void toggleAnalyst('smart_money') }}
                        disabled={isAnalystSaving('smart_money') || !configRead}
                        className={isAnalystOn('smart_money') ? 'seg-item active' : 'seg-item'}>
                        {isAnalystSaving('smart_money') ? <Loader2 className="animate-spin" /> : null}主力资金</button>
                    <button type="button" aria-pressed={isAnalystOn('volume_price')} aria-busy={isAnalystSaving('volume_price')}
                        onClick={() => { void toggleAnalyst('volume_price') }}
                        disabled={isAnalystSaving('volume_price') || !configRead}
                        className={isAnalystOn('volume_price') ? 'seg-item active' : 'seg-item'}>
                        {isAnalystSaving('volume_price') ? <Loader2 className="animate-spin" /> : null}量价分析</button>
                </div>
                {analystError ? <div className="modal-warn">{analystError}</div> : null}

                <div className="grid-2 mt-16">
                    <Field
                        id="settings-debate-rounds"
                        label="辩论轮数上限"
                        type="number"
                        min={1}
                        max={5}
                        value={maxDebateRounds}
                        onChange={e => setMaxDebateRounds(Number(e.target.value))}
                        className="num"
                        disabled={configLoading}
                    />
                    <Field
                        id="settings-risk-rounds"
                        label="风险讨论轮数上限"
                        type="number"
                        min={1}
                        max={5}
                        value={maxRiskRounds}
                        onChange={e => setMaxRiskRounds(Number(e.target.value))}
                        className="num"
                        disabled={configLoading}
                    />
                </div>

                <div className="mt-16">
                    <div className="row" style={{ gap: 8 }}>
                        <label className="field-label" htmlFor="settings-custom-prompt">自定义分析提示</label>
                        <PromptDirtyMark dirty={promptDirty} />
                        {prompt.loaded ? null : <Badge tone="slate" data-prompt-unloaded="true">未加载</Badge>}
                    </div>
                    <textarea
                        id="settings-custom-prompt"
                        className="textarea"
                        rows={3}
                        value={prompt.draft}
                        onChange={e => {
                            // 事件里同步写进源：回包据此判断等待期间有没有新输入，不必等重渲染
                            promptSource.type(e.target.value)
                        }}
                        disabled={!prompt.loaded}
                        data-prompt-state={promptState}
                        data-unsaved={promptDirty ? 'true' : 'false'}
                        style={promptDirty ? { borderColor: 'var(--amber-400)' } : undefined}
                        placeholder="例如：更关注估值安全边际、政策催化与机构资金行为。"
                    />
                </div>
            </Card>

            <FusionSecurityCard
                tokens={tokens}
                tokensLoading={tokensLoading}
                tokenBusy={tokenBusy || revokeBusy}
                tokenName={newTokenName}
                onTokenNameChange={setNewTokenName}
                issuedToken={issuedToken}
                onCreateToken={() => { void handleCreateToken() }}
                onRevokeToken={id => { void handleDeleteToken(id) }}
            />

            <Card
                className="mt-16"
                title="通知与推送"
                icon={<span className="icon-chip chip-teal"><Bell /></span>}
                hint="同一时间只开启一个通道"
            >
                {notifyChannelsError ? (
                    <p className="tiny muted" style={{ margin: '0 0 8px' }}>
                        通知通道状态读取失败：{notifyChannelsError}（状态未读到，通道暂时不显示，稍后重试）
                    </p>
                ) : null}
                <div className="grid-2">
                    <div>
                        {/* 一路一行一个开关，形状一致；运营端没开通的通道整行不渲染。
                            开关只改草稿（互斥），点下面的「保存通知设置」才落库。
                            行序与名单只认 NOTIFY_CHANNELS 一份。 */}
                        {NOTIFY_CHANNELS.map(channel => (
                            <Fragment key={channel}>{renderNotifyRow(channel)}</Fragment>
                        ))}
                        <p className="tiny muted" style={{ margin: '8px 0 0' }}>
                            定时分析完成时，摘要会发送到已开启的通道。
                        </p>
                    </div>
                    <div>
                        {/* 右栏只画当前开启通道的配置块；全部关掉时一块都不画。企业微信那一路的
                            地址与测试发送是既有形态，单独一份；钉钉 / 飞书共用 NotifyChannelField。
                            邮件没有地址可填，它的块跟着左栏邮件开关的草稿态出现；运营端没开放时
                            左栏这一行本身就不渲染，这里也不画。 */}
                        {notifyActive === 'wecom' ? renderWecomField() : null}
                        {notifyActive && notifyActive !== 'wecom' && notifyActive !== 'email'
                            ? renderChannelField(notifyActive)
                            : null}
                        {channelOpen('email') && notifyDraft.email === true ? (
                            <>
                                <div className="row-between">
                                    <span className="field-label" style={{ marginBottom: 0 }}>
                                        {NOTIFY_CHANNEL_LABELS.email}
                                    </span>
                                </div>
                                <p className="tiny muted" style={{ margin: '6px 0 0' }}>
                                    测试邮件只发往本账号的登录邮箱，收件地址不在这里填。
                                </p>
                                <EmailTestRow />
                            </>
                        ) : null}
                    </div>
                </div>
                <Divider />
                <div className="row-between">
                    <span className="tiny muted">通道开关先改在本页草稿里，点「保存通知设置」才提交。</span>
                    <span className="row" style={{ gap: 8 }}>
                        <PromptDirtyMark dirty={notifyUnsaved} />
                        <Btn
                            variant="primary"
                            size="sm"
                            onClick={() => { void handleSaveNotify() }}
                            disabled={notifyChannels === null || notifySaving || saveAllSaving || saving}
                        >
                            {notifySaving ? <Loader2 className="animate-spin" /> : <Save />}
                            {notifySaving ? '保存中...' : '保存通知设置'}
                        </Btn>
                    </span>
                </div>
                {notifyError ? <div className="modal-warn">{notifyError}</div> : null}
            </Card>

            <Card
                className="mt-16"
                title="功能开关"
                icon={<span className="icon-chip chip-violet"><ToggleRight /></span>}
                hint="自动执行默认关闭"
            >
                <p className="tiny muted" style={{ margin: '0 0 8px' }}>
                    运营端已上线的功能才会出现在这里；关闭后本账号的入口与接口一并关闭，
                    只影响你自己，随时可以在这里重新打开。
                    实盘交易通道与自动执行在「实盘交易 › 闸门」弹窗内单独控制。
                </p>
                {prefsLoading ? (
                    <p className="tiny muted" style={{ margin: '0 0 8px' }}>
                        <Loader2 className="animate-spin" style={{ width: 12, height: 12 }} />
                        正在读取功能开关…
                    </p>
                ) : null}
                {prefsError ? <div className="modal-warn">{prefsError}</div> : null}
                {prefRows && visibleSwitchRows.length === 0 ? (
                    <EmptyState
                        state="empty"
                        title="运营端尚未上线这些功能"
                        description="运营端开启后会在这里出现对应开关；未上线的功能不会出现菜单项，也无法通过地址直接打开。"
                    />
                ) : null}
                {visibleSwitchRows.length > 0 ? (
                    <div className="grid-2">
                        {visibleSwitchRows.map(row => {
                            const pref = prefRowOf(row.key)
                            return (
                                <div className="panel-row" key={row.key}>
                                    <div>
                                        <div className="panel-row-title">{row.label}</div>
                                        <div className="panel-row-desc">{row.desc}</div>
                                    </div>
                                    <ToggleSwitch
                                        label={row.label}
                                        checked={pref?.user_enabled === true}
                                        disabled={prefBusy === row.key || !pref}
                                        onChange={next => { void toggleFeatureSwitch(row.key, next) }}
                                    />
                                </div>
                            )
                        })}
                    </div>
                ) : null}
            </Card>

            <SimCapitalCard />

            <Modal
                open={pendingRevokeId !== null}
                title="吊销 Token"
                onClose={closeRevokeDialog}
                footer={
                    <>
                        <button
                            className="btn btn-ghost"
                            type="button"
                            disabled={revokeBusy}
                            onClick={closeRevokeDialog}
                        >
                            取消
                        </button>
                        <button
                            className="btn btn-primary"
                            type="button"
                            disabled={revokeBusy}
                            onClick={() => { void confirmRevokeToken() }}
                        >
                            确定
                        </button>
                    </>
                }
            >
                <p className="small m-0">确定要吊销此 Token 吗？吊销后使用该 Token 的 API 请求将立即失效。</p>
            </Modal>
        </div>
    )
}

/**
 * 邮件通道「发送测试消息」的后端回包：成功时只说发往哪里，地址不接受前端传。
 */
type EmailTestResponse = { sent: boolean; message: string; to?: string }

/**
 * 邮件那一行的测试发送按钮。
 *
 * 打勾的口径是「这一次测试真的发出去了」：未点过、点了失败一律不打勾，`testPassed` 是唯一
 * 依据。把这条判据换成「有配置就打勾」，`Settings.notify.test.tsx` 里失败路径那条用例当场变红 ——
 * 填过 SMTP 与发得出去是两件事，界面不该替用户把后者当默认。
 *
 * 收件人由后端取当前登录用户自己的邮箱，这里既没有输入框、也不带任何地址参数。
 */
export function EmailTestRow() {
    const [sending, setSending] = useState(false)
    const [testPassed, setTestPassed] = useState(false)
    const [message, setMessage] = useState<string | null>(null)
    const [error, setError] = useState<string | null>(null)

    const handleTest = async () => {
        if (sending) return
        setSending(true)
        setMessage(null)
        setError(null)
        try {
            const result = await callFusionApi<EmailTestResponse>('/v1/fusion/notify/test-email', {
                method: 'POST',
            })
            // 契约里的 `sent` 才是「发没发出去」：请求没抛异常只说明后端答了话，
            // `200 {sent:false}` 一样会走到这里。不打勾，把后端给的原因照原样上屏。
            if (result?.sent !== true) {
                setTestPassed(false)
                setError(result?.message ? `${result.message}（测试邮件未发出）` : '测试邮件未发出')
                return
            }
            setTestPassed(true)
            setMessage(result.to ? `${result.message}，目标：${result.to}` : result.message)
        } catch (err) {
            // 失败一律不打勾：没填邮箱、运营端没配发信地址、投递失败三种原因都由后端原文上屏
            setTestPassed(false)
            setError(err instanceof Error ? err.message : '测试邮件发送失败')
        } finally {
            setSending(false)
        }
    }

    return (
        <div>
            <div className="row mt-8" style={{ gap: 8 }}>
                <Btn
                    variant="secondary"
                    size="sm"
                    onClick={() => { void handleTest() }}
                    disabled={sending}
                    data-testid="email-test-send"
                >
                    {sending ? <Loader2 className="animate-spin" /> : <Send />}
                    {sending ? '发送中...' : testPassed ? '已发送' : '发送测试消息'}
                </Btn>
                {testPassed ? (
                    <Badge tone="emerald" data-testid="email-test-passed">配置成功</Badge>
                ) : null}
            </div>
            {message ? (
                <p style={{ margin: '8px 0 0' }}>
                    <Badge tone="emerald">{message}</Badge>
                </p>
            ) : null}
            {error ? <div className="modal-warn">{error}</div> : null}
        </div>
    )
}

function ToggleSwitch({
    checked,
    disabled = false,
    label,
    onChange,
}: {
    checked: boolean
    disabled?: boolean
    label: string
    onChange: (next: boolean) => void
}) {
    return (
        <button
            type="button"
            role="switch"
            aria-checked={checked}
            aria-label={label}
            disabled={disabled}
            onClick={() => onChange(!checked)}
            className={checked ? 'switch on' : 'switch'}
            style={{ border: 'none', padding: 0, cursor: disabled ? 'not-allowed' : 'pointer' }}
        />
    )
}

/**
 * 输入框下面那句状态话：只说**本账号这一份地址**。
 *
 * 钉钉 / 飞书是用户级通道，投递用的是本账号自己的机器人地址，运营端有没有全局凭据
 * 不再是这一块的前提；再提「运营端」只会把用户地址这件事说歪。
 */
export function channelNote(view: NotifyChannelView, storedAs: string): string {
    if (view === 'closed') return ''
    return storedAs ? `已保存：${storedAs}` : '本账号未填写机器人地址'
}

/**
 * 一路机器人通道（钉钉 / 飞书）的**配置块**：地址输入 + 清除 + 状态话。
 *
 * 开关在左栏那一行（见页面里的 `renderNotifyRow`），这里不再画第二个：同一份配置挂两个
 * 控件，用户会以为有两个开关。运营端没上线这一路时**整块返回 null**（连标题行一起隐藏）：
 * 通道对用户不存在，摆一个禁用输入框或一句「未开放」只会让人以为是自己没填对。
 */
export function NotifyChannelField({
    label,
    view,
    value,
    storedAs,
    onChange,
    onClear,
    disabled = false,
}: {
    label: string
    view: NotifyChannelView
    value: string
    /** 已存地址的掩码回显；空串表示本账号还没存过 */
    storedAs: string
    onChange: (next: string) => void
    onClear: () => void
    disabled?: boolean
}) {
    if (view === 'closed') return null
    return (
        <div data-channel-view={view}>
            <span className="field-label" style={{ marginBottom: 0 }}>{label}</span>
            <input
                className="input mono mt-8"
                type="text"
                aria-label={label}
                value={value}
                onChange={event => onChange(event.target.value)}
                disabled={disabled}
                placeholder={storedAs ? '已保存，留空则保持不变' : `填写${label} 地址`}
            />
            <div className="row mt-8" style={{ gap: 8 }}>
                {storedAs ? (
                    <Btn variant="ghost" size="sm" onClick={onClear} disabled={disabled}>
                        清除
                    </Btn>
                ) : null}
                <span className="tiny muted">{channelNote(view, storedAs)}</span>
            </div>
        </div>
    )
}
