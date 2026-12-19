/**
 * 时间显示口径：库里的时间串一律按 UTC 理解，界面一律按北京时间显示到分钟。
 *
 * 后端返回的是 `datetime.isoformat()` 的 UTC 串（可能带 `+00:00`，也可能不带后缀），
 * 不带后缀时补 `Z` 再解析，避免被当成浏览器本地时间导致整体偏 8 小时。
 */
export function stampText(raw: string | null | undefined): string {
    if (!raw) return '—'
    const stamp = new Date(/[Z+]/.test(raw) ? raw : `${raw}Z`)
    if (Number.isNaN(stamp.getTime())) return raw
    return stamp.toLocaleString('zh-CN', {
        timeZone: 'Asia/Shanghai',
        year: 'numeric',
        month: '2-digit',
        day: '2-digit',
        hour: '2-digit',
        minute: '2-digit',
        hour12: false,
    })
}
