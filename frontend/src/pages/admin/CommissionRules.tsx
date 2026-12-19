import { useCallback, useEffect, useMemo, useRef, useState } from 'react'

import { adminApi, type AdminCommissionRules, type AdminCommissionTier } from '@/services/adminApi'

import AdminConsole from './AdminConsole'
import { Icon } from './AdminNavIcons'
import { AdminModal, CardTitle, ErrorState, Notice, PageHead, money } from './adminUi'
import { useWriteAction } from './useWriteAction'

interface TierDraft {
    minInvitee: string
    maxInvitee: string
    ratioPercent: string
}

const DEFAULT_DRAFTS: TierDraft[] = [
    { minInvitee: '0', maxInvitee: '0', ratioPercent: '0' },
    { minInvitee: '1', maxInvitee: '9', ratioPercent: '20' },
    { minInvitee: '10', maxInvitee: '29', ratioPercent: '30' },
    { minInvitee: '30', maxInvitee: '49', ratioPercent: '40' },
    { minInvitee: '50', maxInvitee: '', ratioPercent: '50' },
]

const EXAMPLES = [
    { invitees: 8, orderCents: 99900 },
    { invitees: 18, orderCents: 199900 },
    { invitees: 52, orderCents: 399900 },
]

const BAD_BOUNDS = '边界必须单调递增且不重叠：下一档人数下限要大于上一档人数上限'

function toDraft(tier: AdminCommissionTier): TierDraft {
    return {
        minInvitee: String(tier.min_invitee),
        maxInvitee: tier.max_invitee === null ? '' : String(tier.max_invitee),
        ratioPercent: String(Number(tier.ratio_percent)),
    }
}

function toCents(percent: string): number {
    return Math.round(Number(percent || '0') * 100)
}

export function tiersToPayload(drafts: TierDraft[]) {
    return drafts.map((draft) => ({
        min_invitee: Number(draft.minInvitee || '0'),
        max_invitee: draft.maxInvitee.trim() === '' ? null : Number(draft.maxInvitee),
        ratio_bp: toCents(draft.ratioPercent),
    }))
}

/** 与后端同一口径：下限严格递增，上一档有上限时下一档下限必须更大。 */
export function boundsAreMonotonic(payload: Array<{ min_invitee: number; max_invitee: number | null }>): boolean {
    for (let index = 1; index < payload.length; index += 1) {
        const previous = payload[index - 1]
        const current = payload[index]
        if (current.min_invitee <= previous.min_invitee) return false
        if (previous.max_invitee !== null && current.min_invitee <= previous.max_invitee) return false
    }
    return payload.every((tier) => tier.max_invitee === null || tier.max_invitee >= tier.min_invitee)
}

/** 按人数落档：取第一个覆盖该人数的档位，越界用最后一档。 */
export function ratioFor(tiers: Array<{ min_invitee: number; max_invitee: number | null; ratio_bp: number }>, invitees: number) {
    const hit = tiers.find((tier) => invitees >= tier.min_invitee && (tier.max_invitee === null || invitees <= tier.max_invitee))
    return hit || tiers[tiers.length - 1] || { ratio_bp: 0 }
}

