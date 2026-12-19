import { useCallback, useEffect, useMemo, useState } from 'react'
import type { ReactNode } from 'react'

import {
    adminApi,
    readAdminToken,
    type AdminConfigCenter,
    type AdminConfigGroup,
    type AdminConfigItem,
    type AdminMe,
    MODEL_PROVIDER_PRESETS,
    type AdminConfigSaveResult,
    type AdminModelProbeItem,
    type ModelProviderPreset,
} from '@/services/adminApi'

import SessionWindowField from '@/components/admin/SessionWindowField'

import AdminChannels from './Channels'
import { canAccess } from './AdminConsole'
import { Icon } from './AdminNavIcons'
import { OperatorsPanel } from './Operators'
import { AdminModal, CardTitle, ErrorState, Kv, Notice, stamp } from './adminUi'
import { AdminPage, FormDialog, PanelCard, type DialogMeta, type PageMeta } from './adminFrames'
import { CommissionRulesContent } from './CommissionRules'
import { PlansContent } from './Plans'
import type { ListMessage } from './useListPage'

/**
 * 财务参数不是后端配置分组：它把支付渠道、佣金规则、套餐管理三块内容平铺在同一页，
 * 故在前端导航里补一个固定项。`key` 仍是 channels —— 它是导航标记与状态位，不跟着标题改。
 */
export const CHANNELS_GROUP = { key: 'channels', label: '财务参数', icon: 'banknote' } as const

/**
 * 运营账号同样不是配置分组：内容区直接嵌 Operators.tsx 导出的 OperatorsPanel（无页头、无整页外壳），
 * 入口从主导航搬到这里，排在财务参数之前，只对超级管理员出现。
 * 深链 /admin/operators 由 Operators 的薄壳带 `initialSection` 进来，本页据此选中这一项。
 */
export const OPERATORS_GROUP = { key: 'operators', label: '运营账号', icon: 'shield' } as const

/**
 * 模型接入分组在后端的键名：导航目录、分组分发、清除密钥三处都引用这一个来源。
 * 后端换键名时只改这里，不各处跟着改字面量（改漏不报错，会写到不存在的组）。
 */
export const MODEL_GROUP_KEY = 'model'

/** 顶层分区：左侧导航只出这四项（运营账号与财务参数另由 withEmbeddedNav 插入）。 */
export const SECTION_NAV: Array<{ key: string; label: string; icon: string }> = [
    { key: 'system', label: '系统参数', icon: 'shield' },
    { key: 'business_params', label: '业务参数', icon: 'key' },
    { key: 'suppliers', label: '数据供应商链', icon: 'activity' },
    { key: 'switches', label: '功能开关', icon: 'gear' },
]

/**
 * 分组固定目录：接口没回来时也照静态稿把每个组料的归属画出来，内容区显示错误态。
 * `quota` 也在表里（此前缺它，接口失败时这一页无入口）；它是「业务参数」下的子卡。
 */
export const GROUP_NAV: Array<{ key: string; label: string; icon: string; section: string; order: number }> = [
    { key: MODEL_GROUP_KEY, label: '平台兜底模型接入', icon: 'link', section: 'system', order: 10 },
    { key: 'datasource', label: '数据源凭据与参数', icon: 'database', section: 'system', order: 20 },
    { key: 'proxy', label: '代理IP配置', icon: 'activity', section: 'system', order: 30 },
    { key: 'broker', label: '券商通道', icon: 'banknote', section: 'system', order: 40 },
    { key: 'site', label: '站点与链接', icon: 'link', section: 'business_params', order: 20 },
    { key: 'notify', label: '通知通道与告警策略', icon: 'bell', section: 'business_params', order: 30 },
    { key: 'quota', label: '免费期配额', icon: 'chart', section: 'business_params', order: 40 },
    { key: 'polling', label: '采集与轮询参数', icon: 'activity', section: 'business_params', order: 50 },
    { key: 'trading', label: '交易与风控', icon: 'chart', section: 'business_params', order: 60 },
    { key: 'monitor', label: '盯盘与择时', icon: 'clock', section: 'business_params', order: 70 },
    { key: 'data_chain', label: '数据源降级链', icon: 'database', section: 'suppliers', order: 5 },
    { key: 'longhubang', label: '龙虎榜', icon: 'activity', section: 'suppliers', order: 10 },
    { key: 'sector', label: '板块轮动', icon: 'package', section: 'suppliers', order: 20 },
    { key: 'macro', label: '宏观周期', icon: 'calendar', section: 'suppliers', order: 30 },
    { key: 'switches', label: '功能开关', icon: 'gear', section: 'switches', order: 10 },
]

/** 后端分组带上分区元数据后的形状：接口类型在 services 里保持不动，这里只做展示层扩展。 */
export type ConfigGroupWithSection = AdminConfigGroup & {
    section?: string
    section_label?: string
    order?: number | null
}

/** 旧后端 / 半截响应没带 `section` 时按这张表兜底。 */
const GROUP_SECTION: Record<string, string> = Object.fromEntries(
    GROUP_NAV.map((item) => [item.key, item.section])
)
const GROUP_ORDER: Record<string, number> = Object.fromEntries(
    GROUP_NAV.map((item) => [item.key, item.order])
)

/** 一个分组属于哪个顶层分区：后端字段优先，缺省按静态目录兜底。 */
export function sectionOf(group: Pick<AdminConfigGroup, 'key'> & { section?: string }): string {
    return String(group.section || GROUP_SECTION[group.key] || 'system')
}

/** 分区内的分组：按 `order` 排，缺省时保持后端下发顺序（稳定排序）。 */
export function orderedSectionGroups(
    groups: ConfigGroupWithSection[],
    section: string
): ConfigGroupWithSection[] {
    return groups
        .filter((group) => sectionOf(group) === section)
        .map((group, index) => ({ group, index }))
        .sort((a, b) => {
            const left = a.group.order ?? GROUP_ORDER[a.group.key] ?? a.index
            const right = b.group.order ?? GROUP_ORDER[b.group.key] ?? b.index
            return left === right ? a.index - b.index : left - right
        })
        .map((row) => row.group)
}

/**
 * 导航定序：运营账号紧挨在财务参数之前，财务参数紧挨在「功能开关」之前，各出现一次。
 * 后端分组里没有这两项，接口回来与接口没回来两种情况都要插在同一个位置。
 */
function withEmbeddedNav(sections: Array<{ key: string; label: string; icon: string }>) {
    const rest = sections.filter((item) => item.key !== CHANNELS_GROUP.key && item.key !== OPERATORS_GROUP.key)
    const switchesAt = rest.findIndex((item) => item.key === 'switches')
    const at = switchesAt < 0 ? rest.length : switchesAt
    const next = [...rest]
    // 同一个落点插两次：后插的运营账号就落在先插的财务参数之前
    next.splice(at, 0, { ...CHANNELS_GROUP })
    next.splice(at, 0, { ...OPERATORS_GROUP })
    return next
}

/** 配置分区：运营账号是嵌入的内容块，财务参数是本页自带的三块内容；两者都不是后端分组。 */
export function isConfigSection(section: { key: string }): boolean {
    return section.key !== CHANNELS_GROUP.key && section.key !== OPERATORS_GROUP.key
}

/**
 * 配置分组的最终导航：先按定序插入运营账号与财务参数，再按角色收起运营账号。
 * 角色未读回、读失败、明确不是超管，一律按 false 收起——不给点进去就 403 的入口留任何窗口。
 */
export function configNav(sections: Array<{ key: string; label: string; icon: string }>, superAdmin: boolean) {
    const all = withEmbeddedNav(sections)
    return superAdmin ? all : all.filter((section) => section.key !== OPERATORS_GROUP.key)
}

/**
 * 厂商预设：与用户端 Settings.tsx 共用 services 里的同一张表（第 9 项才允许手填 Base URL）。
 * 运营端实际渲染时优先用配置接口下发的 ``model_presets``（后端 registry 是真源），
 * 这份常量只在接口没带（离线 / 旧后端）时兜底。
 */
export type ProviderPreset = ModelProviderPreset

export const MODEL_PRESETS: ProviderPreset[] = MODEL_PROVIDER_PRESETS

/** 页面骨架文案：标题 / 副标题 / 面包屑 / 说明只在这里写一次。 */
export const PAGE: PageMeta = {
    active: 'config',
    title: '系统配置',
    subtitle: '运营配置中心 · 双层功能开关',
    crumb: '系统 / 系统配置',
    desc: '运营配置按业务分组集中维护。开关为双层模型：运营层决定功能是否上线，用户层决定自己是否使用。',
}

/** 导入配置弹窗的固定文案：放在模块顶层，弹窗本体只剩开关与动作。 */
export const IMPORT_DIALOG: DialogMeta = {
    icon: 'upload',
    title: '导入配置',
    note: '导入内容里的凭据项会加密入库；未知键与掩码占位符会被跳过。',
}

export const MODEL_KEY_FIELD = 'TA_API_KEY'
export const MODEL_MASK = '••••••••'

/** 运行模式这一项的键：中文标签只挂在这一项上，别的下拉照旧用后端下发的 label。 */
export const TRADE_MODE_KEY = 'FUSION_TRADE_MODE'

/**
 * 运行模式的中文显示：入库值仍是 sim / live。
 * 交易闸门（fusion/trading/gates.py）只在值等于 live 时走实盘，其它任何值静默按模拟盘处理，
 * 所以这里只换显示串，不换 option 的 value。文案与用户端 Trading.tsx 的「实盘 / 模拟盘」逐字一致。
 */
export const TRADE_MODE_LABELS: Record<string, string> = { sim: '模拟盘', live: '实盘' }

/** 盯盘时段那一项：它不是单行文本，挂时间选择器，写回串必须不带冒号。 */
export const SESSION_WINDOW_KEY = 'FUSION_MONITOR_SESSION'

/**
 * 时段草稿不合法时的页面提示：草稿留在时段组件里（父级 value 还是最后一个合法值），
 * 这条提示是它唯一的上屏出口 —— 没有它，界面上就只剩一行红字，保存按钮照旧可点。
 */
export const SESSION_BLOCK_HINT = '交易时段有未通过的修改：改回合法时段，或点「重置」丢弃这次改动。'

/** 配置里没有厂商值时的显示文案：不兜底成预设表第一项，页面照实说「未配置」。 */
export const UNCONFIGURED_PROVIDER = '未配置'

/** 协议栏文案：有厂商值但不在预设表里说「不在预设表里」，连值都没有就说「未配置」。 */
export function unknownProviderText(providerId: string): string {
    return providerId ? '未知（不在预设表里）' : '未知（未配置）'
}

/** 「清除密钥」的判定结果：清掉了才允许上屏「已清除」。 */
export interface KeyClearOutcome {
    cleared: boolean
    /** 没清掉时的原因原文（后端返回的 skipped / 回读的库内状态 + 后端文案）。 */
    reason: string
}

/**
 * 按后端返回值判定密钥是否真的清掉了：请求 200 只说明接口通了。
 * 后端把该字段记进 skipped（掩码 / 不可写之类），或回读仍是「已配置」，都算没清掉。
 */
