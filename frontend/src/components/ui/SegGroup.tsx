/**
 * SegGroup · 分段按钮组（设计系统 .seg / .seg-item / .seg-item.active）
 *
 * 受控组件：value + onChange 由调用方持有，本组件只管把选中态映射成 .active。
 * 用于分析报告的「单股报告 / 批量视图」互斥切换等场景，不新增开关类控件。
 */
import type { ReactNode } from 'react'

export interface SegOption<T extends string> {
    /** 选项值 */
    value: T
    /** 选项文案 */
    label: ReactNode
    /** 是否禁用该选项 */
    disabled?: boolean
}

export interface SegGroupProps<T extends string> {
    /** 选项集合 */
    options: readonly SegOption<T>[]
    /** 当前选中值 */
    value: T
    /** 选中项变化回调 */
    onChange: (value: T) => void
    /** 无障碍组名 */
    ariaLabel?: string
    /** 透传到 .seg 容器 */
    className?: string
}

export default function SegGroup<T extends string>({
    options,
    value,
    onChange,
    ariaLabel,
    className = '',
}: SegGroupProps<T>) {
    const rootClassName = ['seg', className].filter(Boolean).join(' ')

    return (
        <div className={rootClassName} role="tablist" aria-label={ariaLabel}>
            {options.map((option) => (
                <button
                    key={option.value}
                    type="button"
                    role="tab"
                    aria-selected={option.value === value}
                    disabled={option.disabled}
                    className={['seg-item', option.value === value ? 'active' : ''].filter(Boolean).join(' ')}
                    onClick={() => onChange(option.value)}
                >
                    {option.label}
                </button>
            ))}
        </div>
    )
}
