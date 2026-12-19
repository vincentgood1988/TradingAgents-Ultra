/**
 * 订阅与续费（/subscription）
 *
 * 订阅到期后**仍可用**：这里是续费入口，被闸门拦住就没人能续费了。
 * 读 `/v1/billing/subscription` 拿状态与能力开关，读 `/v1/billing/plans` 拿可购档位；
 * 下单走 `POST /v1/billing/subscription/order`，只落待支付订单并回支付信息。
 * 金额一律传分，界面用 `centsToYuan` 转元显示。
 */
import { useCallback, useEffect, useRef, useState } from 'react'
import { Crown, Receipt } from 'lucide-react'
import { QRCodeSVG } from 'qrcode.react'

import Badge from '@/components/ui/Badge'
import Btn from '@/components/ui/Btn'
import Card from '@/components/ui/Card'
import EmptyState from '@/components/ui/EmptyState'
import IconChip from '@/components/ui/IconChip'
import Modal from '@/components/ui/Modal'
import UserPageHead from '@/components/fusion/UserPageHead'
import { billingApi, type OrderBody, type PlanItem } from '@/services/billingApi'
import { centsToYuan } from '@/utils/money'
import { expiresText, type SubscriptionState } from '@/services/subscription'

const PERIOD_UNIT_LABELS: Record<string, string> = { day: '天', month: '个月', year: '年' }

/** 支付后轮询订阅变化：3 秒一次，最多 5 分钟。 */
export const PAY_POLL_INTERVAL_MS = 3000
export const PAY_POLL_TIMEOUT_MS = 5 * 60 * 1000
export const PAY_POLL_TIMEOUT_TEXT = '未检测到支付结果'
/** 连续失败到这个次数就不再继续轮询：接口坏了与「还没付」要给不同的说法。 */
export const PAY_POLL_FAILURE_LIMIT = 3
export const PAY_POLL_FAILURE_TEXT = '未能确认支付状态，可稍后在订阅页查看'

/** 周期文案：month × 1 → 「1 个月」 */
export function periodText(plan: PlanItem): string {
    const unit = PERIOD_UNIT_LABELS[plan.period_unit] ?? plan.period_unit
    return `${plan.period_count} ${unit}`
}

