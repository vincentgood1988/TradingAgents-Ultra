import { describe, expect, it, vi } from 'vitest'

import TradeOrderForm, { EMPTY_DRAFT, type TradeOrderFormProps } from '@/pages/fusion/TradeOrderForm'
import Field from '@/components/ui/Field'
import SegGroup from '@/components/ui/SegGroup'

/**
 * 下单表单共享组件：五个输入项（标的 / 方向 / 价格类型 / 数量 / 价格）、错误态与只读态。
 * 组件不持状态、不发请求，直接按 props 渲染，用例也直接按函数返回值读元素树。
 */
type El = { type: unknown; props: Record<string, any> }

const isEl = (value: unknown): value is El =>
    typeof value === 'object' && value !== null && 'props' in (value as Record<string, unknown>)

function collect(node: unknown, out: El[] = []): El[] {
    if (Array.isArray(node)) {
        node.forEach(item => collect(item, out))
        return out
    }
    if (!isEl(node)) return out
    out.push(node)
    Object.values(node.props).forEach(value => collect(value, out))
    return out
}

function render(overrides: Partial<TradeOrderFormProps> = {}): El[] {
    return collect(TradeOrderForm({
        draft: EMPTY_DRAFT,
        errors: {},
        onChange: () => {},
        ...overrides,
    }))
}

const field = (els: El[], id: string) => els.find(el => el.type === Field && el.props.id === id)
const seg = (els: El[], label: string) => els.find(el => el.type === SegGroup && el.props.ariaLabel === label)

describe('下单表单共享组件', () => {
    it('渲染五个输入项：标的 / 方向 / 价格类型 / 数量 / 价格', () => {
        const els = render()
        expect(field(els, 'trade-symbol')).toBeTruthy()
        expect(field(els, 'trade-qty')).toBeTruthy()
        expect(field(els, 'trade-price')).toBeTruthy()
        expect(seg(els, '方向')).toBeTruthy()
        expect(seg(els, '价格类型')).toBeTruthy()
    })

    it('标的与方向可设为只读，仍显示当前值', () => {
        const els = render({
            draft: { ...EMPTY_DRAFT, symbol: '600519', side: 'sell' },
            symbolReadOnly: true,
            sideReadOnly: true,
        })
        expect(field(els, 'trade-symbol')?.props.value).toBe('600519')
        expect(field(els, 'trade-symbol')?.props.readOnly).toBe(true)
        expect(seg(els, '方向')?.props.value).toBe('sell')
        expect(seg(els, '方向')?.props.options.every((option: { disabled?: boolean }) => option.disabled)).toBe(true)
        // 数量与价格仍可填
        expect(field(els, 'trade-qty')?.props.disabled).toBe(false)
        expect(field(els, 'trade-price')?.props.disabled).toBe(false)
    })

    it('整块锁住时五个输入项都不可操作', () => {
        const els = render({ disabled: true })
        ;['trade-symbol', 'trade-qty', 'trade-price'].forEach(id => {
            expect(field(els, id)?.props.disabled).toBe(true)
        })
        ;['方向', '价格类型'].forEach(label => {
            expect(seg(els, label)?.props.options.every((option: { disabled?: boolean }) => option.disabled)).toBe(true)
        })
    })

    it('错误态标在对应输入框上；市价单价格框禁用并压暗', () => {
        const els = render({
            errors: { symbol: '请先填写标的', qty: '数量需为 100 股的整数倍' },
        })
        expect(field(els, 'trade-symbol')?.props['aria-invalid']).toBe('true')
        expect(field(els, 'trade-qty')?.props['aria-invalid']).toBe('true')
        expect(field(els, 'trade-symbol')?.props.style).toEqual({ borderColor: 'var(--rose-500)' })

        const market = render({ draft: { ...EMPTY_DRAFT, priceType: 'market' } })
        expect(field(market, 'trade-price')?.props.disabled).toBe(true)
        expect(field(market, 'trade-price')?.props.style).toEqual({ opacity: 0.6, cursor: 'not-allowed' })
    })

    it('字段改动同时通知草稿与错误清理；切市价单只清价格错误', () => {
        const onChange = vi.fn()
        const onFieldEdit = vi.fn()
        const els = render({ onChange, onFieldEdit })

        field(els, 'trade-qty')?.props.onChange({ target: { value: '200' } })
        expect(onChange).toHaveBeenCalledWith({ qty: '200' })
        expect(onFieldEdit).toHaveBeenCalledWith('qty')

        onChange.mockClear()
        onFieldEdit.mockClear()
        seg(els, '价格类型')?.props.onChange('market')
        expect(onChange).toHaveBeenCalledWith({ priceType: 'market' })
        expect(onFieldEdit).toHaveBeenCalledWith('price')
    })
})
