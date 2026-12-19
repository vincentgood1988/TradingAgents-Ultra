/**
 * FootNote · 页脚脚注（设计系统 .foot-note）
 *
 * 页面末尾或卡片末尾的一行小字说明，居中、次级灰、12px。
 * 只封装 design-system.css 已有的 .foot-note，不发请求、不引第三方库。
 */
import type { ReactNode } from 'react'

export interface FootNoteProps {
    /** 透传类名 */
    className?: string
    /** 脚注内容 */
    children?: ReactNode
}

export default function FootNote({ className = '', children }: FootNoteProps) {
    const classes = ['foot-note', className].filter(Boolean).join(' ')

    return <p className={classes}>{children}</p>
}
