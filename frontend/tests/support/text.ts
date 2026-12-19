/**
 * 测试公用：把渲染出来的元素树读成一屏文字。
 *
 * 只在样式与事件上出现、不会显示成字的 props 一律跳过；其余 props 一路走到底，
 * 展示件把文案放在 children 还是 title 上，读出来都一样。
 */
const QUIET_PROPS = new Set(['className', 'style', 'key', 'onClick', 'onChange', 'onRefresh', 'onRetry', 'onClose', 'role', 'tabIndex'])

type El = { props: Record<string, unknown> }

const isEl = (value: unknown): value is El =>
    typeof value === 'object' && value !== null && '$$typeof' in value && 'props' in value

export function textOf(node: unknown): string {
    if (typeof node === 'string') return node
    if (typeof node === 'number') return String(node)
    if (Array.isArray(node)) return node.map(textOf).join('')
    if (typeof node === 'function' || node === null || typeof node !== 'object') return ''
    if (isEl(node)) {
        return Object.entries(node.props)
            .filter(([key]) => !QUIET_PROPS.has(key))
            .map(([, value]) => textOf(value))
            .join('')
    }
    return Object.entries(node as Record<string, unknown>)
        .filter(([key]) => !QUIET_PROPS.has(key))
        .map(([, value]) => textOf(value))
        .join('')
}
