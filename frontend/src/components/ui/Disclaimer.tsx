/**
 * Disclaimer · 免责声明条（设计系统 .disclaimer）
 *
 * 页面末尾的一整段说明：14px 内边距、12px 字号、次级灰、1.7 行高。
 * 只封装 design-system.css 已有的 .disclaimer，文案由调用方给，不发请求、不引第三方库。
 */
import type { ReactNode } from 'react'

export interface DisclaimerProps {
    /** 透传类名，例如需要额外上边距时传 mt-12 */
    className?: string
    children?: ReactNode
}

export default function Disclaimer({ className = '', children }: DisclaimerProps) {
    const classes = ['disclaimer', className].filter(Boolean).join(' ')

    return <div className={classes}>{children}</div>
}

/**
 * InlineDisclaimer · 跟在页面标题同一行的灰色小字。
 *
 * 只负责字号与颜色（design-system.css 的 .disclaimer-inline），排版由标题行容器控制：
 * 与 h1 基线对齐，窄屏换行时留在标题行内，不挤到副标题。
 */
export function InlineDisclaimer({ className = '', children }: DisclaimerProps) {
    const classes = ['disclaimer-inline', className].filter(Boolean).join(' ')

    return <span className={classes}>{children}</span>
}
