/**
 * 运营端容器层：卡片外壳与表单弹窗外壳只在这里写一次。
 * 页面只给标题、说明与内容，不再各自拼 card-head / modal-foot 那套结构。
 */
import type { ReactNode } from 'react'

import AdminConsole from './AdminConsole'
import { AdminModal, CardTitle, PageHead } from './adminUi'

/** 一张卡片：图标 + 标题 + 提示 + 内容。运营端「一块内容一张卡」全走这里。 */
export function PanelCard({
    icon,
    title,
    hint,
    className = '',
    children,
}: {
    icon: string
    title: ReactNode
    hint?: ReactNode
    className?: string
    children: ReactNode
}) {
    return (
        <div className={className ? `card ${className}` : 'card'}>
            <CardTitle icon={icon} hint={hint}>
                {title}
            </CardTitle>
            {children}
        </div>
    )
}

/** 弹窗的固定文案：icon / title / note 三件套，页面把常量放在模块顶层。 */
export interface DialogMeta {
    icon: string
    title: ReactNode
    note?: ReactNode
}

/**
 * 关闭请求的唯一入口：提交在途（``busy``）时不生效，与主按钮的 ``disabled`` 同一语义。
 * 遮罩点击、右上角 ×、取消按钮三条路都走它，避免「关得掉、请求却已经丢了」。
 */
export function closeWhileBusy(busy: boolean, onClose: () => void): () => void {
    return () => {
        if (busy) return
        onClose()
    }
}

/** 表单弹窗外壳：标题、说明、取消与主按钮页脚一处实现，页面只交内容与提交动作。 */
export function FormDialog({
    meta,
    show,
    busy = false,
    submitLabel,
    onClose,
    onSubmit,
    children,
}: {
    meta: DialogMeta
    show: boolean
    busy?: boolean
    submitLabel: ReactNode
    onClose: () => void
    onSubmit: () => void
    children: ReactNode
}) {
    const requestClose = closeWhileBusy(busy, onClose)
    return (
        <AdminModal
            show={show}
            icon={meta.icon}
            title={meta.title}
            note={meta.note}
            onClose={requestClose}
            footer={
                <>
                    <button className="btn btn-ghost" type="button" disabled={busy} onClick={requestClose}>
                        取消
                    </button>
                    <button className="btn btn-primary" type="button" disabled={busy} onClick={onSubmit}>
                        {submitLabel}
                    </button>
                </>
            }
        >
            {children}
        </AdminModal>
    )
}

/** 页面骨架的固定文案：active / title / subtitle / crumb / desc，页面放模块顶层常量。 */
export interface PageMeta {
    active: string
    title: string
    subtitle: string
    crumb: string
    desc: ReactNode
}

/** 运营端页面骨架：侧边导航外壳 + 页头一处写，页面只给元数据、右上动作与内容。 */
export function AdminPage({
    meta,
    actions,
    children,
}: {
    meta: PageMeta
    actions?: ReactNode
    children: ReactNode
}) {
    return (
        <AdminConsole active={meta.active} title={meta.title} subtitle={meta.subtitle} crumb={meta.crumb}>
            <PageHead title={meta.title} desc={meta.desc} actions={actions} />
            {children}
        </AdminConsole>
    )
}