export function keyClearOutcome(result: AdminConfigSaveResult): KeyClearOutcome {
    const skipped = Array.isArray(result.skipped) ? result.skipped : []
    const item = (result.group?.items || []).find((row) => row.key === MODEL_KEY_FIELD)
    const kept = skipped.includes(MODEL_KEY_FIELD) || Boolean(item?.configured)
    if (!kept) return { cleared: true, reason: '' }
    const why = skipped.includes(MODEL_KEY_FIELD) ? '该字段被后端跳过' : '库内回读仍是已配置'
    const raw = String(result.message || '').trim() || '后端未给出说明'
    return { cleared: false, reason: `${why}；返回原文：${raw}` }
}

/** 清除密钥的提示文案：只有真清掉了才说已清除，否则如实说「后端未清除（原因原文）」。 */
export function clearKeyNotice(outcome: KeyClearOutcome): ListMessage {
    if (outcome.cleared) return { tone: 'info', text: '密钥已清除；没有库值时会回落到 .env' }
    return { tone: 'danger', text: `后端未清除（${outcome.reason}）` }
}

/**
 * 清除密钥后的回读结果：``ok=false`` 时 ``reason`` 是回读失败的原因原文。
 * 回读这件事只有这一个来源：卡片据此上屏一条告警，页面级 message 不参与，免得同一件事两条文案打架。
 */
export interface KeyReadBack {
    ok: boolean
    reason: string
}

/**
 * 清除密钥的收尾文案：写成功与回读是两件事，但只说一条话。
 * 回读没成功（``ok === false``）时，不能把「已清除」改口成「清除失败」，也不能停在成功文案上，
 * 要如实说清「已经清了，但页面上的 Key 状态还是清除前的那份」，并把回读失败的原因附上。
 */
export function clearKeyNoticeWithReadBack(cleared: ListMessage, readBack?: KeyReadBack): ListMessage {
    if (!readBack || readBack.ok) return cleared
    const why = readBack.reason ? `（${readBack.reason}）` : ''
    return {
        tone: 'danger',
        text: `${cleared.text}；但 Key 状态回读失败${why}，页面上的 Key 状态可能还是清除前的`,
    }
}

/** 券商两项：只登记「用哪家」与它的客户端数据目录，密钥位已从后端删掉，这里不留空壳。 */
const BROKER_NAME_KEY = 'BROKER_NAME'
const BROKER_BASE_URL_KEY = 'BROKER_BASE_URL'
const BROKER_KEYS = [BROKER_NAME_KEY, BROKER_BASE_URL_KEY]
const SMTP_KEYS = ['MAIL_HOST', 'MAIL_PORT', 'MAIL_SSL', 'MAIL_FROM', 'MAIL_USER', 'MAIL_PASS']
const SMS_KEYS = [
    'SMS_PROVIDER',
    'SMS_ACCESS_KEY_ID',
    'SMS_ACCESS_KEY_SECRET',
    'SMS_SIGN_NAME',
    'SMS_TEMPLATE_CODE',
    'SMS_TEMPLATE_ALERT',
]

export type ConfigDraft = Record<string, string>

/** 逐模型读数与后端同形，类型只在 services 里声明一份。 */
export type ModelProbeResult = AdminModelProbeItem

/** 逐模型读数的目标标签：后端少带这一项时按空数组渲染，不让整张测试块跟着白屏。 */
export function probeTargetLabels(item: Pick<ModelProbeResult, 'targets'>): string[] {
    return item.targets || []
}

/** 草稿转提交体：只提交真正改过的项，掩码占位与未改动项一律不发。 */
export function collectChanges(items: AdminConfigItem[], draft: ConfigDraft): ConfigDraft {
    const values: ConfigDraft = {}
    items.forEach((item) => {
        if (item.readonly) return
        const next = draft[item.key]
        if (next === undefined) return
        const text = String(next)
        if (item.secret) {
            if (!text || text === item.value) return
            values[item.key] = text
            return
        }
        if (text === String(item.value)) return
        values[item.key] = text
    })
    return values
}

/**
 * 换厂商要写回草稿的补丁：厂商与 Base URL 一次算完，不在事件里分两步写。
 * 切到预设厂商 → 厂商 + 该预设的 Base URL（不换就会把上一个自定义网关带进这次保存，
 * 被后端按「预设厂商的 Base URL 只读」判红，页面上却看不出值是从哪儿来的）；
 * 切到自定义厂商 → 还回记下的手填地址，没记下就显式清空：框里原来那份是上一个厂商的地址，
 * 留着等于把别人家的网关当成他的自定义地址；
 * 厂商没变 → 空补丁，重选同一个厂商不该动已经填好的地址。
 * ``currentId`` 传「预设表里真实存在的那个厂商 id」：配置缺值或 id 不在预设表里时传空串，
 * 判等只认真实存在的厂商值，不拿兜底值当依据说「没变」。
 */
export function providerSwitchPatch(
    next: ModelProviderPreset,
    currentId: string,
    remembered: RememberedBaseUrl,
): ConfigDraft {
    if (currentId && next.id === currentId) return {}
    if (!next.editableBaseUrl) return { TA_LLM_PROVIDER: next.id, TA_BASE_URL: next.baseUrl }
    return { TA_LLM_PROVIDER: next.id, TA_BASE_URL: remembered ?? '' }
}

/**
 * 换券商要写回草稿的补丁：券商与它的客户端数据目录一次算完，不在事件里分两步写。
 *
 * 后端在「券商」与「客户端数据目录」两项上各给了一个出厂值，两者说的是同一家券商（出厂那家）：
 * 选中它 → 带出它的出厂值；选中别的券商 → 清空，不留上一家的目录（留着等于把别人家客户端的
 * 路径当成他的）。目录的取值只认后端下发的 ``default``，这里不另抄一份枚举——那一格的出厂值
 * 就是空串（留空即按客户端默认目录），照抄一份目录名回来等于又把它变回落库值。
 *
 * ``currentBroker`` 是这次改动**之前**下拉框里的那一家：重选当前这家是无效操作，
 * 返回空补丁、不动已经填好的目录（否则运营只是点一下自己，目录就被出厂值顶掉）。
 * 判等只认传进来的当前值，这里不拿 ``default`` 去替换它：「当前」与「出厂」是两件事，
 * 什么时候该退回出厂值由调用方判断（见下）。
 * ``nextBroker`` 是空串（或只剩空白）时一样返回空补丁：那一格一个券商都没选中，
 * 不是一次切换。
 *
 * ``currentBroker`` 为空串只可能是调用方自己也拿不到任何一个界面上看得见的值。
 * 后端这两项目前都补了默认值（``admin/sysconfig.py`` 的 ``_values_from``：库值 / 环境变量拿不到时补
 * 声明的 ``default``），正常部署下调用方拿到的就是保存值；兜底对付的是「接口真给了空串」的形态
 * （老后端、部署错版、以后 ``default`` 变空）——那种形态下浏览器把下拉的第一项（出厂那家）画成
 * 「已选中」，运营点一下自己就等于选中了出厂那家，所以调用方先把当前值落到「下拉里显示的那一项」
 * （``BrokerCard.onBrokerDraft`` 的三级回落：草稿 → 服务端保存值 → 出厂券商），
 * 这里判等才有依据；当前值停在空串，这一下会被当成切换，把他填的目录按出厂值顶掉。
 */
export function brokerSwitchPatch(
    nextBroker: string,
    items: AdminConfigItem[],
    currentBroker: string,
): ConfigDraft {
    const broker = items.find((row) => row.key === BROKER_NAME_KEY)
    const baseUrl = items.find((row) => row.key === BROKER_BASE_URL_KEY)
    if (!broker || !baseUrl) return {}
    if (!nextBroker.trim()) return {}
    if (currentBroker && nextBroker === currentBroker) return {}
    const factory = String(broker.default ?? '')
    return { [BROKER_BASE_URL_KEY]: nextBroker === factory ? String(baseUrl.default ?? '') : '' }
}

/**
 * 运营在自定义厂商下手填的地址。null = 没有可还的地址（没填过，或填了又清空），
 * 与空串分两个意思：空串是「这个框现在确实是空的」，不是一个能还回去的地址。
 */
export type RememberedBaseUrl = string | null

/** 只剩空白的输入等于没填：两头空白去掉，空就是 null。 */
function usableBaseUrl(raw: string): RememberedBaseUrl {
    const text = raw.trim()
    return text ? text : null
}

/**
 * 挂载时的记忆初值：只有当前厂商可编辑，配置里那条地址才算运营手填的地址；
 * 预设厂商（含 baseUrl 为空的 anthropic / google）一律没有可还的地址，不给空串。
 * ``preset`` 为 null 是「这个厂商 id 不在预设表里」：没有预设可依，同样没有可还的地址。
 */
export function seedCustomBaseUrl(preset: ModelProviderPreset | null, configUrl: string): RememberedBaseUrl {
    return preset?.editableBaseUrl ? usableBaseUrl(configUrl) : null
}

/**
 * 模型组提交前的可写判定：Base URL 那一项的 readonly 是接口按下发那一刻的库值算的
 * （库里是 deepseek 时它不可写），运营刚切到「自定义 OpenAI 兼容」时它还停在旧锁定态，
 * 直接照它判可写会把刚填的地址从提交体里丢掉。这里按「将要保存的厂商」重判一次。
 */
export function writableModelItems(
    items: AdminConfigItem[],
    draft: ConfigDraft,
    presets?: ModelProviderPreset[],
): AdminConfigItem[] {
    const table = presets?.length ? presets : MODEL_PRESETS
    const preset = table.find((item) => item.id === String(draft.TA_LLM_PROVIDER ?? '')) || null
    if (!preset?.editableBaseUrl) return items
    return items.map((item) => (item.key === 'TA_BASE_URL' ? { ...item, readonly: false } : item))
}

/** 地址框的记忆更新：只有当前厂商可编辑才记；填成空等于没记住，不留空串当地址。 */
export function rememberCustomBaseUrl(
    editable: boolean,
    typed: string,
    remembered: RememberedBaseUrl,
): RememberedBaseUrl {
    return editable ? usableBaseUrl(typed) : remembered
}

/** 能改记忆的两种事件：运营在可编辑的地址框里打字，以及保存成功后库里的生效值回来了。 */
export type BaseUrlMemoryEvent =
    | { type: 'typed'; editable: boolean; value: string }
    | { type: 'read-back'; seed: RememberedBaseUrl }

/**
 * 记忆的唯一状态转移。只有两种事件会改它：
 * ① ``typed`` —— 运营在可编辑的地址框里打字（框在不可编辑时根本不响应，这就是「确认是运营手填」）；
 * ② ``read-back`` —— 保存成功后按库里生效值刷新（``seed`` 已按「当前厂商可编辑」判定过）。
 * 切换厂商、重选同一家、切分组都不产生事件：记忆不跟草稿走，预设地址就不会被记成他的手填地址。
 */
export function nextRememberedBaseUrl(previous: RememberedBaseUrl, event: BaseUrlMemoryEvent): RememberedBaseUrl {
    if (event.type === 'typed') return rememberCustomBaseUrl(event.editable, event.value, previous)
    return event.seed
}

/** 种子稿：全部项按当前值铺一份，密文项铺掩码（未编辑时不会提交）。 */
export function seedDraft(groups: AdminConfigGroup[]): ConfigDraft {
    const next: ConfigDraft = {}
    groups.forEach((group) => {
        group.items.forEach((item) => {
            next[item.key] = String(item.value ?? '')
        })
    })
    return next
}

