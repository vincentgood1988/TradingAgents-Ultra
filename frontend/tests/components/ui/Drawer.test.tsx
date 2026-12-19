import { readFileSync } from 'node:fs'

import { describe, expect, it, vi } from 'vitest'
import { renderToStaticMarkup } from 'react-dom/server'

import Drawer, { DrawerSurface } from '@/components/ui/Drawer'
import { attachDrawerRuntime, attachDrawerRuntimeIfEnabled } from '@/components/ui/drawerRuntime'

const DRAWER_SOURCE = readFileSync(new URL('../../../src/components/ui/Drawer.tsx', import.meta.url), 'utf8')
const RUNTIME_SOURCE = readFileSync(new URL('../../../src/components/ui/drawerRuntime.ts', import.meta.url), 'utf8')
const STYLE_SOURCE = readFileSync(new URL('../../../src/styles/design-system.css', import.meta.url), 'utf8')

type El = { type: unknown; props: Record<string, any> }

/** 遍历 JSX 元素树（不渲染到 DOM），用于取出回调而不依赖事件模拟。 */
function collect(node: any, out: El[] = []): El[] {
    if (!node || typeof node !== 'object') return out
    if (Array.isArray(node)) {
        for (const child of node) collect(child, out)
        return out
    }
    if (!node.props) return out
    out.push(node as El)
    collect(node.props.children, out)
    return out
}

function byClass(els: El[], cls: string): El[] {
    return els.filter((el) => typeof el.props.className === 'string' && el.props.className.split(/\s+/).includes(cls))
}

function byTag(els: El[], tag: string): El[] {
    return els.filter((el) => el.type === tag)
}

function call(handler: unknown) {
    expect(typeof handler).toBe('function')
    ;(handler as () => void)()
}

/** 最小 document 替身：node 环境没有 DOM，用计数式目标验证「挂上/摘掉」。 */
function makeFakeDoc(initialOverflow: string) {
    const listeners = new Map<string, Set<(event: { key: string }) => void>>()
    const body = { style: { overflow: initialOverflow } }
    const doc = {
        body,
        addEventListener(type: string, listener: (event: { key: string }) => void) {
            const set = listeners.get(type) ?? new Set()
            set.add(listener)
            listeners.set(type, set)
        },
        removeEventListener(type: string, listener: (event: { key: string }) => void) {
            listeners.get(type)?.delete(listener)
        },
    }
    return {
        doc,
        body,
        count(type: string) {
            return listeners.get(type)?.size ?? 0
        },
        press(type: string, key: string) {
            for (const listener of [...(listeners.get(type) ?? [])]) listener({ key })
        },
    }
}

