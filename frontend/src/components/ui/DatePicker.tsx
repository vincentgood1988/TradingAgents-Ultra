/**
 * DatePicker · 日期选择框（设计系统 .input + 右侧 Calendar 按钮）
 *
 * 提交出去的值始终是原生日期输入的原样字符串（YYYY-MM-DD）：本组件只补「点按钮展开面板」
 * 这一层，不碰参数名、查询键名与回调签名。
 * 传了 label / hint 时连字段名与说明一起渲染，可以直接当表单字段用。
 *
 * 定位与留白全部写在组件里：styles/admin.css（.input-wrap / .input-clear / .is-date）属于运营端外壳，
 * 本组件被用户端融合页与运营端共用，不能把自己的定位与留白寄托在别人的样式表上。
 */
import { useRef } from 'react'
import type { CSSProperties, ReactNode } from 'react'
import { Calendar, X } from 'lucide-react'

/** 原生日期输入的类型名只写在这里，页面不再各写各的。 */
const NATIVE_DATE_TYPE = 'date' as const

/**
 * 容器自带定位与内部布局：绝对定位的按钮以本容器为基准，不靠外部样式表补 position。
 * 只写 position / display / flex-shrink：不碰 width 与 flex 简写，
 * 页面传进来的 .w-full / .fw-date 该怎么定宽仍由它们说了算。
 */
const BOX_LOOK: CSSProperties = { position: 'relative', display: 'inline-flex', flexShrink: 0 }

/** 按钮落在容器内侧右端：最右一枚距边 8px，相邻再往里 20px。 */
const BUTTON_EDGE = 8
const BUTTON_STEP = 20
const BUTTON_SIZE = 14

/** 图标比按钮盒小一圈，居中摆放。 */
const ICON_SIZE = BUTTON_SIZE - 2

/** 图标与日期文字之间留 10px，日期文字与原生图标都不钻到按钮底下。 */
const TEXT_GAP = 10

/** 第 index 枚按钮（0 为最右一枚）的完整外观，定位基准是上面的容器。 */
function buttonAt(index: number): CSSProperties {
    return {
        position: 'absolute',
        top: '50%',
        transform: 'translateY(-50%)',
        right: BUTTON_EDGE + BUTTON_STEP * index,
        width: BUTTON_SIZE,
        height: BUTTON_SIZE,
        display: 'flex',
        alignItems: 'center',
        justifyContent: 'center',
        border: 0,
        padding: 0,
        background: 'transparent',
        color: 'var(--text-muted)',
        cursor: 'pointer',
        lineHeight: 1,
    }
}

/**
 * 输入框右侧留白按实际渲染的按钮数算：一枚 32px，两枚 52px，与页面挂了哪些类名无关。
 * 设计系统的宽度按边框盒算（index.css 引入 Tailwind 预置 box-sizing:border-box），
 * 留白落在内边距里，内容区随之收窄，原生日历图标与日期文字都被挤到按钮左边。
 */
function padRight(buttons: number): number {
    return BUTTON_EDGE + BUTTON_STEP * (buttons - 1) + BUTTON_SIZE + TEXT_GAP
}

export interface DatePickerProps {
    /** 原生日期字符串，YYYY-MM-DD */
    value: string
    onChange: (value: string) => void
    id?: string
    /** 外层容器附加类：筛选栏的宽度档 fw-date，表单里铺满用 w-full */
    className?: string
    /** 输入框内联样式，沿用页面原有的宽度写法；右侧留白由组件按按钮数覆盖 */
    style?: CSSProperties
    /** 字段名，走 .field-label */
    label?: ReactNode
    /** 字段下方说明，走 .tiny .muted .mt-8 */
    hint?: ReactNode
    disabled?: boolean
    /** 带一键清除：多一枚图标，留白随按钮数自动加宽 */
    clearable?: boolean
}

/** 展开原生日期面板：优先 showPicker()，浏览器不支持或被拒时退回聚焦 + 点击。 */
export function openNativePicker(input: (HTMLInputElement & { showPicker?: () => void }) | null | undefined): void {
    if (!input) return
    if (typeof input.showPicker === 'function') {
        try {
            input.showPicker()
            return
        } catch {
            // 浏览器要求用户手势、或干脆没实现：落到下面的聚焦 + 点击
        }
    }
    input.focus()
    input.click()
}

export default function DatePicker({
    value,
    onChange,
    id,
    className = '',
    style,
    label,
    hint,
    disabled = false,
    clearable = false,
}: DatePickerProps) {
    const inputRef = useRef<HTMLInputElement | null>(null)
    /** 实际渲染的按钮数：展开按钮恒有，清除按钮只在 clearable 时才有。 */
    const buttons = clearable ? 2 : 1
    const box = (
        <span
            className={['input-wrap', clearable ? 'is-date' : '', className].filter(Boolean).join(' ')}
            style={BOX_LOOK}
        >
            <input
                ref={inputRef}
                id={id}
                className="input"
                type={NATIVE_DATE_TYPE}
                value={value}
                disabled={disabled}
                style={{ ...style, paddingRight: padRight(buttons), minWidth: 0 }}
                onChange={(event) => onChange(event.target.value)}
            />
            <button
                className="input-clear"
                type="button"
                title="展开日期选择器"
                aria-label="展开日期选择器"
                disabled={disabled}
                style={buttonAt(0)}
                onClick={() => openNativePicker(inputRef.current)}
            >
                <Calendar size={ICON_SIZE} />
            </button>
            {clearable ? (
                <button
                    className="input-clear"
                    type="button"
                    title="清除日期"
                    aria-label="清除日期"
                    disabled={disabled}
                    style={buttonAt(1)}
                    onClick={() => onChange('')}
                >
                    <X size={ICON_SIZE} />
                </button>
            ) : null}
        </span>
    )
    if (!label && !hint) return box
    return (
        <div>
            {label ? (
                <label className="field-label" htmlFor={id}>
                    {label}
                </label>
            ) : null}
            {box}
            {hint ? <p className="tiny muted mt-8">{hint}</p> : null}
        </div>
    )
}
