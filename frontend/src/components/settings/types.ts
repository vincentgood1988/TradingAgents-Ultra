/** 融合配置项：`GET /v1/fusion/config` 下发的表单项结构。 */
export type ConfigItem = {
    key: string
    label: string
    type: 'text' | 'password' | 'boolean' | 'integer' | 'number' | string
    description: string
    required: boolean
    secret: boolean
    readonly: boolean
    value: string | number | boolean | null
    configured: boolean | null
    min: number | null
    max: number | null
    min_length: number | null
    options: string[]
    /**
     * 运行期还没有人读这个键（后端 `registry.PENDING_EFFECT_KEYS`）。
     * 为真时标签右侧标「暂未生效」；字段缺省按 false 处理。
     */
    pending?: boolean
}

/** 「暂未生效」标注文案：字段注册了但运行期无人消费。 */
export const PENDING_LABEL = '暂未生效'

/** 配置项是否待生效：字段缺失或非 true 一律按 false，老后端不发该字段也不报错。 */
export function isPending(item: Pick<ConfigItem, 'pending'>): boolean {
    return item.pending === true
}

/** 待保存的改动值：开关给 boolean，文本与数值给 string。 */
export type ChangeValue = string | boolean

/** 凭据占位符，与后端 `registry.MASK` 同一串。 */
export const MASK_PLACEHOLDER = '\u2022'.repeat(8)

export function isNumeric(item: ConfigItem): boolean {
    return item.type === 'integer' || item.type === 'number'
}

export function displayValue(item: ConfigItem): string {
    if (item.value === null || item.value === undefined) return ''
    if (item.type === 'boolean') return item.value ? '开启' : '关闭'
    return String(item.value)
}

export function errorText(error: unknown): string {
    if (error instanceof Error) return error.message
    return String(error)
}
