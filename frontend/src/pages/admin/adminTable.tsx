import type { ReactNode } from 'react'

import { EmptyState, money } from './adminUi'

/** 列表页共用的表格骨架：列声明与空态由页面给，行渲染只在这一处。 */

export interface TableColumn<T> {
    title: string
    render: (row: T) => ReactNode
}

export function DataTable<T>({
    columns,
    rows,
    empty,
}: {
    columns: Array<TableColumn<T>>
    rows: T[]
    empty: { title: string; message: string }
}) {
    return (
        <div className="table-scroll">
            <table className="table">
                <thead>
                    <tr>
                        {columns.map((column) => (
                            <th key={column.title}>{column.title}</th>
                        ))}
                    </tr>
                </thead>
                <tbody>
                    {rows.map((row, index) => (
                        <tr key={rowKey(row) ?? index}>
                            {columns.map((column) => (
                                <td key={column.title}>{column.render(row)}</td>
                            ))}
                        </tr>
                    ))}
                    {!rows.length ? (
                        <tr>
                            <td colSpan={columns.length}>
                                <EmptyState title={empty.title} message={empty.message} />
                            </td>
                        </tr>
                    ) : null}
                </tbody>
            </table>
        </div>
    )
}

function rowKey(row: unknown): string | number | null {
    if (row && typeof row === 'object' && 'id' in row) {
        const value = (row as { id?: unknown }).id
        return typeof value === 'string' || typeof value === 'number' ? value : null
    }
    return null
}

/** 金额列与状态列的口径固定在公共件里，页面只给数据。 */
export function CellNum({ cents }: { cents: unknown }) {
    return <span className="num">{money(cents)}</span>
}

export function CellMono({ children }: { children: ReactNode }) {
    return <span className="mono">{children}</span>
}
