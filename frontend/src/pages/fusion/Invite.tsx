/**
 * 我的邀请与佣金（/invite）
 *
 * 订阅到期后**仍可用**：推广收入与提现是用户自己的钱，不随订阅状态冻结。
 * 读 `/v1/billing/invite`：邀请关系分页 + 我的邀请汇总 + 佣金档位与合计。
 * 所有金额字段都是分，界面用 `centsToYuan` 转元。
 */
import { useCallback, useEffect, useRef, useState } from 'react'
import { CheckCircle2, Copy, Link2, Percent, Users, Wallet as WalletIcon } from 'lucide-react'

import Badge from '@/components/ui/Badge'
import Btn from '@/components/ui/Btn'
import Card from '@/components/ui/Card'
import EmptyState from '@/components/ui/EmptyState'
import IconChip from '@/components/ui/IconChip'
import Modal from '@/components/ui/Modal'
import UserPageHead from '@/components/fusion/UserPageHead'
import { billingApi, type InviteBody } from '@/services/billingApi'
import { centsToYuan } from '@/utils/money'
import { stampText } from '@/utils/stamp'

const STATE_TONES: Record<string, 'emerald' | 'amber' | 'slate'> = {
    effective: 'emerald',
    trial: 'amber',
    unpaid: 'slate',
}

/** 复制成功提示的存活时间（毫秒）；文案里的秒数由它换算，不手写 */
const COPY_HINT_MS = 2000

/** 复制按钮文案：进行中优先，其次是已复制，否则待复制 */
function copyLabelOf(copying: boolean, copied: boolean): string {
    if (copying) return '复制中…'
    return copied ? '已复制' : '复制链接'
}

/**
 * 邀请链接：后端配了 site_url 就用它拼好的链接，没配（null）时用当前站点兜底。
 * 兜底指向本仓真实存在的落地页 /login（本仓没有 /register 路由，指过去就是断链）；
 * 只在前端拼接，不改后端返回，也不假设部署域名。
 */
export function inviteLinkOf(inviteUrl: string | null | undefined, inviteCode: string): string {
    if (inviteUrl) return inviteUrl
    const origin = typeof window !== 'undefined' && window.location ? window.location.origin : ''
    return `${origin}/login?invite=${encodeURIComponent(inviteCode)}`
}

/**
 * 档位表的人数列：`0` / `1-9` / `10-29` / `50 以上`。
 * 只有下限（`max_invitee` 为空）时写「N 以上」；上下限都没给时写「不限」。
 */
function tierRangeText(minInvitee: number, maxInvitee: number | null): string {
    if (maxInvitee === null) return minInvitee > 0 ? `${minInvitee} 以上` : '不限'
    return maxInvitee <= minInvitee ? String(minInvitee) : `${minInvitee}-${maxInvitee}`
}

