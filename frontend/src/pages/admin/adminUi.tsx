import type { ReactNode } from 'react'

import { Icon } from './AdminNavIcons'

/** 列表页与详情弹窗共用的展示件：只做布局与文案，不含取数逻辑。 */

export function PageHead({ title, desc, actions }: { title: string; desc: ReactNode; actions?: ReactNode }) {
    return (
        <div className="page-head">
            <div className="page-head-row">
                <div>
                    <h1>{title}</h1>
                    <p>{desc}</p>
                </div>
                {actions ? <div className="row">{actions}</div> : null}
            </div>
        </div>
    )
}

/**
 * 刷新按钮：转不转圈与能不能点分开判，两者语义不同，不能互相替代。
 * - busy：正在刷新。图标自转、文案改成「<label>中…」，与调用方给的 label 保持一致；
 * - disabled：列表正在做别的操作，此时只禁用，不转圈也不改文案。
 */
export function RefreshButton({
    label = '刷新',
    buttonClass = 'btn btn-ghost btn-sm',
    busy,
    disabled,
    onRefresh,
}: {
    label?: string
    buttonClass?: string
    busy?: boolean
    disabled?: boolean
    onRefresh: () => void
}) {
    return (
        <button className={buttonClass} type="button" disabled={Boolean(busy) || Boolean(disabled)} onClick={onRefresh}>
            <Icon name="refresh" className={busy ? 'spin' : undefined} />
            {busy ? `${label}中…` : label}
        </button>
    )
}

/**
 * 页头右上角的「状态徽标 + 刷新按钮」：各处文案不同，结构与落点只写一次。
 * - busy 只接刷新态（正在重读这份数据）：图标自转、文案改「<label>中…」；
 * - 别的操作在忙用 disabled：只禁用，不转圈也不改文案。
 * 把 busy 拿去塞非刷新态，会同时触发自转与「刷新中…」文案，等于界面在撒谎。
 */
export function RefreshAction({
    badgeClass,
    badge,
    label = '刷新',
    buttonClass = 'btn btn-ghost btn-sm',
    busy,
    disabled,
    onRefresh,
}: {
    badgeClass: string
    badge: ReactNode
    label?: string
    buttonClass?: string
    busy?: boolean
    disabled?: boolean
    onRefresh: () => void
}) {
    return (
        <>
            <span className={badgeClass}>{badge}</span>
            <RefreshButton label={label} buttonClass={buttonClass} busy={busy} disabled={disabled} onRefresh={onRefresh} />
        </>
    )
}

export function CardTitle({ icon, children, hint }: { icon: string; children: ReactNode; hint?: ReactNode }) {
    return (
        <div className="card-head">
            <h2 className="card-title">
                <span className="icon-chip chip-amber">
                    <Icon name={icon} />
                </span>
                {children}
            </h2>
            {hint ? <span className="card-hint">{hint}</span> : null}
        </div>
    )
}

const STATUS_BADGES: Record<string, string> = {
    normal: 'badge badge-emerald',
    disabled: 'badge badge-rose',
    deleted: 'badge badge-slate',
}

export function StatusBadge({ status, label }: { status: string; label?: string | null }) {
    return <span className={STATUS_BADGES[status] || 'badge badge-slate'}>{label || status}</span>
}

export function PermChips({ items }: { items: Array<{ key: string; label: string; granted: boolean }> }) {
    return (
        <div className="row" style={{ gap: 4 }}>
            {items.map((item) => (
                <span key={item.key} className={item.granted ? 'admin-perm' : 'admin-perm off'}>
                    <span className="mono">{item.key}</span>
                    {item.label}
                </span>
            ))}
        </div>
    )
}

/** 一次读数的三种状态：还没读到 / 读失败 / 读到；失败不等于没数据，两者文案必须分开。 */
export type ReadState = 'loading' | 'failed' | 'ready'

export function readStateOf<T>(data: T | null | undefined, error: string | null | undefined): ReadState {
    if (error) return 'failed'
    return data === null || data === undefined ? 'loading' : 'ready'
}

/** 页头徽标与卡片脚注的读数文案：失败说「读取失败」，只有真没读回来才是「正在读取…」。 */
export function readText<T>(
    data: T | null | undefined,
    error: string | null | undefined,
    ready: string,
    loading = '正在读取…',
    failed = '读取失败'
): string {
    const state = readStateOf(data, error)
    if (state === 'failed') return failed
    return state === 'ready' ? ready : loading
}

/** 读失败时唯一允许出现的说法：只说这次没读回来，不解释实现，也不说「没有」。 */
export const READ_FAILED_LINE = '这次请求没有读回来，本块读数不可用。'

/** 空态与表格空行的两句话：真读到空说什么、还没读回来时说什么。 */
export type ReadTextPair = { title: string; message: string }

