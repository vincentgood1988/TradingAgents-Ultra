import { describe, expect, it } from 'vitest'

import {
    formatChangePct,
    formatHighestLianban,
    formatLimitPair,
    formatMoney,
    formatTradeDate,
    formatTurnover,
    formatTurnoverAverage,
    formatUpdatedAt,
    highestLianban,
} from '@/utils/activityFormat'

describe('formatLimitPair', () => {
    it('renders both counts from the snapshot', () => {
        expect(formatLimitPair(42, 6)).toBe('涨停 42 / 跌停 6')
    })

    it('keeps a dash when either side is missing', () => {
        expect(formatLimitPair(null, 6)).toBe('—')
        expect(formatLimitPair(42, undefined)).toBe('—')
    })
})

describe('highestLianban', () => {
    it('returns the highest level that still has stocks', () => {
        expect(highestLianban({ '1': 32, '2': 7, '5': 1 })).toBe(5)
    })

    it('ignores empty levels and empty distributions', () => {
        expect(highestLianban({ '1': 0, '3': 0 })).toBeNull()
        expect(highestLianban({})).toBeNull()
        expect(highestLianban(null)).toBeNull()
    })

    it('formats the level for the card sub line', () => {
        expect(formatHighestLianban({ '1': 32, '4': 2 })).toBe('最高连板 4 连板')
        expect(formatHighestLianban({})).toBe('最高连板 —')
    })
})

describe('amount and rate formatting', () => {
    it('switches between 万亿 and 亿', () => {
        expect(formatMoney(1.82e12)).toBe('1.82 万亿')
        expect(formatMoney(9.64e10)).toBe('964.00 亿')
        expect(formatMoney(52000000)).toBe('52000000')
        expect(formatMoney(null)).toBe('—')
    })

    it('keeps two decimals for turnover and change', () => {
        expect(formatTurnover(2.14)).toBe('2.14%')
        expect(formatTurnover(null)).toBe('—')
        expect(formatChangePct(0.43)).toBe('融资余额环比 +0.43%')
        expect(formatChangePct(-0.2)).toBe('融资余额环比 -0.20%')
        expect(formatChangePct(null)).toBe('环比 —')
        expect(formatTurnoverAverage(1.97)).toBe('近 5 日均值 1.97%')
        expect(formatTurnoverAverage(null)).toBe('近 5 日均值 —')
    })
})

describe('time formatting', () => {
    it('shows the update time and trade date', () => {
        expect(formatUpdatedAt('2026-10-16 14:05:00')).toBe('14:05')
        expect(formatUpdatedAt(null)).toBe('—')
        expect(formatTradeDate('2026-10-16')).toBe('交易日 2026-10-16')
        expect(formatTradeDate(null)).toBe('交易日 —')
    })
})
