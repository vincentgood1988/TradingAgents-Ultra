/**
 * 控制台「资金活跃度」卡片的展示口径：空值一律显示 —，不把缺数渲染成 0。
 */
export function formatLimitPair(up: number | null | undefined, down: number | null | undefined): string {
    if (up === null || up === undefined || down === null || down === undefined) return '—'
    return `涨停 ${up} / 跌停 ${down}`
}

export function highestLianban(dist: Record<string, number> | null | undefined): number | null {
    if (!dist) return null
    let highest: number | null = null
    for (const [level, count] of Object.entries(dist)) {
        const rank = Number(level)
        if (!Number.isFinite(rank) || !count) continue
        if (highest === null || rank > highest) highest = rank
    }
    return highest
}

export function formatHighestLianban(dist: Record<string, number> | null | undefined): string {
    const highest = highestLianban(dist)
    return highest === null ? '最高连板 —' : `最高连板 ${highest} 连板`
}

export function formatMoney(value: number | null | undefined): string {
    if (value === null || value === undefined || !Number.isFinite(value)) return '—'
    const abs = Math.abs(value)
    if (abs >= 1e12) return `${(value / 1e12).toFixed(2)} 万亿`
    if (abs >= 1e8) return `${(value / 1e8).toFixed(2)} 亿`
    return value.toFixed(0)
}

export function formatTurnover(value: number | null | undefined): string {
    if (value === null || value === undefined || !Number.isFinite(value)) return '—'
    return `${value.toFixed(2)}%`
}

export function formatChangePct(value: number | null | undefined): string {
    if (value === null || value === undefined || !Number.isFinite(value)) return '环比 —'
    const sign = value > 0 ? '+' : ''
    return `融资余额环比 ${sign}${value.toFixed(2)}%`
}

export function formatTurnoverAverage(value: number | null | undefined): string {
    if (value === null || value === undefined || !Number.isFinite(value)) return '近 5 日均值 —'
    return `近 5 日均值 ${value.toFixed(2)}%`
}

export function formatUpdatedAt(value: string | null | undefined): string {
    if (!value) return '—'
    const parsed = new Date(String(value).replace(' ', 'T'))
    if (Number.isNaN(parsed.getTime())) return '—'
    return parsed.toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit', hour12: false })
}

export function formatTradeDate(value: string | null | undefined): string {
    return value ? `交易日 ${value}` : '交易日 —'
}