function RuleTable({
    drafts,
    onEdit,
    onRemove,
}: {
    drafts: TierDraft[]
    onEdit: (index: number) => void
    onRemove: (index: number) => void
}) {
    return (
        <div className="table-scroll">
            <table className="table">
                <thead>
                    <tr>
                        <th>档位</th>
                        <th>人数下限</th>
                        <th>人数上限</th>
                        <th>佣金比例</th>
                        <th>操作</th>
                    </tr>
                </thead>
                <tbody>
                    {drafts.map((draft, index) => {
                        const open = draft.maxInvitee.trim() === ''
                        return (
                            <tr key={`${draft.minInvitee}-${index}`}>
                                <td>第 {index + 1} 档</td>
                                <td>
                                    <span className="num">{open && index > 0 ? `≥ ${draft.minInvitee}` : draft.minInvitee}</span>
                                </td>
                                <td>
                                    <span className="num">{open ? '不限' : draft.maxInvitee}</span>
                                </td>
                                <td>
                                    <span className="num strong">{Number(draft.ratioPercent || '0')}%</span>
                                </td>
                                <td>
                                    <div className="table-actions">
                                        <button
                                            aria-label="编辑档位"
                                            className="icon-btn icon-btn-sm tip"
                                            type="button"
                                            data-tip="编辑档位"
                                            onClick={() => onEdit(index)}
                                        >
                                            <Icon name="edit" />
                                        </button>
                                        <button
                                            aria-label="删除档位"
                                            className="icon-btn icon-btn-sm tip"
                                            type="button"
                                            data-tip={index === 0 ? '兜底档位不可删除' : '删除'}
                                            disabled={index === 0}
                                            onClick={() => onRemove(index)}
                                        >
                                            <Icon name="trash" />
                                        </button>
                                    </div>
                                </td>
                            </tr>
                        )
                    })}
                </tbody>
            </table>
        </div>
    )
}

/** 佣金规则页的开关键：值落运营端配置中心（``fusion_config`` 覆盖层），不写死在前端。 */
export const TIERS_SWITCH_KEY = 'COMMISSION_TIERS_ENABLED'
/** 「免费试用是否计入」的开关：同一个功能开关组、同一条写入路径。 */
export const TRIAL_SWITCH_KEY = 'COMMISSION_TRIAL_COUNTED'

/**
 * 缺键的提示语：这是「提示」不是「错误」——开关按关闭显示、仍然可点，点了就把键写进去。
 * 与读失败的文案分开，读失败才是要上屏报警的那一条。
 */
export function switchHintFor(found: boolean): string | null {
    return found ? null : `启用分档规则：配置中心缺少 ${TIERS_SWITCH_KEY}，开关按关闭处理`
}
/** 开关所在的分组：回读只读这一组，不拉整个配置中心。 */
export const SWITCH_GROUP = 'switches'

/** 从配置中心读某个开关键：只有字符串 'true' 算开启，键缺失 / 没有数据一律按 false。 */
export function readSwitchValue(
    center: { groups?: Array<{ items?: Array<{ key: string; value: unknown }> }> } | null,
    key: string,
): boolean {
    const item = (center?.groups || [])
        .flatMap((group) => group.items || [])
        .find((row) => row.key === key)
    return String(item?.value) === 'true'
}

export function readTiersSwitch(center: { groups?: Array<{ items?: Array<{ key: string; value: unknown }> }> } | null): boolean {
    return readSwitchValue(center, TIERS_SWITCH_KEY)
}

export function readTrialSwitch(center: { groups?: Array<{ items?: Array<{ key: string; value: unknown }> }> } | null): boolean {
    return readSwitchValue(center, TRIAL_SWITCH_KEY)
}

/**
 * 回读失败的收尾文案：写已经成功，只是没读回来——两件事分开说，不许把这条说成保存失败，
 * 也不许停在「已保存」上不提一句页面上的开关可能还是旧的。空原因就不留一对空括号。
 */
export function switchReadBackFailedText(reason: string): string {
    const why = reason.trim() ? `（${reason.trim()}）` : ''
    return `开关已保存，但状态回读失败${why}，页面上的开关可能还是保存前的那份`
}

/**
 * 保存即回读的两步：写失败原样抛给调用方（保留它自己的保存失败文案）；
 * 写成功但回读失败时返回一条文案，由调用方上屏。回读成功返回 null——
 * 回读的拒绝绝不会被吞成 null，否则调用方看到的就是「保存成功」。
 */
export async function saveThenReadSwitch(
    save: () => Promise<unknown>,
    read: () => Promise<void>,
): Promise<string | null> {
    await save()
    try {
        await read()
        return null
    } catch (err) {
        return switchReadBackFailedText(err instanceof Error ? err.message : '')
    }
}

