/**
 * 金额换算：后端一律传「分」，界面一律显示两位小数的「元」。
 *
 * 只有这一处做换算与舍入，四个用户端页面都从这里取，避免每页各写一份 ÷100。
 * 入参非法（空、非数字）时返回破折号而不是 0，避免把「读不到」显示成「没钱」。
 */

/** 分 → 元文本（两位小数，不含千分位）：99900 → "999.00" */
export function centsToYuan(value: unknown): string {
    const cents = toCents(value)
    if (cents === null) return '—'
    return (cents / 100).toFixed(2)
}

/** 分 → 数字型分；空值与非法值回 null，不做 0 兜底 */
export function toCents(value: unknown): number | null {
    if (value === null || value === undefined || value === '') return null
    const number = typeof value === 'number' ? value : Number(value)
    if (!Number.isFinite(number)) return null
    return Math.round(number)
}

/** 元（用户输入的文本）→ 分：整数分，四舍五入；非法输入回 null */
export function yuanToCents(value: unknown): number | null {
    const text = String(value ?? '').trim()
    if (!text) return null
    const number = Number(text)
    if (!Number.isFinite(number) || number < 0) return null
    return Math.round(number * 100)
}

/** 分 → 带千分位的元文本：5595300 → "55,953.00" */
export function centsToYuanText(value: unknown): string {
    const cents = toCents(value)
    if (cents === null) return '—'
    const sign = cents < 0 ? '-' : ''
    const abs = Math.abs(cents)
    const whole = Math.floor(abs / 100).toString().replace(/\B(?=(\d{3})+(?!\d))/g, ',')
    const rest = (abs % 100).toString().padStart(2, '0')
    return `${sign}${whole}.${rest}`
}
