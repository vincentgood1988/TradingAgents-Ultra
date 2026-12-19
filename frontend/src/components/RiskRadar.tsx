import { AlertTriangle, Shield, AlertCircle } from 'lucide-react'
import type { RiskItem } from '@/types'
import IconChip from '@/components/ui/IconChip'

const LEVEL_CONFIG = {
    high: { color: 'text-rose-400', bg: 'bg-rose-500/20', label: '高风险', icon: AlertTriangle },
    medium: { color: 'text-amber-400', bg: 'bg-amber-500/20', label: '中风险', icon: AlertCircle },
    low: { color: 'text-emerald-400', bg: 'bg-emerald-500/20', label: '低风险', icon: Shield },
}

export default function RiskRadar({ items }: { items?: RiskItem[] }) {
    const risks: RiskItem[] = items ?? []

    return (
        <div className="card p-4">
            <div className="card-head">
                <h2 className="card-title">
                    <IconChip tone="amber"><AlertTriangle /></IconChip>
                    风险雷达
                </h2>
            </div>

            {risks.length === 0 ? (
                <div className="flex flex-col items-center justify-center py-6 text-center">
                    <Shield className="w-8 h-8 text-[color:var(--slate-300)] dark:text-[color:var(--slate-600)] mb-2" />
                    <p className="tiny muted">分析完成后展示风险评估</p>
                </div>
            ) : (
                <div className="space-y-2">
                    {risks.map((risk, i) => {
                        const config = LEVEL_CONFIG[risk.level]
                        return (
                            <div
                                key={i}
                                className="flex items-start justify-between p-2.5 rounded-lg bg-[color:var(--bg-surface-2)] border border-[color:var(--border-color)] gap-2"
                            >
                                <div className="flex-1 min-w-0">
                                    <span className="small text-[color:var(--text-primary)] block truncate">{risk.name}</span>
                                    {risk.description && (
                                        <span className="tiny muted mt-0.5 block line-clamp-2">{risk.description}</span>
                                    )}
                                </div>
                                <span className={`tiny px-2 py-0.5 rounded-full font-medium shrink-0 ${config.color} ${config.bg}`}>
                                    {config.label}
                                </span>
                            </div>
                        )
                    })}
                </div>
            )}
        </div>
    )
}