describe('Drawer 侧滑抽屉', () => {
    it('open=false 时不渲染遮罩也不渲染面板', () => {
        const html = renderToStaticMarkup(<Drawer open={false} onClose={() => {}} title="席位明细" />)

        expect(html).toBe('')
        expect(html).not.toContain('drawer-mask')
        expect(html).not.toContain('drawer-panel')
    })

    it('open=true 时遮罩与面板同时存在，面板带 dialog 语义', () => {
        const html = renderToStaticMarkup(
            <Drawer open={true} onClose={() => {}} title="席位明细">
                <p>正文</p>
            </Drawer>,
        )

        expect(html).toContain('drawer-mask')
        expect(html).toContain('drawer-panel')
        expect(html).toContain('drawer-head')
        expect(html).toContain('aria-label="席位明细"')
        expect(html).toContain('role="dialog"')
        expect(html).toContain('aria-modal="true"')
        expect(html).toContain('<p>正文</p>')
        expect(html.indexOf('drawer-mask')).toBeLessThan(html.indexOf('drawer-panel'))
    })

    it('点遮罩与点头部收起按钮都走同一个 onClose', () => {
        const onClose = vi.fn()
        const els = collect(DrawerSurface({ onClose, title: '席位明细', children: null }))

        const [mask] = byClass(els, 'drawer-mask')
        expect(mask.props.onClick).toBe(onClose)
        call(mask.props.onClick)
        expect(onClose).toHaveBeenCalledTimes(1)

        const collapse = byTag(els, 'button').filter((el) => el.props.children === '收起')
        expect(collapse).toHaveLength(1)
        expect(collapse[0].props.onClick).toBe(onClose)
        call(collapse[0].props.onClick)
        expect(onClose).toHaveBeenCalledTimes(2)
    })

    it('Esc 键走同一个 onClose，其它键不关', () => {
        const onClose = vi.fn()
        const fake = makeFakeDoc('scroll')
        const teardown = attachDrawerRuntime(fake.doc, onClose)

        fake.press('keydown', 'Enter')
        expect(onClose).not.toHaveBeenCalled()

        fake.press('keydown', 'Escape')
        expect(onClose).toHaveBeenCalledTimes(1)

        teardown()
    })

    it('打开期间锁 body 滚动，关闭后还原挂载前的值且不留监听', () => {
        const onClose = vi.fn()
        const fake = makeFakeDoc('scroll')
        const teardown = attachDrawerRuntime(fake.doc, onClose)

        expect(fake.body.style.overflow).toBe('hidden')
        expect(fake.count('keydown')).toBe(1)

        teardown()

        expect(fake.body.style.overflow).toBe('scroll')
        expect(fake.body.style.overflow).not.toBe('auto')
        expect(fake.count('keydown')).toBe(0)

        fake.press('keydown', 'Escape')
        expect(onClose).not.toHaveBeenCalled()
    })

    it('重复开合不累积监听，嵌套挂载按后进先出还原', () => {
        const fake = makeFakeDoc('clip')
        const first = attachDrawerRuntime(fake.doc, () => {})
        const second = attachDrawerRuntime(fake.doc, () => {})
        expect(fake.count('keydown')).toBe(2)

        second()
        expect(fake.count('keydown')).toBe(1)
        expect(fake.body.style.overflow).toBe('hidden')

        first()
        expect(fake.count('keydown')).toBe(0)
        expect(fake.body.style.overflow).toBe('clip')
    })

    it('Drawer 在 open 时挂运行期资源、关闭或卸载时清干净', () => {
        expect(DRAWER_SOURCE).toMatch(/useEffect\(/)
        expect(DRAWER_SOURCE).toMatch(/if \(!open\) return null/)
        expect(DRAWER_SOURCE).toMatch(/attachDrawerRuntimeIfEnabled\(document, open, canClose,/)
        expect(RUNTIME_SOURCE).toMatch(/if \(!open \|\| !canClose\) return null/)
        expect(RUNTIME_SOURCE).toMatch(/removeEventListener/)
        expect(RUNTIME_SOURCE).toMatch(/style\.overflow = previous/)
    })

    it('设计系统里新增了遮罩与右侧面板的定位规则，且关掉动效偏好', () => {
        expect(STYLE_SOURCE).toMatch(/\.drawer-mask \{[^}]*position: fixed;[^}]*inset: 0;/)
        expect(STYLE_SOURCE).toMatch(/\.drawer-panel \{[^}]*position: fixed;[^}]*right: 0;[^}]*bottom: 0;/)
        expect(STYLE_SOURCE).toMatch(/\.drawer-panel \{[^}]*width: min\(520px, 92vw\);/)
        expect(STYLE_SOURCE).toMatch(/@keyframes drawer-slide-in/)
        expect(STYLE_SOURCE).toMatch(/@media \(prefers-reduced-motion: reduce\) \{[^}]*\.drawer-mask[^}]*animation: none;/)
        expect(STYLE_SOURCE).toMatch(/\.drawer \{[\s\S]*?border-left: 3px solid var\(--amber-500\);/)
    })
})


type FakeNode = { tag: string; attrs: Record<string, string>; focus: () => void; isConnected?: boolean }
type AttrCond = { name: string; value?: string }

function parseAttrConds(text: string): AttrCond[] {
    const out: AttrCond[] = []
    const re = /\[([^\]=]+)(?:="([^"]*)")?\]/g
    let hit = re.exec(text)
    while (hit) {
        out.push({ name: hit[1].trim(), value: hit[2] })
        hit = re.exec(text)
    }
    return out
}

function condHolds(node: FakeNode, cond: AttrCond): boolean {
    if (!(cond.name in node.attrs)) return false
    return cond.value === undefined || node.attrs[cond.name] === cond.value
}

function matchesOne(node: FakeNode, selector: string): boolean {
    const excluded: AttrCond[] = []
    const rest = selector.replace(/:not\(([^)]*)\)/g, (_all, inner: string) => {
        excluded.push(...parseAttrConds(inner))
        return ''
    })
    const tag = rest.match(/^[a-z]+/i)
    if (tag && node.tag !== tag[0].toLowerCase()) return false
    const required = parseAttrConds(tag ? rest.slice(tag[0].length) : rest)
    if (!required.every(cond => condHolds(node, cond))) return false
    return !excluded.some(cond => condHolds(node, cond))
}

