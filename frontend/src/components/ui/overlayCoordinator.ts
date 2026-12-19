/** 浮层互斥：同类共存、跨类互斥，所以用栈记下所有开着的浮层，不用单槽。 */

export type OverlayKind = 'modal' | 'drawer'

/** close 为 null 表示这一层没有关闭途径：它照旧占住位置，但没有任何人能把它顶掉。 */
interface OverlayEntry {
    kind: OverlayKind
    close: (() => void) | null
}

const stack: OverlayEntry[] = []

export function activeOverlayKind(): OverlayKind | null {
    return stack.length === 0 ? null : stack[stack.length - 1].kind
}

export function claimOverlay(kind: OverlayKind, close?: (() => void) | null): () => void {
    const entry: OverlayEntry = { kind, close: typeof close === 'function' ? close : null }

    // 跨类互斥只清别类且关得掉的条目：没有关闭途径的那一层留在栈里继续占位。
    const displaced: OverlayEntry[] = []
    for (let at = stack.length - 1; at >= 0; at -= 1) {
        const item = stack[at]
        if (item.kind === kind || item.close === null) continue
        stack.splice(at, 1)
        displaced.push(item)
    }
    stack.push(entry)
    // 先落栈再回调：close 里可能同步再开一层，栈已就位才不会把它当成孤儿。
    for (const item of displaced) item.close?.()

    let released = false
    return () => {
        if (released) return
        released = true
        const at = stack.indexOf(entry)
        if (at >= 0) stack.splice(at, 1)
    }
}
