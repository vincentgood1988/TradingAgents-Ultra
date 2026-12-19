import type { ReactNode } from 'react'
import Badge from '@/components/ui/Badge'
import Field from '@/components/ui/Field'
import Kv from '@/components/ui/Kv'
import FusionSwitch from '@/components/FusionSwitch'
import { displayValue, isNumeric, isPending, MASK_PLACEHOLDER, PENDING_LABEL } from './types'
import type { ChangeValue, ConfigItem } from './types'

/**
 * 标签文字：待生效项在文字右侧加「暂未生效」徽标，其余项原样返回字符串。
 *
 * 徽标复用设计系统既有 `.badge` / `.badge-amber`，不新增颜色与 CSS 变量；
 * 间距走内联 margin（与页面其它行的 inline style 同一写法）。
 */
export function configLabel(item: ConfigItem, pending?: boolean): ReactNode {
    if (!(pending ?? isPending(item))) return item.label
    return (
        <>
            {item.label}
            <Badge tone="amber" style={{ marginLeft: 8 }}>
                {PENDING_LABEL}
            </Badge>
        </>
    )
}

/** 单个融合配置项的渲染：布尔项出开关，其余出输入框。 */
export default function ConfigField({
    item,
    onChange,
    pending,
}: {
    item: ConfigItem
    onChange: (key: string, value: ChangeValue) => void
    /** 覆盖 item.pending；不传时按 item.pending 判定 */
    pending?: boolean
}) {
    if (item.type === 'boolean') {
        return (
            <Kv
                label={configLabel(item, pending)}
                value={
                    <span className="row" style={{ gap: 10 }}>
                        <span className="tiny muted">{item.description}</span>
                        <FusionSwitch
                            checked={Boolean(item.value)}
                            disabled={item.readonly}
                            label={item.label}
                            onChange={next => onChange(item.key, next)}
                        />
                    </span>
                }
            />
        )
    }
    const numeric = isNumeric(item)
    return (
        <div>
            <Field
                id={`cfg-${item.key}`}
                label={configLabel(item, pending)}
                hint={item.description}
                type={item.secret ? 'password' : numeric ? 'number' : 'text'}
                min={item.min ?? undefined}
                max={item.max ?? undefined}
                disabled={item.readonly}
                value={displayValue(item)}
                placeholder={item.secret ? MASK_PLACEHOLDER : ''}
                className={item.secret || numeric ? 'mono' : ''}
                onChange={event => onChange(item.key, event.target.value)}
            />
        </div>
    )
}