/** 只认抽屉实际用到的那几种选择器片段：标签、属性、:not()。 */
function matchesAny(node: FakeNode, selector: string): boolean {
    return selector.split(',').some(part => matchesOne(node, part.trim()))
}

/** 焦点用例的替身：节点只有 tag / 属性 / focus()，够驱动选择器匹配与焦点转移。 */
function makeFocusHarness(initialOverflow: string) {
    const listeners = new Map<string, Set<(event: Record<string, unknown>) => void>>()
    const doc: Record<string, any> = {
        body: { style: { overflow: initialOverflow } },
        activeElement: null,
        addEventListener(type: string, listener: (event: Record<string, unknown>) => void) {
            const set = listeners.get(type) ?? new Set()
            set.add(listener)
            listeners.set(type, set)
        },
        removeEventListener(type: string, listener: (event: Record<string, unknown>) => void) {
            listeners.get(type)?.delete(listener)
        },
    }
    const node = (tag: string, attrs: Record<string, string> = {}): FakeNode => {
        const el: FakeNode = {
            tag,
            attrs,
            focus() {
                doc.activeElement = el
            },
        }
        return el
    }
    const panelOf = (items: FakeNode[]) => {
        const panel: Record<string, any> = {
            tag: 'section',
            attrs: { tabindex: '-1' },
            focus() {
                doc.activeElement = panel
            },
            querySelectorAll(selector: string) {
                return items.filter(item => matchesAny(item, selector))
            },
        }
        return panel
    }
    const press = (type: string, event: Record<string, unknown>) => {
        for (const listener of [...(listeners.get(type) ?? [])]) listener(event)
    }
    return { doc, listeners, node, panelOf, press }
}

