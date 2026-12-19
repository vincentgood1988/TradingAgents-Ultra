/** 列表页导出：把当前筛选结果落成 CSV，字段顺序由调用方给。 */

function cell(value: unknown): string {
    if (value === null || value === undefined) return ''
    return String(value).replace(/\r|\n/g, ' ').replace(/"/g, '""')
}

export function toCsv(header: string[], rows: Array<Array<unknown>>): string {
    const lines = [header.map(cell).join(',')]
    for (const row of rows) lines.push(row.map(cell).join(','))
    return lines.join('\r\n')
}

/** 加 BOM 再下载：Excel 打开中文表头不乱码。 */
export function downloadCsv(filename: string, header: string[], rows: Array<Array<unknown>>): void {
    const blob = new Blob(['\ufeff' + toCsv(header, rows)], { type: 'text/csv;charset=utf-8' })
    const url = URL.createObjectURL(blob)
    const anchor = document.createElement('a')
    anchor.href = url
    anchor.download = filename
    document.body.appendChild(anchor)
    anchor.click()
    anchor.remove()
    URL.revokeObjectURL(url)
}
