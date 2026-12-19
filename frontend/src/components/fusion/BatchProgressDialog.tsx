import { useEffect, useRef, useState } from 'react'
import { Activity, Loader2 } from 'lucide-react'

import Badge from '@/components/ui/Badge'
import Btn from '@/components/ui/Btn'
import IconChip from '@/components/ui/IconChip'
import Modal from '@/components/ui/Modal'
import { callFusionApi } from '@/services/fusionApi'

import { batchSnapshotFinished, batchTerminalCopy, startBatchPolling, isBatchTerminal } from './batchProgressPolling'
import type { BatchJobSnapshot, BatchTerminalKind } from './batchProgressPolling'

const EMPTY_SNAPSHOT: BatchJobSnapshot = {
    batch_job_id: '',
    status: 'running',
    total: 0,
    done: 0,
    success: 0,
    failed: 0,
    error: null,
    result: null,
    symbols: [],
}

const POLL_ERROR_NOTICE = '状态获取失败，重试中'

function statusBadge(status: string, terminal: BatchTerminalKind | null) {
    if (terminal) return <Badge tone="slate">{batchTerminalCopy(terminal).badge}</Badge>
    if (status === 'completed') return <Badge tone="emerald">已完成</Badge>
    if (status === 'failed') return <Badge tone="rose">批次失败</Badge>
    return (
        <Badge tone="blue">
            <Loader2 size={12} className="animate-spin" />
            进行中
        </Badge>
    )
}

export function BatchProgressBody({
    snapshot,
    pollError,
    pollTerminal = null,
}: {
    snapshot: BatchJobSnapshot
    pollError: string | null
    // 终态原因：null=仍在轮询；其余取值见 BatchTerminalKind（404 与 403 的三种来源）
    pollTerminal?: BatchTerminalKind | null
}) {
    const percent = snapshot.total > 0 ? Math.min(100, Math.round((snapshot.done / snapshot.total) * 100)) : 0
    const finished = isBatchTerminal(snapshot.status)

    return (
        <div className="stack" style={{ gap: 10 }}>
            <div className="row-between">
                {statusBadge(snapshot.status, pollTerminal)}
                <span className="small muted">
                    已完成 <span className="strong num">{`${snapshot.done} / ${snapshot.total}`}</span> 只
                </span>
            </div>
            <div className="bar" style={{ width: '100%' }}>
                <i style={{ width: `${percent}%` }} />
            </div>

            {pollTerminal ? (
                <p className="small" style={{ margin: 0 }}>
                    {batchTerminalCopy(pollTerminal).notice}
                </p>
            ) : pollError ? (
                <p className="tiny" style={{ margin: 0, color: 'var(--rose-500)' }}>
                    {POLL_ERROR_NOTICE}
                </p>
            ) : null}

            <div className="table-scroll" style={{ maxHeight: 240 }}>
                <table className="table">
                    <thead>
                        <tr>
                            <th>标的</th>
                            <th style={{ width: 96 }}>状态</th>
                            <th>说明</th>
                        </tr>
                    </thead>
                    <tbody>
                        {snapshot.symbols.length === 0 ? (
                            <tr>
                                <td colSpan={3}>
                                    <span className="tiny muted">
                                        {pollTerminal ? '没有可查的进度记录' : '已完成标的会在这里逐只出现'}
                                    </span>
                                </td>
                            </tr>
                        ) : (
                            snapshot.symbols.map((item, index) => (
                                <tr key={`${item.symbol ?? 'unknown'}-${index}`}>
                                    <td className="mono">{item.symbol || '—'}</td>
                                    <td>
                                        {item.status === 'completed' ? (
                                            <Badge tone="emerald">已完成</Badge>
                                        ) : (
                                            <Badge tone="rose">失败</Badge>
                                        )}
                                    </td>
                                    <td className="small muted">
                                        {item.status === 'completed'
                                            ? (item.error || '报告已生成')
                                            : (item.error || '未返回失败原因')}
                                    </td>
                                </tr>
                            ))
                        )}
                    </tbody>
                </table>
            </div>

            {snapshot.status === 'failed' ? (
                <p className="small" style={{ margin: 0 }}>
                    批次失败：{snapshot.error || '后端未返回原因'}
                </p>
            ) : finished ? (
                <p className="small" style={{ margin: 0 }}>
                    成功 {snapshot.success} 只 · 失败 {snapshot.failed} 只
                </p>
            ) : pollTerminal ? (
                <p className="tiny muted" style={{ margin: 0 }}>
                    {batchTerminalCopy(pollTerminal).footer}
                </p>
            ) : (
                <p className="tiny muted" style={{ margin: 0 }}>
                    每 3 秒刷新一次状态，关闭窗口不会终止分析。
                </p>
            )}
        </div>
    )
}

export interface BatchProgressDialogProps {
    open: boolean
    batchJobId: string | null
    total: number
    onClose: () => void
    /**
     * 轮询判到「本账号已关掉该功能」时通知页面：由页面收起弹窗并写明原因。
     * 入参是服务端那句拒绝原文，页面照原样上屏，前端不另写一份。
     */
    onDisabled?: (reason: string) => void
}