describe('Drawer 焦点管理与滚动锁计数', () => {
    it('打开后焦点进面板第一个可聚焦元素，关闭后回到打开前的元素', () => {
        const h = makeFocusHarness('')
        const dateInput = h.node('input', { type: 'date' })
        const collapse = h.node('button', { type: 'button' })
        h.doc.activeElement = dateInput

        const teardown = attachDrawerRuntime(h.doc, () => {}, h.panelOf([collapse]))
        try {
            expect(h.doc.activeElement).toBe(collapse)
        } finally {
            teardown()
        }

        expect(h.doc.activeElement).toBe(dateInput)
    })

    it('面板内没有可聚焦元素时焦点落到面板容器本身', () => {
        const h = makeFocusHarness('')
        const panel = h.panelOf([])

        const teardown = attachDrawerRuntime(h.doc, () => {}, panel)
        try {
            expect(h.doc.activeElement).toBe(panel)
            expect(DRAWER_SOURCE).toMatch(/tabIndex=\{-1\}/)
        } finally {
            teardown()
        }
    })

    it('Tab 从头到尾循环、Shift+Tab 反向循环，且都拦下默认的 Tab 移动', () => {
        const h = makeFocusHarness('')
        const first = h.node('button', { type: 'button' })
        const last = h.node('a', { href: '#seat' })
        let prevented = 0
        const tab = (shiftKey = false) =>
            h.press('keydown', { key: 'Tab', shiftKey, preventDefault: () => { prevented += 1 } })

        const teardown = attachDrawerRuntime(h.doc, () => {}, h.panelOf([first, last]))
        try {
            expect(h.doc.activeElement).toBe(first)

            h.doc.activeElement = last
            tab()
            expect(h.doc.activeElement).toBe(first)

            tab(true)
            expect(h.doc.activeElement).toBe(last)

            h.doc.activeElement = first
            tab(true)
            expect(h.doc.activeElement).toBe(last)

            tab()
            expect(h.doc.activeElement).toBe(first)
            expect(prevented).toBe(4)
        } finally {
            teardown()
        }
    })

    it('滚动锁先开的先关不解除（A 先关），后关的才还原', () => {
        const h = makeFocusHarness('')
        const a = attachDrawerRuntime(h.doc, () => {}, h.panelOf([h.node('button')]))
        const b = attachDrawerRuntime(h.doc, () => {}, h.panelOf([h.node('button')]))
        try {
            expect(h.doc.body.style.overflow).toBe('hidden')

            a()
            expect(h.doc.body.style.overflow).toBe('hidden')
            expect(h.listeners.get('keydown')?.size).toBe(1)

            b()
            expect(h.doc.body.style.overflow).toBe('')
            expect(h.doc.body.style.overflow).not.toBe('hidden')
        } finally {
            a()
            b()
        }
    })

    it('滚动锁后开的先关不解除（B 先关），另一个抽屉的 Esc 仍可用', () => {
        const h = makeFocusHarness('')
        const closeA = vi.fn()
        const closeB = vi.fn()
        const a = attachDrawerRuntime(h.doc, closeA, h.panelOf([h.node('button')]))
        const b = attachDrawerRuntime(h.doc, closeB, h.panelOf([h.node('button')]))
        try {
            expect(h.listeners.get('keydown')?.size).toBe(2)

            b()
            expect(h.doc.body.style.overflow).toBe('hidden')
            expect(h.listeners.get('keydown')?.size).toBe(1)

            h.press('keydown', { key: 'Escape' })
            expect(closeA).toHaveBeenCalledTimes(1)
            expect(closeB).not.toHaveBeenCalled()

            a()
            expect(h.doc.body.style.overflow).toBe('')
            expect(h.doc.body.style.overflow).not.toBe('hidden')
        } finally {
            a()
            b()
        }
    })

    it('还原的是第一次加锁前的原值：scroll 不会被还原成空串或 hidden', () => {
        const h = makeFocusHarness('scroll')
        const a = attachDrawerRuntime(h.doc, () => {}, h.panelOf([h.node('button')]))
        const b = attachDrawerRuntime(h.doc, () => {}, h.panelOf([h.node('button')]))
        try {
            expect(h.doc.body.style.overflow).toBe('hidden')

            a()
            expect(h.doc.body.style.overflow).toBe('hidden')

            b()
            expect(h.doc.body.style.overflow).toBe('scroll')
            expect(h.doc.body.style.overflow).not.toBe('')
        } finally {
            a()
            b()
        }
    })

    it('两个抽屉同时开着时，一次 Esc 只关最上层那个', () => {
        const h = makeFocusHarness('')
        const closeA = vi.fn()
        const closeB = vi.fn()
        const a = attachDrawerRuntime(h.doc, closeA, h.panelOf([h.node('button')]))
        const b = attachDrawerRuntime(h.doc, closeB, h.panelOf([h.node('button')]))
        try {
            h.press('keydown', { key: 'Escape' })
            expect(closeB).toHaveBeenCalledTimes(1)
            expect(closeA).not.toHaveBeenCalled()

            b()
            h.press('keydown', { key: 'Escape' })
            expect(closeA).toHaveBeenCalledTimes(1)
        } finally {
            a()
            b()
        }
    })

    it('两个滚动容器各自还原，后加锁的那个不会残留 hidden', () => {
        const outer = makeFocusHarness('scroll')
        const inner = makeFocusHarness('clip')
        const a = attachDrawerRuntime(outer.doc, () => {}, outer.panelOf([outer.node('button')]))
        const b = attachDrawerRuntime(inner.doc, () => {}, inner.panelOf([inner.node('button')]))
        try {
            expect(outer.doc.body.style.overflow).toBe('hidden')
            expect(inner.doc.body.style.overflow).toBe('hidden')

            b()
            expect(inner.doc.body.style.overflow).toBe('clip')
            expect(outer.doc.body.style.overflow).toBe('hidden')

            a()
            expect(outer.doc.body.style.overflow).toBe('scroll')
            expect(inner.doc.body.style.overflow).toBe('clip')
        } finally {
            a()
            b()
        }
    })

    it('打开前的元素已经卸载时不再硬还原焦点', () => {
        const h = makeFocusHarness('')
        const goneTrigger = h.node('input', { type: 'date' })
        goneTrigger.isConnected = false
        const collapse = h.node('button', { type: 'button' })
        h.doc.activeElement = goneTrigger

        const teardown = attachDrawerRuntime(h.doc, () => {}, h.panelOf([collapse]))
        try {
            expect(h.doc.activeElement).toBe(collapse)
        } finally {
            teardown()
        }

        expect(h.doc.activeElement).toBe(collapse)
        expect(h.doc.activeElement).not.toBe(goneTrigger)
    })

    it('下层抽屉先卸载时不把焦点从还开着的上层抢回来', () => {
        const h = makeFocusHarness('')
        const trigger = h.node('input', { type: 'date' })
        h.doc.activeElement = trigger
        const a = attachDrawerRuntime(h.doc, () => {}, h.panelOf([h.node('button')]))
        const b = attachDrawerRuntime(h.doc, () => {}, h.panelOf([h.node('button')]))
        const insideB = h.doc.activeElement
        try {
            a()
            expect(h.doc.activeElement).toBe(insideB)
            expect(h.doc.activeElement).not.toBe(trigger)
        } finally {
            a()
            b()
        }
    })
})