/**
 * 只换掉某个分组里的某一项：清除密钥后的重载走这里，不重铺整张草稿。
 * 整页 load() 会用种子稿覆盖 draft，运营还没保存的厂商 / 地址 / 模型名会跟着一起被丢掉。
 */
export function withGroupItemReplaced(
    center: AdminConfigCenter,
    groupKey: string,
    item: AdminConfigItem,
): AdminConfigCenter {
    return {
        ...center,
        groups: center.groups.map((group) =>
            group.key === groupKey
                ? { ...group, items: group.items.map((row) => (row.key === item.key ? item : row)) }
                : group
        ),
    }
}

function downloadText(fileName: string, text: string) {
    if (typeof document === 'undefined') return
    const blob = new Blob([text], { type: 'application/json;charset=utf-8' })
    const url = URL.createObjectURL(blob)
    const anchor = document.createElement('a')
    anchor.href = url
    anchor.download = fileName
    anchor.click()
    URL.revokeObjectURL(url)
}

export function SwitchRow({
    item,
    on,
    onToggle,
    note,
}: {
    item: AdminConfigItem
    on: boolean
    onToggle: () => void
    note?: ReactNode
}) {
    const locked = item.readonly || item.unavailable
    return (
        <div className="panel-row">
            <div>
                <div className="panel-row-title">{item.label}</div>
                <div className="panel-row-desc">{item.description || item.key}</div>
            </div>
            <div className="row">
                <span className="tiny muted">
                    {locked ? '强制开启' : note || (item.pending ? '暂未生效' : '用户可关闭')}
                </span>
                <span
                    role="switch"
                    aria-checked={on}
                    aria-disabled={locked || undefined}
                    aria-label={`${item.label}开关`}
                    className={on ? 'switch on' : 'switch'}
                    onClick={locked ? undefined : onToggle}
                />
            </div>
        </div>
    )
}

/**
 * 有序链键：值是**有序**的 provider 名，第一条即主源（宏观链的旧两键由后端写回）。
 * 与 ``SESSION_WINDOW_KEY`` 同一类写法：只在这几个键上换控件，别的文本项照旧走文本框。
 */
export const CHAIN_KEYS: string[] = [
    'FUSION_LONGHUBANG_CHAIN',
    'FUSION_MACRO_CHAIN',
    // 全项目唯一取数链：不在白名单里时会在运营端铺成标签云，而不是有序 chip + 下拉。
    'FUSION_DATA_CHAIN',
]

/** 宏观旧的「主源 / 降级源链」两键：保留在接口里做存量兼容，界面上由上面那条有序链代替。 */
export const MACRO_LEGACY_KEYS: string[] = ['FUSION_MACRO_PRIMARY', 'FUSION_MACRO_FALLBACKS']

/** 龙虎榜旧的「主源 / 降级源链」两键：与宏观同口径，也不再作为独立可编辑项上屏。 */
export const LONGHUBANG_LEGACY_KEYS: string[] = ['FUSION_LONGHUBANG_PRIMARY', 'FUSION_LONGHUBANG_FALLBACKS']

/** 只保留在接口里、不上屏的链键：旧后端仍可能下发它们，界面统一挡掉。 */
export const HIDDEN_LEGACY_CHAIN_KEYS: string[] = [...MACRO_LEGACY_KEYS, ...LONGHUBANG_LEGACY_KEYS]

/**
 * 库里的串 → 有序名字数组：空白段丢掉，顺序原样保留（顺序就是生效顺序）。
 *
 * 同名只留第一次出现的那行：运行期读链的 ``split_names`` 本来就去重（同一个 provider 排两遍
 * 不会跑两遍），页面按库值原样铺两行等于向运营谎报生效链；旧文本框存过的 ``"a,a"`` 也在这里
 * 收成一行，运营照着这一行删掉多余的 provider 就与运行期一致。
 */
export function parseChainNames(value: string): string[] {
    const names: string[] = []
    for (const raw of String(value ?? '').split(',')) {
        const name = raw.trim()
        if (name && !names.includes(name)) names.push(name)
    }
    return names
}

/** 有序名字 → 库里的串：英文逗号，不排序、不去重。空数组给空串，即「出厂默认链」。 */
export function formatChainNames(names: string[]): string {
    return names.join(',')
}

/** 上下挪一位；到边界原样返回，不做环回。 */
export function moveChainName(names: string[], index: number, delta: number): string[] {
    const to = index + delta
    if (index < 0 || index >= names.length || to < 0 || to >= names.length) return names
    const next = [...names]
    const [moved] = next.splice(index, 1)
    next.splice(to, 0, moved)
    return next
}

export function removeChainName(names: string[], index: number): string[] {
    return names.filter((_, at) => at !== index)
}

/** 追加到链尾：同一个 provider 已经在链上就不重复加（跑两遍同一个源没有意义）。 */
export function appendChainName(names: string[], name: string): string[] {
    const trimmed = String(name ?? '').trim()
    if (!trimmed || names.includes(trimmed)) return names
    return [...names, trimmed]
}

/**
 * 数据供应商链的有序多选：已选区是一排 chip（右侧 × 删一项），待选区是一个只列未选项的下拉，
 * 选中即追加到链尾。候选只能从后端下发的 ``options`` 里选，不能手填 —— 填错一个 provider 名，
 * 后端只会静默降级、不报错，这正是要消灭的行为。
 *
 * 空选择合法：空串表示「按出厂默认链取数」（裁定第 17 行），所以这里不要求至少选一项。
 * 组件是纯受控的：chip 每次由 ``value`` 现算，不另存一份会与父级跑偏的状态；下拉恒显占位项，
 * 选完就复位，控件里不会留下上一次的选择。
 */
export function ChainSelectField({
    item,
    value,
    disabled,
    onChange,
}: {
    item: AdminConfigItem
    value: string
    disabled: boolean
    onChange: (value: string) => void
}) {
    const names = parseChainNames(value)
    // 后端 public_item 恒下发 options 数组；旧后端 / 半截响应里没有时按「没有候选」处理，
    // 不让整页配置跟着一个缺字段白屏
    const candidates = item.options || []
    // 候选只来自后端 options：页面里不写死任何 provider 名，后端注册表变了这里跟着变。
    // 一张 Map 认名字（中文名 + 在不在候选里），一个 Set 认「已经选过」，逐行查表不再每行扫全表
    const labelByValue = new Map(candidates.map((option) => [option.value, option.label]))
    const picked = new Set(names)
    const labelOf = (name: string): string => labelByValue.get(name) ?? name
    const remaining = candidates.filter((option) => !picked.has(option.value))
    const apply = (next: string[]) => onChange(formatChainNames(next))
    // 下拉选中即追加到链尾；占位项（空串）不触发任何写入
    const pick = (name: string) => {
        if (name) apply(appendChainName(names, name))
    }
    const isMacro = item.key === 'FUSION_MACRO_CHAIN'
    const isGlobal = item.key === 'FUSION_DATA_CHAIN'
    const emptyHint = isGlobal ? '留空 = 出厂优先序' : isMacro ? '留空 = 空链' : '留空 = 出厂默认链'
    const orderHint = isGlobal
        ? '选中顺序即生效顺序 · 第一项最高优先'
        : '选中顺序即生效顺序 · 第一项为主源'
    const note = isGlobal
        ? '全项目共用这一条链：各字段只取自己支持的源，按选中顺序尝试；不支持的源自动跳过并记入降级记录。'
        : isMacro
            ? '选中顺序即生效顺序，第一个为主源；保存时同步写回「主源」与「降级源链」两个旧键。'
            : '选中顺序即生效顺序，第一个为主源；保存时同步写回「主源」与「降级源链」两个旧键，界面不再单独展示它们。'
    return (
        <div className="stack">
            <div className="row-between">
                <span className="tiny muted">{orderHint}</span>
                <span className="tiny muted">{emptyHint}</span>
            </div>
            {/* 旧两键已从界面退场：这里只说明「写了链会同步写回旧键」，
                运营才不会以为库里还留着两套互相打架的写法。 */}
            <p className="tiny muted">{note}</p>
            {names.length ? (
                <div className="chain-chips">
                    {names.map((name, index) => (
                        // chip 的 key 用名字：名字在本组件里唯一（parseChainNames 去重）
                        <span key={name} className="chain-chip">
                            <span>{labelOf(name)}</span>
                            {/* 不在候选里的名字（注册表删过 provider，或旧文本框存下的脏值）要给信号：
                                照原样铺一个 chip 不说一句，运营看不出这一项后端会拒收 */}
                            {labelByValue.has(name) ? null : <span className="badge badge-amber">不在候选里</span>}
                            <button
                                className="chain-chip-x"
                                type="button"
                                aria-label={`移除第 ${index + 1} 项 ${name}`}
                                disabled={disabled}
                                onClick={() => apply(removeChainName(names, index))}
                            >
                                ×
                            </button>
                        </span>
                    ))}
                </div>
            ) : null}
            {/* 待选只有下拉一条路：只列未选项，选中即追加，onChange 后控件回到占位项。
                原生 select 不可键入，天然满足「只读下拉」。 */}
            <div className="row">
                <select className="select" value="" aria-label="选择数据供应商…" disabled={disabled || !remaining.length} onChange={(event) => pick(event.target.value)}>
                    <option value="" disabled>{names.length ? '选择数据供应商…' : `选择数据供应商…（${emptyHint}）`}</option>
                    {remaining.map((option) => (
                        <option key={option.value} value={option.value}>{option.label}</option>
                    ))}
                </select>
                {candidates.length && !remaining.length ? (
                    <span className="tiny muted">候选已全部在链上</span>
                ) : null}
                {candidates.length ? null : <span className="tiny muted">后端未下发候选供应商</span>}
                {names.length ? (
                    <button
                        className="btn btn-ghost btn-sm"
                        type="button"
                        aria-label={isMacro ? '清空' : isGlobal ? '清空（回到出厂优先序）' : '清空（回到出厂默认链）'}
                        disabled={disabled}
                        onClick={() => apply([])}
                    >
                        {isMacro ? '清空' : isGlobal ? '清空（回到出厂优先序）' : '清空（回到出厂默认链）'}
                    </button>
                ) : null}
            </div>
            {names.length ? null : (
                <p className="tiny muted">
                    {isGlobal
                        ? '未选择供应商：留空时按出厂优先序取数'
                        : isMacro
                            ? '未选择数据源：留空表示宏观链一级都不跑'
                            : '未选择供应商：留空时按出厂默认链取数（旧的主源 / 降级源链仍参与装配）'}
                </p>
            )}
            <p className="tiny muted mt-8">
                将写入 <span className="mono">{formatChainNames(names) || '（空）'}</span>
            </p>
        </div>
    )
}

/**
 * 多选枚举（如「启用通道」）：值仍是逗号串（与存量格式一致），勾选项就是串里的名字。
 *
 * 候选只来自后端 ``options``：页面点不出名字之外的值，写侧的 ``_normalize_multiselect``
 * 再拒一次，两侧都不会把不认识的通道名存进库 —— 那正是「存进去、显示生效、运行期静默丢掉」的老坑。
 * 空选择合法：即所有通道都不开放，由各 ``*_ENABLED`` 开关与这个集合共同决定。
 */
