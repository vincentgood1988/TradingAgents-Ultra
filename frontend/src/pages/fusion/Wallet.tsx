/**
 * 钱包与提现（/wallet）
 *
 * 订阅到期后**仍可用**：这是用户自己的钱，不随订阅状态冻结。
 * 读 `/v1/billing/wallet`（余额/冻结/限额/银行卡/实名状态）、`/v1/billing/wallet/ledger`（流水）、
 * `/v1/billing/withdraw`（提现记录）；提交提现走 `POST /v1/billing/withdraw`，金额按分提交。
 * 提现受理后金额从可用余额挪到冻结，两者之和不变——页面上直接展示这三个数。
 */
import { Fragment, useCallback, useEffect, useState, type ReactNode } from 'react'
import { Link } from 'react-router-dom'
import { ArrowRight, Landmark, Wallet as WalletIcon } from 'lucide-react'

import Badge, { type BadgeTone } from '@/components/ui/Badge'
import Btn from '@/components/ui/Btn'
import Card from '@/components/ui/Card'
import EmptyState from '@/components/ui/EmptyState'
import Field from '@/components/ui/Field'
import IconChip from '@/components/ui/IconChip'
import UserPageHead from '@/components/fusion/UserPageHead'
import { billingApi, type LedgerBody, type WalletBody, type WalletCard, type WithdrawBody, type WithdrawInput } from '@/services/billingApi'
import { centsToYuan, yuanToCents } from '@/utils/money'
import { stampText } from '@/utils/stamp'

/**
 * 一人一卡：已绑卡时自动回填那张卡，用户删掉回填值后不再回填（改走二次绑定）。
 *
 * 回填的是 id，卡列表却会随提现提交后的 load() 重新取一次；旧 id 可能已经不在列表里
 * （换卡覆盖了同一行）。那种 id 不能原样交出：否则 cardId 有值、boundCard 找不着，
 * 回填块渲染成空，界面卡在中间态。列表里查不到就当作没选过，有卡就退回第一张。
 */
export function pickedCardId(cards: WalletCard[], choice: string | null): string {
    if (choice === '') {
        return ''
    }
    if (choice !== null && cards.some((card) => card.id === choice)) {
        return choice
    }
    return cards[0]?.id ?? ''
}

/** 收款银行卡这一格的标题：回填块与加载 / 失败占位共用，三种形态换进换出时标题与高度都一致。 */
const BANK_CARD_LABEL = '收款银行卡'

/**
 * 回填两个只读框：户名（张*）与卡号（**** 1111）都取后端下发的脱敏值，`readOnly` 让用户改不了。
 * 完整卡号与完整姓名都不进页面——后端只下发脱敏值（见 billing.py 的 CARD_FIELDS）。
 * 换卡由表单下方那行「换卡」入口完成：清空回填即回到填新卡分支，同卡号丢弃、不同卡号覆盖。
 */
export function BoundCardField({ card }: { card: WalletCard | undefined }) {
    if (!card) {
        return null
    }
    return (
        <div>
            <Field label="持卡人姓名" value={card.holder_masked} readOnly />
            <Field label="银行卡号" value={card.card_display} readOnly />
        </div>
    )
}

/** 提现记录与钱包流水：窗口按恰好 5 行定高，行照原样全渲染，多出来的靠容器内滚动查看。 */
export const RECENT_ROWS = 5
/** 单行 <tr> 的实测高度：13px 字号 + 上下各 9px 内边距 + 1px 分隔线（Chromium 量得 39.8）。 */
export const ROW_HEIGHT = 39.8
/** 表头 <th> 的实测高度：12px 字号 + 上下各 8px 内边距 + 1px 分隔线（Chromium 量得 35.7）。 */
export const HEAD_HEIGHT = 35.7
/** 窗口高度 = 表头 + 5 行：多了就滚，少了按内容收缩（max-height，不是 height）。 */
export const ROW_WINDOW_MAX_HEIGHT = HEAD_HEIGHT + ROW_HEIGHT * RECENT_ROWS

export interface WindowTableProps<T> {
    items: T[]
    rowKey: (item: T) => string
    head: ReactNode
    row: (item: T) => ReactNode
}

export function WindowTable<T>({ items, rowKey, head, row }: WindowTableProps<T>) {
    const scroll = items.length > RECENT_ROWS
    return (
        <div
            className="table-scroll"
            data-row-window={scroll ? 'scroll' : 'fit'}
            data-row-window-rows={items.length}
            style={{ maxHeight: ROW_WINDOW_MAX_HEIGHT, overflowY: scroll ? 'auto' : 'visible' }}
        >
            <table className="table">
                <thead>
                    <tr>{head}</tr>
                </thead>
                <tbody>
                    {items.map((item) => (
                        <Fragment key={rowKey(item)}>{row(item)}</Fragment>
                    ))}
                </tbody>
            </table>
        </div>
    )
}