type RichNode = {
    tag: string
    attrs: Record<string, string>
    parentElement: RichNode | null
    focus: () => void
    isConnected?: boolean
    offsetParent?: unknown
    getClientRects?: () => ArrayLike<unknown>
}

/** 带父子链与可见性字段的替身：够驱动属性过滤、祖先回溯、盒子判定三类分支。 */
function makeRichHarness(initialOverflow: string) {
    const listeners = new Map<string, Set<(event: Record<string, unknown>) => void>>()
    const doc: Record<string, any> = {
        activeElement: null,
        body: {
            style: { overflow: initialOverflow },
            focus() {
                doc.activeElement = doc.body
            },
        },
        addEventListener(type: string, listener: (event: Record<string, unknown>) => void) {
            const set = listeners.get(type) ?? new Set()
            set.add(listener)
            listeners.set(type, set)
        },
        removeEventListener(type: string, listener: (event: Record<string, unknown>) => void) {
            listeners.get(type)?.delete(listener)
        },
    }
    const node = (tag: string, attrs: Record<string, string> = {}): RichNode => {
        const el: RichNode = {
            tag,
            attrs,
            parentElement: null,
            focus() {
                doc.activeElement = el
            },
        }
        return el
    }
    const childOf = (parent: RichNode, tag: string, attrs: Record<string, string> = {}): RichNode => {
        const el = node(tag, attrs)
        el.parentElement = parent
        return el
    }
    const panelOf = (items: RichNode[]) => {
        const panel: Record<string, any> = {
            tag: 'section',
            attrs: { tabindex: '-1' },
            focus() {
                doc.activeElement = panel
            },
            querySelectorAll(selector: string) {
                return items.filter(item => matchesAny(item, selector))
            },
        }
        return panel
    }
    const press = (event: Record<string, unknown>) => {
        for (const listener of [...(listeners.get('keydown') ?? [])]) listener(event)
    }
    return { doc, node, childOf, panelOf, press, listeners }
}

