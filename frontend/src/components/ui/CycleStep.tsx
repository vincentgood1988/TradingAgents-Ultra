/**
 * CycleStep · 周期阶段指示（设计系统 .cycle-track / .cycle-step / .cycle-sub）
 *
 * steps 每一位是一个阶段：传字符串，或传 { key, label, sub } 带副标题的对象。
 * active 传数字表示下标、传字符串表示阶段 key 或阶段名；越界或匹配不到时不点亮任何一格。
 * 只封装 design-system.css 已有的三个类，活跃态挂 .active，不发请求、不引第三方库。
 */
import type { ReactNode } from 'react'

export type CycleStepItem = string | { key?: string; label: ReactNode; sub?: ReactNode }

export interface CycleStepProps {
    /** 阶段列表，顺序即展示顺序 */
    steps: readonly CycleStepItem[]
    /** 当前所处阶段：数字=下标，字符串=阶段 key 或阶段名 */
    active: number | string
    /** 透传到 .cycle-track 容器 */
    className?: string
}

function itemKey(step: CycleStepItem): string {
    if (typeof step === 'string') return step
    return step.key ?? (typeof step.label === 'string' ? step.label : '')
}

export default function CycleStep({ steps, active, className = '' }: CycleStepProps) {
    const rootClassName = ['cycle-track', className].filter(Boolean).join(' ')

    return (
        <div className={rootClassName}>
            {steps.map((step, index) => {
                const key = itemKey(step)
                const on = typeof active === 'number' ? index === active : key === active
                const label = typeof step === 'string' ? step : step.label
                const sub = typeof step === 'string' ? undefined : step.sub

                return (
                    <div key={`${key}-${index}`} className={['cycle-step', on ? 'active' : ''].filter(Boolean).join(' ')}>
                        {label}
                        {sub ? <span className="cycle-sub">{sub}</span> : null}
                    </div>
                )
            })}
        </div>
    )
}
