/**
 * Card · 卡片容器（设计系统 .card / .card-head / .card-title / .card-hint）
 *
 * 只封装 design-system.css 里已有的四类：卡片本体、卡头、卡标题、卡头右侧提示。
 * title 不传时不渲染 .card-head，此时 Card 等价于一个纯 .card 容器。
 * 不引第三方 UI 库、不碰 services/api、不发明新类名。
 */
import type { HTMLAttributes, ReactNode } from 'react'

export interface CardProps extends Omit<HTMLAttributes<HTMLDivElement>, 'title'> {
    /** 卡头标题文案；不传则整条 .card-head 不渲染 */
    title?: ReactNode
    /** 卡标题左侧图标（通常传 <IconChip />） */
    icon?: ReactNode
    /** 卡头右侧提示文案，走 .card-hint */
    hint?: ReactNode
    /** 卡头右侧操作区（按钮组等），与 hint 互斥使用，走设计系统 .row */
    actions?: ReactNode
    /** 卡身内容 */
    children?: ReactNode
}

export default function Card({
    title,
    icon,
    hint,
    actions,
    className = '',
    children,
    ...rest
}: CardProps) {
    const rootClassName = ['card', className].filter(Boolean).join(' ')
    const hasHead = Boolean(title) || Boolean(hint) || Boolean(actions)

    return (
        <div className={rootClassName} {...rest}>
            {hasHead ? (
                <div className="card-head">
                    {title ? (
                        <h2 className="card-title">
                            {icon}
                            {title}
                        </h2>
                    ) : (
                        <span />
                    )}
                    {actions ? <div className="row">{actions}</div> : hint ? <span className="card-hint">{hint}</span> : null}
                </div>
            ) : null}
            {children}
        </div>
    )
}
