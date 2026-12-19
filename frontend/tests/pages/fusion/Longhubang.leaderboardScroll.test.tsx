import { readFileSync } from 'node:fs'

import { describe, expect, it } from 'vitest'

import { reasonCell } from '@/pages/fusion/Longhubang'

const PAGE = readFileSync(new URL('../../../src/pages/fusion/Longhubang.tsx', import.meta.url), 'utf8')
const CSS = readFileSync(new URL('../../../src/styles/design-system.css', import.meta.url), 'utf8')

/** 取出某条 CSS 规则的花括号内容；选择器按「选择器 + 空格 + {」精确匹配，避免修饰类串到子选择器。 */
function block(selector: string): string {
    const head = `${selector} {`
    const start = CSS.indexOf(head)
    expect(start, `缺少规则：${selector}`).toBeGreaterThan(-1)
    return CSS.slice(start + head.length, CSS.indexOf('}', start))
}

describe('龙虎榜榜单可视 13 条', () => {
    it('榜单超 13 条时容器带 535px 高度上限与纵向滚动', () => {
        expect(PAGE).toContain('<div className="table-scroll table-scroll--leaderboard">')
        const leaderboard = block('.table-scroll--leaderboard')
        expect(leaderboard).toContain('max-height: 535px')
        expect(leaderboard).toContain('overflow-y: auto')
        // 表头 35 + 13 行 × 38.5 的口径，不许改成定高
        expect(leaderboard).not.toMatch(/(?<!max-)height:\s*535px/)
    })

    it('榜单不足 13 条时按内容收缩，不出空白区与滚动条', () => {
        const leaderboard = block('.table-scroll--leaderboard')
        expect(leaderboard).not.toMatch(/(?<!max-)height:/)
        expect(leaderboard).not.toContain('min-height')
        expect(leaderboard).toContain('overflow-y: auto')
    })

    it('表头在容器内吸附，且单元格是不透明实色', () => {
        const header = block('.table-scroll--leaderboard .table th')
        expect(header).toContain('position: sticky')
        expect(header).toContain('top: 0')
        expect(header).toMatch(/z-index:\s*[1-9]/)
        // 半透明的 --bg-surface-2 叠在不透明的 --bg-page 上，滚动时下层行不会从表头缝隙透出
        expect(header).toContain('background-color: var(--bg-page)')
        expect(header).toContain('background-image: linear-gradient(var(--bg-surface-2)')
    })

    it('上榜原因列单行省略，行高固定后 13 行才数得准', () => {
        const reason = block('.table-scroll--leaderboard .table td.reason-cell')
        expect(reason).toContain('white-space: nowrap')
        expect(reason).toContain('overflow: hidden')
        expect(reason).toContain('text-overflow: ellipsis')
        expect(PAGE).toContain('className="muted reason-cell"')
        expect(block('.table-scroll--leaderboard .table th,\n.table-scroll--leaderboard .table td')).toContain(
            'line-height: 1.5',
        )
    })

    it('原因全文进 title，原因缺失只留占位符且不产生 title', () => {
        expect(reasonCell('日涨幅偏离值达 7% 的证券')).toEqual({
            text: '日涨幅偏离值达 7% 的证券',
            title: '日涨幅偏离值达 7% 的证券',
        })
        expect(reasonCell(undefined)).toEqual({ text: '—' })
        expect(reasonCell(null)).toEqual({ text: '—' })
        expect(reasonCell('   ')).toEqual({ text: '—' })
        expect(reasonCell(' 日涨幅偏离值达 7% 的证券 ').title).toBe('日涨幅偏离值达 7% 的证券')
        expect(PAGE).toContain('title={reason.title}')
        expect(PAGE).toContain('{reason.text}')
        expect(PAGE).not.toContain("item.detail?.reason || '—'")
    })

    it('数据仍是 50 条，不是 13 条', () => {
        expect(PAGE).toContain('items.slice(0, 50)')
        expect(PAGE).not.toContain('slice(0, 13)')
    })

    it('席位明细那张表没被牵连，全局 .table-scroll 也没动', () => {
        expect(PAGE.match(/className="table-scroll"/g)).toHaveLength(1)
        expect(PAGE.match(/table-scroll--leaderboard/g)).toHaveLength(1)
        const seats = PAGE.slice(PAGE.indexOf('className="table-scroll"'))
        expect(seats).toContain('<th>营业部</th>')
        expect(block('.table-scroll').trim()).toBe('overflow-x: auto;')
    })
})
