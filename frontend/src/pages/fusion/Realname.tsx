/**
 * 实名认证（/wallet/realname）
 *
 * 订阅到期后**仍可用**：实名是提现的前置条件，不能因为订阅到期就卡住。
 * 读 `/v1/billing/realname` 只拿到脱敏结果（姓名首字 + 卡号尾号）；提交走 `POST /v1/billing/realname`，
 * 加密入库与同一证件去重都在后端完成，本页不回显也不缓存明文。
 */
import { useCallback, useEffect, useState } from 'react'
import { Link, Navigate } from 'react-router-dom'
import { ArrowLeft, IdCard } from 'lucide-react'

import Badge from '@/components/ui/Badge'
import Btn from '@/components/ui/Btn'
import Card from '@/components/ui/Card'
import EmptyState from '@/components/ui/EmptyState'
import Field from '@/components/ui/Field'
import IconChip from '@/components/ui/IconChip'
import UserPageHead from '@/components/fusion/UserPageHead'
import { billingApi, type RealnameBody } from '@/services/billingApi'

export default function Realname() {
    const [state, setState] = useState<RealnameBody | null>(null)
    const [realName, setRealName] = useState('')
    const [idCard, setIdCard] = useState('')
    const [busy, setBusy] = useState(false)
    const [error, setError] = useState('')
    const [notice, setNotice] = useState('')

    const load = useCallback(async () => {
        setBusy(true)
        try {
            setState(await billingApi.realname())
            setError('')
        } catch (exc) {
            setError(exc instanceof Error ? exc.message : '实名状态读取失败')
        } finally {
            setBusy(false)
        }
    }, [])

    useEffect(() => {
        void load()
    }, [load])

    const submit = async () => {
        if (!realName.trim() || !idCard.trim()) {
            setError('请填写真实姓名与身份证号')
            return
        }
        setBusy(true)
        setNotice('')
        try {
            const body = await billingApi.submitRealname(realName.trim(), idCard.trim())
            setNotice(body.message)
            setRealName('')
            setIdCard('')
            setError('')
            await load()
        } catch (exc) {
            setError(exc instanceof Error ? exc.message : '实名资料提交失败')
        } finally {
            setBusy(false)
        }
    }

    const status = state?.status ?? 'none'
    // 已通过实名：本页没有可做的事，直接回钱包（提现入口在那里）。
    if (status === 'approved') return <Navigate to="/wallet" replace />
    const canSubmit = status === 'none' || status === 'rejected'
    // 审核中既没有表单可填、也没有驳回原因可看，只留一行状态提示，免得页头下面全空。
    const pendingLabel = state?.status_label || '审核中'

    return (
        <div>
            <UserPageHead
                title="实名认证"
                description="实名信息用于提现打款，加密存储、只做同一证件去重。"
                onRefresh={() => { void load() }}
                busy={busy}
            />

            {error && (
                <Card className="mt-16">
                    <EmptyState state="error" title="实名状态读取失败" description={error} />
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

            {status === 'pending' && <p className="small mt-16">{pendingLabel}</p>}

            {state?.reject_reason && (
                <p className="small mt-16">驳回原因：{state.reject_reason}</p>
            )}

            {canSubmit && (
                <Card
                    className="mt-16"
                    title={status === 'rejected' ? '重新提交实名资料' : '提交实名资料'}
                    icon={<IconChip tone="violet"><IdCard /></IconChip>}
                    hint="姓名与身份证号加密入库，同一证件不能实名两个账号"
                >
                    <div className="grid-2">
                        <Field
                            label="真实姓名"
                            value={realName}
                            placeholder="与身份证一致"
                            onChange={(event) => setRealName(event.target.value)}
                        />
                        <Field
                            label="身份证号"
                            value={idCard}
                            placeholder="15 位或 18 位"
                            onChange={(event) => setIdCard(event.target.value)}
                        />
                    </div>
                    <div className="row mt-12">
                        <Btn variant="primary" size="sm" onClick={() => { void submit() }} disabled={busy}>
                            提交审核
                        </Btn>
                        <Link className="btn btn-ghost btn-sm" to="/wallet">
                            <ArrowLeft size={14} />
                            返回钱包
                        </Link>
                    </div>
                </Card>
            )}
        </div>
    )
}