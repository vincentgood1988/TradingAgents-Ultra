import type { ReactNode } from 'react'

import type { ListMessage } from './useListPage'

import AdminConsole from './AdminConsole'
import { Icon } from './AdminNavIcons'
import { CardTitle, ErrorState, Notice, PageHead, Pager, pendingText, readEmptyPair } from './adminUi'
import { DataTable, type TableColumn } from './adminTable'
import { FilterPanel, type FilterField } from './adminFilterBar'
import { PAGE_SIZE } from './useListPage'

/** 列表页统一版式：页头 + 筛选 + 卡片（错误/表格/分页）+ 提示 + 弹窗，页面只填内容。 */
export interface ListView<T> {
    active: string
    title: string
    subtitle: string
    crumb: string
    headTitle: string
    headDesc: string
    cardIcon: string
    cardTitle: string
    hint: string
    empty: { title: string; message: string }
    fields: FilterField[]
    columns: Array<TableColumn<T>>
    rows: T[]
}

export interface ListPageBindings {
    draft: Record<string, string>
    patch: (key: string, value: string) => void
    applyFilters: () => void
    reset: () => void
    error: string | null
    load: () => Promise<void>
    goto: (page: number) => void
    list: { total?: number; page?: number; page_size?: number; pages?: number } | null
    notice: ListMessage | null
}

/** 一页列表的完整渲染：页头、筛选、卡片、表格、分页、提示与弹窗。
 *  ``filtersLead`` 渲染在筛选面板之上（如日志页的「日志视图」切换卡），与筛选同区。 */
export function renderListPage<T>(
    page: ListPageBindings,
    view: ListView<T>,
    actions: ReactNode,
    alert?: ReactNode,
    dialogs?: ReactNode,
    filtersLead?: ReactNode
) {
    // 表格空行的三态：读失败说失败、还没读回来说读取中，只有真读到空才用页面给的那两句。
    const empty = readEmptyPair(
        page.list,
        page.error,
        view.empty,
        { title: '正在读取…', message: '接口返回后在这里列出这一页的记录。' },
        '读取失败'
    )
    return (
        <ListPageShell
            active={view.active}
            title={view.title}
            subtitle={view.subtitle}
            crumb={view.crumb}
            headTitle={view.headTitle}
            headDesc={view.headDesc}
            actions={actions}
            filters={
                <>
                    {filtersLead}
                    <FilterPanel
                        fields={view.fields}
                        draft={page.draft}
                        patch={page.patch}
                        onSearch={page.applyFilters}
                        onReset={page.reset}
                    />
                </>
            }
            cardIcon={view.cardIcon}
            cardTitle={view.cardTitle}
            hint={view.hint}
            error={page.error}
            onRetry={() => void page.load()}
            table={<DataTable columns={view.columns} rows={view.rows} empty={empty} />}
            pager={
                <Pager
                    total={page.list?.total || 0}
                    page={page.list?.page || 1}
                    pageSize={page.list?.page_size || PAGE_SIZE}
                    pages={page.list?.pages || 0}
                    onChange={page.goto}
                />
            }
            notice={page.notice}
            alert={alert}
        >
            {dialogs}
        </ListPageShell>
    )
}

interface ListPageShellProps {
    active: string
    title: string
    subtitle: string
    crumb: string
    headTitle: string
    headDesc: ReactNode
    actions?: ReactNode
    filters: ReactNode
    cardIcon: string
    cardTitle: string
    hint: string
    error: string | null
    onRetry: () => void
    table: ReactNode
    pager: ReactNode
    notice: ListMessage | null
    alert?: ReactNode
    children?: ReactNode
}

export function ListPageShell(props: ListPageShellProps) {
    return (
        <AdminConsole active={props.active} title={props.title} subtitle={props.subtitle} crumb={props.crumb}>
            <PageHead title={props.headTitle} desc={props.headDesc} actions={props.actions} />
            {props.filters}
            <div className="card mt-16">
                <CardTitle icon={props.cardIcon} hint={pendingText(props.error, props.hint)}>
                    {props.cardTitle}
                </CardTitle>
                {props.error ? <ErrorState message={props.error} onRetry={props.onRetry} /> : props.table}
                {props.pager}
            </div>
            {props.notice ? <Notice tone={props.notice.tone}>{props.notice.text}</Notice> : null}
            {props.alert}
            {props.children}
        </AdminConsole>
    )
}

/** 列表页右上角的导出入口：忙碌态与图标只写一处。 */
export function ExportCsvButton({ busy, onExport }: { busy: boolean; onExport: () => void }) {
    return (
        <button className="btn btn-secondary btn-sm" type="button" disabled={busy} onClick={onExport}>
            <Icon name="download" />
            导出 CSV
        </button>
    )
}
