import { useCallback, useEffect, useState } from 'react'

import { adminApi, type AdminPlan, type AdminPlanList, type PlanPeriodUnit } from '@/services/adminApi'
import { toCents } from '@/utils/money'

import AdminConsole from './AdminConsole'
import { Icon } from './AdminNavIcons'
import { AdminModal, CardTitle, EmptyState, ErrorState, Kv, Notice, PageHead, money, stamp } from './adminUi'

const PLAN_ICON = 'package'

interface FormState {
    name: string
    description: string
    priceYuan: string
    periodDays: string
    sortOrder: string
    enabled: boolean
}

const EMPTY_FORM: FormState = { name: '', description: '', priceYuan: '', periodDays: '', sortOrder: '0', enabled: true }

const PRICE_PATTERN = /^\d+(\.\d{1,2})?$/
const INTEGER_PATTERN = /^\d+$/
/** 描述只做前端软约束：后端列是 TEXT，这里限长避免运营端贴进超长文本。 */
const DESCRIPTION_LIMIT = 120

/** 天数换算回接口的「单位 + 数量」：整年优先，其次整月，否则按天。 */
export function daysToPeriod(days: number): { period_unit: PlanPeriodUnit; period_count: number } {
    if (days > 0 && days % 365 === 0) return { period_unit: 'year', period_count: days / 365 }
    if (days > 0 && days % 30 === 0) return { period_unit: 'month', period_count: days / 30 }
    return { period_unit: 'day', period_count: Math.max(1, days) }
}

/** 元转分：只接受两位小数以内，避免把浮点元写进库。 */
export function yuanToCents(text: string): number | null {
    const value = (text || '').trim()
    if (!PRICE_PATTERN.test(value)) return null
    return Math.round(Number(value) * 100)
}

/**
 * 编辑回显专用：无千分位、固定两位小数（PRICE_PATTERN 不认逗号）；展示侧仍走 money()。
 * 解析与合法性判断复用 toCents；不复用 centsToYuan，是因为它对空值回破折号，回填进输入框会被 PRICE_PATTERN 拦下。
 * 读不到价格时回空串，交给既有的必填校验拦住：补 0.00 等于把「读不到」当成「免费」，直接保存就会把定价静默写成 0。
 */
export function priceText(cents: unknown): string {
    const value = toCents(cents)
    return value === null ? '' : (value / 100).toFixed(2)
}

function formOf(plan: AdminPlan): FormState {
    return {
        name: plan.name,
        description: plan.description ?? '',
        priceYuan: priceText(plan.price_cents),
        periodDays: String(plan.period_days || ''),
        sortOrder: String(plan.sort_order),
        enabled: plan.enabled,
    }
}

export function PlanCard({
    plan,
    busy,
    onEdit,
    onToggle,
}: {
    plan: AdminPlan
    busy: boolean
    onEdit: (plan: AdminPlan) => void
    onToggle: () => void
}) {
    return (
        <div className={plan.enabled ? 'card plan-card' : 'card plan-card plan-off'}>
            <div className="card-head">
                <h2 className="card-title">
                    <span className="icon-chip chip-amber">
                        <Icon name={PLAN_ICON} />
                    </span>
                    {plan.name}
                </h2>
                {plan.enabled ? <span className="badge badge-emerald">已上架</span> : <span className="badge badge-slate">已下架</span>}
            </div>
            <div className="plan-price-row">
                <span className="plan-price num">{money(plan.price_cents)}</span>
                <span className="plan-cycle">元 / {plan.period_days} 天</span>
            </div>
            <div className="kv">
                <span className="kv-k">套餐 ID</span>
                <span className="kv-v mono">{plan.id}</span>
            </div>
            <div className="kv">
                <span className="kv-k">排序</span>
                <span className="kv-v">
                    <span className="num">{plan.sort_order}</span>
                </span>
            </div>
            <div className="kv">
                <span className="kv-k">有效订阅</span>
                <span className="kv-v">
                    <span className="num">{plan.active_subscriptions}</span> 份
                </span>
            </div>
            <div className="row mt-8">
                <button className="btn btn-secondary btn-sm" type="button" onClick={() => onEdit(plan)}>
                    <Icon name="edit" />
                    编辑
                </button>
                <button
                    className={plan.enabled ? 'btn btn-ghost btn-sm' : 'btn btn-secondary btn-sm'}
                    type="button"
                    disabled={busy}
                    onClick={onToggle}
                >
                    {plan.enabled ? '下架' : '上架'}
                </button>
            </div>
        </div>
    )
}

