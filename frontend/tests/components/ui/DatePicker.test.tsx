import { readFileSync, readdirSync } from 'node:fs'

import { describe, expect, it, vi } from 'vitest'

import { createRenderHarness, withHarnessHooks } from '../../test/renderHarness'

/**
 * 日期框没有 jsdom：用受控 hooks 把它真的挂起来，输入框与两枚图标按钮都从元素树上读。
 * useRef 换成测试自己的受控对象，好把假的 input 元素交给「展开」按钮。
 */
const RELAY: { current: unknown } = { current: null }
const RENDER = createRenderHarness()

vi.mock('react', async (importOriginal) => ({
    ...withHarnessHooks(await importOriginal<typeof import('react')>(), RENDER),
    useRef: () => RELAY,
}))

const { default: DatePicker, openNativePicker } = await import('@/components/ui/DatePicker')

type El = { type: unknown; props: Record<string, any> }

const isEl = (value: unknown): value is El =>
    typeof value === 'object' && value !== null && 'props' in (value as Record<string, unknown>)

/** 遍历元素树（不渲染到 DOM）。 */
function collect(node: unknown, out: El[] = []): El[] {
    if (!isEl(node)) return out
    out.push(node)
    const children = node.props.children
    if (Array.isArray(children)) {
        for (const child of children) collect(child, out)
    } else {
        collect(children, out)
    }
    return out
}

const onChange = vi.fn()

function mount(patch: Record<string, unknown> = {}) {
    onChange.mockReset()
    RENDER.mount(() => DatePicker({ value: '2026-11-03', onChange, ...patch }))
    RENDER.round()
    const els = collect(RENDER.tree())
    return {
        box: els.find((el) => el.type === 'span') as El,
        input: els.find((el) => el.type === 'input') as El,
        buttons: els.filter((el) => el.type === 'button'),
        labels: els.filter((el) => el.type === 'label'),
        hint: els.find((el) => el.type === 'p'),
        els,
    }
}

function fakeInput(showPicker?: () => void) {
    return { showPicker, focus: vi.fn(), click: vi.fn() }
}

describe('日期框：输入框 + 右侧展开按钮', () => {
    it('原生日期输入只有一处，值按原样进出，不做任何转格式', () => {
        const { input } = mount()

        expect(input.props.type).toBe('date')
        expect(input.props.value).toBe('2026-11-03')
        input.props.onChange({ target: { value: '2026-12-01' } })
        expect(onChange).toHaveBeenCalledWith('2026-12-01')
    })

    it('右侧按钮点下去展开的是同一个输入框的原生面板', () => {
        const picker = fakeInput(vi.fn())
        RELAY.current = picker
        const { buttons } = mount()

        expect(buttons).toHaveLength(1)
        expect(buttons[0].props['aria-label']).toBe('展开日期选择器')
        buttons[0].props.onClick()

        expect(picker.showPicker).toHaveBeenCalledTimes(1)
        expect(picker.focus).not.toHaveBeenCalled()
        expect(picker.click).not.toHaveBeenCalled()
    })

    it('浏览器没有 showPicker 时退回聚焦 + 点击', () => {
        const picker = fakeInput(undefined)
        RELAY.current = picker
        mount().buttons[0].props.onClick()

        expect(picker.focus).toHaveBeenCalledTimes(1)
        expect(picker.click).toHaveBeenCalledTimes(1)
    })

    it('showPicker 被浏览器拒绝时同样退回聚焦 + 点击，不把异常抛出去', () => {
        const picker = fakeInput(() => {
            throw new DOMException('需要用户手势', 'NotAllowedError')
        })
        RELAY.current = picker

        expect(() => mount().buttons[0].props.onClick()).not.toThrow()
        expect(picker.focus).toHaveBeenCalledTimes(1)
        expect(picker.click).toHaveBeenCalledTimes(1)
    })

    it('输入框还没挂上时点按钮不炸', () => {
        RELAY.current = null
        expect(() => openNativePicker(null)).not.toThrow()
        expect(() => mount().buttons[0].props.onClick()).not.toThrow()
    })

    it('带清除按钮时两枚图标都在，点清除给回空串', () => {
        const { buttons } = mount({ clearable: true, value: '2026-11-03' })

        expect(buttons.map((button) => button.props['aria-label'])).toEqual(['展开日期选择器', '清除日期'])
        buttons[1].props.onClick()
        expect(onChange).toHaveBeenCalledWith('')
    })

    it('禁用态连按钮一起禁用，只读表单不会弹出面板', () => {
        const { input, buttons } = mount({ disabled: true, clearable: true })

        expect(input.props.disabled).toBe(true)
        expect(buttons.every((button) => button.props.disabled === true)).toBe(true)
    })

    it('给了字段名与说明时连 label / hint 一起渲染，label 指到输入框', () => {
        const { input, labels, hint } = mount({ id: 'bt-start', label: '起始日', hint: '区间内第一个采样日' })

        expect(input.props.id).toBe('bt-start')
        expect(labels[0].props.htmlFor).toBe('bt-start')
        expect(labels[0].props.children).toBe('起始日')
        expect(hint?.props.children).toBe('区间内第一个采样日')
    })
})

