import { describe, expect, it } from 'vitest'
import { renderToStaticMarkup } from 'react-dom/server'
import { MemoryRouter } from 'react-router-dom'

import type { AdminCommissionRecord, AdminCommissionRules, AdminWithdrawal } from '@/services/adminApi'

import AdminCommissionRecords, { SETTLE_CONFIRM_TEXT, SettleConfirmDialog, settleSummary } from '@/pages/admin/CommissionRecords'
import AdminOrders from '@/pages/admin/Orders'
import CommissionRulesPage, { ExampleCard, SettingsCard, boundsAreMonotonic, ratioFor, tiersToPayload } from '@/pages/admin/CommissionRules'
import AdminInvites from '@/pages/admin/Invites'
import AdminWithdrawals, { actionsFor, realnameBadge, withdrawalBadge } from '@/pages/admin/Withdrawals'
import { money } from '@/pages/admin/adminUi'

function render(ui: JSX.Element) {
    return renderToStaticMarkup(<MemoryRouter>{ui}</MemoryRouter>)
}

const rulesHtml = render(<CommissionRulesPage />)
const recordsHtml = render(<AdminCommissionRecords />)
const withdrawalsHtml = render(<AdminWithdrawals />)
const invitesHtml = render(<AdminInvites />)
const ordersHtml = render(<AdminOrders />)

const RULES: AdminCommissionRules = {
    tiers: [
        { tier: 1, min_invitee: 0, max_invitee: 0, ratio_bp: 0, ratio_percent: '0' },
        { tier: 2, min_invitee: 1, max_invitee: 9, ratio_bp: 2000, ratio_percent: '20' },
        { tier: 3, min_invitee: 10, max_invitee: null, ratio_bp: 3000, ratio_percent: '30' },
    ],
    unlock_days: 7,
    updated_at: '2026-10-30T09:12:00+00:00',
    updated_by: 'ops@example.com',
    settings: {
        unlock_days: 7,
        trial_counted: false,
        refund_revokes: true,
        settle_batch: '手动触发 · 到期自动可结',
        min_withdraw_cents: 10000,
        max_withdraw_cents: 500000,
        large_threshold_cents: 50000,
    },
    viewer: { email: 'ops@example.com' },
}

const WITHDRAWAL: AdminWithdrawal = {
    id: 'WDR-20261026-1038',
    user_id: 'U-20260805-0182',
    email: 'hu***@example.com',
    amount_cents: 500000,
    amount_yuan: '5000.00',
    card_id: 'CARD-1',
    card_tail: '6217',
    card_display: '**** 6217',
    bank_name: '招商银行',
    realname_status: '已通过',
    approval_level: 'two_grade',
    approval_label: '两级',
    status: 'large_review',
    status_label: '大额复审',
    reviewer_id: 'ops@example.com',
    large_reviewer_id: null,
    reject_reason: null,
    voucher_path: null,
    created_at: '2026-10-26T10:38:00+00:00',
    reviewed_at: '2026-10-26T11:00:00+00:00',
    paid_at: null,
    approval_chain: [
        { step: '提交申请', actor: 'U-20260805-0182', at: '2026-10-26T10:38:00+00:00', result: '已提交' },
        { step: '一级审批', actor: 'ops@example.com', at: '2026-10-26T11:00:00+00:00', result: '转大额复审' },
    ],
}

function columnOrder(html: string, columns: string[]) {
    const head = html.slice(html.indexOf('<thead>'), html.indexOf('</thead>'))
    let cursor = -1
    for (const column of columns) {
        const at = head.indexOf(`<th>${column}</th>`)
        expect(at).toBeGreaterThan(cursor)
        cursor = at
    }
}

