/**
 * Badge · 状态徽标（设计系统 .badge + .badge-<色系>）
 *
 * 色系取值全部来自 design-system.css：emerald / rose / amber / slate / blue / violet /
 * cyan / red / orange / teal / indigo / fuchsia。
 * 涨跌口径按 A 股：看多=rose（红）、看空=emerald（绿）、中性=slate。
 */
import type { HTMLAttributes, ReactNode } from 'react'

export type BadgeTone =
    | 'emerald'
    | 'rose'
    | 'amber'
    | 'slate'
    | 'blue'
    | 'violet'
    | 'cyan'
    | 'red'
    | 'orange'
    | 'teal'
    | 'indigo'
    | 'fuchsia'

export interface BadgeProps extends HTMLAttributes<HTMLSpanElement> {
    /** 色系，默认 slate */
    tone?: BadgeTone
    children?: ReactNode
}

export default function Badge({ tone = 'slate', className = '', children, ...rest }: BadgeProps) {
    const classes = ['badge', `badge-${tone}`, className].filter(Boolean).join(' ')

    return (
        <span className={classes} {...rest}>
            {children}
        </span>
    )
}