describe('日期框自带定位与留白，不靠 admin.css', () => {
    it('外层容器自带 position: relative，绝对定位的按钮有基准', () => {
        const { box, buttons } = mount()

        expect(box.props.style.position).toBe('relative')
        expect(box.props.style.display).toBe('inline-flex')
        // 只占位不抢定宽：不写 width，也不用 flex 简写（页面传的 .w-full / .fw-date 说了算）
        expect(Object.keys(box.props.style).sort()).toEqual(['display', 'flexShrink', 'position'])
        expect(buttons[0].props.style.position).toBe('absolute')
    })

    it('日历按钮自带盒模型与定位，落在容器内侧右端，right 有值且不是 auto', () => {
        const { input, buttons } = mount()
        const style = buttons[0].props.style

        expect(style.position).toBe('absolute')
        expect(typeof style.right).toBe('number')
        expect(style.right).toBeGreaterThan(0)
        expect(style.top).toBe('50%')
        expect(style.width).toBeGreaterThan(0)
        expect(style.height).toBe(style.width)
        expect(style.display).toBe('flex')
        expect(style.border).toBe(0)
        // 按钮整枚落在输入框右侧留白里：右边缘不越过输入框内容区
        expect(style.right + style.width).toBeLessThanOrEqual(input.props.style.paddingRight)
    })

    it('两枚按钮时右端各就各位，互不重叠', () => {
        const { buttons } = mount({ clearable: true })
        const [expand, clear] = buttons.map((button) => button.props.style)

        expect(expand.right).toBe(8)
        expect(clear.right).toBe(28)
        expect(clear.right - expand.right).toBeGreaterThanOrEqual(expand.width)
    })

    it('右侧留白按实际渲染的按钮数算：一枚 32px、两枚 52px', () => {
        expect(mount().buttons).toHaveLength(1)
        expect(mount().input.props.style.paddingRight).toBe(32)

        expect(mount({ clearable: true }).buttons).toHaveLength(2)
        expect(mount({ clearable: true }).input.props.style.paddingRight).toBe(52)
    })

    it('留白不读 is-date 类名：换类名读数不变，非 clearable 不再只有 26px', () => {
        const bare = mount({ className: '' }).input.props.style.paddingRight
        const lookalike = mount({ className: 'is-date fw-date' }).input.props.style.paddingRight
        const clearBare = mount({ clearable: true, className: '' }).input.props.style.paddingRight
        const clearLookalike = mount({ clearable: true, className: 'is-date' }).input.props.style.paddingRight

        expect(bare).toBe(32)
        expect(lookalike).toBe(32)
        expect(clearBare).toBe(52)
        expect(clearLookalike).toBe(52)
        expect(bare).toBeGreaterThan(26)
    })

    it('页面传进来的输入框样式照旧生效，留白覆盖在其上', () => {
        const { input } = mount({ style: { width: 150 } })

        expect(input.props.style.width).toBe(150)
        expect(input.props.style.paddingRight).toBe(32)
    })
})

