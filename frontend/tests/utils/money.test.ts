import { describe, expect, it } from 'vitest'

import { centsToYuan, centsToYuanText, toCents, yuanToCents } from '@/utils/money'

describe('金额换算：接口传分，界面显示元', () => {
    it('turns 99900 cents into 999.00 yuan', () => {
        expect(centsToYuan(99900)).toBe('999.00')
    })

    it('keeps two decimals for small and zero amounts', () => {
        expect(centsToYuan(0)).toBe('0.00')
        expect(centsToYuan(1)).toBe('0.01')
        expect(centsToYuan(29970)).toBe('299.70')
        expect(centsToYuan(998000)).toBe('9980.00')
    })

    it('never shows a fake zero when the value is unreadable', () => {
        expect(centsToYuan(null)).toBe('—')
        expect(centsToYuan(undefined)).toBe('—')
        expect(centsToYuan('')).toBe('—')
        expect(centsToYuan('abc')).toBe('—')
    })

    it('rounds to whole cents and formats thousands only when asked', () => {
        expect(toCents(99900.4)).toBe(99900)
        expect(centsToYuanText(5595300)).toBe('55,953.00')
        expect(centsToYuan(5595300)).toBe('55953.00')
    })

    it('parses a yuan input back to cents for withdraw forms', () => {
        expect(yuanToCents('999')).toBe(99900)
        expect(yuanToCents('999.5')).toBe(99950)
        expect(yuanToCents('0.015')).toBe(2)
        expect(yuanToCents('')).toBeNull()
        expect(yuanToCents('-1')).toBeNull()
        expect(yuanToCents('abc')).toBeNull()
    })
})
