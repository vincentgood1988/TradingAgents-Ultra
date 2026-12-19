import type { ReactNode } from 'react'
import { Lock } from 'lucide-react'

import Card from '@/components/ui/Card'
import EmptyState from '@/components/ui/EmptyState'
import IconChip from '@/components/ui/IconChip'
import { useFusionPrefs } from '@/hooks/useFusionPrefs'
import { FUSION_PREF_KEYS } from '@/services/fusionPrefs'

/** 键 → 开关所在位置：实盘交易与自动执行只在闸门弹窗里，其余七个在设置页的功能开关。 */
const SWITCH_LOCATION: Record<string, string> = {
    [FUSION_PREF_KEYS.trading]: '实盘交易 › 闸门',
    [FUSION_PREF_KEYS.autoExecute]: '实盘交易 › 闸门',
    [FUSION_PREF_KEYS.picker]: '设置 › 功能开关',
    [FUSION_PREF_KEYS.longhubang]: '设置 › 功能开关',
    [FUSION_PREF_KEYS.sector]: '设置 › 功能开关',
    [FUSION_PREF_KEYS.macro]: '设置 › 功能开关',
    [FUSION_PREF_KEYS.newsflow]: '设置 › 功能开关',
    [FUSION_PREF_KEYS.monitor]: '设置 › 功能开关',
    [FUSION_PREF_KEYS.batch]: '设置 › 功能开关',
}

function switchLocationOf(switchKey: string): string {
    return SWITCH_LOCATION[switchKey] ?? '设置 › 功能开关'
}

/**
 * 键缺失或开关数据自相矛盾时的中性卡：不替运营端也不替用户下结论，只给一次重取。
 * 直接返回元素而不是包成组件：门禁用例会在返回的元素树里找这张卡，多一层组件就找不到了。
 */
function unavailableCard(description: string, onRetry: () => void) {
    return (
        <Card
            className="mt-16"
            title="该功能不可用"
            icon={<IconChip tone="slate"><Lock /></IconChip>}
            hint="暂不可用"
        >
            <EmptyState
                state="empty"
                title="该功能不可用"
                description={description}
                actionLabel="重试"
                onAction={onRetry}
            />
        </Card>
    )
}

/** 偏好读取失败时的卡：与中性卡同理，直接返回元素，方便调用方在元素树里取到。 */
function errorCard(description: string, onRetry: () => void) {
    return (
        <Card className="mt-16">
            <EmptyState
                state="error"
                title="功能开关读取失败"
                description={description}
                actionLabel="重试"
                onAction={onRetry}
            />
        </Card>
    )
}

/**
 * 功能上线门（开关双层模型）。
 *
 * 合并生效值为假 → 页面**整块不挂载**业务内容，只给一块说明卡；这是条件渲染，
 * 不是 CSS 隐藏（display:none 会把 DOM 留在页面里，等于入口还在）。
 *
 * 说明卡分三支，措辞随「是哪一层关的」变，用户才知道该去找运营端还是找自己的设置页：
 * - 运营层为假 → 「运营端未开启该功能」；
 * - 运营层为真、用户层为假 → 「你已在本账号关闭该功能」；
 * - 偏好读完了、行集合里却没有这个键 → 中性「该功能不可用」：键缺失可能因为后端键集合
 *   变短、新键还没上线，或返回了空集合，分不清是哪一层的事，就不许替任何一方下结论；
 *   这一支与错误分支同源带一个「重试」，用户能重取一次偏好，而不是停在一张无处可点的卡片上。
 *
 * 取不到开关数据时按加载 / 读取失败 / 状态不明三态兜底，宁可先不显示，
 * 也不在未确认的情况下放行，更不把「不知道」写成「运营端未开启」。
 *
 * mode 决定门禁的作用范围：
 * - 'effective'（默认）：按合并生效值拦，两层任一关闭都整块不挂载业务内容；
 * - 'operator'：只按运营层拦，运营端关闭才整卡拦住。实盘交易页用它——
 *   用户自己关闭时页面照常可用，由页面就地禁用下单区并指出打开开关的位置。
 */