export function MultiSelectField({
    item,
    value,
    disabled,
    onChange,
}: {
    item: AdminConfigItem
    value: string
    disabled: boolean
    onChange: (value: string) => void
}) {
    // 与链键同一种取值口径（逗号串 → 去重有序名单），直接复用同一次解析
    const picked = parseChainNames(value)
    const candidates = item.options || []
    const toggle = (name: string) => {
        const next = picked.includes(name) ? picked.filter((each) => each !== name) : [...picked, name]
        onChange(next.join(','))
    }
    return (
        <div className="seg">
            {candidates.length ? (
                candidates.map((option) => {
                    const on = picked.includes(option.value)
                    return (
                        <button
                            key={option.value}
                            type="button"
                            className={on ? 'tag active' : 'tag'}
                            aria-pressed={on}
                            aria-label={`${on ? '取消' : '选择'}通道 ${option.label}`}
                            disabled={disabled}
                            onClick={() => toggle(option.value)}
                        >
                            {option.label}
                        </button>
                    )
                })
            ) : (
                <span className="tiny muted">后端未下发候选</span>
            )}
        </div>
    )
}

export function ConfigField({
    item,
    draft,
    editing,
    onDraft,
    onEdit,
    onReveal,
    revealable,
    onValidity,
    resetSeq = 0,
}: {
    item: AdminConfigItem
    draft: ConfigDraft
    editing: boolean
    onDraft: (key: string, value: string) => void
    onEdit: (key: string, editing: boolean) => void
    onReveal: (item: AdminConfigItem) => void
    revealable: boolean
    /** 字段自己判出的合法性（键 + 是否通过）：页面拿它禁用保存按钮，非法草稿就不会静默丢掉。 */
    onValidity?: (key: string, valid: boolean) => void
    /** 重置序号：加一即让时段组件重开实例，把残留的非法行一起清掉。 */
    resetSeq?: number
}) {
    const value = draft[item.key] ?? String(item.value ?? '')
    const numeric = item.type === 'integer' || item.type === 'number'
    const shared = {
        className: numeric ? 'input num' : 'input mono',
        placeholder: item.unavailable ? '未接入' : item.description || item.key,
        disabled: item.readonly || item.unavailable,
        onChange: (event: { target: { value: string } }) => onDraft(item.key, event.target.value),
    }
    // 只有运行模式这一项换成中文显示：其它下拉（加密方式、服务商等）的值本身就是显示串
    const modeLabels = item.key === TRADE_MODE_KEY ? TRADE_MODE_LABELS : null
    const input = item.secret ? (
        editing ? (
            <input {...shared} type="password" value={value === item.value ? '' : value} placeholder="粘贴新的凭据值" />
        ) : (
            <input className="input mono" type="password" value={String(item.value ?? '')} readOnly placeholder="••••••••" />
        )
    ) : !item.secret && item.type === 'text' && item.key === SESSION_WINDOW_KEY ? (
        // 时间选择器只挂在「非密文的文本项」上：这一项被声明成 secret 或 select，就走它自己的控件，
        // 两个分支互斥，不会出现密码框里塞一个时段选择器这种组合。
        // key 跟着重置序号走：重置把草稿铺回库值时重开一个实例，残留的非法行不留在界面上。
        <SessionWindowField
            key={`${item.key}:${resetSeq}`}
            value={value}
            disabled={item.readonly || item.unavailable}
            onChange={(next) => onDraft(item.key, next)}
            onValidityChange={onValidity ? (valid) => onValidity(item.key, valid) : undefined}
        />
    ) : !item.secret && CHAIN_KEYS.includes(item.key) ? (
        // 链键挂有序多选：候选只来自后端 options，运营不能手填 provider 名
        // （填错名字后端只静默降级、不报错，这正是要消灭的行为）。空选择合法，代表出厂默认链。
        // 不要求 type 为 text：龙虎榜降级链与宏观链声明成 multiselect，仍走这一套有序控件。
        <ChainSelectField
            item={item}
            value={value}
            disabled={item.readonly || item.unavailable}
            onChange={(next) => onDraft(item.key, next)}
        />
    ) : item.type === 'multiselect' ? (
        // 多选枚举（如「启用通道」）：候选只来自后端 options，值仍是逗号串
        <MultiSelectField
            item={item}
            value={value}
            disabled={item.readonly || item.unavailable}
            onChange={(next) => onDraft(item.key, next)}
        />
    ) : item.type === 'select' ? (
        <select className="select" value={value} disabled={item.readonly || item.unavailable}
            onChange={(event) => onDraft(item.key, event.target.value)}>
            {item.options.map((option) => (
                <option key={option.value} value={option.value}>
                    {modeLabels?.[option.value] ?? option.label}
                </option>
            ))}
        </select>
    ) : numeric ? (
        <input
            {...shared}
            type="number"
            min={item.min ?? undefined}
            max={item.max ?? undefined}
            value={value}
            step={item.type === 'integer' ? 1 : 'any'}
        />
    ) : (
        <input {...shared} type="text" value={value} />
    )

    return (
        <div>
            <label className="field-label">
                {item.label}
                {item.pending ? <span className="badge badge-amber ml-8">暂未生效</span> : null}
                {item.unavailable ? <span className="badge badge-slate ml-8">未接入</span> : null}
            </label>
            {item.secret ? (
                <div className="input-row">
                    {input}
                    {revealable ? (
                        <button className="btn btn-ghost btn-sm" type="button" onClick={() => onReveal(item)}>
                            查看明文
                        </button>
                    ) : null}
                    <button
                        className="btn btn-secondary btn-sm"
                        type="button"
                        disabled={item.readonly || item.unavailable}
                        onClick={() => onEdit(item.key, !editing)}
                    >
                        {editing ? '取消' : '修改'}
                    </button>
                </div>
            ) : (
                input
            )}
            {item.type !== 'select' && item.type !== 'integer' && !item.secret ? null : null}
            {item.description ? <p className="tiny muted mt-8">{item.description}</p> : null}
            {/* 不可配置项的灰显理由：只给标记与理由齐全的行加一句，缺理由不留空行。 */}
            {item.unavailable && item.unavailable_reason ? (
                <p className="tiny muted mt-8">{item.unavailable_reason}</p>
            ) : null}
        </div>
    )
}

function FieldGrid({
    items,
    draft,
    editing,
    onDraft,
    onEdit,
    onReveal,
    revealable,
    onValidity,
    resetSeq,
}: {
    items: AdminConfigItem[]
    draft: ConfigDraft
    editing: Record<string, boolean>
    onDraft: (key: string, value: string) => void
    onEdit: (key: string, editing: boolean) => void
    onReveal: (item: AdminConfigItem) => void
    revealable: boolean
    onValidity?: (key: string, valid: boolean) => void
    resetSeq?: number
}) {
    if (!items.length) return null
    return (
        <div className="grid-2">
            {items.map((item) => (
                <ConfigField
                    key={item.key}
                    item={item}
                    draft={draft}
                    editing={Boolean(editing[item.key])}
                    onDraft={onDraft}
                    onEdit={onEdit}
                    onReveal={onReveal}
                    revealable={revealable}
                    onValidity={onValidity}
                    resetSeq={resetSeq}
                />
            ))}
        </div>
    )
}


