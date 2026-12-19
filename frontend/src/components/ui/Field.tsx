/**
 * Field · 表单字段（设计系统 .field-label / .input / .input-row）
 *
 * label 走 .field-label；输入框走 .input；inline=true 时把输入框与 children（按钮等）
 * 一起放进 .input-row，对应设计稿「输入框 + 发送验证码」那一行。
 * hint 走设计系统的 .tiny .muted .mt-8。
 * 其余属性原样透传到 <input>，className 也加在 <input> 上。
 * 组件外层自带一个 <div>，可直接作为 .grid-2 / .grid-3 的子元素：grid 只按直接子元素
 * 排轨道，Fragment 不产生盒子会把 label/input/hint 拆成三个独立网格项。
 */
import type { InputHTMLAttributes, ReactNode } from 'react'

export interface FieldProps extends InputHTMLAttributes<HTMLInputElement> {
    /** 字段名，走 .field-label */
    label?: ReactNode
    /** 字段下方补充说明 */
    hint?: ReactNode
    /** true 时输入框与 children 一起包进 .input-row */
    inline?: boolean
    /** 排在输入框之后的节点（inline 时同一行，否则另起） */
    children?: ReactNode
}

export default function Field({
    label,
    hint,
    inline = false,
    className = '',
    id,
    children,
    ...rest
}: FieldProps) {
    const inputClassName = ['input', className].filter(Boolean).join(' ')
    const inputEl = <input id={id} className={inputClassName} {...rest} />

    return (
        <div>
            {label ? (
                <label className="field-label" htmlFor={id}>
                    {label}
                </label>
            ) : null}
            {inline ? <div className="input-row">{inputEl}{children}</div> : inputEl}
            {!inline && children ? children : null}
            {hint ? <p className="tiny muted mt-8">{hint}</p> : null}
        </div>
    )
}
