/**
 * Modal · 弹窗（设计系统 .modal-mask / .modal / .modal-head / .modal-title /
 *                .modal-body / .modal-foot / .modal-note）
 *
 * .modal-mask 默认 display:none，加上 .show 才显示——所以 open=false 时整块不可见且不占位。
 * 点击遮罩与右上角关闭按钮都回调 onClose，弹窗内部点击不冒泡到遮罩。
 * 本组件不持有状态、不发请求，开关由调用方控制。
 */
import { useEffect, useRef } from 'react'
import type { ReactNode } from 'react'
import { createPortal } from 'react-dom'
import { X } from 'lucide-react'

import { claimOverlay } from './overlayCoordinator'

export interface ModalProps {
    /** 是否显示 */
    open: boolean
    /** 标题文案 */
    title?: ReactNode
    /** 标题左侧图标（通常传 <IconChip />） */
    icon?: ReactNode
    /** 标题下方补充说明，走 .modal-note */
    note?: ReactNode
    /** 底部操作区，走 .modal-foot */
    footer?: ReactNode
    /** 关闭回调（遮罩点击、关闭按钮、Esc 由调用方决定） */
    onClose?: () => void
    /** .modal 的最大宽度（px）；默认 468，与设计系统一致，不传时其他页面像素级不变 */
    width?: number
    /** 透传到 .modal 本体 */
    className?: string
    children?: ReactNode
}

export default function Modal({
    open,
    title,
    icon,
    note,
    footer,
    onClose,
    width = 468,
    className = '',
    children,
}: ModalProps) {
    const onCloseRef = useRef(onClose)
    const canClose = typeof onClose === 'function'

    useEffect(() => {
        onCloseRef.current = onClose
    }, [onClose])

    // 打开即占住浮层位，关闭或卸载时把位子还回去；另一类浮层开起来时由它调用这里的 close。
    useEffect(() => {
        if (!open) return undefined
        return claimOverlay('modal', canClose ? () => onCloseRef.current?.() : null)
    }, [open, canClose])

    const maskClassName = ['modal-mask', open ? 'show' : ''].filter(Boolean).join(' ')
    const bodyClassName = ['modal', className].filter(Boolean).join(' ')

    const mask = (
        <div
            className={maskClassName}
            role="dialog"
            aria-modal={open ? true : undefined}
            aria-hidden={open ? undefined : true}
            onClick={onClose}
        >
            <div className={bodyClassName} style={{ maxWidth: width }} onClick={(event) => event.stopPropagation()}>
                <div className="modal-head">
                    <div>
                        <h3 className="modal-title">
                            {icon}
                            {title}
                        </h3>
                        {note ? <p className="modal-note">{note}</p> : null}
                    </div>
                    <button type="button" className="icon-btn" aria-label="关闭" onClick={onClose}>
                        <X />
                    </button>
                </div>
                {children ? <div className="modal-body">{children}</div> : null}
                {footer ? <div className="modal-foot">{footer}</div> : null}
            </div>
        </div>
    )

    // 打开时挂到 body：调用点常落在 position: sticky / overflow: hidden 的容器里，那层自带层叠上下文，
    // 弹窗留在原地时 z-index 只对内层有效，会被右边的卡片盖住、按钮点不到。
    // 直接拿 body 当容器，不额外塞一个 div，关掉或卸载时 React 把整块从 body 摘走，不留空壳。
    // 没有 document（node 里跑的服务端渲染）就按原样渲染，不碰 body。
    if (!open || typeof document === 'undefined' || !document.body) return mask
    return createPortal(mask, document.body)
}