/** 运营端「模型接入」卡：字段顺序与栅格照用户端 Settings.tsx 的同名卡，不自造样式。 */
export function ModelAccessCard({
    group,
    draft,
    onDraft,
    onReload,
    presets,
}: {
    group: AdminConfigGroup
    draft: ConfigDraft
    onDraft: (key: string, value: string) => void
    /** 清除密钥后的定点重载：只刷「模型 Key」这一项，不重铺整张草稿；返回 ok=false 表示回读没成功。 */
    onReload?: () => Promise<KeyReadBack | undefined> | KeyReadBack | undefined
    /** 厂商预设：优先用配置接口下发的（后端是唯一真源），没带才回落到常量。 */
    presets?: ModelProviderPreset[]
}) {
    const items = Object.fromEntries(group.items.map((item) => [item.key, item]))
    const table = presets?.length ? presets : MODEL_PRESETS
    // 配置里没有厂商值就是空串，不兜底成预设表的第一项：兜底会把页面显示成一家运营没选过的厂商
    const providerId = String(draft.TA_LLM_PROVIDER ?? items.TA_LLM_PROVIDER?.value ?? '')
    // 配置里的厂商 id 在预设表里找不到时按 null 处理：渲染时按原值只读显示，
    // 不静默回落到 table[0]（那会把页面显示成另一家厂商，运营看不出降级发生过）
    const matched = table.find((item) => item.id === providerId) || null
    const baseUrlEditable = Boolean(matched?.editableBaseUrl)
    const rawBaseUrl = String(draft.TA_BASE_URL ?? items.TA_BASE_URL?.value ?? '')
    // 库里那条地址被判成「未配置」的原因（后端原文）：只有真的有问题才有值，合法地址与预设厂商都是 null
    const baseUrlProblem = String(items.TA_BASE_URL?.base_url_problem ?? '').trim()
    const baseUrl = matched && !matched.editableBaseUrl ? matched.baseUrl : rawBaseUrl
    const keySaved = Boolean(items[MODEL_KEY_FIELD]?.configured)
    const keyValue = String(draft[MODEL_KEY_FIELD] ?? '')
    const keyInput = keyValue === MODEL_MASK ? '' : keyValue
    // 刚输入、还没保存的新 Key：此时清除会用空串覆盖后端，把这份输入无声丢掉，所以按钮先禁用
    const keyPending = keyInput.trim().length > 0
    // 自定义厂商下运营手填的地址：切到预设厂商再切回来时还给他，不把预设地址当成他的网关。
    // 库里的生效值（厂商 + 地址）：保存成功会重读分组，这两个值随之变成库里的新值。
    const savedPreset = table.find((item) => item.id === String(items.TA_LLM_PROVIDER?.value ?? '')) || null
    const savedSeed = seedCustomBaseUrl(savedPreset, String(items.TA_BASE_URL?.value ?? ''))
    // 记忆初值按挂载时那一项来；之后只有两种事件会改它（打字 / 保存后回读），不跟草稿走
    const [rememberedUrl, setRememberedUrl] = useState<RememberedBaseUrl>(() => seedCustomBaseUrl(matched, rawBaseUrl))
    useEffect(() => {
        setRememberedUrl((prev) => nextRememberedBaseUrl(prev, { type: 'read-back', seed: savedSeed }))
    }, [savedSeed])
    const [testing, setTesting] = useState(false)
    const [results, setResults] = useState<ModelProbeResult[]>([])
    const [probeError, setProbeError] = useState<string | null>(null)
    const [clearing, setClearing] = useState(false)
    const [notice, setNotice] = useState<ListMessage | null>(null)

    /** 表单当前值：未保存也测，Key 只在真的输入了才带上。 */
    const probeValues = () => {
        const values: ConfigDraft = {
            TA_LLM_PROVIDER: providerId,
            TA_LLM_QUICK: String(draft.TA_LLM_QUICK ?? ''),
            TA_LLM_DEEP: String(draft.TA_LLM_DEEP ?? ''),
        }
        if (baseUrlEditable) values.TA_BASE_URL = baseUrl
        if (keyInput.trim()) values[MODEL_KEY_FIELD] = keyInput.trim()
        return values
    }

    const runProbe = async () => {
        setTesting(true)
        setProbeError(null)
        setResults([])
        try {
            // 走统一请求层：401 会清掉旧令牌，错误原文按 detail 解析（对象也能取出 message）
            const body = await adminApi.testModelConfig(probeValues(), '你好')
            setResults((body.results || []) as ModelProbeResult[])
        } catch (err) {
            setProbeError(err instanceof Error ? err.message : '测试连接没有成功，请稍后重试')
        } finally {
            setTesting(false)
        }
    }

    const clearKey = async () => {
        setClearing(true)
        setNotice(null)
        try {
            const saved = await adminApi.saveConfigGroup(MODEL_GROUP_KEY, { [MODEL_KEY_FIELD]: '' })
            const outcome = keyClearOutcome(saved)
            // 后端把空密文当「保持原值」时不能报已清除：文案只认返回值
            if (outcome.cleared) onDraft(MODEL_KEY_FIELD, '')
            const cleared = clearKeyNotice(outcome)
            setNotice(cleared)
            // 回读是另一件事：写成功、读失败时下面这条会把话说全，不留「已保存」+ 旧状态的组合。
            // 回读失败只在卡片这一处上屏（onReload 返回结果，不自己写页面级 message）
            const readBack = await onReload?.()
            setNotice(clearKeyNoticeWithReadBack(cleared, readBack))
        } catch (err) {
            setNotice({ tone: 'danger', text: err instanceof Error ? err.message : '密钥清除失败，请稍后重试' })
        } finally {
            setClearing(false)
        }
    }

    return (
        <div className="card">
            <CardTitle icon="database" hint={keySaved ? `Key 已保存 · ${MODEL_MASK}` : 'Key 未保存'}>
                {group.label || '模型接入'}
            </CardTitle>
            <div className="grid-2 mt-16">
                <div>
                    <label className="field-label" htmlFor="admin-model-provider">
                        模型厂商
                    </label>
                    <select
                        id="admin-model-provider"
                        className="select"
                        value={providerId}
                        onChange={(event) => {
                            // 表里没有这个值就不动草稿：拿预设表第一项顶上等于替运营换了厂商
                            const next = table.find((item) => item.id === event.target.value)
                            if (!next) return
                            const patch = providerSwitchPatch(next, matched?.id ?? '', rememberedUrl)
                            Object.entries(patch).forEach(([key, value]) => onDraft(key, value))
                        }}
                    >
                        {matched ? null : (
                            <option value={providerId}>
                                {providerId ? `${providerId}（不在预设表里）` : UNCONFIGURED_PROVIDER}
                            </option>
                        )}
                        {table.map((item) => (
                            <option key={item.id} value={item.id}>
                                {item.label}
                            </option>
                        ))}
                    </select>
                    {matched ? null : (
                        <p className="modal-warn mt-8">
                            {providerId
                                ? `配置里的厂商「${providerId}」不在预设表里：页面按原值只读显示，不替你换成别的厂商。核对后端下发的预设后重新选择厂商。`
                                : '配置里没有「模型厂商」这一项：页面按未配置只读显示，不替你选一家预设。选好厂商再保存即可写入。'}
                        </p>
                    )}
                </div>
                <div>
                    <span className="field-label">接入协议</span>
                    <div className="input row row-tight">
                        <span className="muted">{matched ? matched.protocol : unknownProviderText(providerId)}</span>
                    </div>
                </div>
                <div className="card-span">
                    <label className="field-label" htmlFor="admin-model-base-url">
                        Base URL
                    </label>
                    <input
                        id="admin-model-base-url"
                        className="input mono"
                        type="text"
                        value={baseUrl}
                        disabled={!baseUrlEditable}
                        placeholder="https://your-openai-compatible-endpoint/v1"
                        onChange={(event) => {
                            onDraft('TA_BASE_URL', event.target.value)
                            // 框在不可编辑时不响应，能走到这里就是「运营手填」的那一次
                            setRememberedUrl((prev) =>
                                nextRememberedBaseUrl(prev, { type: 'typed', editable: baseUrlEditable, value: event.target.value })
                            )
                        }}
                    />
                    {/* 说的是库里存着的那条地址，不是输入框里的草稿：只贴后端原文，合法地址时整段不出 */}
                    {baseUrlProblem ? <p className="modal-warn mt-8">{baseUrlProblem}</p> : null}
                    <p className="tiny muted mt-8">
                        {baseUrlEditable
                            ? '自定义 OpenAI 兼容服务需要自行填写 Base URL，必须是 http(s):// 合法地址。'
                            : '该厂商的 Base URL 由预设提供且只读。'}
                    </p>
                </div>
                <div>
                    <label className="field-label" htmlFor="admin-model-quick">
                        常规模型 · 轻量任务
                    </label>
                    <input
                        id="admin-model-quick"
                        className="input mono"
                        type="text"
                        value={String(draft.TA_LLM_QUICK ?? '')}
                        placeholder="例如：gpt-4.1-mini / deepseek-chat / moonshot-v1-8k"
                        onChange={(event) => onDraft('TA_LLM_QUICK', event.target.value)}
                    />
                </div>
                <div>
                    <label className="field-label" htmlFor="admin-model-deep">
                        推理模型 · 复杂任务
                    </label>
                    <input
                        id="admin-model-deep"
                        className="input mono"
                        type="text"
                        value={String(draft.TA_LLM_DEEP ?? '')}
                        placeholder="例如：gpt-4.1 / deepseek-reasoner / kimi-k2-0905-preview"
                        onChange={(event) => onDraft('TA_LLM_DEEP', event.target.value)}
                    />
                </div>
                <div className="card-span">
                    <label className="field-label" htmlFor="admin-model-key">
                        模型 Key
                    </label>
                    <div className="input-row">
                        <input
                            id="admin-model-key"
                            className="input mono"
                            type="password"
                            value={keyInput}
                            placeholder={keySaved ? '已保存，留空则保持不变' : '输入平台兜底模型 API Key'}
                            onChange={(event) => onDraft(MODEL_KEY_FIELD, event.target.value)}
                        />
                        <button
                            className="btn btn-ghost btn-sm"
                            type="button"
                            disabled={!keySaved || clearing || keyPending}
                            onClick={() => void clearKey()}
                        >
                            清除密钥
                        </button>
                    </div>
                    {keyPending ? (
                        <p className="tiny muted mt-8">
                            框里有一个刚输入但没保存的新 Key：清除会把它一起丢掉，先保存或把输入框清空再清除。
                        </p>
                    ) : null}
                    <p className="tiny muted mt-8">
                        系统兜底 Key 以密文入库、只显示掩码；用户自己的 Key 优先级更高。
                    </p>
                </div>
                <div className="card card-soft card-span card-pad">
                    <div className="row-between">
                        <div>
                            <div className="small strong">连通性测试</div>
                            <p className="tiny muted note-snug">
                                用当前表单配置各发一条测试消息，不会保存设置。
                            </p>
                        </div>
                        <button
                            className="btn btn-secondary btn-sm"
                            type="button"
                            disabled={testing}
                            onClick={() => void runProbe()}
                        >
                            {testing ? '测试中...' : '测试连接'}
                        </button>
                    </div>
                    {probeError ? <div className="modal-warn">{probeError}</div> : null}
                    {results.length ? (
                        <div className="stack mt-12">
                            {results.map((item, index) => (
                                <div key={`${item.model}-${index}`} className="card card-soft card-pad-sm">
                                    <div className="row tiny muted row-tight">
                                        <span className="strong">{probeTargetLabels(item).join(' / ')}</span>
                                        <span className="mono">{item.model}</span>
                                        <span className="mono">HTTP {item.http_status ?? '连接错误'}</span>
                                    </div>
                                    {item.content ? (
                                        <pre className="small pre-wrap">
                                            {item.content}
                                        </pre>
                                    ) : null}
                                    {item.error ? (
                                        <p className="small note-gap">
                                            <span className="badge badge-rose">{item.error}</span>
                                        </p>
                                    ) : null}
                                </div>
                            ))}
                        </div>
                    ) : null}
                </div>
            </div>
            {notice ? <Notice tone={notice.tone}>{notice.text}</Notice> : null}
        </div>
    )
}

export type GroupCardProps = GroupFields & {
    group: AdminConfigGroup
    onToggle: (item: AdminConfigItem) => void
    /** 定点重载的返回值一路透传：ok=false = 回读没成功，卡片据此不再报「已刷新」。 */
    onReload?: () => Promise<KeyReadBack | undefined> | KeyReadBack | undefined
    presets?: ModelProviderPreset[]
    /** 数据源降级链右侧的三个业务参数：只有 data_chain 这张卡用得上。 */
    supplierParams?: SupplierParam[]
}

/**
 * 分组分发：模型组走模型接入卡，券商组走券商一张卡，通知组走五通道卡，其余走通用卡。
 * 形参按语义压成几行（不再一项一行）：分发器只转发，不在这里拆一屏字段。
 */
export function GroupCard({
    group, onToggle, presets, onReload, supplierParams,
    draft, editing, onDraft, onEdit, onReveal, revealable, onValidity, resetSeq, cardResetSeq,
}: GroupCardProps) {
    if (group.key === MODEL_GROUP_KEY) {
        return (
            <ModelAccessCard
                // key 跟着「用户点重置」走，不跟数据重读走：这张卡里手填过的地址、测试结果、
                // 提示语都不来自 props，读一次配置就重挂一次等于无故把它们清空（C-22 ②）。
                // 去掉 key 不行：重置要的正是「丢掉这一屏残留」，换成下面这个序号才不误伤。
                key={`${group.key}:${cardResetSeq ?? 0}`}
                group={group}
                draft={draft}
                onDraft={onDraft}
                onReload={onReload}
                presets={presets}
            />
        )
    }
    const fields = { draft, editing, onDraft, onEdit, onReveal, revealable, onValidity, resetSeq }
    if (group.key === 'broker') return <BrokerCard group={group} fields={fields} />
    if (group.key === 'notify') return <NotifyChannelsCard group={group} fields={fields} />
    if (group.key === 'data_chain') return <DataChainCard group={group} fields={fields} params={supplierParams || []} />
    return <PlainGroupCard group={group} fields={fields} onToggle={onToggle} />
}

/** group 里的通用字段：FieldGrid 要的那几项传一次，别再在每张卡上各拆一遍。 */
export type GroupFields = {
    draft: ConfigDraft
    editing: Record<string, boolean>
    onDraft: (key: string, value: string) => void
    onEdit: (key: string, editing: boolean) => void
    onReveal: (item: AdminConfigItem) => void
    revealable: boolean
    /** 字段自己判出的合法性：可选，缺省时页面就按「没有这一路读数」处理 */
    onValidity?: (key: string, valid: boolean) => void
    /** 重置序号：加一即重建带内部草稿的字段（数据重读与用户点重置都推进它） */
    resetSeq?: number
    /** 卡片重置序号：只有用户点重置才推进；缺省 0 表示这一路没有重置动作 */
    cardResetSeq?: number
}

