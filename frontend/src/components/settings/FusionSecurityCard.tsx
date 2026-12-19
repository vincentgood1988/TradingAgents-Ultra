import { useState } from 'react'
import { CheckCircle2, Copy, KeyRound, Loader2, ShieldCheck, Trash2 } from 'lucide-react'
import Badge from '@/components/ui/Badge'
import Btn from '@/components/ui/Btn'
import Card from '@/components/ui/Card'
import EmptyState from '@/components/ui/EmptyState'
import IconChip from '@/components/ui/IconChip'
import type { UserToken } from '@/types'

/** 令牌表格列定义（名称 / 创建时间 / 最近使用 / 操作） */
const TOKEN_COLUMNS: ReadonlyArray<{ key: string; label: string; right?: boolean }> = [
    { key: 'name', label: '名称' },
    { key: 'created_at', label: '创建时间' },
    { key: 'last_used_at', label: '最近使用' },
    { key: 'actions', label: '操作', right: true },
]

/** 令牌上限，与后端一致 */
const TOKEN_LIMIT = 10

const stamp = (value?: string | null): string => (value ? value.slice(0, 16).replace('T', ' ') : '—')

export interface FusionSecurityCardProps {
    tokens: UserToken[]
    tokensLoading: boolean
    tokenBusy: boolean
    tokenName: string
    onTokenNameChange: (value: string) => void
    /** 新建令牌的明文，只在当次展示 */
    issuedToken: string
    onCreateToken: () => void
    onRevokeToken: (id: string) => void
}

/** 设置页「安全与凭据」卡片：API 访问令牌列表 + 卡内创建令牌。 */
export default function FusionSecurityCard({
    tokens,
    tokensLoading,
    tokenBusy,
    tokenName,
    onTokenNameChange,
    issuedToken,
    onCreateToken,
    onRevokeToken,
}: FusionSecurityCardProps) {
    const [copied, setCopied] = useState(false)

    const copyIssued = () => {
        navigator.clipboard.writeText(issuedToken)
        setCopied(true)
        window.setTimeout(() => setCopied(false), 2000)
    }

    const limitReached = tokens.length >= TOKEN_LIMIT

    return (
        <Card
            className="mt-16"
            title="安全与凭据"
            icon={<IconChip tone="amber"><ShieldCheck /></IconChip>}
            hint="掩码存储 · 不回显明文"
        >
            <div className="row-between">
                <span className="field-label" style={{ marginBottom: 0 }}>API 访问令牌</span>
                {tokenBusy ? (
                    <span className="row tiny muted" style={{ gap: 4 }}>
                        <Loader2 className="animate-spin" style={{ width: 12, height: 12 }} />
                        处理中…
                    </span>
                ) : null}
            </div>
            <p className="tiny muted" style={{ margin: '4px 0 10px' }}>
                令牌用于外部客户端访问本系统接口，最多创建 10 个；创建后仅在当次展示，请立即复制保存。
            </p>

            {tokensLoading ? (
                <EmptyState state="loading" title="" description="正在读取令牌列表…" />
            ) : tokens.length === 0 ? (
                <EmptyState
                    state="empty"
                    title="还没有访问令牌"
                    description="在下方输入名称创建第一个令牌，创建后只在当次展示，请立即复制保存。"
                />
            ) : (
                <div className="table-scroll">
                    <table className="table">
                        <thead>
                            <tr>
                                {TOKEN_COLUMNS.map(column => (
                                    <th key={column.key} className={column.right ? 'right' : undefined}>
                                        {column.label}
                                    </th>
                                ))}
                            </tr>
                        </thead>
                        <tbody>
                            {tokens.map(token => (
                                <tr key={token.id}>
                                    <td>
                                        <div className="strong">{token.name}</div>
                                        <div className="tiny muted mono">
                                            {'•'.repeat(16)}{token.token_hint || '****'}
                                        </div>
                                    </td>
                                    <td className="mono muted">{stamp(token.created_at)}</td>
                                    <td className="mono muted">
                                        {token.last_used_at ? stamp(token.last_used_at) : '未使用'}
                                    </td>
                                    <td className="right">
                                        <Btn
                                            variant="ghost"
                                            size="sm"
                                            title="吊销令牌"
                                            disabled={tokenBusy}
                                            onClick={() => onRevokeToken(token.id)}
                                        >
                                            <Trash2 />
                                            吊销
                                        </Btn>
                                    </td>
                                </tr>
                            ))}
                        </tbody>
                    </table>
                </div>
            )}

            <div className="input-row">
                <input
                    className="input"
                    type="text"
                    value={tokenName}
                    placeholder="给新令牌起个名字，如：Open Claw"
                    onChange={event => onTokenNameChange(event.target.value)}
                />
                <Btn
                    variant="primary"
                    onClick={onCreateToken}
                    disabled={tokenBusy || !tokenName.trim() || limitReached}
                >
                    {tokenBusy ? <Loader2 className="animate-spin" /> : <KeyRound />}
                    创建令牌
                </Btn>
            </div>

            {issuedToken ? (
                <div className="card-soft mt-12" style={{ padding: 12 }}>
                    <div className="row-between">
                        <Badge tone="emerald">新令牌（仅本次展示）</Badge>
                        <Btn variant="ghost" size="sm" title="复制新令牌" onClick={copyIssued}>
                            {copied ? <CheckCircle2 /> : <Copy />}
                            复制
                        </Btn>
                    </div>
                    <code className="mono small" style={{ wordBreak: 'break-all' }}>{issuedToken}</code>
                    <p className="tiny muted" style={{ margin: '8px 0 0' }}>
                        关闭或刷新本页后只能看到令牌名称，请立即复制保存。
                    </p>
                </div>
            ) : null}

            <p className="tiny muted" style={{ margin: '8px 0 0' }}>
                {limitReached
                    ? `已达到令牌上限（${TOKEN_LIMIT} 个），吊销历史令牌后才能继续生成。`
                    : `当前 ${tokens.length} / ${TOKEN_LIMIT}，名称为空时不能创建。`}
            </p>
        </Card>
    )
}
