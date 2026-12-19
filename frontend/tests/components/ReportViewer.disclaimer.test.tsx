import { describe, expect, it } from 'vitest'

import { ReportDisclaimer } from '@/components/ReportViewer'

/**
 * 卡H2d：免责声明首句必须是「以下内容」，不得写成「以上内容」。
 * 报告详情页与智能分析页共用 ReportDisclaimer 这一份文案，这里直接渲染组件取文本。
 */
type El = { props: Record<string, unknown> }

const isEl = (value: unknown): value is El =>
    typeof value === 'object' && value !== null && '$$typeof' in value && 'props' in value

function textOf(node: unknown): string {
    if (typeof node === 'string') return node
    if (typeof node === 'number') return String(node)
    if (Array.isArray(node)) return node.map(textOf).join('')
    if (isEl(node)) return textOf(node.props.children)
    return ''
}

describe('ReportDisclaimer · 文案', () => {
    it('首句用「以下内容」，全文不含「以上内容」', () => {
        const text = textOf((ReportDisclaimer as unknown as (props: Record<string, unknown>) => unknown)({}))

        expect(text).toContain('免责声明：以下内容由模型基于公开数据、历史信息与预设规则自动生成')
        expect(text).not.toContain('以上内容')
    })
})
