/**
 * Tag · 细标签（设计系统 .tag / .tag.active）
 *
 * 设计稿里用于股票、策略这一类小圆角标签；active 表示被选中的筛选项。
 */
import type { HTMLAttributes, ReactNode } from 'react'

export interface TagProps extends HTMLAttributes<HTMLSpanElement> {
    /** 是否选中态，走 .tag.active */
    active?: boolean
    children?: ReactNode
}

export default function Tag({ active = false, className = '', children, ...rest }: TagProps) {
    const classes = ['tag', active ? 'active' : '', className].filter(Boolean).join(' ')

    return (
        <span className={classes} {...rest}>
            {children}
        </span>
    )
}
