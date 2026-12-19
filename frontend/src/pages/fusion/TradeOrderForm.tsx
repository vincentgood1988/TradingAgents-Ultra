import Field from '@/components/ui/Field'
import SegGroup, { type SegOption } from '@/components/ui/SegGroup'
import type { DraftErrors } from './tradingDraft'

/**
 * 下单表单的五个输入项：标的、方向、价格类型、数量、价格。
 * 页面上的下单面板与委托行的卖出弹窗共用这一份结构，避免两处 JSX 各写一遍后走样。
 * 只用 props 驱动，不持状态、不发请求；字段标红口径与页面原有实现一致。
 */
export type Draft = {
    symbol: string
    side: 'buy' | 'sell'
    priceType: 'limit' | 'market'
    qty: string
    price: string
}

export const EMPTY_DRAFT: Draft = { symbol: '', side: 'buy', priceType: 'limit', qty: '', price: '' }

/** 校验不通过的输入框只换边框色，取设计系统里已有的 rose，不新增类名与色值 */
const INVALID_INPUT_STYLE = { borderColor: 'var(--rose-500)' }
/** 市价单不需要价格：价格框禁用后按 .input 的原样式压暗，不另造禁用配色 */
const LOCKED_INPUT_STYLE = { opacity: 0.6, cursor: 'not-allowed' }

const SIDE_OPTIONS: readonly SegOption<Draft['side']>[] = [
    { value: 'buy', label: '买入' },
    { value: 'sell', label: '卖出' },
]

const PRICE_TYPE_OPTIONS: readonly SegOption<Draft['priceType']>[] = [
    { value: 'limit', label: '限价' },
    { value: 'market', label: '市价' },
]

export type TradeOrderFormProps = {
    draft: Draft
    errors: DraftErrors
    /** 整块锁住：实盘开关关闭或尚未读到时，输入项与分段按钮都不可操作 */
    disabled?: boolean
    /** 标的只读：弹窗里标的固定为该行标的，但仍显示当前值 */
    symbolReadOnly?: boolean
    /** 方向只读：弹窗里方向固定为卖出 */
    sideReadOnly?: boolean
    /** 输入框 id 前缀：面板与弹窗同屏时要错开，避免 label 的 htmlFor 指错元素 */
    idPrefix?: string
    onChange: (patch: Partial<Draft>) => void
    /** 某个字段被用户改动：调用方据此清掉该字段的错误态 */
    onFieldEdit?: (key: keyof DraftErrors) => void
}

export default function TradeOrderForm({
    draft,
    errors,
    disabled = false,
    symbolReadOnly = false,
    sideReadOnly = false,
    idPrefix = 'trade',
    onChange,
    onFieldEdit,
}: TradeOrderFormProps) {
    const marketOrder = draft.priceType === 'market'
    const lockSide = disabled || sideReadOnly
    const sideOptions = lockSide ? SIDE_OPTIONS.map((option) => ({ ...option, disabled: true })) : SIDE_OPTIONS
    const priceTypeOptions = disabled
        ? PRICE_TYPE_OPTIONS.map((option) => ({ ...option, disabled: true }))
        : PRICE_TYPE_OPTIONS

    return (
        <div className="grid-2">
            <div style={{ gridColumn: '1 / -1' }}>
                <Field
                    id={`${idPrefix}-symbol`}
                    label="标的"
                    type="text"
                    disabled={disabled}
                    readOnly={symbolReadOnly || undefined}
                    placeholder="输入代码或名称"
                    value={draft.symbol}
                    aria-invalid={errors.symbol ? 'true' : 'false'}
                    style={errors.symbol ? INVALID_INPUT_STYLE : undefined}
                    onChange={(ev) => {
                        onChange({ symbol: ev.target.value })
                        onFieldEdit?.('symbol')
                    }}
                />
            </div>
            <div>
                <span className="field-label">方向</span>
                <SegGroup
                    ariaLabel="方向"
                    options={sideOptions}
                    value={draft.side}
                    onChange={(side) => onChange({ side })}
                />
            </div>
            <div>
                <span className="field-label">价格类型</span>
                <SegGroup
                    ariaLabel="价格类型"
                    options={priceTypeOptions}
                    value={draft.priceType}
                    onChange={(priceType) => {
                        onChange({ priceType })
                        if (priceType === 'market') onFieldEdit?.('price')
                    }}
                />
            </div>
            <div>
                <Field
                    id={`${idPrefix}-qty`}
                    className="num"
                    label="数量（股）"
                    type="number"
                    step={100}
                    disabled={disabled}
                    min={100}
                    placeholder="100 股的整数倍"
                    value={draft.qty}
                    aria-invalid={errors.qty ? 'true' : 'false'}
                    style={errors.qty ? INVALID_INPUT_STYLE : undefined}
                    onChange={(ev) => {
                        onChange({ qty: ev.target.value })
                        onFieldEdit?.('qty')
                    }}
                />
            </div>
            <div>
                <Field
                    id={`${idPrefix}-price`}
                    className="num"
                    label="价格（元）"
                    type="number"
                    step="0.01"
                    placeholder={marketOrder ? '市价单不需要价格' : '限价单必填'}
                    value={draft.price}
                    disabled={marketOrder || disabled}
                    aria-invalid={errors.price ? 'true' : 'false'}
                    style={
                        marketOrder
                            ? LOCKED_INPUT_STYLE
                            : errors.price
                              ? INVALID_INPUT_STYLE
                              : undefined
                    }
                    onChange={(ev) => {
                        onChange({ price: ev.target.value })
                        onFieldEdit?.('price')
                    }}
                />
            </div>
        </div>
    )
}
