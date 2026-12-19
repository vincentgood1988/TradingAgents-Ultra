import type { ReactNode } from 'react'
import FusionSwitch from './FusionSwitch'

export type SourceRow = {
    name: string
    credential: string
    status: string
    enabled: boolean
}

export default function FusionSourceTable({
    rows,
    renderSwitch,
}: {
    rows: SourceRow[]
    renderSwitch?: (row: SourceRow) => ReactNode
}) {
    return (
        <div className="mt-5 overflow-x-auto">
            <table className="w-full small">
                <thead>
                    <tr className="text-left tiny uppercase tracking-wide muted">
                        <th className="pb-3 font-medium">数据源</th>
                        <th className="pb-3 font-medium">凭据</th>
                        <th className="pb-3 font-medium">状态</th>
                        <th className="pb-3 font-medium">启用</th>
                    </tr>
                </thead>
                <tbody className="divide-y divide-[color:var(--slate-200)]/70 dark:divide-[color:var(--slate-700)]/60">
                    {rows.map(row => (
                        <tr key={row.name}>
                            <td className="py-3 text-[color:var(--text-primary)]">{row.name}</td>
                            <td className="py-3 font-mono tiny muted">{row.credential}</td>
                            <td className="py-3">
                                <span
                                    className={`inline-flex items-center rounded-full px-2.5 py-0.5 tiny font-medium ${
                                        row.enabled
                                            ? 'bg-emerald-50 text-emerald-600 dark:bg-emerald-950/40 dark:text-emerald-300'
                                            : 'bg-[color:var(--bg-surface-3)] muted'
                                    }`}
                                >
                                    {row.status}
                                </span>
                            </td>
                            <td className="py-3">
                                {renderSwitch ? (
                                    renderSwitch(row)
                                ) : (
                                    <FusionSwitch checked={row.enabled} disabled label={row.name} onChange={() => undefined} />
                                )}
                            </td>
                        </tr>
                    ))}
                </tbody>
            </table>
        </div>
    )
}