describe('佣金规则页', () => {
    it('renders the five reference columns in order under the console shell', () => {
        columnOrder(rulesHtml, ['档位', '人数下限', '人数上限', '佣金比例', '操作'])
        for (const className of ['layout-main main-admin', 'page-head', 'page-head-row', 'grid-2 mt-16', 'table-scroll', 'table-actions', 'admin-alert']) {
            expect(rulesHtml).toContain(className)
        }
        expect(rulesHtml).toContain('分档规则')
        expect(rulesHtml).toContain('新增档位')
        expect(rulesHtml).toContain('重置为默认')
        expect(rulesHtml).toContain('边界必须单调递增')
        expect(rulesHtml).toContain('兜底档位不可删除')
        expect(rulesHtml).toContain('示例计算')
        expect(rulesHtml).not.toContain('PLAN-MONTH-30')
    })

    it('renders the settlement settings card with the reference wording', () => {
        // 开关值由页面从配置中心读来后传入：这里显式给 true，不再依赖组件的默认值
        const html = renderToStaticMarkup(<SettingsCard rules={RULES} tiersEnabled onToggle={() => undefined} />)
        expect(html).toContain('结算设置')
        expect(html).toContain('kv-k')
        expect(html).toContain('T+7 天（订单支付后 7 天解冻）')
        // 「免费试用是否计入」已是真开关：初始态关闭，不再是只读徽标
        expect(html).toContain('aria-label="免费试用计入佣金开关"')
        expect(html).toContain('aria-checked="false"')
        expect(html).not.toContain('badge badge-rose">否')
        expect(html).toContain('自动撤销并扣回')
        expect(html).toContain('100.00')
        expect(html).toContain('5,000.00')
        expect(html).toContain('手动触发 · 到期自动可结')
        expect(html).toContain('switch on')
    })

    it('computes the example commission from the tier ratio in cents', () => {
        const tiers = RULES.tiers.map((tier) => ({ min_invitee: tier.min_invitee, max_invitee: tier.max_invitee, ratio_bp: tier.ratio_bp }))
        const html = renderToStaticMarkup(<ExampleCard tiers={tiers} invitees={8} orderCents={99900} />)
        expect(html).toContain('card card-soft admin-example')
        expect(html).toContain('20%')
        expect(html).toContain('999.00')
        expect(html).toContain('199.80')
        expect(ratioFor(tiers, 52).ratio_bp).toBe(3000)
    })

    it('turns percent drafts into basis points and rejects non-monotonic bounds', () => {
        const payload = tiersToPayload([
            { minInvitee: '0', maxInvitee: '0', ratioPercent: '0' },
            { minInvitee: '1', maxInvitee: '9', ratioPercent: '20' },
            { minInvitee: '10', maxInvitee: '', ratioPercent: '30' },
        ])
        expect(payload).toEqual([
            { min_invitee: 0, max_invitee: 0, ratio_bp: 0 },
            { min_invitee: 1, max_invitee: 9, ratio_bp: 2000 },
            { min_invitee: 10, max_invitee: null, ratio_bp: 3000 },
        ])
        expect(boundsAreMonotonic(payload)).toBe(true)
        expect(boundsAreMonotonic([{ min_invitee: 0, max_invitee: 9 }, { min_invitee: 5, max_invitee: null }])).toBe(false)
        expect(boundsAreMonotonic([{ min_invitee: 10, max_invitee: null }, { min_invitee: 10, max_invitee: null }])).toBe(false)
    })
})

describe('佣金流水页', () => {
    it('renders the eight reference columns, the yuan badge and the settle action', () => {
        columnOrder(recordsHtml, ['推广人', '被推广人 ID', '关联订单号', '订单金额（元）', '佣金比例', '佣金金额（元）', '状态', '解冻时间'])
        expect(recordsHtml).toContain('金额单位：元')
        expect(recordsHtml).toContain('立即结算')
        expect(recordsHtml).toContain('导出 CSV')
        expect(recordsHtml).toContain('filter-bar')
        expect(recordsHtml).toContain('table-scroll')
        expect(recordsHtml).toContain('pager-info')
        expect(recordsHtml).toContain('colSpan="9"')
        expect(recordsHtml).not.toContain('PAY-ALIPAY-20261026143012-8F3K2A')
        // 结算要二次确认：未点按钮时不弹窗
        expect(recordsHtml).not.toContain('确认立即结算')
    })

    it('shows the settle result and asks for confirmation before settling', () => {
        expect(
            settleSummary({ accrued_count: 0, settled_count: 2, total_cents: 19980, settled: [], accrued: [] })
        ).toBe('已结算 2 笔，合计 199.80 元')
        const dialog = renderToStaticMarkup(
            <SettleConfirmDialog show busy={false} onClose={() => undefined} onConfirm={() => undefined} />
        )
        expect(dialog).toContain('确认立即结算')
        expect(dialog).toContain(SETTLE_CONFIRM_TEXT)
        expect(dialog).toContain('确认结算')
        expect(dialog).toContain('取消')
    })
})

