/**
 * 下单面板的前置校验：页面只管状态与渲染，规则集中在纯函数里，便于单测直接覆盖。
 * 市价单不需要价格，价格项的校验只在限价单下执行。
 */
export type DraftErrors = { symbol?: string; qty?: string; price?: string }

export type DraftValues = {
    symbol: string
    priceType: 'limit' | 'market'
    qty: string
    price: string
}

export const SYMBOL_REQUIRED = '请先填写标的'
export const QTY_LOT_REQUIRED = '数量需为 100 股的整数倍'
export const PRICE_POSITIVE = '价格必须大于 0'

/** 一次收全所有字段的问题，不提前返回：用户改一轮就能全部补齐 */
export function validateDraft(draft: DraftValues): DraftErrors {
    const next: DraftErrors = {}
    if (!draft.symbol.trim()) next.symbol = SYMBOL_REQUIRED
    const qty = Number(draft.qty)
    if (!Number.isFinite(qty) || qty <= 0 || qty % 100 !== 0) next.qty = QTY_LOT_REQUIRED
    if (draft.priceType !== 'market') {
        const price = Number(draft.price)
        if (!Number.isFinite(price) || price <= 0) next.price = PRICE_POSITIVE
    }
    return next
}

/** 输入框内容一改就清掉该字段的问题；没有该项时原样返回，避免多余重渲染 */
export function clearFieldError(prev: DraftErrors, key: keyof DraftErrors): DraftErrors {
    if (prev[key] === undefined) return prev
    const next = { ...prev }
    delete next[key]
    return next
}

/** 提示文案：只有一项时直接报该项原文，多项时只报条数，具体位置由输入框标红指出 */
export function draftErrorToast(errs: DraftErrors): string {
    const messages = Object.values(errs).filter((item): item is string => Boolean(item))
    if (messages.length === 0) return ''
    return messages.length === 1 ? messages[0] : `有 ${messages.length} 项未填写或填写有误`
}
