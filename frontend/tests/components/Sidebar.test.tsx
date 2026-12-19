import { describe, expect, it, vi } from 'vitest'
import { renderToStaticMarkup } from 'react-dom/server'
import { MemoryRouter } from 'react-router-dom'

// enabled：运营层开着的键；userOff：运营层开着、但本账号自己关掉的键。
const prefs = vi.hoisted(() => ({ enabled: new Set<string>(), userOff: new Set<string>() }))

// 侧栏按合并生效值过滤：mock 同时给出 operatorOn（老函数仍留着，别处还在用）与
// effectiveOn（侧栏实际读的这个）。两者取值故意可分辨 —— 只关用户层时 operatorOn 仍为真，
// 侧栏若还在读 operatorOn，下面第 ⑤ 条就会变红。
vi.mock('@/hooks/useFusionPrefs', () => ({
    useFusionPrefs: () => ({
        operatorOn: (key: string) => prefs.enabled.has(key),
        effectiveOn: (key: string) => prefs.enabled.has(key) && !prefs.userOff.has(key),
    }),
}))

import Sidebar from '@/components/Sidebar'
import { navItems } from '@/components/sidebarNav'

const SWITCH_KEYS = navItems
    .map(item => item.switchKey)
    .filter((key): key is string => Boolean(key))

function render(): string {
    return renderToStaticMarkup(
        <MemoryRouter initialEntries={['/']}>
            <Sidebar />
        </MemoryRouter>,
    )
}

function withSwitchesOn(): string {
    prefs.enabled = new Set(SWITCH_KEYS)
    return render()
}

describe('用户端侧边栏开关过滤', () => {
    it('② 运营层全开时渲染出盯盘中心入口，路径就是路由表里的那条', () => {
        const html = withSwitchesOn()
        const item = navItems.find(entry => entry.path === '/monitor')
        expect(item).toMatchObject({ path: '/monitor', label: '盯盘中心' })
        expect(html).toContain('href="/monitor"')
        expect(html).toContain('盯盘中心')
    })

    it('③ 盯盘中心挂的开关关掉后，菜单里不再有这一项', () => {
        prefs.enabled = new Set(SWITCH_KEYS.filter(key => key !== 'FUSION_ENABLE_MONITOR'))
        const html = render()
        expect(html).not.toContain('href="/monitor"')
        expect(html).not.toContain('盯盘中心')
        // 只关盯盘这一个开关，别的开关项（选股中心）照旧渲染
        expect(html).toContain('href="/picker"')
    })

    it('③ 开关全关时带开关的项整块消失，不带开关的项照旧在', () => {
        prefs.enabled = new Set<string>()
        const html = render()
        for (const path of ['/picker', '/longhubang', '/sector', '/macro', '/news-flow', '/monitor', '/trading']) {
            expect(html).not.toContain(`href="${path}"`)
        }
        for (const path of ['/', '/portfolio-jobs', '/analysis', '/backtest', '/review', '/reports', '/portfolio']) {
            expect(html).toContain(`href="${path}"`)
        }
    })

    it('④ 搬到右上角用户菜单的六项不再出现在侧边栏', () => {
        const html = withSwitchesOn()
        for (const path of ['/feedback', '/invite', '/wallet', '/wallet/realname', '/subscription', '/settings']) {
            expect(html).not.toContain(`href="${path}"`)
        }
    })

    it('⑤ 用户层关掉的功能（运营层仍开）菜单里也不出现', () => {
        prefs.enabled = new Set(SWITCH_KEYS)
        prefs.userOff = new Set(['FUSION_ENABLE_SECTOR'])
        const html = render()
        // 运营层没关，但本账号关了 → 这一项必须消失
        expect(html).not.toContain('href="/sector"')
        // 同一层里别的键不受牵连
        expect(html).toContain('href="/picker"')
        prefs.userOff = new Set<string>()
    })
})
