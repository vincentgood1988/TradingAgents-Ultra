/**
 * IconChip · 图标胶囊（设计系统 .icon-chip + .chip-<色系>）
 *
 * 卡片标题左侧、表头图标、空状态图标都用它；尺寸默认 26px，需要更大时由 className 透传。
 */
import type { HTMLAttributes, ReactNode } from 'react'

export type IconChipTone =
    | 'blue'
    | 'violet'
    | 'emerald'
    | 'cyan'
    | 'amber'
    | 'slate'
    | 'rose'
    | 'red'
    | 'orange'
    | 'teal'
    | 'indigo'
    | 'fuchsia'

export interface IconChipProps extends HTMLAttributes<HTMLSpanElement> {
    /** 色系，默认 blue */
    tone?: IconChipTone
    /** 图标节点，一般传 lucide-react 图标 */
    children?: ReactNode
}

export default function IconChip({ tone = 'blue', className = '', children, ...rest }: IconChipProps) {
    const classes = ['icon-chip', `chip-${tone}`, className].filter(Boolean).join(' ')

    return (
        <span className={classes} {...rest}>
            {children}
        </span>
    )
}