describe('抽屉焦点收尾：IME 合成、子节点定位、不可见候选、面板重挂载、无面板、还原目标脱离', () => {
    it('输入法合成期间按 Esc 不关抽屉，合成结束后同一个键才关', () => {
        const h = makeRichHarness('')
        const onClose = vi.fn()
        const teardown = attachDrawerRuntime(h.doc, onClose, h.panelOf([h.node('button')]))
        try {
            h.press({ key: 'Escape', isComposing: true })
            expect(onClose).not.toHaveBeenCalled()

            h.press({ key: 'Escape', isComposing: true })
            expect(onClose).not.toHaveBeenCalled()

            h.press({ key: 'Escape', isComposing: false })
            expect(onClose).toHaveBeenCalledTimes(1)

            h.press({ key: 'Escape' })
            expect(onClose).toHaveBeenCalledTimes(2)
        } finally {
            teardown()
        }
    })

    it('Safari 合成期间 isComposing 报 false 但 keyCode 229 时按 Esc 不关，keyCode 0 才关', () => {
        const h = makeRichHarness('')
        const onClose = vi.fn()
        const teardown = attachDrawerRuntime(h.doc, onClose, h.panelOf([h.node('button')]))
        try {
            h.press({ key: 'Escape', isComposing: false, keyCode: 229 })
            expect(onClose).not.toHaveBeenCalled()

            h.press({ key: 'Escape', isComposing: false, keyCode: 229, shiftKey: false })
            expect(onClose).not.toHaveBeenCalled()

            h.press({ key: 'Escape', isComposing: false, keyCode: 0 })
            expect(onClose).toHaveBeenCalledTimes(1)
        } finally {
            teardown()
        }
    })

    it("旧版浏览器合成期间 key 报 'Process' 时按 Esc 也不关", () => {
        const h = makeRichHarness('')
        const onClose = vi.fn()
        const teardown = attachDrawerRuntime(h.doc, onClose, h.panelOf([h.node('button')]))
        try {
            h.press({ key: 'Process', isComposing: false, keyCode: 0 })
            expect(onClose).not.toHaveBeenCalled()

            h.press({ key: 'Escape', isComposing: false, keyCode: 0 })
            expect(onClose).toHaveBeenCalledTimes(1)
        } finally {
            teardown()
        }
    })

    it('焦点停在可聚焦元素的子节点上时，Tab 按 DOM 顺序走，不回到首尾', () => {
        const h = makeRichHarness('')
        const first = h.node('button', { type: 'button' })
        const host = h.node('button', { type: 'button' })
        const marker = h.childOf(host, 'svg')
        const last = h.node('a', { href: '#seat' })
        let prevented = 0
        const tab = (shiftKey = false) => h.press({ key: 'Tab', shiftKey, preventDefault: () => { prevented += 1 } })

        const teardown = attachDrawerRuntime(h.doc, () => {}, h.panelOf([first, host, last]))
        try {
            expect(h.doc.activeElement).toBe(first)

            h.doc.activeElement = marker
            tab()
            expect(h.doc.activeElement).toBe(last)

            h.doc.activeElement = marker
            tab(true)
            expect(h.doc.activeElement).toBe(first)

            expect(prevented).toBe(2)
        } finally {
            teardown()
        }
    })

    it('候选里混入 hidden、inert 祖先、禁用 fieldset、无盒子元素时逐个跳过', () => {
        const h = makeRichHarness('')
        const first = h.node('button', { type: 'button' })
        const hiddenOne = h.node('button', { type: 'button', hidden: '' })
        const inertBox = h.node('div', { inert: '' })
        const inertOne = h.childOf(inertBox, 'button', { type: 'button' })
        const disabledBox = h.node('fieldset', { disabled: '' })
        const disabledOne = h.childOf(disabledBox, 'input', { type: 'text' })
        const boxless = h.node('button', { type: 'button' })
        boxless.getClientRects = () => []
        const last = h.node('a', { href: '#seat' })
        const panel = h.panelOf([first, hiddenOne, inertOne, disabledOne, boxless, last])

        const teardown = attachDrawerRuntime(h.doc, () => {}, panel)
        try {
            expect(h.doc.activeElement).toBe(first)

            h.press({ key: 'Tab', preventDefault: () => {} })
            expect(h.doc.activeElement).toBe(last)

            h.press({ key: 'Tab', shiftKey: true, preventDefault: () => {} })
            expect(h.doc.activeElement).toBe(first)

            expect(h.doc.activeElement).not.toBe(hiddenOne)
            expect(h.doc.activeElement).not.toBe(inertOne)
            expect(h.doc.activeElement).not.toBe(disabledOne)
            expect(h.doc.activeElement).not.toBe(boxless)
        } finally {
            teardown()
        }
    })

    it('面板节点被整块替换后，Tab 陷阱作用在新节点上', () => {
        const h = makeRichHarness('')
        const oldFirst = h.node('button', { type: 'button' })
        const oldSecond = h.node('button', { type: 'button' })
        const newFirst = h.node('button', { type: 'button' })
        const newSecond = h.node('a', { href: '#seat' })
        const ref: { current: unknown } = { current: h.panelOf([oldFirst, oldSecond]) }

        const teardown = attachDrawerRuntime(h.doc, () => {}, ref)
        try {
            expect(h.doc.activeElement).toBe(oldFirst)

            ref.current = h.panelOf([newFirst, newSecond])

            h.press({ key: 'Tab', preventDefault: () => {} })
            expect(h.doc.activeElement).toBe(newFirst)

            h.press({ key: 'Tab', preventDefault: () => {} })
            expect(h.doc.activeElement).toBe(newSecond)

            h.press({ key: 'Tab', preventDefault: () => {} })
            expect(h.doc.activeElement).toBe(newFirst)
        } finally {
            teardown()
        }
    })

    it('面板缺失时 Tab 不被吞，焦点照浏览器默认移动', () => {
        const h = makeRichHarness('')
        const trigger = h.node('button', { type: 'button' })
        h.doc.activeElement = trigger
        const prevented = vi.fn()

        const teardown = attachDrawerRuntime(h.doc, () => {}, null)
        try {
            h.press({ key: 'Tab', preventDefault: prevented })
            expect(prevented).not.toHaveBeenCalled()

            h.press({ key: 'Tab', shiftKey: true, preventDefault: prevented })
            expect(prevented).not.toHaveBeenCalled()

            expect(h.doc.activeElement).toBe(trigger)
        } finally {
            teardown()
        }
    })

    it('面板晚一步挂进 ref 时陷阱立刻作用于它，不用重挂监听', () => {
        const h = makeRichHarness('')
        const trigger = h.node('button', { type: 'button' })
        h.doc.activeElement = trigger
        const ref: { current: unknown } = { current: null }
        const prevented = vi.fn()

        const teardown = attachDrawerRuntime(h.doc, () => {}, ref)
        try {
            const first = h.node('button', { type: 'button' })
            const second = h.node('a', { href: '#seat' })
            ref.current = h.panelOf([first, second])

            h.press({ key: 'Tab', preventDefault: prevented })
            expect(prevented).toHaveBeenCalledTimes(1)
            expect(h.doc.activeElement).toBe(first)

            h.press({ key: 'Tab', preventDefault: prevented })
            expect(h.doc.activeElement).toBe(second)

            h.press({ key: 'Tab', preventDefault: prevented })
            expect(h.doc.activeElement).toBe(first)
        } finally {
            teardown()
        }
    })

    it('还原目标已脱离文档且焦点也丢了时，焦点落到 body 而不是留在空处', () => {
        const h = makeRichHarness('')
        const trigger = h.node('input', { type: 'date' })
        h.doc.activeElement = trigger

        const teardown = attachDrawerRuntime(h.doc, () => {}, h.panelOf([h.node('button', { type: 'button' })]))
        trigger.isConnected = false
        h.doc.activeElement = null
        teardown()

        expect(h.doc.activeElement).toBe(h.doc.body)
        expect(h.doc.activeElement).not.toBe(trigger)
        expect(h.doc.body.style.overflow).toBe('')
    })

    it('还原目标已脱离文档但下层抽屉仍握着焦点时，不把焦点抢走', () => {
        const h = makeRichHarness('')
        const trigger = h.node('input', { type: 'date' })
        h.doc.activeElement = trigger

        const teardown = attachDrawerRuntime(h.doc, () => {}, h.panelOf([h.node('button', { type: 'button' })]))
        const below = h.node('button', { type: 'button' })
        trigger.isConnected = false
        h.doc.activeElement = below
        teardown()

        expect(h.doc.activeElement).toBe(below)
        expect(h.doc.activeElement).not.toBe(h.doc.body)
    })
})


