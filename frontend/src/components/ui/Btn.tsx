/**
 * Btn · 按钮（设计系统 .btn + .btn-primary / .btn-secondary / .btn-ghost + .btn-sm）
 *
 * variant 决定主/次/幽灵三种外观，size=sm 走设计系统的 .btn-sm，block=true 走 .w-full。
 * 默认 type="button"，避免在表单里误触发提交；需要提交时显式传 type="submit"。
 */
import type { ButtonHTMLAttributes, ReactNode } from 'react'

export type BtnVariant = 'primary' | 'secondary' | 'ghost'

export interface BtnProps extends ButtonHTMLAttributes<HTMLButtonElement> {
    /** 外观：primary=主色渐变，secondary=次按钮，ghost=透明按钮 */
    variant?: BtnVariant
    /** 尺寸：md 默认，sm 走 .btn-sm */
    size?: 'md' | 'sm'
    /** 是否占满一行（.w-full） */
    block?: boolean
    children?: ReactNode
}

export default function Btn({
    variant = 'secondary',
    size = 'md',
    block = false,
    className = '',
    type = 'button',
    children,
    ...rest
}: BtnProps) {
    const classes = [
        'btn',
        variant === 'primary' ? 'btn-primary' : '',
        variant === 'secondary' ? 'btn-secondary' : '',
        variant === 'ghost' ? 'btn-ghost' : '',
        size === 'sm' ? 'btn-sm' : '',
        block ? 'w-full' : '',
        className,
    ]
        .filter(Boolean)
        .join(' ')

    return (
        <button type={type} className={classes} {...rest}>
            {children}
        </button>
    )
}
