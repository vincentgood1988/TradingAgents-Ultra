import { readFileSync } from 'node:fs'

import { afterEach, describe, expect, it, vi } from 'vitest'

import { attachDrawerRuntime } from '@/components/ui/drawerRuntime'
import { activeOverlayKind, claimOverlay } from '@/components/ui/overlayCoordinator'

const COORDINATOR_SOURCE = readFileSync(new URL('../../../src/components/ui/overlayCoordinator.ts', import.meta.url), 'utf8')
const MODAL_SOURCE = readFileSync(new URL('../../../src/components/ui/Modal.tsx', import.meta.url), 'utf8')
const DRAWER_SOURCE = readFileSync(new URL('../../../src/components/ui/Drawer.tsx', import.meta.url), 'utf8')
const RUNTIME_SOURCE = readFileSync(new URL('../../../src/components/ui/drawerRuntime.ts', import.meta.url), 'utf8')

const claimed: Array<() => void> = []

/** 登记表是模块内存里的单例，用例之间不能互相留残留，统一在结尾按登记顺序反向释放。 */
function claim(kind: 'modal' | 'drawer', close?: (() => void) | null): () => void {
    const release = claimOverlay(kind, close)
    claimed.push(release)
    return release
}

afterEach(() => {
    while (claimed.length > 0) claimed.pop()?.()
})