function cssBlock(selector: string, source = STYLE_SOURCE): Record<string, string> {
    const at = source.indexOf(`${selector} {`)
    if (at < 0) throw new Error(`样式里找不到 ${selector}`)
    const from = source.indexOf('{', at) + 1
    const body = source.slice(from, source.indexOf('}', from)).replace(/\/\*[\s\S]*?\*\//g, '')
    const out: Record<string, string> = {}
    for (const part of body.split(';')) {
        const colon = part.indexOf(':')
        if (colon <= 0) continue
        out[part.slice(0, colon).trim()] = part.slice(colon + 1).trim()
    }
    return out
}

/** 变量表：:root 是深色默认值，浅色主题块按同名覆盖。 */
function themeTokens(light: boolean): Record<string, string> {
    const base = cssBlock(':root')
    return light ? { ...base, ...cssBlock('html[data-theme="light"]') } : base
}

function resolveVar(value: string, tokens: Record<string, string>, depth = 0): string {
    const hit = /^var\((--[\w-]+)\)$/.exec(value.trim())
    if (!hit) return value.trim()
    const next = tokens[hit[1]]
    if (next === undefined || depth > 8) return value.trim()
    return resolveVar(next, tokens, depth + 1)
}

/** 未知写法按 -1 返回：宁可判红也不把读不出 alpha 的颜色当成不透明。 */
function alphaOf(color: string): number {
    const hex = /^#([0-9a-f]{6})([0-9a-f]{2})?$/i.exec(color)
    if (hex) return hex[2] ? parseInt(hex[2], 16) / 255 : 1
    const rgb = /^rgba?\(([^)]+)\)$/i.exec(color)
    if (!rgb) return -1
    const parts = rgb[1].split(',').map(piece => piece.trim())
    return parts.length === 4 ? Number(parts[3]) : 1
}