/** 空态的三态文案：读失败说失败、还没读回来说读取中，只有真读到空才用调用方给的「没有…」。 */
export function emptyReadText<T>(
    data: T | null | undefined,
    error: string | null | undefined,
    empty: ReadTextPair,
    loading: ReadTextPair,
    failed: ReadTextPair
): ReadTextPair {
    const state = readStateOf(data, error)
    if (state === 'failed') return failed
    return state === 'ready' ? empty : loading
}

/** 空态三类文案：真读到空 / 还没读回来 / 读数失败时的标题与说明。 */
export type EmptyTexts = { empty: ReadTextPair; loading: ReadTextPair; failedTitle: string }

/** 空态与表格空行的三态文案：失败那一句全站统一用 READ_FAILED_LINE，页面只给标题。 */
export function readEmptyPair<T>(
    data: T | null | undefined,
    error: string | null | undefined,
    empty: ReadTextPair,
    loading: ReadTextPair,
    failedTitle: string
): ReadTextPair {
    return emptyReadText(data, error, empty, loading, { title: failedTitle, message: READ_FAILED_LINE })
}

export type ReadEmptyProps<T> = {
    data: T | null | undefined
    error: string | null | undefined
    texts: EmptyTexts
}

/** 表格里的三态空态：页面只给读数字段与三类文案，判据与渲染落点只在公共件里。 */
export function renderReadEmptyState<T>({ data, error, texts }: ReadEmptyProps<T>) {
    return <EmptyState {...readEmptyPair(data, error, texts.empty, texts.loading, texts.failedTitle)} />
}

/** 计数类读数：接口没给这个字段时按「读取中 / 读取失败」说，不当成 0。 */
export function countText(
    value: number | null | undefined,
    error: string | null | undefined,
    ready: (count: number) => string,
    loading = '正在读取…',
    failed = '读取失败'
): string {
    const state = readStateOf(value, error)
    if (state === 'failed') return failed
    return state === 'ready' ? ready(Number(value)) : loading
}

/** 读数徽标配色：读失败用红、读到值用绿、还没读到（含字段缺失）用灰。 */
export function readBadgeClass(state: ReadState): string {
    if (state === 'failed') return 'badge badge-rose'
    return state === 'ready' ? 'badge badge-emerald' : 'badge badge-slate'
}

/** 读数还没到时的占位文案：读失败说失败，只有真没读回来才是「正在读取…」。 */
export function pendingText(error: string | null | undefined, loading = '正在读取…', failed = '读取失败'): string {
    return error ? failed : loading
}

export function ErrorState({ message, onRetry }: { message: string; onRetry?: () => void }) {
    return (
        <div className="empty" role="alert">
            <Icon name="alert" />
            <div className="empty-title">接口读取失败</div>
            <div>{message}</div>
            {onRetry ? (
                <button className="btn btn-secondary mt-12" type="button" onClick={onRetry}>
                    <Icon name="refresh" />
                    重新加载
                </button>
            ) : null}
        </div>
    )
}

export function EmptyState({ title, message }: { title: string; message: string }) {
    return (
        <div className="empty">
            <Icon name="search" />
            <div className="empty-title">{title}</div>
            <div>{message}</div>
        </div>
    )
}

export function Notice({ tone, children }: { tone: 'info' | 'danger'; children: ReactNode }) {
    return (
        <div className={tone === 'danger' ? 'admin-alert danger mt-16' : 'admin-alert mt-16'} role={tone === 'danger' ? 'alert' : undefined}>
            <Icon name={tone === 'danger' ? 'alert' : 'shield'} />
            <div>{children}</div>
        </div>
    )
}

export function Pager({
    total,
    page,
    pageSize,
    pages,
    onChange,
}: {
    total: number
    page: number
    pageSize: number
    pages: number
    onChange: (page: number) => void
}) {
    const buttons = Array.from({ length: Math.min(5, Math.max(pages, 1)) }, (_, index) => index + 1)
    return (
        <div className="pager">
            <span className="pager-info">
                共 {total} 条 · 每页 {pageSize} 条
            </span>
            <button className="btn btn-ghost btn-sm" type="button" disabled={page <= 1} onClick={() => onChange(page - 1)}>
                上一页
            </button>
            {buttons.map((item) => (
                <button
                    key={item}
                    className={item === page ? 'btn btn-primary btn-sm' : 'btn btn-ghost btn-sm'}
                    type="button"
                    onClick={() => onChange(item)}
                >
                    {item}
                </button>
            ))}
            <button
                className="btn btn-ghost btn-sm"
                type="button"
                disabled={pages === 0 || page >= pages}
                onClick={() => onChange(page + 1)}
            >
                下一页
            </button>
        </div>
    )
}

