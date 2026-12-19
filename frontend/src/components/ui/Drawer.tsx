import { useEffect, useRef } from 'react'
import type { MutableRefObject, ReactNode } from 'react'

import { attachDrawerRuntimeIfEnabled } from './drawerRuntime'
import { claimOverlay } from './overlayCoordinator'

export interface DrawerProps {
    /** 是否展开 */
    open: boolean
    /** 关闭回调：头部「收起」、点遮罩、按 Esc 三条路都走它 */
    onClose?: () => void
    /** 抽屉标题 */
    title?: ReactNode
    /** 标题左侧图标（通常传 <IconChip />） */
    icon?: ReactNode
    /** 标题右侧附加内容（徽标等），排在「收起」按钮之前 */
    actions?: ReactNode
    /** 透传到外层容器 */
    className?: string
    children?: ReactNode
}

export type DrawerSurfaceProps = Omit<DrawerProps, 'open'> & {
    /** 面板节点：运行期要在它内部找可聚焦元素，静态渲染时可不传 */
    panelRef?: MutableRefObject<HTMLElement | null>
}

/** 遮罩 + 右侧面板的静态结构：不带任何运行期副作用，可在无 DOM 环境下直接取回调核对。 */
export function DrawerSurface({ onClose, title, icon, actions, className = '', panelRef, children }: DrawerSurfaceProps) {
    return (
        <div className={className || undefined}>
            <div className="drawer-mask" onClick={onClose} aria-hidden="true" />
            <section
                ref={panelRef}
                className="drawer-panel"
                role="dialog"
                aria-modal="true"
                aria-label={typeof title === 'string' ? title : undefined}
                tabIndex={-1}
            >
                <div className="drawer-head">
                    <h2 className="card-title">
                        {icon}
                        {title}
                    </h2>
                    <div className="row">
                        {actions}
                        {onClose ? (
                            <button type="button" className="btn btn-ghost btn-sm" onClick={onClose}>
                                收起
                            </button>
                        ) : null}
                    </div>
                </div>
                {children}
            </section>
        </div>
    )
}

export default function Drawer({ open, onClose, ...rest }: DrawerProps) {
    // onClose 常是内联箭头函数：走 ref 取值，避免每次父级渲染都重挂监听、重锁滚动；
    // 依赖里只放「有没有关闭途径」这个布尔值，函数本身换了身份不该触发重挂。
    const onCloseRef = useRef(onClose)
    const panelRef = useRef<HTMLElement | null>(null)
    const canClose = typeof onClose === 'function'

    useEffect(() => {
        onCloseRef.current = onClose
    }, [onClose])

    useEffect(() => {
        return attachDrawerRuntimeIfEnabled(document, open, canClose, () => onCloseRef.current?.(), panelRef) ?? undefined
    }, [open, canClose])

    // 运行期管滚动锁与焦点陷阱，这里只管互斥：职责不同，生命周期相同。
    useEffect(() => {
        if (!open) return undefined
        return claimOverlay('drawer', canClose ? () => onCloseRef.current?.() : null)
    }, [open, canClose])

    if (!open) return null

    return <DrawerSurface {...rest} onClose={onClose} panelRef={canClose ? panelRef : undefined} />
}
