/**
 * Bar · 进度 / 占比条（设计系统 .bar 与 .bar > i）
 *
 * value 取值 0–100，超出范围按边界截断；NaN 等非法值按 0 处理。
 * 条宽默认撑满父容器，需要固定宽度时由 className 或 style 透传给外层 .bar。
 * 只封装 design-system.css 已有的 .bar，不发请求、不引第三方库。
 */
import type { HTMLAttributes } from 'react'

export interface BarProps extends Omit<HTMLAttributes<HTMLSpanElement>, 'children'> {
    /** 进度或占比，0–100，超出范围按边界截断 */
    value: number
    /** 透传类名，例如 mt-12 / w-[70px] 这类宽度与间距 */
    className?: string
}

export default function Bar({ value, className = '', ...rest }: BarProps) {
    const raw = Number(value)
    const percent = Number.isFinite(raw) ? Math.max(0, Math.min(100, raw)) : 0
    const classes = ['bar', className].filter(Boolean).join(' ')

    return (
        <span
            className={classes}
            role="progressbar"
            aria-valuenow={Math.round(percent)}
            aria-valuemin={0}
            aria-valuemax={100}
            {...rest}
        >
            <i style={{ width: `${percent}%` }} />
        </span>
    )
}