/** 券商通道组：只有券商与客户端数据目录两项，字段按固定键序取；邮箱六项已并入通知分组的邮件通道。 */
export function BrokerCard({ group, fields }: { group: AdminConfigGroup; fields: GroupFields }) {
    const pick = (keys: string[]) => group.items.filter((item) => keys.includes(item.key))
    // 券商那一张卡的下拉要联动目录框：换券商时把该券商的目录补进同一份草稿，两个框不各说各话。
    // 改动前的券商值在这里先取：草稿已经写进本次选中值之后，就分不清「换了一家」与「重选自己」了。
    const onBrokerDraft = (key: string, value: string) => {
        if (key !== BROKER_NAME_KEY) {
            fields.onDraft(key, value)
            return
        }
        // 当前值要跟下拉里「看得见的那一项」一致，三级回落：草稿 → 服务端保存值 → 出厂券商。
        // 现在的后端两项都补了默认值（``admin/sysconfig.py`` 的 ``_values_from``：库值 / 环境变量
        // 拿不到时补声明的 ``default``），第二级一般就非空；第三级兜的是「接口真给了空串」的形态
        // （老后端、部署错版、以后 default 变空）。那种形态下下拉仍把第一项（出厂那家）画成已选中，
        // 当前值不退回出厂值，守卫拿到空串就判不出「重选自己」，运营点一下自己会被当成切换，
        // 已经填好的目录按出厂值（空串）顶掉。
        const brokerItem = group.items.find((item) => item.key === BROKER_NAME_KEY)
        const saved = String(brokerItem?.value ?? '')
        const factory = String(brokerItem?.default ?? '')
        const current = String(fields.draft[BROKER_NAME_KEY] ?? '') || saved || factory
        fields.onDraft(key, value)
        Object.entries(brokerSwitchPatch(value, group.items, current)).forEach(([patchKey, patchValue]) =>
            fields.onDraft(patchKey, patchValue)
        )
    }
    return (
        <PanelCard icon="key" title="券商通道" hint="实盘走哪家券商 · 客户端数据目录，留空按客户端默认目录">
            <FieldGrid items={pick(BROKER_KEYS)} {...fields} onDraft={onBrokerDraft} />
        </PanelCard>
    )
}

/**
 * 通知五通道：左栏逐路开关（单开互斥），右栏只画当前开启那一路的参数。
 *
 * ``FUSION_NOTIFY_CHANNELS`` 是旧版的多选名单，只留读兼容：本卡不渲染它，
 * 写入只看五个 ``*_ENABLED`` —— 打开一路就把另外四路在同一份草稿里写成关。
 */
const NOTIFY_CHANNEL_ROWS: Array<{ key: string; enableKey: string; fieldKeys: string[] }> = [
    { key: 'email', enableKey: 'FUSION_NOTIFY_EMAIL_ENABLED', fieldKeys: SMTP_KEYS },
    {
        key: 'wecom',
        enableKey: 'FUSION_NOTIFY_WECOM_ENABLED',
        fieldKeys: ['FUSION_NOTIFY_WECOM_WEBHOOK', 'FUSION_NOTIFY_TIMEOUT_SEC'],
    },
    {
        key: 'dingtalk',
        enableKey: 'FUSION_NOTIFY_DINGTALK_ENABLED',
        fieldKeys: ['FUSION_DINGTALK_WEBHOOK', 'FUSION_DINGTALK_KEYWORD', 'FUSION_NOTIFY_TIMEOUT_SEC'],
    },
    {
        key: 'feishu',
        enableKey: 'FUSION_NOTIFY_FEISHU_ENABLED',
        fieldKeys: ['FUSION_FEISHU_WEBHOOK', 'FUSION_NOTIFY_TIMEOUT_SEC'],
    },
    { key: 'sms', enableKey: 'FUSION_NOTIFY_SMS_ENABLED', fieldKeys: SMS_KEYS },
]

export function NotifyChannelsCard({ group, fields }: { group: AdminConfigGroup; fields: GroupFields }) {
    const byKey = new Map(group.items.map((item) => [item.key, item]))
    const rows: Array<{ key: string; enableKey: string; fieldKeys: string[]; item: AdminConfigItem }> = []
    for (const row of NOTIFY_CHANNEL_ROWS) {
        const item = byKey.get(row.enableKey)
        if (item) rows.push({ ...row, item })
    }
    const isOn = (enableKey: string): boolean => {
        const item = byKey.get(enableKey)
        return Boolean(item) && String(fields.draft[enableKey] ?? item?.value ?? '') === 'true'
    }
    // 历史数据可能多路同时开着（旧版没有互斥）：右栏只认名单里第一路，多出来的几路由保存写成关。
    const active = rows.find((row) => isOn(row.enableKey)) ?? null
    /**
     * 点一下开关：打开一路就把其余四路在同一份草稿里写成关，保存时一次落库。
     * 关掉一路不自动打开别的，五路可以全关。
     */
    const toggleChannel = (enableKey: string) => {
        const next = !isOn(enableKey)
        fields.onDraft(enableKey, next ? 'true' : 'false')
        if (!next) return
        for (const row of rows) {
            if (row.enableKey !== enableKey) fields.onDraft(row.enableKey, 'false')
        }
    }
    // 右栏只画当前开启那一路的参数：``active`` 由 ``isOn`` 选出，邮件开关一关这一路就不再是 active，
    // 邮件六项（``SMTP_KEYS``）随之整块不渲染——参数输入框严格跟随「邮件推送」开关。
    const params = active
        ? active.fieldKeys
              .map((key) => byKey.get(key))
              .filter((item): item is AdminConfigItem => Boolean(item))
        : []
    return (
        <PanelCard icon="bell" title={group.label} hint={group.hint}>
            <div className="grid-2 mt-8">
                <div>
                    {rows.map((row) => (
                        <SwitchRow
                            key={row.enableKey}
                            item={row.item}
                            on={isOn(row.enableKey)}
                            onToggle={() => toggleChannel(row.enableKey)}
                            note="该通道是否上线"
                        />
                    ))}
                </div>
                <div className="card card-soft card-pad">
                    <div className="small strong">{active ? `${active.item.label}参数` : '通道参数'}</div>
                    {active ? null : (
                        <p className="tiny muted mt-8">五路都未开启；打开左侧任意一路后，这里只显示该通道的参数。</p>
                    )}
                    <FieldGrid items={params} {...fields} />
                </div>
            </div>
            <p className="tiny muted mt-12">凭据类字段一律掩码显示，查看或修改明文都会写入审计。</p>
        </PanelCard>
    )
}

/** 开关行右上角那句说明：功能开关组的开关由运营层总闸控制，其余组走同一句兜底文案。 */
function switchRowNote(group: AdminConfigGroup, item: AdminConfigItem): string | undefined {
    if (group.kind === 'switches') return undefined
    if (item.pending) return '暂未生效'
    return '运营层控制'
}

/** 其余分组：开关行在前、普通字段在后，标题与提示照后端下发。 */
export function PlainGroupCard({
    group,
    fields,
    onToggle,
}: {
    group: AdminConfigGroup
    fields: GroupFields
    onToggle: (item: AdminConfigItem) => void
}) {
    // 宏观与龙虎榜的旧主源 / 降级链两键仍是接口的一部分（旧调用点与存量兼容），
    // 但界面只留一条有序链。
    const visible = group.items.filter((item) => !HIDDEN_LEGACY_CHAIN_KEYS.includes(item.key))
    const switches = visible.filter((item) => item.type === 'boolean')
    const rest = visible.filter((item) => item.type !== 'boolean')
    return (
        <PanelCard icon={group.kind === 'switches' ? 'gear' : 'database'} title={group.label} hint={group.hint}>
            {switches.length ? (
                <div className="mt-8">
                    {switches.map((item) => (
                        <SwitchRow
                            key={item.key}
                            item={item}
                            on={String(fields.draft[item.key] ?? item.value) === 'true'}
                            onToggle={() => onToggle(item)}
                            note={switchRowNote(group, item)}
                        />
                    ))}
                </div>
            ) : null}
            <FieldGrid items={rest} {...fields} />
            <p className="tiny muted mt-12">凭据类字段一律掩码显示，查看或修改明文都会写入审计。</p>
        </PanelCard>
    )
}

/** 数据源降级链右侧的业务参数：来自 longhubang / sector / macro 三个分组，保存单元仍是原分组。 */
export type SupplierParam = {
    item: AdminConfigItem
    groupLabel: string
}

/** 单个业务参数：左标签、中输入框、右上限说明，三者同一行，窄屏才换行。 */
function SupplierParamRow({ item, groupLabel, fields }: { item: AdminConfigItem; groupLabel: string; fields: GroupFields }) {
    const value = fields.draft[item.key] ?? String(item.value ?? '')
    const numeric = item.type === 'integer' || item.type === 'number'
    const disabled = item.readonly || item.unavailable
    const label = `${groupLabel} · ${item.label}`
    return (
        <label className="supplier-param-row">
            <span className="small">{label}</span>
            {numeric ? (
                <input
                    className="input num"
                    type="number"
                    min={item.min ?? undefined}
                    max={item.max ?? undefined}
                    step={item.type === 'integer' ? 1 : 'any'}
                    value={value}
                    disabled={disabled}
                    aria-label={label}
                    onChange={(event) => fields.onDraft(item.key, event.target.value)}
                />
            ) : (
                <input
                    className="input mono"
                    type="text"
                    value={value}
                    disabled={disabled}
                    aria-label={label}
                    onChange={(event) => fields.onDraft(item.key, event.target.value)}
                />
            )}
            <span className="tiny muted">{item.description || item.key}</span>
        </label>
    )
}

/**
 * 数据源降级链卡：左侧是全项目唯一的总链（chip + × + 下拉），右侧是三个业务参数。
 * 三个参数原本各占一张卡，这里只搬位置，保存仍按原分组提交，参数键一个都不新增。
 */
export function DataChainCard({
    group,
    fields,
    params,
}: {
    group: AdminConfigGroup
    fields: GroupFields
    params: SupplierParam[]
}) {
    const chain = group.items.find((item) => item.key === 'FUSION_DATA_CHAIN')
    return (
        <PanelCard icon="database" title={group.label} hint={group.hint}>
            <div className="supplier-chain-layout mt-8">
                <div className="min-w-0">
                    {chain ? (
                        <ConfigField
                            item={chain}
                            draft={fields.draft}
                            editing={Boolean(fields.editing[chain.key])}
                            onDraft={fields.onDraft}
                            onEdit={fields.onEdit}
                            onReveal={fields.onReveal}
                            revealable={fields.revealable}
                            onValidity={fields.onValidity}
                            resetSeq={fields.resetSeq}
                        />
                    ) : null}
                </div>
                <div className="supplier-param-list">
                    {params.map((param) => (
                        <SupplierParamRow
                            key={param.item.key}
                            item={param.item}
                            groupLabel={param.groupLabel}
                            fields={fields}
                        />
                    ))}
                </div>
            </div>
        </PanelCard>
    )
}

/** 内容区该显示哪一态：两处不读配置中心的分区先于错误态，其余分区的错误态优先于一切。 */
export type ConfigBodyKind = 'error' | 'operators' | 'channels' | 'group' | 'loading' | 'empty'

export function configBodyKind(state: {
    error: string | null
    showChannels: boolean
    /** 运营账号内容块同样不读配置中心：配置中心读失败不许把它一起打掉。 */
    showOperators?: boolean
    hasGroup: boolean
    /** 配置中心是否已经读回来（center !== null）：读回来了却没有分组，不能一直说「读取中」。 */
    loaded: boolean
}): ConfigBodyKind {
    // 运营账号是嵌入的内容块，数据自己取：配置中心读失败与它无关
    if (state.showOperators) return 'operators'
    // 财务参数分区不读配置中心：三块各自取数、各自报错，配置中心读失败不许把三块一起打掉
    if (state.showChannels) return 'channels'
    // 其余分区的内容都来自配置中心：读不到就是一条要上屏的错误
    if (state.error) return 'error'
    if (state.hasGroup) return 'group'
    return state.loaded ? 'empty' : 'loading'
}

