/**
 * 测试公用：把受控 hooks 渲染出来的元素树摊平成元素列表。
 *
 * 页面把五个输入项收进了共享表单组件 TradeOrderForm：这里展开一层，继续按输入框读数。
 */
import TradeOrderForm from '@/pages/fusion/TradeOrderForm'

export type El = { type: unknown; props: Record<string, any> }

export const isEl = (value: unknown): value is El =>
    typeof value === 'object' && value !== null && 'props' in (value as Record<string, unknown>)

export function collect(node: unknown, out: El[] = []): El[] {
    if (Array.isArray(node)) {
        node.forEach(item => collect(item, out))
        return out
    }
    if (!isEl(node)) return out
    if (node.type === TradeOrderForm) {
        collect((node.type as (props: Record<string, any>) => unknown)(node.props), out)
        return out
    }
    out.push(node)
    Object.values(node.props).forEach(value => collect(value, out))
    return out
}