export function AdminModal({
    show,
    title,
    icon,
    note,
    onClose,
    footer,
    children,
}: {
    show: boolean
    title: ReactNode
    icon: string
    note?: ReactNode
    onClose: () => void
    footer?: ReactNode
    children: ReactNode
}) {
    if (!show) return null
    return (
        <div className="modal-mask show" onClick={(event) => event.target === event.currentTarget && onClose()}>
            <div className="modal modal-wide">
                <div className="modal-head">
                    <h3 className="modal-title">
                        <span className="icon-chip chip-amber">
                            <Icon name={icon} />
                        </span>
                        {title}
                    </h3>
                    <button aria-label="关闭" className="icon-btn icon-btn-sm" type="button" title="关闭" onClick={onClose}>
                        <Icon name="close" />
                    </button>
                </div>
                {note ? <p className="modal-note">{note}</p> : null}
                <div className="modal-body">{children}</div>
                {footer ? <div className="modal-foot">{footer}</div> : null}
            </div>
        </div>
    )
}

/** 列表页共用的详情弹窗：只读展示，底部只留关闭，失败原因留在弹窗里。 */
export function DetailModal({
    show,
    icon,
    title,
    note,
    failure,
    onClose,
    children,
}: {
    show: boolean
    icon: string
    title: ReactNode
    note?: ReactNode
    failure?: string | null
    onClose: () => void
    children: ReactNode
}) {
    return (
        <AdminModal
            show={show}
            icon={icon}
            title={title}
            note={note}
            onClose={onClose}
            footer={
                <button className="btn btn-ghost" type="button" onClick={onClose}>
                    关闭
                </button>
            }
        >
            {failure ? <ErrorState message={failure} /> : null}
            {children}
        </AdminModal>
    )
}

export function SectionCard({ icon, title, children }: { icon: string; title: string; children: ReactNode }) {
    return (
        <div className="card card-soft">
            <div className="card-head">
                <h3 className="card-title">
                    <span className="icon-chip chip-amber">
                        <Icon name={icon} />
                    </span>
                    {title}
                </h3>
            </div>
            {children}
        </div>
    )
}

export function Kv({ label, children }: { label: ReactNode; children: ReactNode }) {
    return (
        <div className="kv">
            <span className="kv-k">{label}</span>
            <span className="kv-v">{children}</span>
        </div>
    )
}

export function Missing({ reason }: { reason: string | null }) {
    return <p className="admin-section-missing">未接入：{reason || '暂无可用的数据来源'}</p>
}

export interface ReasonDialogProps {
    show: boolean
    title: string
    note: string
    icon?: string
    reasonLabel: string
    reason: string
    onReason: (value: string) => void
    error: string | null
    busy: boolean
    confirmLabel: string
    onClose: () => void
    onConfirm: () => void
    warn?: ReactNode
    children?: ReactNode
}

/**
 * 撤销与退款共用的确认弹窗：正文由调用方给，原因必填，失败提示留在弹窗内。
 * 形参按语义分组（弹窗 / 原因 / 动作），不占一屏标识符行。
 */
export function ReasonDialog({
    show, title, note, icon = 'alert',
    reasonLabel, reason, onReason,
    error, busy, confirmLabel,
    onClose, onConfirm, warn, children,
}: ReasonDialogProps) {
    return (
        <AdminModal
            show={show}
            icon={icon}
            title={title}
            note={note}
            onClose={onClose}
            footer={
                <>
                    <button className="btn btn-ghost" type="button" onClick={onClose}>
                        取消
                    </button>
                    <button className="btn btn-primary" type="button" disabled={busy} onClick={onConfirm}>
                        {confirmLabel}
                    </button>
                </>
            }
        >
            {children}
            <div className="mt-16">
                <label className="field-label">{reasonLabel}</label>
                <textarea className="textarea" rows={3} value={reason} onChange={(event) => onReason(event.target.value)} />
            </div>
            {warn ? (
                <div className="modal-warn">
                    <Icon name="alert" />
                    <div>{warn}</div>
                </div>
            ) : null}
            {error ? <Notice tone="danger">{error}</Notice> : null}
        </AdminModal>
    )
}

/** 金额一律以「分」传输，展示时除以 100 并按千分位补齐两位小数。 */
export function money(cents: unknown): string {
    const value = Number(cents || 0) / 100
    return value.toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })
}

/** 时间戳来自库里的两种写法：去掉 T 与微秒后按分钟展示，解析不了就原样显示。 */
export function stamp(value: unknown): string {
    if (value === null || value === undefined || value === '') return '—'
    const text = String(value).replace('T', ' ')
    return text.length > 16 ? text.slice(0, 16) : text
}

export function ActionButton({
    icon,
    tip,
    onClick,
    disabled,
}: {
    icon: string
    tip: string
    onClick: () => void
    disabled?: boolean
}) {
    return (
        <button aria-label={tip} className="icon-btn icon-btn-sm tip" type="button" data-tip={tip} onClick={onClick} disabled={disabled}>
            <Icon name={icon} />
        </button>
    )
}
