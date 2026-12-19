import { describe, expect, it } from 'vitest'
import { renderToStaticMarkup } from 'react-dom/server'

import { TotpStatusRow } from '@/pages/admin/Profile'

function render(ui: JSX.Element) {
    return renderToStaticMarkup(ui)
}

const noop = () => {}

describe('个人中心的动态验证器开关', () => {
    it('未绑定：只给「启用」入口，并说明当前未绑定', () => {
        const html = render(<TotpStatusRow enabled={false} onEnable={noop} onDisable={noop} />)
        expect(html).toContain('动态验证器')
        expect(html).toContain('未绑定')
        expect(html).toContain('badge badge-slate')
        expect(html).toContain('>启用<')
        expect(html).not.toContain('>关闭<')
    })

    it('已绑定：给「关闭」入口，说明可以关掉', () => {
        const html = render(<TotpStatusRow enabled onEnable={noop} onDisable={noop} />)
        expect(html).toContain('已绑定')
        expect(html).toContain('badge badge-emerald')
        expect(html).toContain('>关闭<')
        expect(html).not.toContain('>启用<')
    })

    it('按钮只挂在徽标旁边，不额外放大这一行', () => {
        const html = render(<TotpStatusRow enabled={false} onEnable={noop} onDisable={noop} />)
        expect(html).toContain('<div class="kv">')
        expect(html).toContain('class="row"')
        expect(html).toContain('btn btn-ghost btn-sm')
    })
})
