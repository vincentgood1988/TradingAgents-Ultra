import { readFileSync } from 'node:fs'

import { describe, expect, it, vi } from 'vitest'
import { renderToStaticMarkup } from 'react-dom/server'

import { AttributionPanel, attributionQuery, readReviewReadings } from '@/pages/fusion/Review'

/** 真库返回的逐键样本：两笔已平仓成交各一条归因 */
const BODY_WITH_ITEMS = {
    status: 'success',
    snapshot_id: 2,
    period_start: '2026-10-01',
    period_end: '2026-10-31',
    count: 2,
    items: [
        {
            trade_id: 4,
            symbol: '000001.SZ',
            side: 'sell',
            qty: 1000,
            price: 10.6,
            is_sim: true,
            created_at: '2026-10-24 14:20:00',
            report_id: 'demo-report-000001',
            pool_id: 102,
            expected: '卖出 · 信心中 · 目标价 11.00 · 止损价 12.50',
            actual: '2026-10-24 平仓，成交价 10.60，成本 11.80，收益率 -10.17%，持仓 10 天',
            verdict: 'right',
            verdict_label: '命中',
            reason: '当时判断为看空，这笔实际收益率 -10.17%，方向与结果一致。',
            analysts: [],
            manual_edited: false,
        },
        {
            trade_id: 2,
            symbol: '600519.SH',
            side: 'sell',
            qty: 100,
            price: 1850.0,
            is_sim: true,
            created_at: '2026-10-22 14:10:00',
            report_id: 'demo-report-600519',
            pool_id: 101,
            expected: '买入 · 信心高 · 目标价 1800.00 · 止损价 1600.00',
            actual: '2026-10-22 平仓，成交价 1850.00，成本 1700.00，收益率 +8.82%，持仓 10 天',
            verdict: 'right',
            verdict_label: '命中',
            reason: '当时判断为看多，这笔实际收益率 +8.82%，方向与结果一致。',
            analysts: [
                { agent: '市场分析', verdict: '看多', stance: 'bull', key_finding: '放量突破前高', matched: 'right' },
                { agent: '基本面分析', verdict: '看空', stance: 'bear', key_finding: '毛利率下滑', matched: 'wrong' },
            ],
            manual_edited: false,
        },
    ],
}

/** 完全没有快照时：items 为空 */
const BODY_NO_SNAPSHOT = {
    status: 'empty',
    snapshot_id: null,
    count: 0,
    items: [],
    message: '该区间还没有复盘快照，先跑一次复盘。',
}

/** 快照在但归因行为 0 条：items 为空 */
const BODY_EMPTY_ITEMS = {
    status: 'success',
    snapshot_id: 1,
    period_start: '2026-09-29',
    period_end: '2026-10-28',
    count: 0,
    items: [],
}

const EMPTY_TITLE = '还没有可归因的复盘'

function renderBody(body: unknown): string {
    return renderToStaticMarkup(<AttributionPanel body={body as never} />)
}

function stubFetch(handler: (url: string, init?: RequestInit) => Response): string[] {
    const urls: string[] = []
    vi.stubGlobal('fetch', async (input: unknown, init?: RequestInit) => {
        const url = String(input)
        urls.push(url)
        return handler(url, init)
    })
    return urls
}

function json(body: unknown, status = 200): Response {
    return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } })
}

const REVIEW_SOURCE = readFileSync(new URL('../../../src/pages/fusion/Review.tsx', import.meta.url), 'utf8')