describe('融合页没有 admin.css 时的日期框', () => {
    /** Longhubang 那处的调用形态：只给宽度，非 clearable。 */
    const LONGHUBANG = { style: { width: 150 }, value: '2026-11-03' }

    it('按钮仍在容器内，没有样式表也不会被定位到容器外', () => {
        const { box, input, buttons } = mount(LONGHUBANG)
        const style = buttons[0].props.style

        expect(box.props.style.position).toBe('relative')
        expect(style.position).toBe('absolute')
        expect(style.right).toBeGreaterThanOrEqual(0)
        expect(style.right + style.width).toBeLessThanOrEqual(input.props.style.paddingRight)
        expect(style.right + style.width).toBeLessThan(150)
        expect(input.props.style.paddingRight).toBe(32)
        expect(input.props.style.width).toBe(150)
    })

    it('原生图标与日期文字都在按钮左边：留白落在内边距里，按钮不压内容', () => {
        const { input, buttons } = mount(LONGHUBANG)
        const band = input.props.style.paddingRight
        const rightmost = buttons[0].props.style

        // 32 = 距边 8 + 按钮 14 + 与内容间隔 10：按钮整枚在留白里，内容从 32px 起
        expect(band).toBe(32)
        expect(rightmost.right + rightmost.width).toBe(22)
        expect(rightmost.right + rightmost.width + 10).toBe(band)
        // 留白落在内边距里需要边框盒：输入框带着 min-width 0，窄父容器里也不会顶出容器
        expect(input.props.style.minWidth).toBe(0)
    })

    it('组件自己不引入任何样式表，定位与留白都从渲染树读得到', () => {
        const src = readFileSync(new URL('../../../src/components/ui/DatePicker.tsx', import.meta.url), 'utf8')

        expect(src).not.toMatch(/(?:import|require)[^\n]*\.css/)
        // 留白由按钮数算出，不读任何一个可选类名
        expect(src).toContain('padRight(buttons)')
    })
})

describe('日期框的落地范围', () => {
    /** 原生日期输入的属性名；拆成两段拼，免得本文件自己也命中扫描。 */
    const NATIVE_ATTRIBUTE = ['type', '="date"'].join('')
    const SRC = new URL('../../../src/', import.meta.url)

    function sources(dir: URL, out: Array<{ path: string; text: string }> = []) {
        for (const entry of readdirSync(dir, { withFileTypes: true })) {
            const child = new URL(`${entry.name}${entry.isDirectory() ? '/' : ''}`, dir)
            if (entry.isDirectory()) {
                sources(child, out)
            } else if (/\.(ts|tsx)$/.test(entry.name)) {
                out.push({ path: decodeURIComponent(child.pathname), text: readFileSync(child, 'utf8') })
            }
        }
        return out
    }

    it('页面不再自己写原生日期输入，类型只在日期框里出现一次', () => {
        const hits = sources(SRC).filter((file) => file.text.includes(NATIVE_ATTRIBUTE))
        expect(hits.map((file) => file.path.split('/src/')[1])).toEqual([])
    })

    it('六个页面都改用了日期框', () => {
        const files = sources(SRC)
        const pages = [
            'pages/admin/adminFilterBar.tsx',
            'pages/admin/Subscriptions.tsx',
            'pages/admin/Maintenance.tsx',
            'pages/fusion/Longhubang.tsx',
            'pages/fusion/Review.tsx',
            'pages/fusion/Backtest.tsx',
        ]
        for (const page of pages) {
            const file = files.find((item) => item.path.endsWith(page))
            expect(file, `找不到 ${page}`).toBeTruthy()
            expect(file!.text, `${page} 没有引用日期框`).toContain("from '@/components/ui/DatePicker'")
        }
    })
})
