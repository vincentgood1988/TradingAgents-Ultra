import { BarChart3 } from 'lucide-react'
import type { KeyMetric } from '@/types'
import IconChip from '@/components/ui/IconChip'

const STATUS_COLOR = {
    good: 'text-rose-400',
    neutral: 'text-[color:var(--slate-200)]',
    bad: 'text-emerald-400',
}

export default function KeyMetrics({ items }: { items?: KeyMetric[] }) {
    const metrics: KeyMetric[] = items ?? []

    return (
        <div className="card p-4">
            <div className="card-head">
                <h2 className="card-title">
                    <IconChip tone="blue"><BarChart3 /></IconChip>
                    关键指标速览
                </h2>
            </div>

            {metrics.length === 0 ? (
                <div className="flex flex-col items-center justify-center py-6 text-center">
                    <BarChart3 className="w-8 h-8 text-[color:var(--slate-300)] dark:text-[color:var(--slate-600)] mb-2" />
                    <p className="tiny muted">分析完成后展示关键指标</p>
                </div>
            ) : (
                <div className="space-y-2">
                    {metrics.map((metric) => (
                        <div
                            key={metric.name}
                            className="flex items-center justify-between py-2 border-b border-[color:var(--slate-100)] dark:border-[color:var(--slate-700)]/30 last:border-0"
                        >
                            <span className="small muted">{metric.name}</span>
                            <span className={`small font-medium ${STATUS_COLOR[metric.status]}`}>
                                {metric.value}
                            </span>
                        </div>
                    ))}
                </div>
            )}
        </div>
    )
}
