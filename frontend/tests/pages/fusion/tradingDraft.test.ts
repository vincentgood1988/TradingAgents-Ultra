import { describe, expect, it } from 'vitest'

import { clearFieldError, validateDraft, type DraftErrors } from '@/pages/fusion/tradingDraft'

describe('validateDraft', () => {
    it('reports every empty field at once instead of stopping at the first one', () => {
        const errs = validateDraft({ symbol: '  ', priceType: 'limit', qty: '', price: '' })
        expect(errs.symbol).toBe('请先填写标的')
        expect(errs.qty).toBe('数量需为 100 股的整数倍')
        expect(errs.price).toBe('价格必须大于 0')
        expect(Object.keys(errs)).toEqual(['symbol', 'qty', 'price'])
    })

    it('skips the price check on market orders', () => {
        const errs = validateDraft({ symbol: '600519', priceType: 'market', qty: '100', price: '' })
        expect(errs.price).toBeUndefined()
        expect(errs).toEqual({})
    })
})

describe('clearFieldError', () => {
    it('drops the edited field and keeps the rest so the red border follows the input', () => {
        const prev: DraftErrors = { symbol: '请先填写标的', qty: '数量需为 100 股的整数倍' }
        const next = clearFieldError(prev, 'symbol')
        expect(next.symbol).toBeUndefined()
        expect(next.qty).toBe('数量需为 100 股的整数倍')
        expect(prev.symbol).toBe('请先填写标的')
    })
})
