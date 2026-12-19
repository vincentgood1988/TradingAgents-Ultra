/**
 * Divider · 分隔线（设计系统 .divider）
 *
 * 一条 1px 分隔线，用于卡片内部把「条件区」与「结果区」这类相邻板块分开。
 * 只封装 design-system.css 已有的 .divider，不改边距、不加新类名、不发请求。
 */
import type { HTMLAttributes } from 'react'

export interface DividerProps extends HTMLAttributes<HTMLDivElement> {
    /** 透传类名，例如需要更紧的间距时传 mt-8 */
    className?: string
}

export default function Divider({ className = '', ...rest }: DividerProps) {
    const classes = ['divider', className].filter(Boolean).join(' ')

    return <div className={classes} role="separator" aria-orientation="horizontal" {...rest} />
}