/** 回读闸门的形参：``run`` 拿到的 ``fresh()`` 为 false 表示这一路已经过期。 */
export interface SwitchReadGate {
    issue(run: (fresh: () => boolean) => Promise<void>): Promise<void>
}

/**
 * 开关回读的唯一闸门，两条性质一起保证「页面显示的永远是最后一次写入 / 最后一次发起的那个值」：
 * ① 串行 —— 后来的回读排在前一路之后跑，同一时刻只有一个 configGroup 请求在飞；
 * ② 只认最后一次发起 —— 先发起、后回来的那一路即使拿到结果也判为过期，不许写回页面。
 * 前一路失败不挡住后一路：链上只留「跑完了」这一事实，拒绝仍然回给各自的调用方。
 */
export function createSwitchReadGate(): SwitchReadGate {
    let chain: Promise<unknown> = Promise.resolve()
    let issued = 0
    return {
        issue(run) {
            issued += 1
            const mine = issued
            const fresh = () => mine === issued
            const next = chain.then(
                () => run(fresh),
                () => run(fresh),
            )
            chain = next.then(
                () => undefined,
                () => undefined,
            )
            return next
        },
    }
}

/**
 * 开关只有 on / off 两个值：读不到就是 off，没有第三态。
 * 忙、没有 handler 算「现在不能操作」——aria 与实际点击行为必须一致。
 */
export function switchProps({
    checked,
    label,
    onToggle,
    busy = false,
}: {
    checked: boolean
    label: string
    onToggle?: () => void
    busy?: boolean
}) {
    const locked = busy || !onToggle
    // 键盘：回车 / 空格都切换（与原生按钮一致），空格要拦掉页面滚动
    const onKeyDown = (event: { key: string; preventDefault: () => void }) => {
        if (event.key !== 'Enter' && event.key !== ' ' && event.key !== 'Spacebar') return
        event.preventDefault()
        onToggle?.()
    }
    return {
        locked,
        props: {
            // 只有 "true" / "false" 两个取值，读不到值的时候是 false
            'aria-checked': checked === true,
            'aria-label': label,
            'aria-disabled': locked ? (true as const) : undefined,
            'data-state': checked === true ? 'on' : 'off',
            className: checked === true ? 'switch on' : 'switch',
            // 可操作时进 Tab 序列；不可操作时退出，aria 与实际能不能按必须一致
            tabIndex: locked ? -1 : 0,
            onClick: locked ? undefined : onToggle,
            onKeyDown: locked ? undefined : onKeyDown,
        },
    }
}

export function tiersSwitchProps({
    tiersEnabled,
    onToggle,
    busy = false,
}: {
    tiersEnabled: boolean
    onToggle?: () => void
    busy?: boolean
}) {
    return switchProps({ checked: tiersEnabled, label: '启用分档规则开关', onToggle, busy })
}