/** 错误态没有可保存的内容：保存 / 重置入口一律不出，别在「读取失败」下面还挂着一排按钮。 */
export function showsConfigActions(kind: ConfigBodyKind): boolean {
    return kind !== 'error'
}

/**
 * 资金两块共用的权限点：主导航里那两项已删，这里是唯一出处，两块别各写一份。
 */
const FINANCE_PERMISSION = ['finance', 'approve']

/**
 * 会话读数的三态：`ready` 之外都不放行受限区块。
 * 单独建型是为了让「未知」与「没有权限」在类型上分得开，调用处不必再判 null。
 */
export type SessionState =
    | { state: 'loading' }
    | { state: 'ready'; me: AdminMe }
    | { state: 'error'; message: string }

/**
 * 财务参数分区的内容：按「支付渠道 → 佣金规则 → 套餐管理」平铺三块，顺序即业务口径。
 * 三块各自取数、各自报错：一块读失败只占自己那一块，另两块照常加载。
 * 支付渠道本身无壳；佣金规则与套餐管理取各页导出的无壳内容组件（默认导出仍带整页外壳，深链照旧）。
 * 权限逐块判定：资金两块要 finance + approve，套餐要 sys_config；无权限的块整块不渲染。
 * 形参是**已读回**的账号：权限点未知时由调用方挡在门外，这里不做「未知先放行」。
 */
export function FinancePanels({ me }: { me: AdminMe }) {
    const canFinance = canAccess(me, FINANCE_PERMISSION)
    const canPlans = canAccess(me, 'sys_config')
    // 一个权限点都没有时不摆一个空容器：空屏比一句「没有权限」更像坏掉了
    if (!canFinance && !canPlans) {
        return (
            <div className="card">
                <p className="admin-section-missing">当前账号没有财务参数分区的查看权限</p>
            </div>
        )
    }
    return (
        <div className="stack">
            {canFinance ? <AdminChannels /> : null}
            {canFinance ? <CommissionRulesContent /> : null}
            {canPlans ? <PlansContent /> : null}
        </div>
    )
}

/**
 * `initialSection`：深链入口（/admin/operators 的薄壳）指定进入时选中哪一项，缺省仍是系统参数。
 * 它只决定初值；本页内切分组不写 URL（点「运营账号」时地址保持不变）。
 */
