import { describe, expect, it, vi } from 'vitest'
import { renderToStaticMarkup } from 'react-dom/server'
import { MemoryRouter } from 'react-router-dom'

// enabled：运营层开着的键；userOff：运营层开着、但本账号自己关掉的键。
// 两个函数故意取值可分辨：只关用户层时 operatorOn 仍为真、effectiveOn 为假。
const prefs = vi.hoisted(() => ({ enabled: new Set<string>(), userOff: new Set<string>() }))

vi.mock('@/hooks/useFusionPrefs', () => ({
    useFusionPrefs: () => ({
        operatorOn: (key: string) => prefs.enabled.has(key),
        effectiveOn: (key: string) => prefs.enabled.has(key) && !prefs.userOff.has(key),
    }),
}))

import Sidebar from '@/components/Sidebar'
import { navItems } from '@/components/sidebarNav'
import { FUSION_PREF_KEYS } from '@/services/fusionPrefs'

const SWITCH_ITEMS = navItems.filter(item => item.switchKey)
const SWITCH_KEYS = SWITCH_ITEMS.map(item => item.switchKey as string)
const TRADING_KEY = FUSION_PREF_KEYS.trading
const OTHER_SWITCH_ITEMS = SWITCH_ITEMS.filter(item => item.switchKey !== TRADING_KEY)

function renderWith(operatorOn: string[], userOff: string[] = []): string {
    prefs.enabled = new Set(operatorOn)
    prefs.userOff = new Set(userOff)
    return renderToStaticMarkup(
        <MemoryRouter initialEntries={['/']}>
            <Sidebar />
        </MemoryRouter>,
    )
}

describe('侧栏入口门禁：实盘交易只看运营端', () => {
    it('① 用户自己关掉实盘交易，侧栏入口仍然在，点得进 /trading', () => {
        const html = renderWith(SWITCH_KEYS, [TRADING_KEY])
        expect(html).toContain('href="/trading"')
        expect(html).toContain('实盘交易')
    })

    it('① 用户关掉实盘交易不影响其余受控项：选股中心照旧按合并生效值出现', () => {
        const html = renderWith(SWITCH_KEYS, [TRADING_KEY])
        expect(html).toContain('href="/picker"')
        expect(html).toContain('选股中心')
    })

    it('② 运营端关闭实盘交易，侧栏入口不出现', () => {
        const html = renderWith(SWITCH_KEYS.filter(key => key !== TRADING_KEY))
        expect(html).not.toContain('href="/trading"')
        expect(html).not.toContain('实盘交易')
    })

    it('③ 运营端开启、用户也开启，侧栏入口出现', () => {
        const html = renderWith(SWITCH_KEYS)
        expect(html).toContain('href="/trading"')
        expect(html).toContain('实盘交易')
    })

    it('计数：受控菜单项共 7 项（实盘交易 + 其余六个）', () => {
        expect(SWITCH_ITEMS).toHaveLength(7)
        // 「只有实盘交易走运营端口径」由 ① 与 ④ 一起锁住：
        // ① 用户关掉实盘交易入口仍在；④ 其余六项用户关掉后逐个消失。
    })
})

describe('侧栏入口门禁：其余受控项仍按合并生效值过滤', () => {
    it.each(OTHER_SWITCH_ITEMS.map(item => [item.label, item.path, item.switchKey as string]))(
        '④ 用户关掉「%s」后该项从侧栏消失，实盘交易入口不受牵连',
        (label, path, key) => {
            const html = renderWith(SWITCH_KEYS, [key])
            expect(html).not.toContain(`href="${path}"`)
            expect(html).not.toContain(label)
            expect(html).toContain('href="/trading"')
        },
    )
})

describe('侧栏入口门禁：运营端关闭时不因本改动放松', () => {
    it('运营端全关、用户全开，任何受控项都不出现', () => {
        const html = renderWith([])
        for (const item of SWITCH_ITEMS) {
            expect(html).not.toContain(`href="${item.path}"`)
        }
        // 不受开关控制的项照旧渲染
        expect(html).toContain('href="/"')
        expect(html).toContain('href="/analysis"')
    })
})