export function SettingsCard({
    rules,
    tiersEnabled = false,
    onToggle,
    busy = false,
    trialCounted,
    onToggleTrial,
    trialBusy = false,
    switchHint = null,
}: {
    rules: AdminCommissionRules
    /** 只有两个值：读不到值就是 false，没有「未知态」。 */
    tiersEnabled?: boolean
    onToggle?: () => void
    busy?: boolean
    /** 「免费试用是否计入」：同样只有 on / off，值来自配置中心。 */
    trialCounted?: boolean
    onToggleTrial?: () => void
    trialBusy?: boolean
    /** 缺键提示（只做说明，不影响开关可点）。 */
    switchHint?: string | null
}) {
    const settings = rules.settings
    // 页面把配置中心读回的值显式传进来；单独渲染这张卡时退回接口里的同一个值。
    const trialOn = trialCounted ?? settings.trial_counted
    const { props: tiersProps } = tiersSwitchProps({ tiersEnabled, onToggle, busy })
    const { props: trialProps } = switchProps({
        checked: trialOn,
        label: '免费试用计入佣金开关',
        onToggle: onToggleTrial,
        busy: trialBusy,
    })
    return (
        <div className="card card-fill">
            <CardTitle icon="database" hint="保存后次日生效">
                结算设置
            </CardTitle>
            <div className="kv">
                <span className="kv-k">结算周期</span>
                <span className="kv-v">T+{settings.unlock_days} 天（订单支付后 {settings.unlock_days} 天解冻）</span>
            </div>
            <div className="kv">
                <span className="kv-k">免费试用是否计入</span>
                <span className="kv-v">
                    <span role="switch" {...trialProps} />
                </span>
            </div>
            <div className="kv">
                <span className="kv-k">退款订单佣金</span>
                <span className="kv-v">{settings.refund_revokes ? '自动撤销并扣回' : '不处理'}</span>
            </div>
            <div className="kv">
                <span className="kv-k">撤销订单佣金</span>
                <span className="kv-v">{settings.refund_revokes ? '自动撤销并扣回' : '不处理'}</span>
            </div>
            <div className="kv">
                <span className="kv-k">最低提现金额</span>
                <span className="kv-v">
                    <span className="num">{money(settings.min_withdraw_cents)}</span> 元
                </span>
            </div>
            <div className="kv">
                <span className="kv-k">单笔提现上限</span>
                <span className="kv-v">
                    <span className="num">{money(settings.max_withdraw_cents)}</span> 元
                </span>
            </div>
            <div className="kv">
                <span className="kv-k">结算批次</span>
                <span className="kv-v">{settings.settle_batch}</span>
            </div>
            <div className="kv">
                <span className="kv-k">启用分档规则</span>
                <span className="kv-v">
                    <span role="switch" {...tiersProps} />
                </span>
            </div>
            {switchHint ? <p className="tiny muted mt-8">{switchHint}</p> : null}
        </div>
    )
}

export function ExampleCard({
    tiers,
    invitees,
    orderCents,
}: {
    tiers: Array<{ min_invitee: number; max_invitee: number | null; ratio_bp: number }>
    invitees: number
    orderCents: number
}) {
    const tier = ratioFor(tiers, invitees)
    const ratio = tier.ratio_bp / 100
    const commission = Math.floor((orderCents * tier.ratio_bp) / 10000)
    return (
        <div className="card card-soft admin-example">
            <div className="kv">
                <span className="kv-k">有效推广人数</span>
                <span className="kv-v">
                    <span className="num">{invitees}</span> 人
                </span>
            </div>
            <div className="kv">
                <span className="kv-k">适用比例</span>
                <span className="kv-v">
                    <span className="num">{ratio}%</span>
                </span>
            </div>
            <div className="kv">
                <span className="kv-k">订单金额</span>
                <span className="kv-v">
                    <span className="num">{money(orderCents)}</span> 元
                </span>
            </div>
            <div className="kv">
                <span className="kv-k">佣金金额</span>
                <span className="kv-v">
                    <span className="num strong">{money(commission)}</span> 元
                </span>
            </div>
        </div>
    )
}

/**
 * 佣金规则的无壳内容：独立路由（默认导出）与「系统配置 → 财务参数」一页平铺共用这一份内容，
 * 加载、保存、弹窗、权限全部只在这里写一遍；外壳只由下面那个默认导出提供。
 * 内容自带 PageHead、告警条与弹窗：调用方只给外壳容器，不要再包一层页头。
 */
