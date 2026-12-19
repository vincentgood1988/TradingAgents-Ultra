import { describe, expect, it } from 'vitest'
import { renderToStaticMarkup } from 'react-dom/server'

import ConfigField from '@/components/settings/ConfigField'
import type { ConfigItem } from '@/components/settings/types'

const BASE: ConfigItem = {
    key: 'FUSION_LOG_OUTPUT',
    label: '日志输出',
    type: 'text',
    description: '运营端：日志输出详细度。',
    required: false,
    secret: false,
    readonly: false,
    value: 'masked',
    configured: null,
    min: null,
    max: null,
    min_length: null,
    options: [],
}

const noop = () => {}

describe('ConfigField pending badge', () => {
    it('marks pending items with the fixed copy on the label', () => {
        const html = renderToStaticMarkup(
            <ConfigField item={{ ...BASE, pending: true }} onChange={noop} />
        )
        expect(html).toContain('暂未生效')
        expect(html).toContain('badge-amber')
    })
})

describe('ConfigField without pending', () => {
    it('renders no badge markup at all', () => {
        const html = renderToStaticMarkup(<ConfigField item={BASE} onChange={noop} />)
        expect(html).not.toContain('暂未生效')
        expect(html).not.toContain('badge')
    })
})

describe('ConfigField boolean rows', () => {
    it('badges a pending switch row too', () => {
        const html = renderToStaticMarkup(
            <ConfigField
                item={{ ...BASE, key: 'FUSION_AUTO_FAILOVER', label: '主源失败自动切换备用源', type: 'boolean', pending: true }}
                onChange={noop}
            />
        )
        expect(html).toContain('暂未生效')
        expect(html).toContain('badge-amber')
    })

    it('leaves a wired switch row untouched', () => {
        const html = renderToStaticMarkup(
            <ConfigField item={{ ...BASE, key: 'FUSION_NEWS_LIVE', type: 'boolean', pending: false }} onChange={noop} />
        )
        expect(html).not.toContain('暂未生效')
        expect(html).not.toContain('badge')
    })
})