const STATUS_TONES: Record<string, BadgeTone> = {
    pending: 'amber',
    reviewing: 'amber',
    large_review: 'violet',
    approved: 'emerald',
    paid: 'emerald',
    rejected: 'rose',
}

export default function Wallet() {
    const [wallet, setWallet] = useState<WalletBody | null>(null)
    const [ledger, setLedger] = useState<LedgerBody | null>(null)
    const [withdrawals, setWithdrawals] = useState<WithdrawBody | null>(null)
    const [busy, setBusy] = useState(false)
    const [error, setError] = useState('')
    const [notice, setNotice] = useState('')
    const [amount, setAmount] = useState('')
    const [cardChoice, setCardChoice] = useState<string | null>(null)
    const [holder, setHolder] = useState('')
    const [cardNo, setCardNo] = useState('')

    const load = useCallback(async () => {
        setBusy(true)
        try {
            const [walletBody, ledgerBody, withdrawBody] = await Promise.all([
                billingApi.wallet(),
                billingApi.ledger(),
                billingApi.withdrawals(),
            ])
            setWallet(walletBody)
            setLedger(ledgerBody)
            setWithdrawals(withdrawBody)
            setError('')
        } catch (exc) {
            setError(exc instanceof Error ? exc.message : '钱包数据读取失败')
        } finally {
            setBusy(false)
        }
    }, [])

    useEffect(() => {
        void load()
    }, [load])

    /** 提交提现：回填的卡直接引用；删掉回填值后按新卡提交，同卡号丢弃、不同卡号覆盖（加密由后端负责） */
    const submit = async () => {
        const cents = yuanToCents(amount)
        if (cents === null || cents <= 0) {
            setError('提现金额请填写大于 0 的数字')
            return
        }
        const payload: WithdrawInput = { amount_cents: cents }
        if (cardId) {
            payload.card_id = cardId
        } else {
            if (!holder.trim() || !cardNo.trim()) {
                setError('请填写持卡人与卡号，或保留已绑定的银行卡')
                return
            }
            payload.card = { holder_name: holder.trim(), card_no: cardNo.trim() }
        }
        setBusy(true)
        setNotice('')
        try {
            const body = await billingApi.withdraw(payload)
            setNotice(body.message)
            setAmount('')
            setHolder('')
            setCardNo('')
            setCardChoice(null)
            setError('')
            await load()
        } catch (exc) {
            setError(exc instanceof Error ? exc.message : '提现申请提交失败')
        } finally {
            setBusy(false)
        }
    }

    /** 删掉回填值＝改走二次绑定：两个新卡输入框要跟着清空，不能留着上次输入的内容。 */
    const clearBackfill = () => {
        setCardChoice('')
        setHolder('')
        setCardNo('')
    }

    const cards = wallet?.cards ?? []
    const cardId = pickedCardId(cards, cardChoice)
    const boundCard = cards.find((card) => card.id === cardId)
    const limits = wallet?.limits

    /**
     * 钱包数据还没到时的银行卡区域占位：标题与回填块共用同一份常量，换进换出时格子高度不跳。
     * 读取失败就别再挂着「加载中」，那一格跟着报失败态——文案只说数据读取失败，
     * 因为 `error` 是三个请求共用的，单看它分不出是哪一路挂了。
     */
    const cardPlaceholder = (
        <div>
            <span className="field-label">{BANK_CARD_LABEL}</span>
            <EmptyState
                state={error ? 'error' : 'loading'}
                title={error ? '数据读取失败' : ''}
                description={error ? '刷新页面或点右上角刷新后重试' : undefined}
            />
        </div>
    )

    return (
        <div>
            <UserPageHead
                title="钱包与提现"
                description="推广佣金到账后进入可用余额；提现申请提交即冻结，审批通过后打款，驳回则原路解冻。"
                badges={wallet ? <Badge tone="blue">实名：{wallet.realname.status_label}</Badge> : null}
                onRefresh={() => { void load() }}
                busy={busy}
            />

            {error && (
                <Card className="mt-16">
                    <EmptyState state="error" title="钱包数据读取失败" description={error} />
                </Card>
            )}
            {notice && (
                <Card className="mt-16">
                    <div className="row">
                        <Badge tone="emerald">已提交</Badge>
                        <span>{notice}</span>
                    </div>
                </Card>
            )}

            <div className="grid-3 mt-16">
                <Card>
                    <span className="field-label">可用余额（元）</span>
                    <div className="num" style={{ fontSize: 24 }}>{centsToYuan(wallet?.balance_cents)}</div>
                </Card>
                <Card>
                    <span className="field-label">冻结中（元）</span>
                    <div className="num" style={{ fontSize: 24 }}>{centsToYuan(wallet?.frozen_cents)}</div>
                </Card>
                <Card>
                    <span className="field-label">合计（元）</span>
                    <div className="num" style={{ fontSize: 24 }}>{centsToYuan(wallet?.total_cents)}</div>
                </Card>
            </div>

            <Card
                className="mt-16"
                title="申请提现"
                icon={<IconChip tone="emerald"><WalletIcon /></IconChip>}
                hint={
                    limits
                        ? `单笔 ${centsToYuan(limits.min_cents)} ~ ${centsToYuan(limits.max_cents)} 元`
                        : '读取限额中'
                }
            >
                <div className="grid-3">
                    <Field
                        label="提现金额（元）"
                        value={amount}
                        placeholder="例如 100.00"
                        inputMode="decimal"
                        onChange={(event) => setAmount(event.target.value)}
                    />
                    {wallet === null ? (
                        cardPlaceholder
                    ) : boundCard ? (
                        <BoundCardField card={boundCard} />
                    ) : (
                        <>
                            <Field
                                label="持卡人姓名"
                                value={holder}
                                placeholder="与实名认证一致"
                                onChange={(event) => setHolder(event.target.value)}
                            />
                            <Field
                                label="银行卡号"
                                value={cardNo}
                                placeholder="12 ~ 19 位数字"
                                inputMode="numeric"
                                onChange={(event) => setCardNo(event.target.value)}
                            />
                        </>
                    )}
                </div>
                {wallet !== null && boundCard ? (
                    <div className="row mt-8">
                        <span className="tiny muted">
                            {boundCard.bank_name ? `${boundCard.bank_name} · ` : ''}一人一张，换卡即覆盖
                        </span>
                        <Btn variant="ghost" size="sm" aria-label="删除已回填的银行卡" onClick={clearBackfill}>
                            换卡
                        </Btn>
                    </div>
                ) : null}
                <div className="row mt-12">
                    <Btn variant="primary" size="sm" onClick={() => { void submit() }} disabled={busy}>
                        提交提现申请
                    </Btn>
                    <Link className="btn btn-ghost btn-sm" to="/wallet/realname">
                        实名认证
                        <ArrowRight size={14} />
                    </Link>
                    <span className="tiny muted">银行卡户名需与实名认证的姓名一致。</span>
                </div>
            </Card>

            <Card
                className="mt-16"
                title="提现记录"
                icon={<IconChip tone="amber"><Landmark /></IconChip>}
                hint={`共 ${withdrawals?.total ?? 0} 条`}
            >
                {withdrawals === null ? (
                    <EmptyState state="loading" title="" />
                ) : withdrawals.items.length === 0 ? (
                    <EmptyState state="empty" title="还没有提现记录" description="提交提现申请后会出现在这里。" />
                ) : (
                    <WindowTable
                        items={withdrawals.items}
                        rowKey={(row) => row.id}
                        head={
                            <>
                                <th>金额（元）</th>
                                <th>银行卡</th>
                                <th>状态</th>
                                <th>提交时间</th>
                                <th>备注</th>
                            </>
                        }
                        row={(row) => (
                            <tr>
                                <td className="num">{centsToYuan(row.amount_cents)}</td>
                                <td className="mono">{row.card_display ?? '—'}</td>
                                <td>
                                    <Badge tone={STATUS_TONES[row.status] ?? 'slate'}>{row.status_label}</Badge>
                                </td>
                                <td className="num">{stampText(row.created_at)}</td>
                                <td>{row.reject_reason ?? '—'}</td>
                            </tr>
                        )}
                    />
                )}
            </Card>

            <Card className="mt-16" title="钱包流水" icon={<IconChip tone="violet"><WalletIcon /></IconChip>}
                hint={`共 ${ledger?.total ?? 0} 条`}>
                {ledger === null ? (
                    <EmptyState state="loading" title="" />
                ) : ledger.items.length === 0 ? (
                    <EmptyState state="empty" title="还没有流水" description="佣金入账、提现冻结与打款都会在这里留痕。" />
                ) : (
                    <WindowTable
                        items={ledger.items}
                        rowKey={(row) => row.id}
                        head={
                            <>
                                <th>时间</th>
                                <th>类型</th>
                                <th>金额（元）</th>
                                <th>余额（元）</th>
                                <th>备注</th>
                            </>
                        }
                        row={(row) => (
                            <tr>
                                <td className="num">{stampText(row.created_at)}</td>
                                <td>{row.kind_label}</td>
                                <td className="num">{centsToYuan(row.amount_cents)}</td>
                                <td className="num">{centsToYuan(row.balance_after_cents)}</td>
                                <td>{row.remark ?? '—'}</td>
                            </tr>
                        )}
                    />
                )}
            </Card>
        </div>
    )
}