export default function AdminSysConfig({ initialSection }: { initialSection?: string } = {}) {
    const [center, setCenter] = useState<AdminConfigCenter | null>(null)
    const [active, setActive] = useState<string>(initialSection || 'system')
    const [draft, setDraft] = useState<ConfigDraft>({})
    const [editing, setEditing] = useState<Record<string, boolean>>({})
    const [error, setError] = useState<string | null>(null)
    const [busy, setBusy] = useState<string | null>(null)
    const [message, setMessage] = useState<ListMessage | null>(null)
    const [revealed, setRevealed] = useState<{ label: string; key: string; value: string } | null>(null)
    const [revealError, setRevealError] = useState<string | null>(null)
    const [importOpen, setImportOpen] = useState(false)
    const [importText, setImportText] = useState('')
    const [importError, setImportError] = useState<string | null>(null)
    /** 字段自己判出的合法性：键 → 是否通过。只有报了 false 的键才会挡保存。 */
    const [fieldValidity, setFieldValidity] = useState<Record<string, boolean>>({})
    /**
     * 字段重置序号：加一让带内部草稿的字段重开实例，把界面上的残留非法行一起丢掉。
     * 数据重读（``load()``）也要推进它：只换 value 的话字段实例还活着，界面留着上一次的行。
     */
    const [resetSeq, setResetSeq] = useState(0)
    /**
     * 卡片重置序号：**只**由「用户点重置」推进，数据重读一律不动它。
     *
     * 与上面那个序号是两个用途，不共用一个数：模型接入卡里有几项不来自 props、
     * 明确设计为跨渲染存活的状态（手填过的地址、连通性测试结果、清除密钥的提示语），
     * 数据重读把它们清掉纯属误伤——运营导入一份配置，屏幕上刚测完的结果不该自己消失。
     */
    const [cardResetSeq, setCardResetSeq] = useState(0)

    /**
     * 当前会话账号：导航里「运营账号」按角色收显（Operators 后端六个端点全是 require_super_admin），
     * 财务参数三块按权限点收显。读回之前（loading）与读失败（error）一律不放行受限区块 ——
     * 权限点未知按「没有权限」处理，不许先放行再收回；读失败要上屏并可重试，不能停在一屏空白。
     */
    const [session, setSession] = useState<SessionState>({ state: 'loading' })
    /** 重试 = 序号加一：读账号只有 effect 这一条入口，重试不另起一条请求路径。 */
    const [sessionTry, setSessionTry] = useState(0)
    const me = session.state === 'ready' ? session.me : null
    const superAdmin = me?.role === 'super_admin'
    const retrySession = () => {
        setSession({ state: 'loading' })
        setSessionTry((prev) => prev + 1)
    }

    /** 固定双栏只属于系统配置页：用 body 类承载（整页布局不用 :has()），卸载时移除。 */
    useEffect(() => {
        // 用例在无 DOM 的 node 环境里跑（react-test-renderer 会执行 effect），这里跳过。
        if (typeof document === 'undefined') return
        document.body.classList.add('admin-config-fixed')
        return () => document.body.classList.remove('admin-config-fixed')
    }, [])

    useEffect(() => {
        if (!readAdminToken()) {
            // 没有令牌：这页马上会被 AdminConsole 带去登录，账号读数也别留着
            setSession({ state: 'loading' })
            return
        }
        let cancelled = false
        adminApi
            .me()
            .then((next) => {
                if (!cancelled) setSession({ state: 'ready', me: next })
            })
            .catch((err: unknown) => {
                if (cancelled) return
                setSession({
                    state: 'error',
                    message: err instanceof Error ? err.message : '账号权限读取失败，请稍后重试',
                })
            })
        return () => {
            cancelled = true
        }
    }, [sessionTry])

    const load = useCallback(async () => {
        setError(null)
        try {
            const body = await adminApi.configCenter()
            setCenter(body)
            setDraft(seedDraft(body.groups))
            setEditing({})
            // 读回来的是库值，草稿整份换了：字段上一轮报的合法性读数不再代表它（H1）。
            // 别指望字段马上再报一次 —— 上报只认 error，值没变时它不会再报，
            // 那条 false 就会把保存按钮一直钉在禁用态。
            setFieldValidity({})
            // 序号加一让带内部行状态的字段重开实例（M2）：只换 value 的话字段实例还活着，
            // 界面留着上一次的行，看不到刚导入 / 刚保存的库值。
            // 只推进字段那一个序号：卡片（模型接入卡）里的内部状态不跟着数据重读清空。
            setResetSeq((prev) => prev + 1)
        } catch (err) {
            setCenter(null)
            setError(err instanceof Error ? err.message : '配置读取失败，请稍后重试')
        }
    }, [])

    useEffect(() => {
        void load()
    }, [load])

    /**
     * 清除密钥后的定点重载：只把「模型 Key」这一项换成后端的新状态（configured / 掩码），
     * 不重铺整张草稿 —— 整页重载会用种子稿把还没保存的厂商 / 地址 / 模型名一起冲掉。
     * 回读失败不在这里上屏：结果交给调用方合成唯一那条告警，成功时也不会留下上一次的旧错误。
     */
    const reloadModelKey = useCallback(async (): Promise<KeyReadBack> => {
        try {
            const body = await adminApi.configGroup(MODEL_GROUP_KEY)
            const item = (body.group.items || []).find((row) => row.key === MODEL_KEY_FIELD)
            if (!item) {
                return { ok: false, reason: '回读没有带回「模型 Key」这一项' }
            }
            setCenter((prev) => (prev ? withGroupItemReplaced(prev, MODEL_GROUP_KEY, item) : prev))
            return { ok: true, reason: '' }
        } catch (err) {
            return { ok: false, reason: err instanceof Error ? err.message : '回读请求没有成功' }
        }
    }, [])

    const groups = center?.groups || []
    /**
     * 左侧只画顶层分区：后端下发的 section 决定有哪些分区，缺省时按静态目录兜底。
     * 接口没回来（center === null）时仍画全部分区，内容区显示错误态。
     * 角色没读回之前先收起那一项，读回是超管才出现（读失败同样收起）。
     */
    const nav = useMemo(() => {
        let sections: Array<{ key: string; label: string; icon: string }> = SECTION_NAV
        if (center) {
            const present = new Set(groups.map((group) => sectionOf(group)))
            const listed = SECTION_NAV.filter((section) => present.has(section.key))
            sections = listed.length ? listed : SECTION_NAV
        }
        return configNav(sections, superAdmin)
    }, [center, groups, superAdmin])
    const showChannels = active === CHANNELS_GROUP.key
    const showOperators = active === OPERATORS_GROUP.key
    const currentSection = showChannels || showOperators
        ? null
        : nav.find((section) => section.key === active && isConfigSection(section)) ||
          nav.find(isConfigSection) ||
          null
    /** 一个分区内的分组：保存单元仍是每个组自己（卡片下方仍按组保存）。 */
    const currentGroups = useMemo(() => {
        if (!currentSection) return []
        const ordered = orderedSectionGroups(groups, currentSection.key)
        // 数据供应商链只留一张「数据源降级链」卡：龙虎榜 / 板块轮动 / 宏观周期的业务参数
        // 由这张卡右侧统一渲染，三个分组不再各自成卡。
        return currentSection.key === 'suppliers'
            ? ordered.filter((group) => group.key === 'data_chain')
            : ordered
    }, [groups, currentSection])
    /** 三个业务参数照旧归各自分组保存，这里只把它们交给总链卡渲染。 */
    const supplierParams = useMemo(() => {
        if (!currentSection || currentSection.key !== 'suppliers') return []
        return orderedSectionGroups(groups, 'suppliers')
            .filter((group) => group.key !== 'data_chain')
            .flatMap((group) => group.items.map((item) => ({ item, groupLabel: group.label })))
    }, [groups, currentSection])
    const echoEnabled = Boolean(center?.echo_enabled)
    const bodyKind = configBodyKind({
        error,
        showChannels,
        showOperators,
        hasGroup: currentGroups.length > 0,
        loaded: center !== null,
    })

    const patchDraft = (key: string, value: string) => setDraft((prev) => ({ ...prev, [key]: value }))
    /**
     * 字段报上来的合法性：只记变化，同值直接返回上一份，免得每轮渲染都换一个新对象。
     * 身份稳定（deps 为空）也是必须的：字段的 useEffect 依赖它，每轮换新引用会让 effect 空转。
     */
    const markValidity = useCallback((key: string, valid: boolean) => {
        setFieldValidity((prev) => (prev[key] === valid ? prev : { ...prev, [key]: valid }))
    }, [])
    /** 有字段明确报「当前草稿不合法」：保存一律拦住，不许出现「点了保存却什么都没变」。 */
    const blocked = useMemo(
        () => Object.keys(fieldValidity).some((key) => fieldValidity[key] === false),
        [fieldValidity]
    )
    /**
     * 切导航分组：换分组等于把上一组的字段整片卸载，那些字段报上来的合法性读数只对它们那一份草稿成立。
     * 留着的后果是「一条 false 没人再改得回来」—— 字段已经卸载、不会再上报，保存按钮永久灰着。
     * 新分组的字段挂载时各自会报一次，读数不会缺；点当前分组不动（那个字段还在屏幕上，它的判定还算数）。
     */
    const switchSection = (key: string) => {
        // 屏幕上显示的是 currentSection（active 不在导航里时退到第一个分区）或运营账号块，比的是它，不是 active
        const shown = showOperators ? OPERATORS_GROUP.key : currentSection?.key
        if (key === shown) return
        setActive(key)
        setFieldValidity({})
    }
    const markEditing = (key: string, editingNow: boolean) =>
        setEditing((prev) => ({ ...prev, [key]: editingNow }))
    const toggle = (item: AdminConfigItem) =>
        patchDraft(item.key, String(draft[item.key] ?? item.value) === 'true' ? 'false' : 'true')

    const changes = useMemo(() => {
        const out: Array<{ key: string; values: ConfigDraft }> = []
        groups.forEach((group) => {
            // 模型组按「将要保存的厂商」重判可写：接口那份 readonly 描述的是读数那一刻
            const items =
                group.key === MODEL_GROUP_KEY ? writableModelItems(group.items, draft, center?.model_presets) : group.items
            const values = collectChanges(items, draft)
            if (Object.keys(values).length) out.push({ key: group.key, values })
        })
        return out
    }, [groups, draft, center])

    const save = useCallback(async () => {
        // 非法草稿进不了 draft，changes 里自然也没有它 —— 先看这一路，别让「没有需要保存的修改」把红字糊过去
        if (blocked) {
            setMessage({ tone: 'danger', text: SESSION_BLOCK_HINT })
            return
        }
        if (!changes.length) {
            setMessage({ tone: 'danger', text: '没有需要保存的修改' })
            return
        }
        setBusy('save')
        setMessage(null)
        let saved = 0
        try {
            for (const change of changes) {
                const result = await adminApi.saveConfigGroup(change.key, change.values)
                saved += result.saved
            }
            setMessage({ tone: 'info', text: `已保存 ${saved} 项，保存后 30 秒内下发到所有节点` })
            await load()
        } catch (err) {
            setMessage({ tone: 'danger', text: err instanceof Error ? err.message : '配置保存失败，请稍后重试' })
        } finally {
            setBusy(null)
        }
    }, [blocked, changes, load])

    const reset = () => {
        if (!center) return
        setDraft(seedDraft(center.groups))
        setEditing({})
        // 重置是「放弃这次改动」：序号加一让时段组件按库值重开实例，残留的非法行随之消失，
        // 同时把上一次报上来的不合法读数清掉，否则保存按钮会一直停在禁用态。
        // 卡片那个序号只在这里推进：用户点重置才是「把这一屏残留全部丢掉」，
        // 页面挂载与每次配置重读都不算（它们只换数据，不清运营手上的东西）。
        setResetSeq((prev) => prev + 1)
        setCardResetSeq((prev) => prev + 1)
        setFieldValidity({})
        setMessage({ tone: 'info', text: '已丢弃未保存的修改' })
    }

    const reveal = (item: AdminConfigItem) => {
        if (!echoEnabled) {
            setMessage({ tone: 'danger', text: '凭据回显未开启（FUSION_CREDENTIAL_ECHO=false），开启后才能查看明文' })
            return
        }
        setRevealError(null)
        setBusy(`reveal:${item.key}`)
        adminApi
            .revealConfig(item.key)
            .then((body) => setRevealed({ label: body.label, key: body.key, value: body.value }))
            .catch((err: unknown) => {
                setRevealed(null)
                setRevealError(err instanceof Error ? err.message : '凭据读取失败，请稍后重试')
            })
            .finally(() => setBusy(null))
    }

    const exportConfig = async () => {
        setBusy('export')
        setMessage(null)
        try {
            const body = await adminApi.exportConfig()
            downloadText(body.file_name, body.content)
            setMessage({
                tone: 'info',
                text: `已导出 ${body.keys} 项，排除 ${body.excluded_secrets} 个凭据项`,
            })
        } catch (err) {
            setMessage({ tone: 'danger', text: err instanceof Error ? err.message : '配置导出失败，请稍后重试' })
        } finally {
            setBusy(null)
        }
    }

    const submitImport = async () => {
        setImportError(null)
        if (!importText.trim()) {
            setImportError('请粘贴配置文件内容')
            return
        }
        setBusy('import')
        try {
            const body = await adminApi.importConfig(importText)
            setImportOpen(false)
            setImportText('')
            setMessage({
                tone: 'info',
                text: `已导入 ${body.saved} 项` + (body.ignored.length ? `，忽略 ${body.ignored.length} 个未知键` : ''),
            })
            await load()
        } catch (err) {
            setImportError(err instanceof Error ? err.message : '配置导入失败，请稍后重试')
        } finally {
            setBusy(null)
        }
    }

    const headActions: ReactNode = showsConfigActions(bodyKind) && !showChannels && !showOperators ? (
        <>
            <button className="btn btn-ghost btn-sm" type="button" disabled={busy === 'reset'} onClick={reset}>
                <Icon name="refresh" />
                重置
            </button>
            <button
                className="btn btn-primary"
                type="button"
                disabled={busy === 'save' || blocked}
                onClick={() => void save()}
            >
                <Icon name="check" />
                保存
            </button>
        </>
    ) : null

    const sectionCards = currentGroups.length ? (
        // 一个分区里可能有多个组；每个组仍是独立的卡片与独立的保存单元（PUT /config/{group}）。
        // key 跟着组 key 走：换分区必须是换实例，上一个分区里的探测结果 / 提示语不串到下一屏。
        <div className="stack">
            {currentGroups.map((group) => (
                <GroupCard
                    key={group.key}
                    group={group}
                    draft={draft}
                    editing={editing}
                    onDraft={patchDraft}
                    onEdit={markEditing}
                    onToggle={toggle}
                    onReveal={reveal}
                    onReload={reloadModelKey}
                    revealable={echoEnabled}
                    onValidity={markValidity}
                    resetSeq={resetSeq}
                    cardResetSeq={cardResetSeq}
                    presets={center?.model_presets}
                    supplierParams={supplierParams}
                />
            ))}
        </div>
    ) : null

    return (
        <AdminPage meta={PAGE} actions={headActions}>
            <div className="admin-settings mt-16">
                <div className="card">
                    <CardTitle icon="gear">配置分组</CardTitle>
                    <div className="admin-settings-nav">
                        {nav.map((item) => (
                            <div
                                key={item.key}
                                className={item.key === active ? 'admin-settings-item active' : 'admin-settings-item'}
                                onClick={() => switchSection(item.key)}
                            >
                                <Icon name={item.icon} />
                                {item.label}
                            </div>
                        ))}
                    </div>
                    <p className="tiny muted mt-12">凭据类字段一律掩码显示，查看或修改明文都会写入审计。</p>
                    <div className="row mt-12">
                        <button className="btn btn-ghost btn-sm" type="button" disabled={busy === 'export'} onClick={() => void exportConfig()}>
                            <Icon name="download" />
                            导出配置
                        </button>
                        <button className="btn btn-ghost btn-sm" type="button" onClick={() => setImportOpen(true)}>
                            <Icon name="upload" />
                            导入配置
                        </button>
                        {center ? <span className="tiny muted">最近更新 {stamp(center.updated_at)}</span> : null}
                    </div>
                </div>
                <div className="stack">
                    {bodyKind === 'operators' ? <OperatorsPanel /> : null}
                    {bodyKind === 'error' ? (
                        <div className="card">
                            <ErrorState message={error ?? ''} onRetry={() => void load()} />
                        </div>
                    ) : null}
                    {bodyKind === 'channels' ? (
                        session.state === 'ready' ? (
                            <>
                                {/* 配置分组读失败与这三块无关：不许拿错误态盖掉这一屏，
                                    但也不能把失败藏起来 —— 在顶上留一条带重试的告警 */}
                                {error ? (
                                    <Notice tone="danger">
                                        配置分组读取失败：{error}
                                        <button className="btn btn-secondary btn-sm mt-8" type="button" onClick={() => void load()}>
                                            <Icon name="refresh" />
                                            重试读取配置
                                        </button>
                                    </Notice>
                                ) : null}
                                <FinancePanels me={session.me} />
                            </>
                        ) : session.state === 'error' ? (
                            <div className="card">
                                <ErrorState message={session.message} onRetry={retrySession} />
                            </div>
                        ) : (
                            <div className="card">
                                <p className="admin-section-missing">正在读取账号权限…</p>
                            </div>
                        )
                    ) : bodyKind === 'group' ? (
                        sectionCards
                    ) : bodyKind === 'loading' || bodyKind === 'empty' ? (
                        // 只剩这两态：运营账号 / 财务参数 / 错误态都已在上面的分支里处理，
                        // 别再给运营账号块下面挂一张「正在读取配置…」（它不读配置中心）。
                        <div className="card">
                            <p className="admin-section-missing">
                                {bodyKind === 'empty' ? '后端没有下发可编辑的配置分组' : '正在读取配置…'}
                            </p>
                        </div>
                    ) : null}
                    {showsConfigActions(bodyKind) && !showChannels && !showOperators ? (
                        <div className="row mt-16">
                            <span className="tiny muted">保存后 30 秒内下发到所有节点。</span>
                            {blocked ? <span className="tiny modal-warn">{SESSION_BLOCK_HINT}</span> : null}
                        </div>
                    ) : null}
                </div>
            </div>
            {message ? <Notice tone={message.tone}>{message.text}</Notice> : null}
            <AdminModal
                show={revealed !== null}
                icon="eye"
                title={`凭据明文 · ${revealed?.label || ''}`}
                note="明文只在本次弹窗内展示，读取动作已写入操作审计。"
                onClose={() => setRevealed(null)}
                footer={
                    <button className="btn btn-ghost" type="button" onClick={() => setRevealed(null)}>
                        关闭
                    </button>
                }
            >
                <Kv label="配置键">
                    <span className="mono">{revealed?.key}</span>
                </Kv>
                <Kv label="明文">
                    <span className="mono">{revealed?.value}</span>
                </Kv>
            </AdminModal>
            <FormDialog
                meta={IMPORT_DIALOG}
                show={importOpen}
                busy={busy === 'import'}
                submitLabel="开始导入"
                onClose={() => setImportOpen(false)}
                onSubmit={() => void submitImport()}
            >
                <label className="field-label">配置文件内容</label>
                <textarea
                    className="textarea mono"
                    rows={10}
                    value={importText}
                    onChange={(event) => setImportText(event.target.value)}
                    placeholder='{"groups": {"datasource": {"FUSION_FETCH_TIMEOUT_SEC": 20}}}'
                />
                {importError ? <ErrorState message={importError} /> : null}
            </FormDialog>
            {revealError ? <Notice tone="danger">{revealError}</Notice> : null}
        </AdminPage>
    )
}