export default function Invite() {
    const [data, setData] = useState<InviteBody | null>(null)
    const [busy, setBusy] = useState(false)
    const [error, setError] = useState('')
    const [copied, setCopied] = useState(false)
    const [copyFailed, setCopyFailed] = useState(false)
    const [copying, setCopying] = useState(false)
    /** 档位表弹窗：徽标点击打开，数据是接口里的 commission.tiers */
    const [tiersOpen, setTiersOpen] = useState(false)
    /** 提示收起的定时器：连点只留最后一个，卸载时也要清掉 */
    const copyTimerRef = useRef<number | null>(null)

    useEffect(() => () => {
        if (copyTimerRef.current !== null) window.clearTimeout(copyTimerRef.current)
    }, [])

    const load = useCallback(async () => {
        setBusy(true)
        try {
            setData(await billingApi.invite())
            setError('')
        } catch (exc) {
            setError(exc instanceof Error ? exc.message : '邀请数据读取失败')
        } finally {
            setBusy(false)
        }
    }, [])

    useEffect(() => {
        void load()
    }, [load])

    const summary = data?.summary
    const commission = data?.commission
    const inviteCode = data?.invite_code ?? ''
    const inviteLink = inviteCode ? inviteLinkOf(data?.invite_url, inviteCode) : ''

    /** 复制成功才给「已复制」；剪贴板不可用（非安全上下文）或被拒时明说失败，不谎报。 */
    const copyInviteLink = async () => {
        if (typeof navigator === 'undefined' || !navigator.clipboard?.writeText) {
            setCopied(false)
            setCopyFailed(true)
            return
        }
        if (copyTimerRef.current !== null) {
            window.clearTimeout(copyTimerRef.current)
            copyTimerRef.current = null
        }
        setCopyFailed(false)
        setCopied(false)
        setCopying(true)
        try {
            await navigator.clipboard.writeText(inviteLink)
            setCopied(true)
            copyTimerRef.current = window.setTimeout(() => {
                copyTimerRef.current = null
                setCopied(false)
            }, COPY_HINT_MS)
        } catch {
            setCopyFailed(true)
        } finally {
            setCopying(false)
        }
    }

    return (
        <div>
            <UserPageHead
                title="我的邀请与佣金"
                description="邀请好友注册并付费后，按有效推广人数落档计佣；佣金到账后进钱包，可直接提现。"
                badges={
                    commission ? (
                        <button
                            type="button"
                            className="badge badge-violet"
                            style={{ cursor: 'pointer', border: 0 }}
                            aria-haspopup="dialog"
                            aria-expanded={tiersOpen}
                            onClick={() => setTiersOpen(true)}
                        >
                            当前第 {commission.tier} 档 · {commission.ratio_percent}%
                        </button>
                    ) : null
                }
                onRefresh={() => { void load() }}
                busy={busy}
            />

            {error && (
                <Card className="mt-16">
                    <EmptyState state="error" title="邀请数据读取失败" description={error} />
                </Card>
            )}

            <div className="grid-4 mt-16">
                <Card>
                    <span className="field-label">有效推广</span>
                    <div className="num" style={{ fontSize: 24 }}>{summary?.effective ?? 0}</div>
                    <p className="tiny muted m-0">已首付并计入档位</p>
                </Card>
                <Card>
                    <span className="field-label">试用中</span>
                    <div className="num" style={{ fontSize: 24 }}>{summary?.trial ?? 0}</div>
                    <p className="tiny muted m-0">尚未首付</p>
                </Card>
                <Card>
                    <span className="field-label">未付费</span>
                    <div className="num" style={{ fontSize: 24 }}>{summary?.unpaid ?? 0}</div>
                    <p className="tiny muted m-0">已注册未订阅</p>
                </Card>
                <Card>
                    <span className="field-label">累计佣金（元）</span>
                    <div className="num" style={{ fontSize: 24 }}>{centsToYuan(commission?.total_cents)}</div>
                    <p className="tiny muted m-0">含待解冻与冻结中</p>
                </Card>
            </div>

            <div className="grid-2 mt-16">
                <Card
                    title="邀请链接"
                    icon={<IconChip tone="violet"><Link2 /></IconChip>}
                    hint="好友通过此链接注册并首付后计佣"
                >
                    {inviteCode ? (
                        <>
                            <span className="field-label">邀请码</span>
                            <div className="mono" style={{ fontSize: 20, letterSpacing: 2 }}>{inviteCode}</div>
                            <span className="field-label mt-12">完整链接</span>
                            <div className="flex items-center gap-2">
                                <span className="tiny mono" style={{ wordBreak: 'break-all' }}>{inviteLink}</span>
                                <Btn size="sm" onClick={() => { void copyInviteLink() }} disabled={copying}>
                                    {copied ? <CheckCircle2 style={{ width: 12, height: 12 }} /> : <Copy style={{ width: 12, height: 12 }} />}
                                    {copyLabelOf(copying, copied)}
                                </Btn>
                            </div>
                            {copied ? <p className="tiny muted mt-8">链接已复制，{COPY_HINT_MS / 1000} 秒后提示消失。</p> : null}
                            {copyFailed ? (
                                <p className="tiny mt-8" role="alert" style={{ color: 'var(--rose-500)' }}>
                                    当前环境不支持一键复制，请手动选中链接复制。
                                </p>
                            ) : null}
                        </>
                    ) : error ? (
                        <EmptyState state="error" title="邀请码读取失败" description="请刷新页面后重试。" />
                    ) : data === null ? (
                        <EmptyState state="loading" title="" description="正在读取邀请码…" />
                    ) : (
                        <EmptyState state="empty" title="邀请码暂不可用" description="刷新页面重新获取；仍不可用请联系运营。" />
                    )}
                </Card>

                <Card
                    title="佣金统计"
                    icon={<IconChip tone="emerald"><WalletIcon /></IconChip>}
                    actions={
                        <span className="tiny muted">
                            档位比例 {commission?.ratio_percent ?? '0'}%｜佣金按订单实付金额乘以当前档位比例计算，
                            解冻后自动进钱包「可用余额」；订单退款时对应佣金一并撤销。有效推广人数只增不减，档位不会被下调。
                        </span>
                    }
                >
                    <div className="stack">
                        <div className="row-between">
                            <span className="field-label" style={{ marginBottom: 0 }}>已结算</span>
                            <span className="num">{centsToYuan(commission?.settled_cents)} 元</span>
                        </div>
                        <div className="row-between">
                            <span className="field-label" style={{ marginBottom: 0 }}>冻结中</span>
                            <span className="num">{centsToYuan(commission?.frozen_cents)} 元</span>
                        </div>
                        <div className="row-between">
                            <span className="field-label" style={{ marginBottom: 0 }}>待解冻</span>
                            <span className="num">{centsToYuan(commission?.pending_cents)} 元</span>
                        </div>
                    </div>
                </Card>
            </div>

            <Card
                className="mt-16"
                title="我的邀请"
                icon={<IconChip tone="blue"><Users /></IconChip>}
                hint={`共 ${data?.total ?? 0} 条`}
            >
                {data === null ? (
                    <EmptyState state="loading" title="" />
                ) : data.items.length === 0 ? (
                    <EmptyState
                        state="empty"
                        title="还没有邀请记录"
                        description="把注册链接发给好友，对方绑定为你的被推广人后会出现在这里。"
                    />
                ) : (
                    <div className="table-scroll">
                        <table className="table">
                            <thead>
                                <tr>
                                    <th>被推广人</th>
                                    <th>被邀请人邮箱</th>
                                    <th>绑定时间</th>
                                    <th>首付时间</th>
                                    <th>状态</th>
                                </tr>
                            </thead>
                            <tbody>
                                {data.items.map((row) => (
                                    <tr key={row.id}>
                                        <td className="mono">{row.invitee_user_id.slice(0, 8)}</td>
                                        <td>{row.invitee_email || '—'}</td>
                                        <td className="num">{stampText(row.bound_at)}</td>
                                        <td className="num">{stampText(row.first_paid_at)}</td>
                                        <td>
                                            <Badge tone={STATE_TONES[row.state] ?? 'slate'}>{row.state_label}</Badge>
                                        </td>
                                    </tr>
                                ))}
                            </tbody>
                        </table>
                    </div>
                )}
            </Card>

            <Modal
                open={tiersOpen}
                title="佣金档位"
                icon={<IconChip tone="violet"><Percent /></IconChip>}
                note="有效推广人 = 通过本人邀请码注册且完成首次付费的用户，试用与未付费不计入。"
                onClose={() => setTiersOpen(false)}
            >
                {commission ? (
                    <div className="table-scroll">
                        <table className="table">
                            <thead>
                                <tr>
                                    <th>有效推广人数</th>
                                    <th>佣金比例</th>
                                </tr>
                            </thead>
                            <tbody>
                                {commission.tiers.map((tier) => (
                                    <tr key={tier.tier}>
                                        <td>{tierRangeText(tier.min_invitee, tier.max_invitee)}</td>
                                        <td className="num">{tier.ratio_percent}%</td>
                                    </tr>
                                ))}
                            </tbody>
                        </table>
                    </div>
                ) : null}
            </Modal>
        </div>
    )
}