describe('提现审批页', () => {
    it('renders the nine reference columns and never shows a raw card or holder', () => {
        columnOrder(withdrawalsHtml, ['单号', '用户', '金额（元）', '银行卡', '实名状态', '审批层级', '状态', '申请时间', '操作'])
        expect(withdrawalsHtml).toContain('filter-bar')
        expect(withdrawalsHtml).toContain('input-wrap fw-md')
        // 金额下限筛选已删：筛选区不再出现这个字段与请求参数
        expect(withdrawalsHtml).not.toContain('金额下限')
        expect(withdrawalsHtml).toContain('badge badge-amber')
        expect(withdrawalsHtml).toContain('colSpan="9"')
        expect(withdrawalsHtml).not.toContain('card_no')
        expect(withdrawalsHtml).not.toContain('holder_name')
        expect(withdrawalBadge('large_review')).toBe('badge badge-rose')
        expect(realnameBadge('已通过')).toBe('badge badge-emerald')
        expect(realnameBadge('未提交')).toBe('badge badge-slate')
    })

    it('only offers the actions the current state allows', () => {
        const handlers = {
            approve: () => undefined,
            review: () => undefined,
            reject: () => undefined,
            voucher: () => undefined,
            paid: () => undefined,
            detail: () => undefined,
        }
        const pending = renderToStaticMarkup(<>{actionsFor({ ...WITHDRAWAL, status: 'pending' }, handlers)}</>)
        expect(pending).toContain('data-tip="审批"')
        expect(pending).toContain('data-tip="驳回"')
        expect(pending).not.toContain('data-tip="复审"')

        const large = renderToStaticMarkup(<>{actionsFor(WITHDRAWAL, handlers)}</>)
        expect(large).toContain('data-tip="复审"')

        const approved = renderToStaticMarkup(<>{actionsFor({ ...WITHDRAWAL, status: 'approved' }, handlers)}</>)
        expect(approved).toContain('data-tip="上传凭证"')
        expect(approved).toContain('data-tip="先上传凭证再打款"')
        expect(approved).toContain('disabled')

        const ready = renderToStaticMarkup(
            <>{actionsFor({ ...WITHDRAWAL, status: 'approved', voucher_path: '/vouchers/a.png' }, handlers)}</>
        )
        expect(ready).toContain('data-tip="打款"')

        const paid = renderToStaticMarkup(<>{actionsFor({ ...WITHDRAWAL, status: 'paid' }, handlers)}</>)
        expect(paid).toContain('data-tip="查看凭证"')
    })
})

function channelOptionsOf(html: string): string[][] {
    const section = html.split('>渠道<')[1]?.split('</select>')[0] || ''
    return [...section.matchAll(/<option value="([^"]*)"[^>]*>([^<]*)<\/option>/g)]
        .map((match) => [match[1], match[2]])
}

describe('支付订单页 · 渠道下拉白名单', () => {
    it('只暴露全部渠道 / 微信支付 / 支付宝 / 人工核销四项', () => {
        expect(channelOptionsOf(ordersHtml)).toEqual([
            ['', '全部渠道'],
            ['wechatpay', '微信支付'],
            ['alipay', '支付宝'],
            ['manual', '人工核销'],
        ])
    })

    it('渠道区多出任何第四项都会被这条断言抓到', () => {
        const injected = ordersHtml.replace(
            '<option value="manual">人工核销</option>',
            '<option value="manual">人工核销</option><option value="stripe">Stripe</option>',
        )
        expect(channelOptionsOf(injected)).toEqual([
            ['', '全部渠道'],
            ['wechatpay', '微信支付'],
            ['alipay', '支付宝'],
            ['manual', '人工核销'],
            ['stripe', 'Stripe'],
        ])
    })
})

describe('邀请关系页', () => {
    it('renders the five reference columns and the state summary badge', () => {
        columnOrder(invitesHtml, ['推广人', '被推广人邮箱', '绑定时间', '首付时间', '是否有效'])
        expect(invitesHtml).toContain('filter-bar')
        expect(invitesHtml).toContain('导出 CSV')
        expect(invitesHtml).toContain('colSpan="5"')
        expect(invitesHtml).toContain('正在读取…')
    })
})

describe('金额换算', () => {
    it('keeps cents and yuan apart', () => {
        expect(money(19980)).toBe('199.80')
        expect(money(500000)).toBe('5,000.00')
        expect(money(0)).toBe('0.00')
    })
})
