/** 抽屉运行期资源：body 滚动锁、Esc 关闭、焦点移入与 Tab 循环，挂上与摘除成对出现。 */

export interface DrawerKeyEvent {
    key: string
    shiftKey?: boolean
    isComposing?: boolean
    keyCode?: number
    preventDefault?: () => void
}

export interface DrawerKeyTarget {
    addEventListener(type: 'keydown', listener: (event: DrawerKeyEvent) => void): void
    removeEventListener(type: 'keydown', listener: (event: DrawerKeyEvent) => void): void
}

export interface DrawerScrollTarget {
    style: { overflow: string }
}

export interface DrawerFocusable {
    focus(): void
    isConnected?: boolean
}

/** 判定可见性与禁用状态要用到的节点表面：真实 DOM 全有，最小替身按需实现。 */
export interface DrawerElement extends DrawerFocusable {
    attrs?: Record<string, string>
    tag?: string
    tagName?: string
    hidden?: boolean
    offsetParent?: unknown
    parentElement?: DrawerElement | null
    parentNode?: DrawerElement | null
    ownerDocument?: { defaultView?: { getComputedStyle?(node: unknown): { visibility?: string; display?: string } } | null } | null
    hasAttribute?(name: string): boolean
    getClientRects?(): ArrayLike<unknown>
}

export interface DrawerPanel {
    querySelectorAll(selector: string): ArrayLike<unknown>
    focus(): void
}

/** 面板可能被整块换掉：只留引用，节点在回调里现取。 */
export interface DrawerPanelRef {
    readonly current?: unknown
}

export type DrawerPanelSource = DrawerPanel | DrawerPanelRef | null | undefined

export interface DrawerDocument extends DrawerKeyTarget {
    body: DrawerScrollTarget
    activeElement?: unknown
}

interface BodyLock {
    count: number
    previous: string
}

const FOCUSABLE_SELECTOR = [
    'a[href]',
    'button:not([disabled])',
    'input:not([disabled])',
    'select:not([disabled])',
    'textarea:not([disabled])',
    '[tabindex]:not([tabindex="-1"])',
].join(', ')

/** 祖先链回溯的上限：环状的父子链或过深的嵌套都不该把一次按键拖成死循环。 */
const MAX_ANCESTOR_DEPTH = 64

const bodyLocks = new Map<DrawerScrollTarget, BodyLock>()
const attachedStacks: number[] = []
let nextAttachId = 0

/** 计数归零才能还原：中途还原会让还在开着的那个滚动容器提前解锁，后关的再写回 hidden 就锁死了。 */
export function lockBodyScroll(body: DrawerScrollTarget): () => void {
    let lock = bodyLocks.get(body)
    if (!lock) {
        lock = { count: 0, previous: body.style.overflow }
        bodyLocks.set(body, lock)
    }
    lock.count += 1
    body.style.overflow = 'hidden'

    let released = false
    return () => {
        if (released) return
        released = true
        const current = bodyLocks.get(body)
        if (!current) return
        current.count -= 1
        if (current.count > 0) return
        const previous = current.previous
        bodyLocks.delete(body)
        body.style.overflow = previous
    }
}

/** 卸载的节点 focus() 是空操作：先把焦点还给一个已经不存在的元素，键盘就没有落点。 */
function isAttached(node: DrawerFocusable): boolean {
    return node.isConnected !== false
}

/** 最上层抽屉才处理 Esc 与 Tab：两个抽屉同时开着时，一次 Esc 不该把两个都关掉。 */
function isTopMost(attachId: number): boolean {
    return attachedStacks[attachedStacks.length - 1] === attachId
}

function asFocusable(value: unknown): DrawerFocusable | null {
    if (!value || typeof value !== 'object') return null
    const candidate = value as DrawerFocusable
    return typeof candidate.focus === 'function' ? candidate : null
}

function asPanel(value: unknown): DrawerPanel | null {
    if (!value || typeof value !== 'object') return null
    const candidate = value as DrawerPanel
    return typeof candidate.querySelectorAll === 'function' ? candidate : null
}

/** ref 与面板本身都收：传节点时直接用，传 ref 时每次现读 current，面板重挂载后照样命中新节点。 */
function resolvePanel(source: DrawerPanelSource): DrawerPanel | null {
    if (!source) return null
    const direct = asPanel(source)
    if (direct) return direct
    return asPanel((source as DrawerPanelRef).current)
}

