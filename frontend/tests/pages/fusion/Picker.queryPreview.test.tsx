import { readFileSync } from 'node:fs'

import { describe, expect, it } from 'vitest'

import { strategyQueryText } from '@/pages/fusion/Picker'

const PICKER_SOURCE = readFileSync(new URL('../../../src/pages/fusion/Picker.tsx', import.meta.url), 'utf8')

/** 后端新版下发的策略项：preview 是替换好占位符的完整串，template 是原始模板。 */
const MAIN_FORCE_WITH_PREVIEW = {
    strategy_id: 'main_force',
    name: '主力选股',
    query_template: '{start_date}以来资金净流入前100名，并计算区间涨跌幅，{cap}非st非科创板，所属行业，总市值',
    query_preview: '近5日以来资金净流入前100名，并计算区间涨跌幅，50-300亿非st非科创板，所属行业，总市值',
    default_top_n: 100,
}

/** 旧版接口回来的策略项：只有 query_template，没有 query_preview。 */
const MAIN_FORCE_TEMPLATE_ONLY = {
    strategy_id: 'main_force',
    name: '主力选股',
    query_template: '{start_date}以来资金净流入前100名，并计算区间涨跌幅，{cap}非st非科创板，所属行业，总市值',
    default_top_n: 100,
}

describe('选股中心条件串回填', () => {
    it('接口带 query_preview 时填完整串，肉眼看不到占位符', () => {
        const text = strategyQueryText(MAIN_FORCE_WITH_PREVIEW)
        expect(text).toBe(MAIN_FORCE_WITH_PREVIEW.query_preview)
        expect(text).not.toBe(MAIN_FORCE_WITH_PREVIEW.query_template)
        expect(text).not.toContain('{')
        expect(text).not.toContain('}')
    })

    it('旧版接口没有 query_preview 时回退模板，不报错', () => {
        expect(strategyQueryText(MAIN_FORCE_TEMPLATE_ONLY)).toBe(MAIN_FORCE_TEMPLATE_ONLY.query_template)
    })

    it('两个字段都缺时回退空串，不抛错', () => {
        expect(strategyQueryText({ strategy_id: 'x', name: '缺字段', query_template: '', default_top_n: 5 })).toBe('')
        expect(
            strategyQueryText({ strategy_id: 'y', name: '缺模板', query_template: '', query_preview: '', default_top_n: 5 }),
        ).toBe('')
    })

    it('首屏回填与点击切换都走同一条回退链，不再直接取模板', () => {
        expect(PICKER_SOURCE).toContain('return item.query_preview ?? item.query_template ?? \'\'')
        expect(PICKER_SOURCE).toContain('setQuery(strategyQueryText(item))')
        expect(PICKER_SOURCE).toContain('const template = current ? strategyQueryText(current) : \'\'')
        expect(PICKER_SOURCE).not.toContain('setQuery(item.query_template')
        expect(PICKER_SOURCE).not.toContain("?.query_template ?? ''")
    })

    it('兜底策略列表的 preview 与模板同为空串', () => {
        const fallbackBlock = PICKER_SOURCE.slice(
            PICKER_SOURCE.indexOf('const FALLBACK_STRATEGIES'),
            PICKER_SOURCE.indexOf('export default function Picker'),
        )
        const rows = fallbackBlock.split('\n').filter(line => line.includes('strategy_id:'))
        expect(rows).toHaveLength(5)
        for (const row of rows) {
            expect(row).toContain("query_template: ''")
            expect(row).toContain("query_preview: ''")
        }
    })
})
