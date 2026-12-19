import type { ReactNode } from 'react'

import DatePicker from '@/components/ui/DatePicker'

import { Icon } from './AdminNavIcons'

/** 列表页筛选工具栏的公共件：标签 + 宽度档 + 清除按钮，两个列表页共用一套。 */

export interface FilterOption {
    value: string
    label: string
}

export type FilterWidth = 'fw-xs' | 'fw-md' | 'fw-lg'

export function FilterBar({ children }: { children: ReactNode }) {
    return <div className="filter-bar">{children}</div>
}

export type FilterField =
    | { kind: 'text'; key: string; label: string; width?: FilterWidth; placeholder?: string; mono?: boolean }
    | { kind: 'select'; key: string; label: string; width?: FilterWidth; options: FilterOption[] }
    | { kind: 'dateRange'; key: string; toKey: string; label: string }

/** 筛选卡片：字段由页面用数据声明，工具栏与清除按钮只在这里写一次。 */
export function FilterPanel({
    fields,
    draft,
    patch,
    onSearch,
    onReset,
}: {
    fields: FilterField[]
    draft: Record<string, string>
    patch: (key: string, value: string) => void
    onSearch: () => void
    onReset: () => void
}) {
    return (
        <div className="card mt-16">
            <FilterBar>
                {fields.map((field) => {
                    if (field.kind === 'text') {
                        return (
                            <FilterText
                                key={field.key}
                                label={field.label}
                                width={field.width}
                                mono={field.mono}
                                placeholder={field.placeholder}
                                value={draft[field.key] || ''}
                                onChange={(value) => patch(field.key, value)}
                            />
                        )
                    }
                    if (field.kind === 'select') {
                        return (
                            <FilterSelect
                                key={field.key}
                                label={field.label}
                                width={field.width}
                                options={field.options}
                                value={draft[field.key] || ''}
                                onChange={(value) => patch(field.key, value)}
                            />
                        )
                    }
                    return (
                        <FilterDateRange
                            key={field.key}
                            label={field.label}
                            from={draft[field.key] || ''}
                            to={draft[field.toKey] || ''}
                            onFrom={(value) => patch(field.key, value)}
                            onTo={(value) => patch(field.toKey, value)}
                        />
                    )
                })}
                <FilterActions onSearch={onSearch} onReset={onReset} />
            </FilterBar>
        </div>
    )
}

export function FilterText({
    label,
    width = 'fw-lg',
    value,
    onChange,
    placeholder,
    mono,
    type = 'text',
}: {
    label: string
    width?: FilterWidth
    value: string
    onChange: (value: string) => void
    placeholder?: string
    mono?: boolean
    type?: 'text' | 'email'
}) {
    return (
        <>
            <span className="filter-bar-label">{label}</span>
            <span className={`input-wrap ${width}`}>
                <input
                    className={mono ? 'input mono' : 'input'}
                    type={type}
                    placeholder={placeholder}
                    value={value}
                    onChange={(event) => onChange(event.target.value)}
                />
                <button className="input-clear" type="button" aria-label="清除" onClick={() => onChange('')}>
                    <Icon name="close" />
                </button>
            </span>
        </>
    )
}

export function FilterSelect({
    label,
    width = 'fw-xs',
    value,
    onChange,
    options,
}: {
    label: string
    width?: FilterWidth
    value: string
    onChange: (value: string) => void
    options: FilterOption[]
}) {
    return (
        <>
            <span className="filter-bar-label">{label}</span>
            <select className={`select ${width}`} value={value} onChange={(event) => onChange(event.target.value)}>
                {options.map((option) => (
                    <option key={option.value} value={option.value}>
                        {option.label}
                    </option>
                ))}
            </select>
        </>
    )
}

function DateBox({ value, onChange }: { value: string; onChange: (value: string) => void }) {
    return <DatePicker className="fw-date" clearable value={value} onChange={onChange} />
}

export function FilterDateRange({
    label,
    from,
    to,
    onFrom,
    onTo,
}: {
    label: string
    from: string
    to: string
    onFrom: (value: string) => void
    onTo: (value: string) => void
}) {
    return (
        <>
            <span className="filter-bar-label">{label}</span>
            <DateBox value={from} onChange={onFrom} />
            <span className="filter-bar-sep">至</span>
            <DateBox value={to} onChange={onTo} />
        </>
    )
}

export function FilterActions({ onSearch, onReset }: { onSearch: () => void; onReset: () => void }) {
    return (
        <span className="filter-bar-actions">
            <button className="btn btn-primary btn-sm" type="button" onClick={onSearch}>
                <Icon name="search" />
                查询
            </button>
            <button className="btn btn-ghost btn-sm" type="button" onClick={onReset}>
                <Icon name="refresh" />
                重置
            </button>
        </span>
    )
}