/**
 * 套餐管理的无壳内容：独立路由（默认导出）与「系统配置 → 财务参数」一页平铺共用这一份内容，
 * 加载、保存、弹窗、权限全部只在这里写一遍；外壳只由下面那个默认导出提供。
 * 内容自带 PageHead、提示条与弹窗：调用方只给外壳容器，不要再包一层页头。
 */
export function PlansContent() {
    const [list, setList] = useState<AdminPlanList | null>(null)
    const [error, setError] = useState<string | null>(null)
    const [busy, setBusy] = useState<string | null>(null)
    const [message, setMessage] = useState<{ tone: 'info' | 'danger'; text: string } | null>(null)
    const [editing, setEditing] = useState<AdminPlan | 'new' | null>(null)
    const [form, setForm] = useState<FormState>(EMPTY_FORM)
    const [formError, setFormError] = useState<string | null>(null)

    const load = useCallback(async () => {
        setError(null)
        try {
            setList(await adminApi.listPlans())
        } catch (err) {
            setError(err instanceof Error ? err.message : '套餐列表读取失败，请稍后重试')
        }
    }, [])

    useEffect(() => {
        void load()
    }, [load])

    const openCreate = () => {
        setForm(EMPTY_FORM)
        setFormError(null)
        setEditing('new')
    }

    const openEdit = (plan: AdminPlan) => {
        setForm(formOf(plan))
        setFormError(null)
        setEditing(plan)
    }

    const closeDialog = () => {
        setEditing(null)
        setFormError(null)
    }

    const submit = async () => {
        const cents = yuanToCents(form.priceYuan)
        if (!form.name.trim()) {
            setFormError('套餐名称不能为空')
            return
        }
        if (cents === null) {
            setFormError('价格请填非负数字，最多两位小数')
            return
        }
        if (!INTEGER_PATTERN.test(form.periodDays.trim()) || Number(form.periodDays) < 1) {
            setFormError('计费周期请填大于 0 的整数天')
            return
        }
        if (!INTEGER_PATTERN.test(form.sortOrder.trim())) {
            setFormError('排序请填整数')
            return
        }
        if (form.description.trim().length > DESCRIPTION_LIMIT) {
            setFormError(`套餐描述最多 ${DESCRIPTION_LIMIT} 个字`)
            return
        }
        const period = daysToPeriod(Number(form.periodDays))
        const payload = {
            name: form.name.trim(),
            description: form.description.trim() || null,
            price_cents: cents,
            period_unit: period.period_unit,
            period_count: period.period_count,
            sort_order: Number(form.sortOrder),
            enabled: form.enabled,
        }
        setBusy('save')
        setMessage(null)
        setFormError(null)
        try {
            const result = editing === 'new' ? await adminApi.createPlan(payload) : await adminApi.updatePlan(String((editing as AdminPlan).id), payload)
            setMessage({ tone: 'info', text: result.message })
            closeDialog()
            await load()
        } catch (err) {
            setFormError(err instanceof Error ? err.message : '保存没有成功，请稍后重试')
        } finally {
            setBusy(null)
        }
    }

    const toggle = async (plan: AdminPlan) => {
        setBusy(plan.id)
        setMessage(null)
        try {
            const result = await adminApi.togglePlan(plan.id, !plan.enabled)
            setMessage({ tone: 'info', text: result.message })
            await load()
        } catch (err) {
            setMessage({ tone: 'danger', text: err instanceof Error ? err.message : '上下架没有成功，请稍后重试' })
        } finally {
            setBusy(null)
        }
    }

    const plans = list?.items || []
    const title = editing === 'new' ? '新增套餐' : editing ? `编辑套餐 · ${editing.name}` : ''

    return (
        <>
            <PageHead
                title="套餐管理"
                desc="三档订阅套餐的周期、价格、排序与启停状态。下架套餐保留历史订阅，用户端不再展示。"
                actions={
                    <button className="btn btn-primary" type="button" onClick={openCreate}>
                        <Icon name="plus" />
                        新增套餐
                    </button>
                }
            />

            {error ? (
                <div className="card mt-16">
                    <ErrorState message={error} onRetry={() => void load()} />
                </div>
            ) : (
                <div className="grid-3 mt-16">
                    {plans.map((plan) => (
                        <PlanCard
                            key={plan.id}
                            plan={plan}
                            busy={busy === plan.id}
                            onEdit={openEdit}
                            onToggle={() => void toggle(plan)}
                        />
                    ))}
                    {!plans.length ? (
                        <div className="card">
                            <EmptyState title="还没有套餐档位" message="点右上角「新增套餐」创建第一个档位。" />
                        </div>
                    ) : null}
                </div>
            )}

            <div className="card mt-16">
                <CardTitle icon="alert" hint="不可逆操作需二次确认">
                    套餐规则
                </CardTitle>
                <ul className="small muted" style={{ margin: 0, paddingLeft: 20, lineHeight: 1.9 }}>
                    <li>已产生订阅的套餐不可删除，只能下架；下架后用户端下单页不再展示该档位。</li>
                    <li>改价只影响新订单，已产生的订单一律按原价结算，不做补差与退差。</li>
                    <li>排序值越小越靠前；同一排序值按创建时间升序展示。</li>
                </ul>
            </div>

            {message ? <Notice tone={message.tone}>{message.text}</Notice> : null}

            <AdminModal
                show={editing !== null}
                icon={PLAN_ICON}
                title={title}
                note="已产生订阅的套餐不可删除，只能下架。"
                onClose={closeDialog}
                footer={
                    <>
                        <button className="btn btn-ghost" type="button" onClick={closeDialog}>
                            取消
                        </button>
                        <button className="btn btn-primary" type="button" disabled={busy === 'save'} onClick={() => void submit()}>
                            {busy === 'save' ? '保存中…' : '保存'}
                        </button>
                    </>
                }
            >
                <div className="grid-2">
                    <div>
                        <label className="field-label">套餐名称</label>
                        <span className="input-wrap w-full">
                            <input
                                className="input"
                                type="text"
                                value={form.name}
                                onChange={(event) => setForm({ ...form, name: event.target.value })}
                            />
                            <button className="input-clear" type="button" aria-label="清除" onClick={() => setForm({ ...form, name: '' })}>
                                <Icon name="close" />
                            </button>
                        </span>
                    </div>
                    <div>
                        <label className="field-label">价格（元）</label>
                        <span className="input-wrap w-full">
                            <input
                                className="input num"
                                type="text"
                                value={form.priceYuan}
                                onChange={(event) => setForm({ ...form, priceYuan: event.target.value })}
                            />
                            <button className="input-clear" type="button" aria-label="清除" onClick={() => setForm({ ...form, priceYuan: '' })}>
                                <Icon name="close" />
                            </button>
                        </span>
                        <p className="tiny muted mt-8" style={{ marginBottom: 0 }}>
                            以整数分存储，展示时换算为元。
                        </p>
                    </div>
                    <div>
                        <label className="field-label">计费周期（天）</label>
                        <span className="input-wrap w-full">
                            <input
                                className="input num"
                                type="text"
                                value={form.periodDays}
                                onChange={(event) => setForm({ ...form, periodDays: event.target.value })}
                            />
                            <button className="input-clear" type="button" aria-label="清除" onClick={() => setForm({ ...form, periodDays: '' })}>
                                <Icon name="close" />
                            </button>
                        </span>
                    </div>
                    <div>
                        <label className="field-label">排序</label>
                        <span className="input-wrap w-full">
                            <input
                                className="input num"
                                type="text"
                                value={form.sortOrder}
                                onChange={(event) => setForm({ ...form, sortOrder: event.target.value })}
                            />
                            <button className="input-clear" type="button" aria-label="清除" onClick={() => setForm({ ...form, sortOrder: '' })}>
                                <Icon name="close" />
                            </button>
                        </span>
                    </div>
                </div>
                <div className="mt-16">
                    <label className="field-label">套餐描述</label>
                    <textarea
                        className="textarea"
                        rows={3}
                        maxLength={DESCRIPTION_LIMIT}
                        placeholder="选填，展示在用户端套餐卡片上"
                        value={form.description}
                        onChange={(event) => setForm({ ...form, description: event.target.value })}
                    />
                    <p className="tiny muted mt-8" style={{ marginBottom: 0 }}>
                        选填，最多 {DESCRIPTION_LIMIT} 字；留空则用户端不显示该行。
                    </p>
                </div>
                <div className="kv mt-16">
                    <span className="kv-k">启用状态</span>
                    <span className="kv-v">
                        <span
                            role="switch"
                            aria-checked={form.enabled}
                            className={form.enabled ? 'switch on' : 'switch'}
                            onClick={() => setForm({ ...form, enabled: !form.enabled })}
                        />
                    </span>
                </div>
                <div className="admin-alert mt-16">
                    <Icon name="alert" />
                    <div>改价只影响新订单，已产生的订单一律按原价结算。</div>
                </div>
                {formError ? <Notice tone="danger">{formError}</Notice> : null}
                {editing && editing !== 'new' ? (
                    <Kv label="最近更新">
                        <span className="mono">{stamp(editing.updated_at)}</span>
                    </Kv>
                ) : null}
            </AdminModal>
        </>
    )
}

export default function AdminPlans() {
    return (
        <AdminConsole
            active="plans"
            title="套餐管理"
            subtitle="档位 · 周期 · 价格 · 上下架"
            crumb="财务 / 套餐管理"
        >
            <PlansContent />
        </AdminConsole>
    )
}