export type FeatureGateMode = 'effective' | 'operator'

export default function FeatureGate({
    switchKey,
    mode = 'effective',
    children,
    error: errorOverride,
    onRetry,
}: {
    switchKey: string
    mode?: FeatureGateMode
    /** 被门禁保护的内容；门禁本身单独用作整页拦截时可以不传 */
    children?: ReactNode
    /** 调用方已持有偏好读取错误时传入：不再先显示本实例的加载态，直接把真实错误摆出来 */
    error?: string
    /** 与 error 配套的重试；不传则用本实例的 reload */
    onRetry?: () => void
}) {
    const { rows, loading, error, rowOf, operatorOn, effectiveOn, reload } = useFusionPrefs()
    const retry = onRetry ?? (() => { void reload() })

    // 调用方已经拿到读取错误时，不论本实例缓存里有没有旧行，都先把真实失败原因摆出来；
    // 否则这里再挂一个实例重新拉一次，先冒出来的「加载中」或旧数据会把失败原因盖掉。
    if (errorOverride) {
        return errorCard(errorOverride, retry)
    }

    if (rows === null && loading) {
        return (
            <Card className="mt-16">
                <EmptyState
                    state="loading"
                    title="正在读取功能开关…"
                    description="正在确认该功能是否已在运营端上线。"
                />
            </Card>
        )
    }

    if (rows === null && error) {
        return errorCard(error, retry)
    }

    // 既没在加载、也没有错误，却拿不到行集合：分不清是哪一层的事，不许替任何一方下结论。
    if (rows === null) {
        return unavailableCard('功能开关状态暂不可用；可点下方「重试」重新读取。', retry)
    }

    // 偏好已读完、没有报错，但行集合里没有请求的这个键：既不是运营端关的，也不是本账号关的，
    // 落一条中性的「该功能不可用」。既不许空白，也不许套用到上面两种归属里任一方。
    if (rows !== null && rowOf(switchKey) === null) {
        return unavailableCard(
            '功能开关里暂时没有这一项；可点下方「重试」重新读取。',
            retry,
        )
    }

    // operator 模式下只认运营层：用户层关闭不拦整页，交由页面把受影响的区块就地禁用。
    const gatedOn = mode === 'operator' ? operatorOn(switchKey) : effectiveOn(switchKey)

    if (!gatedOn) {
        // 两层都为假时按运营层口径说话：运营端没上线时用户改自己的开关也没用，先说清这一点。
        if (!operatorOn(switchKey)) {
            return (
                <Card
                    className="mt-16"
                    title="运营端未开启该功能"
                    icon={<IconChip tone="slate"><Lock /></IconChip>}
                    hint="功能未上线"
                >
                    <EmptyState
                        state="empty"
                        title="运营端未开启该功能"
                        description="该功能尚未在运营端上线，页面与入口都不会出现；需要使用时请联系运营端开启后再打开。"
                    />
                    <p className="tiny muted" style={{ margin: '4px 0 0' }}>
                        用户的个人开关只在运营端开启后才生效，关闭运营端时用户设置一律忽略。
                    </p>
                </Card>
            )
        }
        // 走到这里只可能是 'effective' 模式。只有用户层确实关闭才归到用户头上；
        // 合并值为假、用户层却没关（字段缺失或数据自相矛盾）时，按中性「不可用」处理。
        if (rowOf(switchKey)?.user_enabled !== false) {
            return unavailableCard(
                '功能开关状态暂不一致；可点下方「重试」重新读取。',
                retry,
            )
        }
        return (
            <Card
                className="mt-16"
                title="你已在本账号关闭该功能"
                icon={<IconChip tone="slate"><Lock /></IconChip>}
                hint="本账号已关闭"
            >
                <EmptyState
                    state="empty"
                    title="你已在本账号关闭该功能"
                    description={`需要时在「${switchLocationOf(switchKey)}」里重新打开。`}
                />
            </Card>
        )
    }

    return <>{children}</>
}
