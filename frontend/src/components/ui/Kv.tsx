/**
 * Kv · 键值行（设计系统 .kv / .kv-k / .kv-v）
 *
 * 报告详情、设置页都在用的「标签 : 数值」一行，上边距与外边距由调用方 className 透传控制。
 */
import type { ReactNode } from 'react'

export interface KvProps {
    /** 左侧键名，走 .kv-k */
    label: ReactNode
    /** 右侧数值，走 .kv-v */
    value: ReactNode
    /** 值区附加类名，例如 num / mono */
    valueClassName?: string
    /** 透传到 .kv 行本身 */
    className?: string
}

export default function Kv({ label, value, valueClassName = '', className = '' }: KvProps) {
    const rootClassName = ['kv', className].filter(Boolean).join(' ')
    const valueCls = ['kv-v', valueClassName].filter(Boolean).join(' ')

    return (
        <div className={rootClassName}>
            <span className="kv-k">{label}</span>
            <span className={valueCls}>{value}</span>
        </div>
    )
}
