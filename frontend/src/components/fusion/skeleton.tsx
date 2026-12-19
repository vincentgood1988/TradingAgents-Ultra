import type { CSSProperties } from 'react'

/**
 * U3 骨架屏共用小组件（§11.7 DRY）：供 SectorSkeleton / NewsFlowSkeleton 复用。
 *
 * 只产出骨架块本身：颜色与动效全部来自 design-system.css 既有 `.skeleton` / `.sk-bar`，
 * 不新增变量、不写死像素；块本身一律 `aria-hidden`，容器（`aria-busy` + `sr-only`）由各页骨架组件负责。
 */

/** 生成 [0, count) 的稳定序号数组，供定长占位复用。 */
export function indices(count: number): number[] {
    return Array.from({ length: count }, (_, index) => index)
}

/** 一条骨架横线（`.sk-line`）；宽高由调用方的 className / style 覆写。 */
export function SkLine({ className, style }: { className?: string; style?: CSSProperties }) {
    return <div className={`skeleton sk-line ${className ?? ''}`.trim()} style={style} aria-hidden="true" />
}

/** 一枚骨架胶囊（`.sk-chip`），对齐新闻流的平台 / 时间 / 情绪徽标位。 */
export function SkChip() {
    return <span className="skeleton sk-chip" aria-hidden="true" />
}

/** 一行键值骨架（`.sk-kv`）：左右两条 bar，对齐真实 `.kv` 的 padding 与虚线分隔。 */
export function SkKvRow() {
    return (
        <div className="sk-kv" aria-hidden="true">
            <span className="sk-bar sk-kv-k" />
            <span className="sk-bar sk-kv-v" />
        </div>
    )
}

/** 各列的占位宽度（%），按列序循环取值；行内再按行号做小幅错落，观测上更接近真实表。 */
const COLUMN_WIDTHS = [72, 60, 54, 58, 52]

/** 表格骨架：直接复用 `.table` 结构（表头 + 若干行），单元格内放 `.sk-bar`，不新增类。 */
export function SkTableRows({ columns, rows }: { columns: number; rows: number }) {
    const widthAt = (column: number, row: number) => COLUMN_WIDTHS[column % COLUMN_WIDTHS.length] - (row % 3) * 7
    return (
        <div className="table-scroll">
            <table className="table" aria-hidden="true">
                <thead>
                    <tr>
                        {indices(columns).map(column => (
                            <th key={column}>
                                <span className="sk-bar" style={{ width: `${widthAt(column, 0)}%` }} />
                            </th>
                        ))}
                    </tr>
                </thead>
                <tbody>
                    {indices(rows).map(row => (
                        <tr key={row}>
                            {indices(columns).map(column => (
                                <td key={column}>
                                    <span className="sk-bar" style={{ width: `${widthAt(column, row + 1)}%` }} />
                                </td>
                            ))}
                        </tr>
                    ))}
                </tbody>
            </table>
        </div>
    )
}