function parentOf(node: unknown): DrawerElement | null {
    if (!node || typeof node !== 'object') return null
    const element = node as DrawerElement
    if (element.parentElement) return element.parentElement
    if (element.parentNode) return element.parentNode
    return null
}

function hasAttr(node: DrawerElement, name: string): boolean {
    if (typeof node.hasAttribute === 'function') return node.hasAttribute(name)
    const attrs = node.attrs
    return !!attrs && name in attrs
}

function tagOf(node: DrawerElement): string {
    const tag = node.tagName ?? node.tag
    return typeof tag === 'string' ? tag.toLowerCase() : ''
}

const FORM_CONTROLS = new Set(['button', 'input', 'select', 'textarea', 'optgroup', 'option', 'fieldset'])

/** hidden / inert / disabled 的子节点拿不到焦点，祖先命中与自身命中一样处理。 */
function isBlocked(node: DrawerElement): boolean {
    let cursor: DrawerElement | null = node
    let depth = 0
    while (cursor && depth < MAX_ANCESTOR_DEPTH) {
        if (hasAttr(cursor, 'hidden') || hasAttr(cursor, 'inert') || cursor.hidden === true) return true
        if (hasAttr(cursor, 'disabled')) {
            const tag = tagOf(cursor)
            const own = cursor === node ? FORM_CONTROLS.has(tag) : tag === 'fieldset'
            if (own) return true
        }
        cursor = parentOf(cursor)
        depth += 1
    }
    return false
}

/** 没有盒子或整块不可见的元素，focus() 之后焦点仍在原处。 */
function isRendered(node: DrawerElement): boolean {
    if (typeof node.getClientRects === 'function') {
        if (node.getClientRects().length === 0) return false
    } else if ('offsetParent' in node && node.offsetParent === null) {
        return false
    }
    const view = node.ownerDocument && node.ownerDocument.defaultView
    if (!view || typeof view.getComputedStyle !== 'function') return true
    const style = view.getComputedStyle(node)
    return !style || (style.visibility !== 'hidden' && style.display !== 'none')
}

function isFocusable(node: DrawerFocusable): boolean {
    const element = node as DrawerElement
    if (isBlocked(element)) return false
    return isRendered(element)
}

function focusablesIn(panel: DrawerPanel): DrawerFocusable[] {
    const found = panel.querySelectorAll(FOCUSABLE_SELECTOR)
    const out: DrawerFocusable[] = []
    for (let index = 0; index < found.length; index += 1) {
        const item = asFocusable(found[index])
        if (!item) continue
        if (!isFocusable(item)) continue
        out.push(item)
    }
    return out
}

/** activeElement 自身加整条祖先链：落点判定与下标判定共用这一条回溯。 */
function focusChain(doc: DrawerDocument): unknown[] {
    const chain: unknown[] = []
    let cursor: unknown = doc.activeElement
    let depth = 0
    while (cursor && depth < MAX_ANCESTOR_DEPTH) {
        chain.push(cursor)
        cursor = parentOf(cursor)
        depth += 1
    }
    return chain
}

/**
 * focus() 打在隐藏或不可聚焦的元素上是静默空操作：回读 activeElement 才知道到底落上没有。
 * 宿主把焦点转交给内部 input 时 activeElement 是它的后代，严格相等会把这一手判成落空。
 */
function focusLands(doc: DrawerDocument, node: DrawerFocusable): boolean {
    node.focus()
    if (!('activeElement' in doc)) return true
    return focusChain(doc).includes(node)
}

/** 从 start 起按 step 绕圈，逐个试到真的落上焦点为止；都被挡回来说明这一圈没有落点。 */
function focusFrom(doc: DrawerDocument, items: DrawerFocusable[], start: number, step: number): boolean {
    const count = items.length
    for (let tried = 0; tried < count; tried += 1) {
        const at = (((start + step * tried) % count) + count) % count
        if (focusLands(doc, items[at])) return true
    }
    return false
}

/** 面板自身 tabindex=-1：没有可聚焦子元素时焦点落在面板上，键盘仍留在抽屉里。 */
function moveFocusIn(doc: DrawerDocument, panel: DrawerPanel): void {
    if (focusFrom(doc, focusablesIn(panel), 0, 1)) return
    focusLands(doc, panel)
}