describe('浮层互斥：弹窗与抽屉不同时打开', () => {
    it('① 弹窗已开时开抽屉：先关弹窗，当前浮层变成抽屉', () => {
        const closeModal = vi.fn()
        claim('modal', closeModal)
        expect(activeOverlayKind()).toBe('modal')

        const closeDrawer = vi.fn()
        claim('drawer', closeDrawer)

        expect(closeModal).toHaveBeenCalledTimes(1)
        expect(closeDrawer).not.toHaveBeenCalled()
        expect(activeOverlayKind()).toBe('drawer')
    })

    it('② 抽屉已开时开弹窗：先关抽屉，当前浮层变成弹窗', () => {
        const closeDrawer = vi.fn()
        claim('drawer', closeDrawer)
        expect(activeOverlayKind()).toBe('drawer')

        const closeModal = vi.fn()
        claim('modal', closeModal)

        expect(closeDrawer).toHaveBeenCalledTimes(1)
        expect(closeModal).not.toHaveBeenCalled()
        expect(activeOverlayKind()).toBe('modal')
    })

    it('③ 同类不相斥：两个弹窗依次打开，先开的不被强制关闭', () => {
        const closeFirst = vi.fn()
        claim('modal', closeFirst)

        const closeSecond = vi.fn()
        claim('modal', closeSecond)

        expect(closeFirst).not.toHaveBeenCalled()
        expect(closeSecond).not.toHaveBeenCalled()
        expect(activeOverlayKind()).toBe('modal')
    })

    it('④ 释放幂等：同一个释放函数调两次不出错，也不影响后来登记的浮层', () => {
        const releaseModal = claim('modal', vi.fn())
        releaseModal()
        expect(activeOverlayKind()).toBeNull()

        releaseModal()
        expect(activeOverlayKind()).toBeNull()

        const closeDrawer = vi.fn()
        claim('drawer', closeDrawer)
        releaseModal()

        expect(activeOverlayKind()).toBe('drawer')
        expect(closeDrawer).not.toHaveBeenCalled()
    })

    it('被顶掉的一方稍后自己释放时，不把后来者的登记清掉', () => {
        const releaseModal = claim('modal', vi.fn())
        claim('drawer', vi.fn())

        releaseModal()

        expect(activeOverlayKind()).toBe('drawer')
    })

    it('没有关闭途径的抽屉仍然占位，后开的弹窗不会以为自己是第一层', () => {
        claim('drawer', null)
        expect(activeOverlayKind()).toBe('drawer')

        const closeModal = vi.fn()
        claim('modal', closeModal)

        expect(closeModal).not.toHaveBeenCalled()
        expect(activeOverlayKind()).toBe('modal')
    })

    it('关掉当前浮层之后，再开另一类不会去调已被关掉那一方的 close', () => {
        const closeModal = vi.fn()
        const releaseModal = claim('modal', closeModal)
        releaseModal()
        expect(activeOverlayKind()).toBeNull()

        claim('drawer', vi.fn())

        expect(closeModal).not.toHaveBeenCalled()
        expect(activeOverlayKind()).toBe('drawer')
    })

    it('两个组件都把自身登记进协调器，登记的种类互不相同', () => {
        expect(MODAL_SOURCE).toMatch(/claimOverlay\('modal'/)
        expect(DRAWER_SOURCE).toMatch(/claimOverlay\('drawer'/)
        expect(MODAL_SOURCE).toMatch(/useEffect\(/)
        expect(DRAWER_SOURCE).toMatch(/useEffect\(/)
    })

    it('互斥登记不落浏览器存储，也不和抽屉运行期混成一个模块', () => {
        expect(COORDINATOR_SOURCE).not.toMatch(/localStorage|sessionStorage/)
        expect(RUNTIME_SOURCE).not.toMatch(/overlayCoordinator|claimOverlay/)
    })
})

type StubElement = {
    tag: string
    attrs: Record<string, string>
    parentElement: StubElement | null
    focus: () => void
}

/**
 * 抽屉运行期只用得到三样东西：body 的溢出值、keydown 的收与发、activeElement 的读回。
 * 替身只做这三件事；querySelectorAll 直接回候选表，省掉选择器引擎。
 */
class FocusHarness {
    activeElement: any = null
    body: any = {
        style: { overflow: 'auto' },
        focus: () => {
            this.activeElement = this.body
        },
    }
    private listeners: Array<(event: any) => void> = []

    addEventListener(_type: string, listener: (event: any) => void): void {
        this.listeners.push(listener)
    }

    removeEventListener(_type: string, listener: (event: any) => void): void {
        const at = this.listeners.indexOf(listener)
        if (at >= 0) this.listeners.splice(at, 1)
    }

    key(event: Record<string, unknown>): void {
        for (const listener of [...this.listeners]) listener(event)
    }

    element(parent: StubElement | null = null): StubElement {
        const el: StubElement = {
            tag: 'button',
            attrs: {},
            parentElement: parent,
            focus: () => {
                this.activeElement = el
            },
        }
        return el
    }

    panel(items: StubElement[]): any {
        const panel: any = {
            tag: 'section',
            attrs: { tabindex: '-1' },
            parentElement: null,
            focus: () => {
                this.activeElement = panel
            },
            querySelectorAll: (_selector: string) => items,
        }
        return panel
    }
}

describe('抽屉焦点落点：祖先链一套判据', () => {
    it('⑥ 焦点转发型宿主：宿主把焦点交给内部 input 时判为落上，不跳到下一个候选', () => {
        const h = new FocusHarness()
        const outside = h.element()
        h.activeElement = outside
        const host = h.element()
        const inner = h.element(host)
        host.focus = () => {
            h.activeElement = inner
        }
        const next = h.element()

        const teardown = attachDrawerRuntime(h, () => {}, h.panel([host, next]))
        try {
            expect(h.activeElement).toBe(inner)
            expect(h.activeElement).not.toBe(next)
        } finally {
            teardown()
        }
    })

    it('⑥ Tab 时焦点留在转发型宿主内部，按它在候选表里的位置继续走', () => {
        const h = new FocusHarness()
        const first = h.element()
        const host = h.element()
        const inner = h.element(host)
        host.focus = () => {
            h.activeElement = inner
        }
        const last = h.element()
        const prevented = vi.fn()

        const teardown = attachDrawerRuntime(h, () => {}, h.panel([first, host, last]))
        try {
            expect(h.activeElement).toBe(first)

            h.activeElement = inner
            h.key({ key: 'Tab', preventDefault: prevented })

            expect(h.activeElement).toBe(last)
            expect(prevented).toHaveBeenCalledTimes(1)
        } finally {
            teardown()
        }
    })

    it('⑦ 所有候选都落不上时，焦点落到面板，Tab 仍被拦住不外溢', () => {
        const h = new FocusHarness()
        const outside = h.element()
        h.activeElement = outside
        const stuckOne = h.element()
        stuckOne.focus = () => {}
        const stuckTwo = h.element()
        stuckTwo.focus = () => {}
        const panel = h.panel([stuckOne, stuckTwo])
        const prevented = vi.fn()

        const teardown = attachDrawerRuntime(h, () => {}, panel)
        try {
            expect(h.activeElement).toBe(panel)

            h.activeElement = outside
            h.key({ key: 'Tab', preventDefault: prevented })

            expect(prevented).toHaveBeenCalledTimes(1)
            expect(h.activeElement).toBe(panel)
            expect(h.activeElement).not.toBe(outside)
        } finally {
            teardown()
        }
    })

    it('⑦ 反向 Tab 同样落回面板，焦点不留在遮罩后面', () => {
        const h = new FocusHarness()
        const outside = h.element()
        h.activeElement = outside
        const stuck = h.element()
        stuck.focus = () => {}
        const panel = h.panel([stuck])
        const prevented = vi.fn()

        const teardown = attachDrawerRuntime(h, () => {}, panel)
        try {
            h.activeElement = outside
            h.key({ key: 'Tab', shiftKey: true, preventDefault: prevented })

            expect(prevented).toHaveBeenCalledTimes(1)
            expect(h.activeElement).toBe(panel)
        } finally {
            teardown()
        }
    })
})

describe('浮层栈：同类叠开后先关上层，不再出现假空栈', () => {
    it('① 甲弹窗开 → 乙弹窗开 → 乙关：栈顶仍是甲那个弹窗', () => {
        const closeFirst = vi.fn()
        claim('modal', closeFirst)
        const closeSecond = vi.fn()
        const releaseSecond = claim('modal', closeSecond)

        releaseSecond()

        expect(closeFirst).not.toHaveBeenCalled()
        expect(closeSecond).not.toHaveBeenCalled()
        expect(activeOverlayKind()).toBe('modal')
    })

    it('② 承①：乙关掉之后再开抽屉，甲被关掉，栈里只剩抽屉', () => {
        const closeFirst = vi.fn()
        claim('modal', closeFirst)
        const releaseSecond = claim('modal', vi.fn())

        releaseSecond()
        expect(activeOverlayKind()).toBe('modal')

        const closeDrawer = vi.fn()
        claim('drawer', closeDrawer)

        expect(closeFirst).toHaveBeenCalledTimes(1)
        expect(closeDrawer).not.toHaveBeenCalled()
        expect(activeOverlayKind()).toBe('drawer')
    })

    it('③ 抽屉开 → 弹窗开：抽屉被关掉，栈顶是弹窗', () => {
        const closeDrawer = vi.fn()
        claim('drawer', closeDrawer)
        const closeModal = vi.fn()
        claim('modal', closeModal)

        expect(closeDrawer).toHaveBeenCalledTimes(1)
        expect(closeModal).not.toHaveBeenCalled()
        expect(activeOverlayKind()).toBe('modal')
    })

    it('④ 两个弹窗同开：先开的不被强制关闭，且两者都记在栈里', () => {
        const closeFirst = vi.fn()
        claim('modal', closeFirst)
        const closeSecond = vi.fn()
        claim('modal', closeSecond)

        expect(closeFirst).not.toHaveBeenCalled()
        expect(closeSecond).not.toHaveBeenCalled()
        expect(activeOverlayKind()).toBe('modal')

        const closeDrawer = vi.fn()
        claim('drawer', closeDrawer)

        expect(closeFirst).toHaveBeenCalledTimes(1)
        expect(closeSecond).toHaveBeenCalledTimes(1)
        expect(activeOverlayKind()).toBe('drawer')
    })

    it('⑤ 同一释放函数调两次，不动栈里其它条目', () => {
        const closeFirst = vi.fn()
        claim('modal', closeFirst)
        const releaseSecond = claim('modal', vi.fn())

        releaseSecond()
        releaseSecond()

        expect(activeOverlayKind()).toBe('modal')

        const closeDrawer = vi.fn()
        claim('drawer', closeDrawer)

        expect(closeFirst).toHaveBeenCalledTimes(1)
        expect(closeDrawer).not.toHaveBeenCalled()
        expect(activeOverlayKind()).toBe('drawer')

        releaseSecond()

        expect(activeOverlayKind()).toBe('drawer')
        expect(closeDrawer).not.toHaveBeenCalled()
    })

    it('没有关闭途径的浮层留在栈里，关掉上层后栈顶回落到它而不是空栈', () => {
        const releaseBlind = claim('drawer', null)
        const closeModal = vi.fn()
        const releaseModal = claim('modal', closeModal)

        expect(closeModal).not.toHaveBeenCalled()
        releaseModal()

        expect(closeModal).not.toHaveBeenCalled()
        expect(activeOverlayKind()).toBe('drawer')

        releaseBlind()

        expect(activeOverlayKind()).toBeNull()
    })
})