describe('复盘归因展示', () => {
    it('有归因数据时按真实字段渲染逐笔条目', () => {
        const html = renderBody(BODY_WITH_ITEMS)
        expect(html).toContain('600519.SH')
        expect(html).toContain('000001.SZ')
        expect(html).toContain('当时论据：买入 · 信心高 · 目标价 1800.00 · 止损价 1600.00')
        expect(html).toContain('实际走势：2026-10-22 平仓，成交价 1850.00，成本 1700.00，收益率 +8.82%，持仓 10 天')
        expect(html).toContain('当时判断为看空，这笔实际收益率 -10.17%，方向与结果一致。')
        expect(html).toContain('命中')
        expect(html).toContain('市场分析')
        expect(html).toContain('基本面分析')
        expect(html).not.toContain(EMPTY_TITLE)
    })

    it('没有快照时给明确空态，不是空白也不报错', () => {
        const html = renderBody(BODY_NO_SNAPSHOT)
        expect(html).toContain(EMPTY_TITLE)
        expect(html).toContain('该区间还没有复盘快照，先跑一次复盘。')
        expect(html).not.toContain('当时论据')
    })

    it('快照在但归因行为 0 条时同样走空态', () => {
        const html = renderBody(BODY_EMPTY_ITEMS)
        expect(html).toContain(EMPTY_TITLE)
        expect(html).not.toContain('当时论据')
    })

    it('接口失败把后端原因抛给页面已有的错误 surface', async () => {
        stubFetch((url) => {
            if (url.includes('/v1/fusion/review/attribution')) {
                return json({ detail: '归因读数暂时取不到' }, 503)
            }
            if (url.includes('/v1/fusion/review/summary')) return json({ status: 'success', snapshot_id: 2 })
            if (url.includes('/v1/fusion/review/trades')) return json({ count: 0, total: 0, items: [] })
            return json({ status: 'success', count: 0, suggestions: [], note: '', applied: false })
        })
        try {
            await expect(readReviewReadings('2026-10-01', '2026-10-31')).rejects.toThrow('归因读数暂时取不到')
        } finally {
            vi.unstubAllGlobals()
        }
        expect(REVIEW_SOURCE.match(/state="error"/g) ?? []).toHaveLength(1)
        expect(REVIEW_SOURCE).not.toContain('attributionError')
    })
})

describe('归因请求带不带快照编号', () => {
    it('有快照编号就精确取这一次复盘', () => {
        expect(attributionQuery(7)).toBe('?snapshot_id=7')
    })

    it('没有快照编号就留空，由后端取最新一次', () => {
        expect(attributionQuery(null)).toBe('')
    })

    it('页面把当前快照编号传下去', async () => {
        const urls = stubFetch((url) => {
            if (url.includes('/v1/fusion/review/summary')) return json({ status: 'success', snapshot_id: 42 })
            if (url.includes('/v1/fusion/review/trades')) return json({ count: 0, total: 0, items: [] })
            if (url.includes('/v1/fusion/review/feedback')) return json({ status: 'success', count: 0, suggestions: [] })
            return json(BODY_WITH_ITEMS)
        })
        try {
            await readReviewReadings('2026-10-01', '2026-10-31')
        } finally {
            vi.unstubAllGlobals()
        }
        const attributionUrl = urls.filter((url) => url.includes('/v1/fusion/review/attribution'))
        expect(attributionUrl).toHaveLength(1)
        expect(attributionUrl[0]).toContain('snapshot_id=42')
    })

    it('总览没有快照编号时不带该参数', async () => {
        const urls = stubFetch((url) => {
            if (url.includes('/v1/fusion/review/summary')) return json({ status: 'empty', snapshot_id: null })
            if (url.includes('/v1/fusion/review/trades')) return json({ count: 0, total: 0, items: [] })
            if (url.includes('/v1/fusion/review/feedback')) return json({ status: 'success', count: 0, suggestions: [] })
            return json(BODY_EMPTY_ITEMS)
        })
        try {
            await readReviewReadings('2026-10-01', '2026-10-31')
        } finally {
            vi.unstubAllGlobals()
        }
        const attributionUrl = urls.filter((url) => url.includes('/v1/fusion/review/attribution'))
        expect(attributionUrl).toHaveLength(1)
        expect(attributionUrl[0]).not.toContain('snapshot_id')
    })
})