/** 焦点可能停在可聚焦容器的子节点上（按钮里的 svg、自定义 select、被转交的内部 input）：祖先链上最近的候选即当前位置。 */
function focusedIndex(doc: DrawerDocument, panel: DrawerPanel, items: DrawerFocusable[]): number {
    for (const node of focusChain(doc)) {
        const at = items.indexOf(node as DrawerFocusable)
        if (at >= 0) return at
        if (node === (panel as unknown)) return -1
    }
    return -1
}

/**
 * 合成判据不能只看 isComposing：Safari 与部分旧版 Chromium/Firefox 在合成期间把它报成 false，
 * 只留 keyCode 229（旧规范）或 key 为 'Process'。任一成立都算合成中。
 */
function isComposingKey(event: DrawerKeyEvent): boolean {
    return event.isComposing === true || event.keyCode === 229 || event.key === 'Process'
}

/**
 * Tab 必须拦掉浏览器默认移动：只调 focus() 会被默认行为再挪一步，焦点就漏到遮罩后面。
 * 但拦下之前要先确认焦点真的落上了——落不上还拦，Tab 就被吞在原地，键盘直接卡死。
 */
function keepFocusInside(doc: DrawerDocument, panel: DrawerPanel | null, event: DrawerKeyEvent): void {
    if (!panel) return
    const step = event.shiftKey ? -1 : 1
    const items = focusablesIn(panel)
    if (items.length === 0) {
        if (focusLands(doc, panel)) event.preventDefault?.()
        return
    }
    const index = focusedIndex(doc, panel, items)
    const start = index === -1 ? (event.shiftKey ? items.length - 1 : 0) : index + step
    // 候选全部落不上时与空列表同一条退路：焦点交给面板再拦默认 Tab，否则浏览器把焦点挪到遮罩后面。
    if (focusFrom(doc, items, start, step) || focusLands(doc, panel)) event.preventDefault?.()
}

/**
 * 还原目标可能随父抽屉一起卸载，也可能在打开期间就被顶层抽屉接管：写回一个不在文档里的节点，
 * 焦点就丢了。原元素还在就还给它；否则只要现在还握着焦点的节点还在，就不抢；都丢了才退到 body。
 */
function restoreFocus(doc: DrawerDocument, restoreTo: DrawerFocusable | null): void {
    const current = asFocusable(doc.activeElement)
    if (restoreTo && isAttached(restoreTo) && current !== restoreTo) {
        restoreTo.focus()
        return
    }
    if (current && isAttached(current)) return
    asFocusable(doc.body)?.focus()
}

/**
 * 没有关闭途径就不挂运行期：滚动锁与焦点陷阱挂上之后，页面上再没有能把它们摘掉的入口，
 * 用户只会拿到一个关不掉、也滚不动的层。
 */
export function attachDrawerRuntimeIfEnabled(
    doc: DrawerDocument,
    open: boolean,
    canClose: boolean,
    close: () => void,
    panelSource?: DrawerPanelSource,
): (() => void) | null {
    if (!open || !canClose) return null
    return attachDrawerRuntime(doc, close, panelSource)
}

export function attachDrawerRuntime(
    doc: DrawerDocument,
    onClose: () => void,
    panelSource?: DrawerPanelSource,
): () => void {
    const attachId = nextAttachId
    nextAttachId += 1
    attachedStacks.push(attachId)

    const restoreTo = asFocusable(doc.activeElement)
    const unlock = lockBodyScroll(doc.body)
    const listener = (event: DrawerKeyEvent) => {
        if (!isTopMost(attachId)) return
        // 输入法合成期间 Esc 是取消候选词、Tab 是选词：此时关抽屉会把已输入的内容丢掉。
        if (isComposingKey(event)) return
        if (event.key === 'Escape') {
            onClose()
            return
        }
        if (event.key === 'Tab') keepFocusInside(doc, resolvePanel(panelSource), event)
    }
    doc.addEventListener('keydown', listener)
    const entered = resolvePanel(panelSource)
    if (entered) moveFocusIn(doc, entered)

    return () => {
        // 还开着更上层的抽屉时不还原：焦点归它，抢回来会把用户的操作目标拽走。
        const ownsFocus = isTopMost(attachId)
        doc.removeEventListener('keydown', listener)
        const at = attachedStacks.indexOf(attachId)
        if (at >= 0) attachedStacks.splice(at, 1)
        unlock()
        if (!ownsFocus) return
        restoreFocus(doc, restoreTo)
    }
}