describe('抽屉收口：运行期准入、面板底色、浮层层级、Tab 落点', () => {
    it('不传 onClose 时一个运行期资源都不挂：滚动锁不动，keydown 不挂', () => {
        const fake = makeFakeDoc('scroll')
        const teardown = attachDrawerRuntimeIfEnabled(fake.doc, true, false, () => {}, { current: null })

        expect(teardown).toBeNull()
        expect(fake.body.style.overflow).toBe('scroll')
        expect(fake.body.style.overflow).not.toBe('hidden')
        expect(fake.count('keydown')).toBe(0)
        expect(DRAWER_SOURCE).toMatch(/attachDrawerRuntimeIfEnabled\(document, open, canClose,/)
        expect(DRAWER_SOURCE).toMatch(/panelRef=\{canClose \? panelRef : undefined\}/)
    })

    it('传了 onClose 才挂运行期，摘除时滚动锁与监听成套还回去', () => {
        const fake = makeFakeDoc('scroll')
        const close = vi.fn()
        const teardown = attachDrawerRuntimeIfEnabled(fake.doc, true, true, close, { current: null })

        expect(teardown).not.toBeNull()
        expect(fake.body.style.overflow).toBe('hidden')
        expect(fake.count('keydown')).toBe(1)

        fake.press('keydown', 'Escape')
        expect(close).toHaveBeenCalledTimes(1)

        teardown?.()

        expect(fake.body.style.overflow).toBe('scroll')
        expect(fake.count('keydown')).toBe(0)
    })

    it('深色与浅色主题下面板底色都不透明，页面内容不会透进面板文字', () => {
        const background = cssBlock('.drawer-panel').background
        expect(background).toBeTruthy()

        for (const [theme, light] of [['dark', false], ['light', true]] as const) {
            const color = resolveVar(background, themeTokens(light))
            expect(color, `${theme} 主题底色`).not.toMatch(/^rgba/)
            expect(alphaOf(color), `${theme} 主题底色 ${color}`).toBe(1)
        }
    })

    it('改动没有动公共变量本身，其余用到 --bg-surface-2 的规则仍拿半透明值', () => {
        const tokens = themeTokens(false)
        expect(resolveVar('var(--bg-surface-2)', tokens)).toBe('rgba(30, 41, 59, .50)')
        expect(cssBlock('.drawer-panel').background).not.toBe('var(--bg-surface-2)')
    })

    it('抽屉整层落在弹窗之下：确认框的层级高于抽屉面板', () => {
        const zOf = (selector: string) => Number(cssBlock(selector)['z-index'])

        expect(zOf('.modal-mask')).toBe(90)
        expect(zOf('.drawer-mask')).toBeLessThan(zOf('.drawer-panel'))
        expect(zOf('.drawer-panel')).toBeLessThan(zOf('.modal-mask'))
        expect(zOf('.drawer-mask')).toBeGreaterThanOrEqual(60)
    })

    it('打开时第一个候选的 focus() 没落上就顺延，焦点不留在抽屉外', () => {
        const h = makeRichHarness('')
        const trigger = h.node('button', { type: 'button' })
        h.doc.activeElement = trigger
        const stuck = h.node('button', { type: 'button' })
        stuck.focus = () => {}
        const second = h.node('button', { type: 'button' })

        const teardown = attachDrawerRuntime(h.doc, () => {}, h.panelOf([stuck, second]))
        try {
            expect(h.doc.activeElement).toBe(second)
            expect(h.doc.activeElement).not.toBe(stuck)
            expect(h.doc.activeElement).not.toBe(trigger)
        } finally {
            teardown()
        }
    })

    it('Tab 的下一个候选 focus() 没落上时继续顺延，不把按键吞在原地', () => {
        const h = makeRichHarness('')
        const first = h.node('button', { type: 'button' })
        const stuck = h.node('button', { type: 'button' })
        stuck.focus = () => {}
        const third = h.node('a', { href: '#seat' })
        const prevented = vi.fn()

        const teardown = attachDrawerRuntime(h.doc, () => {}, h.panelOf([first, stuck, third]))
        try {
            expect(h.doc.activeElement).toBe(first)

            h.doc.activeElement = first
            h.press({ key: 'Tab', preventDefault: prevented })
            expect(h.doc.activeElement).toBe(third)
            expect(h.doc.activeElement).not.toBe(stuck)
            expect(prevented).toHaveBeenCalledTimes(1)
        } finally {
            teardown()
        }
    })
})