export type BatchReading<T> = { batchJobId: string; value: T }

export interface BatchReadings {
    snapshot: BatchReading<BatchJobSnapshot> | null
    error: BatchReading<string> | null
    terminal: BatchReading<BatchTerminalKind> | null
}

// 读数必须连同批号一起存：换批号后，旧批号的读数不得参与渲染。
// 进度快照、取状态失败、轮询终态三处都只走这一条判定，不各写一套。
//
// 快照优先：已经拿到终态快照（完成 / 失败）时，轮询终态不再参与渲染 —— 那是这一批的真实结果，
// 不许被「已关闭」这类收尾状态盖掉。徽标与页脚读的都是这里返回的同一个 pollTerminal，
// 所以不会出现「上面写已关闭、下面写成功 N 只」。
export function resolveBatchReadings(
    readings: BatchReadings,
    batchJobId: string | null,
    total: number,
): { view: BatchJobSnapshot; pollErrorMessage: string | null; pollTerminal: BatchTerminalKind | null } {
    const read = <T,>(reading: BatchReading<T> | null): T | null => {
        if (!reading || batchJobId === null) return null
        return reading.batchJobId === batchJobId ? reading.value : null
    }
    const snapshot = read(readings.snapshot)
    const terminal = read(readings.terminal)
    // 拿不到快照、或快照仍在跑的时候，才用轮询终态兜底
    const snapshotFinal = batchSnapshotFinished(snapshot)
    return {
        view: snapshot ?? { ...EMPTY_SNAPSHOT, batch_job_id: batchJobId ?? '', total },
        pollErrorMessage: read(readings.error),
        pollTerminal: snapshotFinal ? null : terminal,
    }
}

export default function BatchProgressDialog({
    open,
    batchJobId,
    total,
    onClose,
    onDisabled,
}: BatchProgressDialogProps) {
    const [snapshotReading, setSnapshotReading] = useState<BatchReading<BatchJobSnapshot> | null>(null)
    const [pollErrorReading, setPollErrorReading] = useState<BatchReading<string> | null>(null)
    const [terminalReading, setTerminalReading] = useState<BatchReading<BatchTerminalKind> | null>(null)

    // 通知页面的回调放进 ref 再取：轮询的起停只该跟着「批号 + 开合」走，
    // 调用方换个闭包不该把正在跑的那条定时链重排一遍。
    const onDisabledRef = useRef(onDisabled)
    useEffect(() => {
        onDisabledRef.current = onDisabled
    }, [onDisabled])

    // 最近一次拿到的快照连同批号：轮询回调是 effect 创建时那一版的闭包，读不到后续 setState 的新值，
    // 收口判定要读的「此刻快照是不是终态」只能走这个引用。批号不符时按没有快照处理，与渲染同源。
    const snapshotRef = useRef<BatchReading<BatchJobSnapshot> | null>(null)

    useEffect(() => {
        if (!open || !batchJobId) return undefined
        const polling = startBatchPolling({
            fetchSnapshot: () => callFusionApi<BatchJobSnapshot>(`/v1/fusion/batch/${batchJobId}`),
            onSnapshot: next => {
                snapshotRef.current = { batchJobId, value: next }
                setSnapshotReading({ batchJobId, value: next })
                setPollErrorReading(null)
                setTerminalReading(null)
            },
            onError: error => {
                setPollErrorReading({
                    batchJobId,
                    value: error instanceof Error ? error.message : POLL_ERROR_NOTICE,
                })
            },
            onTerminal: (kind, error) => {
                setPollErrorReading(null)
                setTerminalReading({ batchJobId, value: kind })
                // 本账号关掉了批量分析：这一批再也查不回来，交给页面收起弹窗并写明原因。
                // 但快照已是终态时不许收口 —— 判据与渲染路径同一个（batchSnapshotFinished）：
                // 这一批的真实结果已经在手上，一条「已关闭」不该把它盖掉。
                const latest = snapshotRef.current
                const latestSnapshot = latest !== null && latest.batchJobId === batchJobId ? latest.value : null
                if (kind === 'disabled' && !batchSnapshotFinished(latestSnapshot)) {
                    onDisabledRef.current?.(error instanceof Error ? error.message : '')
                }
            },
        })
        return () => polling.stop()
    }, [batchJobId, open])

    const { view, pollErrorMessage, pollTerminal } = resolveBatchReadings(
        { snapshot: snapshotReading, error: pollErrorReading, terminal: terminalReading },
        batchJobId,
        total,
    )

    return (
        <Modal
            open={open}
            title="批量分析进度"
            icon={<IconChip tone="violet"><Activity /></IconChip>}
            note={batchJobId ? `批号 ${batchJobId.slice(0, 8)} · 共 ${total} 只` : undefined}
            width={560}
            onClose={onClose}
            footer={
                <Btn variant="secondary" size="sm" onClick={onClose}>
                    关闭
                </Btn>
            }
        >
            <BatchProgressBody snapshot={view} pollError={pollErrorMessage} pollTerminal={pollTerminal} />
        </Modal>
    )
}
