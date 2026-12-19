/**
 * ExpiredGate · 订阅到期只读引导
 *
 * 命中「禁用清单 + 已到期」时不渲染页面本体，改渲染这张引导卡：当前套餐、到期时间、
 * 被限制的能力，以及一个「一键续费」入口（跳 `/subscription`）。
 *
 * 三条口径：
 *   1. **菜单不隐藏**：本组件只换主区内容，侧边栏与顶栏照旧展开，用户看得到功能存在；
 *   2. **不做二次判定**：是否禁用只看 `/v1/auth/me` 下发的 `subscription`（服务端闸门
 *      同样是这一份清单），前端不另立一套规则；
 *   3. **不传参也不炸**：`subscription` / `capability` 都可省略——省略时分别读登录态与
 *      当前路径，供 `Layout` 一处挂载，18 条既有路由一行都不用改。
 */
import type { ReactNode } from 'react'
import { Link, useLocation } from 'react-router-dom'
import { ArrowRight, Lock, ShieldCheck } from 'lucide-react'

import Badge from '@/components/ui/Badge'
import Card from '@/components/ui/Card'
import IconChip from '@/components/ui/IconChip'
import { useAuthStore } from '@/stores/authStore'
import {
    capabilityOfPath,
    expiresText,
    isCapabilityLocked,
    type SubscriptionState,
} from '@/services/subscription'

export interface ExpiredGateProps {
    /** 订阅状态；不传则读登录态里的 `subscription` */
    subscription?: SubscriptionState | null
    /** 能力名；不传则按当前路径推断 */
    capability?: string | null
    /** 放行时渲染的页面本体 */
    children?: ReactNode
}

/** 引导卡：标题 + 套餐 + 到期时间 + 受限能力 + 一键续费 */
export function ExpiredGuide({
    subscription,
    capability,
}: {
    subscription: SubscriptionState
    capability: string
}) {
    const label = subscription.capabilities?.labels?.[capability] ?? capability
    return (
        <Card
            className="mt-16"
            title="订阅已到期，这项功能暂时只读"
            icon={
                <IconChip tone="amber">
                    <Lock />
                </IconChip>
            }
            hint={`当前状态：${subscription.status_label}`}
        >
            <div className="stack">
                <p className="m-0">
                    「{label}」需要生效中的订阅才能使用。续费后立即恢复，不用重新登录。
                </p>
                <div className="grid-3">
                    <div>
                        <span className="field-label">当前套餐</span>
                        <div>{subscription.plan_name ?? '—'}</div>
                    </div>
                    <div>
                        <span className="field-label">到期时间</span>
                        <div className="num">{expiresText(subscription)}</div>
                    </div>
                    <div>
                        <span className="field-label">订阅状态</span>
                        <div>
                            <Badge tone={subscription.expired ? 'amber' : 'emerald'}>
                                {subscription.status_label}
                            </Badge>
                        </div>
                    </div>
                </div>
                <div className="row">
                    <Link className="btn btn-primary" to="/subscription">
                        一键续费
                        <ArrowRight size={14} />
                    </Link>
                    <Link className="btn btn-ghost" to="/wallet">
                        <ShieldCheck size={14} />
                        查看钱包与提现
                    </Link>
                </div>
                <p className="tiny muted m-0">
                    邀请佣金、钱包提现、实名认证与续费页始终可用，不会被订阅状态限制。
                </p>
            </div>
        </Card>
    )
}

export default function ExpiredGate({ subscription, capability, children }: ExpiredGateProps) {
    const location = useLocation()
    const stored = useAuthStore((state) => state.user?.subscription ?? null)
    const state = subscription === undefined ? stored : subscription
    const key = capability === undefined ? capabilityOfPath(location.pathname) : capability

    if (!isCapabilityLocked(state, key)) {
        return <>{children}</>
    }
    return <ExpiredGuide subscription={state as SubscriptionState} capability={key as string} />
}