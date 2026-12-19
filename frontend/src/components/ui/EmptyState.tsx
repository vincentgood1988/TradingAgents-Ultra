/**
 * EmptyState · 空状态统一组件（UI 整改 B1 地基层）
 *
 * 四态分开做（Boss 2026-10-24 定），禁止合并成一句「暂无数据」：
 *   loading    请求进行中                「加载中…」
 *   empty      从未同步过 / 首次无数据     说明缺什么 + 怎么得到（通常带一个操作）
 *   no-result  有数据但筛选为空          「没有匹配的记录」（通常带「清除筛选」）
 *   error      请求出错                  人话错误原因（不含接口路径、查询参数、环境变量名）
 *
 * 视觉基准沿用现网外观：居中、次级灰用设计系统 --text-muted、小字号用 .small、上下留白 py-6。
 * 只依赖 Tailwind 工具类与现有依赖，不引用接口层，不发任何请求。
 */
import type { ReactNode } from 'react'

export type EmptyStateState = 'loading' | 'empty' | 'no-result' | 'error'

/** 规范默认文案：loading / no-result 有固定说法，empty / error 必须由调用方给出具体内容 */
const DEFAULT_TITLE: Partial<Record<EmptyStateState, string>> = {
    loading: '加载中…',
    'no-result': '没有匹配的记录',
}

const ROLE: Record<EmptyStateState, 'status' | 'alert'> = {
    loading: 'status',
    empty: 'status',
    'no-result': 'status',
    error: 'alert',
}

export interface EmptyStateProps {
    /** 空状态态名，四态各走各的文案与语义 */
    state: EmptyStateState
    /** 主文案。state 为 loading / no-result 时可传空串，落回规范默认文案 */
    title: string
    /** 补充说明：empty 态写缺什么 + 怎么得到；error 态写人话原因 */
    description?: string
    /** 操作按钮文案，例如「拉取榜单」「清除筛选」「重试」 */
    actionLabel?: string
    /** 操作回调，与 actionLabel 配套使用 */
    onAction?: () => void
    /** 透传类名，供 col-span-full 等栅格场景使用 */
    className?: string
    children?: ReactNode
}

export default function EmptyState({
    state,
    title,
    description,
    actionLabel,
    onAction,
    className = '',
    children,
}: EmptyStateProps) {
    const heading = title || DEFAULT_TITLE[state] || ''
    const rootClassName = [
        'py-6 text-center small muted',
        className,
    ]
        .filter(Boolean)
        .join(' ')

    return (
        <div
            role={ROLE[state]}
            data-state={state}
            aria-busy={state === 'loading' ? true : undefined}
            className={rootClassName}
        >
            {heading ? <p className="m-0">{heading}</p> : null}
            {description ? (
                <p className="m-0 mt-1 tiny muted">{description}</p>
            ) : null}
            {children}
            {actionLabel ? (
                <button
                    type="button"
                    onClick={onAction}
                    className="mt-3 inline-flex cursor-pointer items-center justify-center rounded-full border border-[color:var(--slate-300)] bg-transparent px-3 py-1 tiny font-medium text-[color:var(--text-primary)] transition-colors hover:bg-[color:var(--bg-surface-3)] dark:border-[color:var(--slate-600)]"
                >
                    {actionLabel}
                </button>
            ) : null}
        </div>
    )
}
