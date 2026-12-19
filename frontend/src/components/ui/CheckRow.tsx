/**
 * CheckRow · 勾选行（设计系统 .check-row）
 *
 * 一行「勾选框 + 文案 + 可选补充说明」，checked / onChange 由调用方持有，本组件不存状态。
 * 不传 onChange 时按只读展示处理（挂 readOnly 避免 React 受控告警），不发请求、不引第三方库。
 */
import type { ReactNode } from 'react'

export interface CheckRowProps {
    /** 是否勾选 */
    checked: boolean
    /** 勾选框右侧主文案 */
    label: ReactNode
    /** 主文案下方补充说明，走设计系统 .tiny .muted */
    description?: ReactNode
    /** 勾选变化回调；不传则按只读展示 */
    onChange?: (checked: boolean) => void
    /** 是否禁用 */
    disabled?: boolean
    /** 勾选框 id，便于外部 label / 无障碍关联 */
    id?: string
    /** 透传到 .check-row 行本身 */
    className?: string
}

export default function CheckRow({
    checked,
    label,
    description,
    onChange,
    disabled = false,
    id,
    className = '',
}: CheckRowProps) {
    const rootClassName = ['check-row', className].filter(Boolean).join(' ')

    return (
        <label className={rootClassName} htmlFor={id}>
            <input
                id={id}
                type="checkbox"
                checked={checked}
                disabled={disabled}
                readOnly={onChange ? undefined : true}
                onChange={onChange ? (event) => onChange(event.target.checked) : undefined}
            />
            {description ? (
                <span>
                    {label}
                    <span className="tiny muted" style={{ display: 'block', marginTop: 2 }}>
                        {description}
                    </span>
                </span>
            ) : (
                label
            )}
        </label>
    )
}