export default function Subscription() {
    const [state, setState] = useState<SubscriptionState | null>(null)
    const [plans, setPlans] = useState<PlanItem[]>([])
    const [busy, setBusy] = useState(false)
    const [error, setError] = useState('')
    const [order, setOrder] = useState<OrderBody | null>(null)
    const [pollNote, setPollNote] = useState('')
    const beforeOrderRef = useRef<SubscriptionState | null>(null)
    // 已提交的最新订阅状态：下单时从这里取基准，不读渲染闭包里的 state。
    // 请求在飞期间用户点刷新会换掉 state，闭包里的旧值 / 引用都不该决定基准。
    const stateRef = useRef<SubscriptionState | null>(null)
    const mountedRef = useRef(true)

    useEffect(() => {
        mountedRef.current = true
        return () => {
            mountedRef.current = false
        }
    }, [])

    const load = useCallback(async () => {
        setBusy(true)
        try {
            const [subscription, planList] = await Promise.all([billingApi.subscription(), billingApi.plans()])
            if (!mountedRef.current) return
            stateRef.current = subscription
            setState(subscription)
            setPlans(planList.items)
            setError('')
        } catch (exc) {
            if (!mountedRef.current) return
            setError(exc instanceof Error ? exc.message : '订阅状态读取失败')
        } finally {
            if (mountedRef.current) setBusy(false)
        }
    }, [])

    useEffect(() => {
        void load()
    }, [load])

    const placeOrder = async (plan: PlanItem) => {
        // 基准是「点击下单这一刻」的已提交状态：先快照，再发请求。
        // 刷新在下单飞行期间落地也不会改写这份快照，否则支付到账比对会拿错基准。
        beforeOrderRef.current = stateRef.current
        setBusy(true)
        try {
            const body = await billingApi.order(plan.id)
            if (!mountedRef.current) return
            setPollNote('')
            setOrder(body)
            setError('')
        } catch (exc) {
            if (!mountedRef.current) return
            setError(exc instanceof Error ? exc.message : '下单失败')
        } finally {
            if (mountedRef.current) setBusy(false)
        }
    }

    // 弹窗打开后轮询订阅：套餐或到期时间与下单前不同即视为支付到账，自动关闭。
    useEffect(() => {
        if (!order) return undefined
        const before = beforeOrderRef.current
        let active = true
        let failures = 0
        const changed = (next: SubscriptionState) =>
            next.plan_id !== (before?.plan_id ?? null) || next.expires_at !== (before?.expires_at ?? null)
        let timer = 0
        let timeout = 0
        const stop = () => {
            window.clearInterval(timer)
            window.clearTimeout(timeout)
        }
        timer = window.setInterval(() => {
            void billingApi
                .subscription()
                .then((next) => {
                    if (!active) return
                    failures = 0
                    // 成功判据不动：只有套餐或到期时间真的变了才算到账。
                    if (!changed(next)) return
                    stateRef.current = next
                    setState(next)
                    setOrder(null)
                })
                .catch(() => {
                    if (!active) return
                    failures += 1
                    // 连续失败不再静默：说清是「确认不了」，并停掉轮询，不把接口坏掉说成还没付。
                    if (failures < PAY_POLL_FAILURE_LIMIT) return
                    stop()
                    setPollNote(PAY_POLL_FAILURE_TEXT)
                })
        }, PAY_POLL_INTERVAL_MS)
        timeout = window.setTimeout(() => {
            stop()
            if (active) setPollNote(PAY_POLL_TIMEOUT_TEXT)
        }, PAY_POLL_TIMEOUT_MS)
        return () => {
            active = false
            stop()
        }
    }, [order])

    return (
        <div>
            <UserPageHead
                title="订阅与续费"
                description="查看当前套餐与到期时间，续费后立即生效。到期不会删除数据，只是暂时只读。"
                badges={
                    state ? <Badge tone={state.expired ? 'amber' : 'emerald'}>{state.status_label}</Badge> : null
                }
                onRefresh={() => { void load() }}
                busy={busy}
            />

            {error && (
                <Card className="mt-16">
                    <EmptyState state="error" title="订阅状态读取失败" description={error} />
                </Card>
            )}

            <Card
                className="mt-16"
                title="我的订阅"
                icon={<IconChip tone="violet"><Crown /></IconChip>}
                hint={state?.plan_name ? `当前套餐：${state.plan_name}` : '还没有生效中的套餐'}
            >
                {state === null ? (
                    <EmptyState state="loading" title="" />
                ) : (
                    <div className="grid-3">
                        <div>
                            <span className="field-label">当前套餐</span>
                            <div>{state.plan_name ?? '—'}</div>
                        </div>
                        <div>
                            <span className="field-label">到期时间</span>
                            <div className="num">{expiresText(state)}</div>
                        </div>
                        <div>
                            <span className="field-label">剩余天数</span>
                            <div className="num">{state.expired ? '0' : `${state.days_left}`} 天</div>
                        </div>
                    </div>
                )}
            </Card>

            <Modal
                open={order !== null}
                title={order?.payment.manual || !order?.payment.pay_url ? '下单成功' : '扫码支付'}
                icon={<IconChip tone="violet"><Crown /></IconChip>}
                onClose={() => setOrder(null)}
                footer={
                    order?.payment.manual ? (
                        <button className="btn btn-primary" type="button" onClick={() => setOrder(null)}>
                            确定
                        </button>
                    ) : (
                        <button className="btn btn-ghost" type="button" onClick={() => setOrder(null)}>
                            关闭
                        </button>
                    )
                }
            >
                {order ? (
                    <>
                        {order.payment.pay_url ? (
                            <div style={{ textAlign: 'center' }}>
                                <QRCodeSVG
                                    value={order.payment.pay_url}
                                    size={184}
                                    level="M"
                                    marginSize={2}
                                    bgColor="#FFFFFF"
                                    fgColor="#000000"
                                    aria-label="支付二维码"
                                />
                                <p className="small">请用{order.payment.channel_name || '对应渠道'}扫码支付</p>
                            </div>
                        ) : (
                            <p className="small">请等待运营人工核销</p>
                        )}
                        <div className="mt-8">
                            <div className="kv">
                                <span className="kv-k">订单号</span>
                                <span className="kv-v num">{order.order.trade_id}</span>
                            </div>
                            <div className="kv">
                                <span className="kv-k">应付金额</span>
                                <span className="kv-v num">
                                    {centsToYuan(order.payment.amount_cents)} {order.payment.currency}
                                </span>
                            </div>
                            <div className="kv">
                                <span className="kv-k">支付渠道</span>
                                <span className="kv-v">{order.payment.channel_name}</span>
                            </div>
                        </div>
                        <p className="tiny muted">{order.payment.hint}</p>
                        {pollNote ? <p className="tiny muted">{pollNote}</p> : null}
                    </>
                ) : null}
            </Modal>

            <Card
                className="mt-16"
                title="套餐"
                icon={<IconChip tone="blue"><Receipt /></IconChip>}
                hint="价格为分，界面换算成元"
            >
                {plans.length === 0 ? (
                    <EmptyState state="empty" title="暂无可购套餐" description="运营端上架套餐后这里会出现。" />
                ) : (
                    <div className="grid-4">
                        {plans.map((plan) => (
                            <div className="card" key={plan.id}>
                                <div className="row-between">
                                    <h3 className="card-title">{plan.name}</h3>
                                    <Badge tone="blue">{periodText(plan)}</Badge>
                                </div>
                                <p className="num" style={{ fontSize: 24, margin: '8px 0' }}>
                                    ¥ {centsToYuan(plan.price_cents)}
                                </p>
                                {plan.description && <p className="tiny muted">{plan.description}</p>}
                                <Btn variant="primary" size="sm" onClick={() => { void placeOrder(plan) }} disabled={busy}>
                                    立即续费
                                </Btn>
                            </div>
                        ))}
                    </div>
                )}
            </Card>
        </div>
    )
}