export function CommissionRulesContent() {
    const [rules, setRules] = useState<AdminCommissionRules | null>(null)
    const [drafts, setDrafts] = useState<TierDraft[]>(DEFAULT_DRAFTS)
    const [error, setError] = useState<string | null>(null)
    const [editing, setEditing] = useState<number | null>(null)
    const [localError, setLocalError] = useState<string | null>(null)
    // 只有 on / off 两个值：读不到就是 false，不设第三态，也不默认成「已开启」
    const [tiersEnabled, setTiersEnabled] = useState(false)
    const [trialCounted, setTrialCounted] = useState(false)
    const [switchBusy, setSwitchBusy] = useState(false)
    const [trialBusy, setTrialBusy] = useState(false)
    // 忙态的唯一真源：同一帧里的连点看不到 state 的更新，只靠 state 会写重，所以判据落在这把同步锁上，
    // 渲染用的 state 是它的投影 —— 两者只由 markSwitchBusy() 一处一起改，不各写一份
    const switchBusyRef = useRef(false)
    const trialBusyRef = useRef(false)
    // 回读闸门：串行 + 只认最后一次发起（三个调用点共用这一个）
    const switchReadGate = useRef<SwitchReadGate>(createSwitchReadGate())
    // 读 / 写失败与「缺键提示」分两条：前者是要报警的错误，后者只是说明
    const [switchError, setSwitchError] = useState<string | null>(null)
    const [trialError, setTrialError] = useState<string | null>(null)
    const [trialNotice, setTrialNotice] = useState<string | null>(null)
    const [switchHint, setSwitchHint] = useState<string | null>(null)
    const write = useWriteAction()

    /** 忙态的唯一写入口：守卫读的同步锁与渲染用的 state 在这里一起改。 */
    function markSwitchBusy(busy: boolean) {
        switchBusyRef.current = busy
        setSwitchBusy(busy)
    }

    /** 试用开关的忙态：与分档开关同一套「同步锁 + 渲染投影」写法。 */
    function markTrialBusy(busy: boolean) {
        trialBusyRef.current = busy
        setTrialBusy(busy)
    }

    /**
     * 规则表读取：挂载与错误态重试共用这一份。
     * 用 useCallback 收口而不是每次渲染重建 —— 挂载 effect 的依赖数组才写得出真话（见下面的 effect）。
     */
    const loadRules = useCallback(() => {
        return adminApi
            .commissionRules()
            .then((payload) => {
                setRules(payload)
                setDrafts(payload.tiers.map(toDraft))
            })
            .catch((err) => setError(err instanceof Error ? err.message : '佣金规则读取失败，请稍后重试'))
    }, [])

    /**
     * 只读开关那一个键（读一个分组，不拉整个配置中心）：保存后回读、手动刷新、重试都走这里。
     * 返回的 promise 在状态写好之后才落地，调用方靠它把 busy 覆盖到重读完成。
     * 读失败分两种：未过期的那一路先写状态（按 false 显示 + switchError），再把拒绝原样抛给调用方，
     * 保存侧据此知道这次没有读回成功，不许把「没读回来」当成写成功；已经过期的那一路就地收掉，
     * 不再向下游抛 —— 后面发起的那一次才是当前真相。各调用点各自处置自己那条拒绝。
     */
    const readSwitch = useCallback((): Promise<void> => {
        return switchReadGate.current.issue((fresh) =>
            adminApi
                .configGroup(SWITCH_GROUP)
                .then((payload) => {
                    // 已过期的那一路不写页面：后发起的那一路才是最后一次写入的写照
                    if (!fresh()) return
                    const found = (payload.group.items || []).some((row) => row.key === TIERS_SWITCH_KEY)
                    // 缺键只影响提示文案：开关按 false 显示，仍然可点，点了就把键写进去
                    setSwitchHint(switchHintFor(found))
                    setSwitchError(null)
                    setTiersEnabled(readTiersSwitch({ groups: [payload.group] }))
                    setTrialCounted(readTrialSwitch({ groups: [payload.group] }))
                    // 回读成功即刷新这两条：上一次操作的成功/失败提示不能压在新值旁边。
                    setTrialError(null)
                    setTrialNotice(null)
                })
                .catch((err: unknown) => {
                    // 已经过期的那一路就地收掉：它不是当前真相，再往下抛只会在调用方造出
                    // 「保存成功但没读回来」的假告警 —— 后发起的那一次可能已经把开关读回来了
                    if (!fresh()) return
                    // 读失败也按 false：不当成「已开启」，也不留上一次的旧值；
                    // 错误写到 switchError，由页面级的告警条上屏（不再只挂在「规则已读到」那一段里）
                    setSwitchHint(null)
                    setSwitchError(err instanceof Error ? err.message : '开关读取失败，请稍后重试')
                    setTiersEnabled(false)
                    setTrialCounted(false)
                    setTrialError(null)
                    setTrialNotice(null)
                    // 没过期的这一路照旧把拒绝抛给调用方：保存侧靠它知道「这次没读回来」
                    throw err
                }),
        )
    }, [])

    /**
     * 告警条旁的重试入口：只重读开关那一个键，不连带重读规则 —— 两条读取各重试各的。
     * 走的是 readSwitch 同一个受守卫入口，不另起读取路径；忙态判据仍是 switchBusyRef，
     * 重试期间连点只发一次请求。失败已经由 readSwitch 写进 switchError（告警条负责上屏），
     * 这里只收掉这条拒绝，免得留下一个没人处理的 rejection。
     */
    function retrySwitch() {
        if (switchBusyRef.current) return
        markSwitchBusy(true)
        void readSwitch()
            .catch(() => undefined)
            .finally(() => markSwitchBusy(false))
    }

    /**
     * 两个开关共用的保存即回读：守卫、忙碌投影、失败文案与回读顺序只在这里写一遍。
     * 各自只提供自己的键、忙态入口和提示写入函数，避免一条路径修了另一条漏掉。
     */
    function toggleSwitch({
        key,
        next,
        busyRef,
        markBusy,
        setError,
        setNotice,
        success,
        fallback,
    }: {
        key: string
        next: boolean
        busyRef: { current: boolean }
        markBusy: (busy: boolean) => void
        setError: (text: string | null) => void
        setNotice?: (text: string | null) => void
        success?: string
        fallback: string
    }) {
        // 守卫只看忙不忙：连点两次只发一次保存（同步锁挡同一帧，state 挡下一帧，两者一起改）
        if (busyRef.current) return
        markBusy(true)
        setError(null)
        setNotice?.(null)
        saveThenReadSwitch(
            () => adminApi.saveConfigGroup(SWITCH_GROUP, { [key]: next ? 'true' : 'false' }),
            readSwitch,
        )
            .then((readBackFailure) => {
                // 读回失败走这里而不是 catch：写其实成功了，只补一句「没读回来」，不说成保存失败
                if (readBackFailure) {
                    setError(readBackFailure)
                    return
                }
                if (success) setNotice?.(success)
            })
            .catch((err: unknown) => {
                setError(err instanceof Error ? err.message : fallback)
            })
            .finally(() => {
                markBusy(false)
            })
    }

    function toggleTiers() {
        toggleSwitch({
            key: TIERS_SWITCH_KEY,
            next: !tiersEnabled,
            busyRef: switchBusyRef,
            markBusy: markSwitchBusy,
            setError: setSwitchError,
            fallback: '开关保存失败，请稍后重试',
        })
    }

    /** 试用开关：保存即回读；成功给一条上屏提示，失败单独上屏，不混进分档开关的错误。 */
    function toggleTrial() {
        const next = !trialCounted
        toggleSwitch({
            key: TRIAL_SWITCH_KEY,
            next,
            busyRef: trialBusyRef,
            markBusy: markTrialBusy,
            setError: setTrialError,
            setNotice: setTrialNotice,
            success: next
                ? '已保存：免费试用期内的订单计入佣金档位'
                : '已保存：免费试用期内的订单不计入佣金档位',
            fallback: '试用开关保存失败，请稍后重试',
        })
    }

    /**
     * 整页加载只在挂载时跑一次：规则与开关各读各的，互不牵连。
     * 「重试」不再复用这一份 —— 错误态只重试失败的那一次读取（见 ErrorState 的 onRetry）。
     */
    useEffect(() => {
        setError(null)
        void loadRules()
        // 读失败已经写进 switchError（页面级告警条负责上屏），这里只收掉这条拒绝，
        // 免得整页加载留下一个没人处理的 rejection
        void readSwitch().catch(() => undefined)
        // 两个 loader 都是 useCallback 收口的稳定引用：依赖写实了，重渲染就不会再读一遍
    }, [loadRules, readSwitch])

    /** 错误态的重试只重试失败的那一次读取：规则读失败就只重读规则，不连开关一起拉。 */
    function retryRules() {
        setError(null)
        void loadRules()
    }

    const payload = useMemo(() => tiersToPayload(drafts), [drafts])

    const save = () => {
        setLocalError(null)
        if (!boundsAreMonotonic(payload)) {
            setLocalError(BAD_BOUNDS)
            return
        }
        void write.run('save', () => adminApi.saveCommissionRules({ tiers: payload, unlock_days: rules?.unlock_days ?? null }), {
            fallback: '规则保存失败，请稍后重试',
            // 保存成功只重读开关这一个键：不重拉规则表，也不重拉整个配置中心
            // 回读失败单记一条开关告警：规则确实存进去了，别让 useWriteAction 把它算成规则保存失败
            onSuccess: rules
                ? () =>
                      readSwitch().catch((err: unknown) =>
                          setSwitchError(switchReadBackFailedText(err instanceof Error ? err.message : ''))
                      )
                : undefined,
        })
    }

    const resetToDefault = () => {
        setLocalError(null)
        setDrafts(DEFAULT_DRAFTS.map((item) => ({ ...item })))
    }

    const addTier = () => {
        const last = payload[payload.length - 1]
        const lower = last?.max_invitee === null || last?.max_invitee === undefined ? payload.length * 10 : last.max_invitee + 1
        setDrafts((prev) => [...prev, { minInvitee: String(lower), maxInvitee: '', ratioPercent: '0' }])
        setEditing(drafts.length)
    }

    const removeTier = (index: number) => {
        if (index === 0) return
        setDrafts((prev) => prev.filter((_item, position) => position !== index))
    }

    const patchDraft = (index: number, key: keyof TierDraft, value: string) => {
        setDrafts((prev) => prev.map((item, position) => (position === index ? { ...item, [key]: value } : item)))
    }

    const notice = write.message || (localError ? { tone: 'danger' as const, text: localError } : null)

    return (
        <>
            <PageHead
                title="佣金规则"
                desc="按有效推广人数分档计算佣金，结算周期与试用计入规则在同一页维护。"
                actions={
                    <>
                        <button className="btn btn-ghost btn-sm" type="button" onClick={resetToDefault}>
                            <Icon name="refresh" />
                            重置为默认
                        </button>
                        <button className="btn btn-primary" type="button" disabled={write.busy === 'save'} onClick={save}>
                            <Icon name="check" />
                            保存
                        </button>
                    </>
                }
            />
            {error ? <ErrorState message={error} onRetry={retryRules} /> : null}
            <div className="grid-2 mt-16">
                <div className="card">
                    <div className="card-head">
                        <h2 className="card-title">
                            <span className="icon-chip chip-amber">
                                <Icon name="percent" />
                            </span>
                            分档规则
                        </h2>
                        <div className="row" style={{ gap: 10 }}>
                            <span className="card-hint admin-tiers-count">共 {drafts.length} 个档位 · 边界必须单调递增</span>
                            <button className="btn btn-primary btn-sm" type="button" onClick={addTier}>
                                <Icon name="plus" />
                                新增档位
                            </button>
                        </div>
                    </div>
                    <RuleTable drafts={drafts} onEdit={setEditing} onRemove={removeTier} />
                    <p className="tiny muted mt-12">
                        有效推广人 = 通过本人邀请码注册且完成首次付费的用户，试用与未付费不计入。
                    </p>
                    <p className="tiny muted mt-8">
                        边界必须单调递增且不重叠；兜底档位（0 人 / 0%）不可删除；「重置为默认」可恢复为系统预置的 5 档。
                    </p>
                </div>
                {rules ? (
                    <SettingsCard
                        rules={rules}
                        tiersEnabled={tiersEnabled}
                        onToggle={toggleTiers}
                        busy={switchBusy}
                        trialCounted={trialCounted}
                        onToggleTrial={toggleTrial}
                        trialBusy={trialBusy}
                        switchHint={switchHint}
                    />
                ) : (
                    <div className="card" />
                )}
            </div>
            {/* 开关的读 / 写失败走页面级告警：不挂在「规则已读到」那一段里，
                规则读失败（左侧是错误态）时这条也照样看得见。告警条里带一个只重读开关的重试入口：
                运营不必刷新整页；它与规则侧的「重新加载」各管一条读取，互不牵连 */}
            {switchError ? (
                <Notice tone="danger">
                    {switchError}
                    <button
                        className="btn btn-secondary btn-sm mt-8"
                        type="button"
                        disabled={switchBusy}
                        onClick={retrySwitch}
                    >
                        <Icon name="refresh" />
                        重试读取开关
                    </button>
                </Notice>
            ) : null}
            {trialNotice ? <Notice tone="info">{trialNotice}</Notice> : null}
            {trialError ? <Notice tone="danger">{trialError}</Notice> : null}
            
            <div className="card mt-16">
                <CardTitle icon="alert" hint="按当前规则">
                    示例计算
                </CardTitle>
                <div className="grid-3 admin-example-grid">
                    {EXAMPLES.map((item) => (
                        <ExampleCard key={item.invitees} tiers={payload} invitees={item.invitees} orderCents={item.orderCents} />
                    ))}
                </div>
            </div>
            {notice ? <Notice tone={notice.tone}>{notice.text}</Notice> : null}
            <AdminModal
                show={editing !== null}
                icon="percent"
                title={`编辑档位${editing === null ? '' : ` · 第 ${editing + 1} 档`}`}
                note="档位比例只升不降；降档需提交审批。"
                onClose={() => setEditing(null)}
                footer={
                    <>
                        <button className="btn btn-ghost" type="button" onClick={() => setEditing(null)}>
                            取消
                        </button>
                        <button className="btn btn-primary" type="button" onClick={() => setEditing(null)}>
                            保存档位
                        </button>
                    </>
                }
            >
                {editing !== null && drafts[editing] ? (
                    <div className="grid-2">
                        <div>
                            <label className="field-label">人数下限（含）</label>
                            <span className="input-wrap w-full">
                                <input
                                    className="input num"
                                    type="text"
                                    value={drafts[editing].minInvitee}
                                    onChange={(event) => patchDraft(editing, 'minInvitee', event.target.value)}
                                />
                            </span>
                        </div>
                        <div>
                            <label className="field-label">人数上限（含）</label>
                            <span className="input-wrap w-full">
                                <input
                                    className="input num"
                                    type="text"
                                    value={drafts[editing].maxInvitee}
                                    onChange={(event) => patchDraft(editing, 'maxInvitee', event.target.value)}
                                />
                            </span>
                            <p className="tiny muted mt-8" style={{ marginBottom: 0 }}>
                                上限留空表示该档不封顶。
                            </p>
                        </div>
                        <div>
                            <label className="field-label">佣金比例（%）</label>
                            <span className="input-wrap w-full">
                                <input
                                    className="input num"
                                    type="text"
                                    value={drafts[editing].ratioPercent}
                                    onChange={(event) => patchDraft(editing, 'ratioPercent', event.target.value)}
                                />
                            </span>
                            <p className="tiny muted mt-8" style={{ marginBottom: 0 }}>
                                单位 %，取值 0–50，步长 1。
                            </p>
                        </div>
                    </div>
                ) : null}
            </AdminModal>
        </>
    )
}

export default function AdminCommissionRules() {
    return (
        <AdminConsole active="commission-rules" title="佣金规则" subtitle="分档比例 · 结算周期" crumb="财务 / 佣金规则">
            <CommissionRulesContent />
        </AdminConsole>
    )
}
