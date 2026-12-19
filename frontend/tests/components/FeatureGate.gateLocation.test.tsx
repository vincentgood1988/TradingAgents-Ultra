import { describe, expect, it, vi } from 'vitest'
import { renderToStaticMarkup } from 'react-dom/server'

// 功能门禁读的是开关 hook：用受控桩造出「运营层开、用户层关」与「键缺失」两种态。
type Row = { key: string; operator_enabled: boolean; user_enabled: boolean; effective: boolean }
const prefs = vi.hoisted(() => ({ rows: null as Row[] | null }))

vi.mock('@/hooks/useFusionPrefs', () => {
    const find = (key: string) => (prefs.rows ?? []).find(row => row.key === key) ?? null
    return {
        useFusionPrefs: () => ({
            rows: prefs.rows,
            loading: false,
            error: '',
            rowOf: find,
            operatorOn: (key: string) => find(key)?.operator_enabled === true,
            effectiveOn: (key: string) => find(key)?.effective === true,
            reload: async () => {},
            setEnabled: async () => {
                throw new Error('用例不写开关')
            },
        }),
    }
})

import FeatureGate from '@/components/FeatureGate'
import EmptyState from '@/components/ui/EmptyState'
import { FUSION_PREF_KEYS } from '@/services/fusionPrefs'

function row(key: string, operatorEnabled: boolean, userEnabled: boolean): Row {
    return { key, operator_enabled: operatorEnabled, user_enabled: userEnabled, effective: operatorEnabled && userEnabled }
}

const FEATURE_KEYS = [
    FUSION_PREF_KEYS.picker,
    FUSION_PREF_KEYS.longhubang,
    FUSION_PREF_KEYS.sector,
    FUSION_PREF_KEYS.macro,
    FUSION_PREF_KEYS.newsflow,
    FUSION_PREF_KEYS.monitor,
    FUSION_PREF_KEYS.batch,
]

const GATE_KEYS = [FUSION_PREF_KEYS.trading, FUSION_PREF_KEYS.autoExecute]

function renderGate(switchKey: string): string {
    return renderToStaticMarkup(
        <FeatureGate switchKey={switchKey}>
            <div data-testid="gate-body">业务正文</div>
        </FeatureGate>,
    )
}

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

/** 取第 5 分支（本账号已关闭）正文：从组件树里读传进 EmptyState 的 description，不猜 HTML 片段。 */
function closedBody(switchKey: string): string {
    prefs.rows = [row(switchKey, true, false)]
    const tree = FeatureGate({ switchKey, children: null }) as unknown
    const empty = collect(tree).find(el => el.type === EmptyState)
    expect(empty, '找不到关闭分支的 EmptyState').toBeTruthy()
    return String(empty?.props.description ?? '')
}

describe('功能门禁：开关所在位置按对照表取值', () => {
    it('实盘交易与自动执行指向「实盘交易 › 闸门」弹窗', () => {
        GATE_KEYS.forEach(key => {
            prefs.rows = [row(key, true, false)]
            const html = renderGate(key)
            expect(html).toContain('实盘交易 › 闸门')
            expect(html).not.toContain('设置 › 功能开关')
        })
    })

    it('其余七个功能仍指向「设置 › 功能开关」', () => {
        FEATURE_KEYS.forEach(key => {
            prefs.rows = [row(key, true, false)]
            const html = renderGate(key)
            expect(html).toContain('设置 › 功能开关')
            expect(html).not.toContain('实盘交易 › 闸门')
        })
    })

    it('实盘交易被关闭时，正文直接给闸门弹窗这个出口', () => {
        expect(closedBody(FUSION_PREF_KEYS.trading)).toBe('需要时在「实盘交易 › 闸门」里重新打开。')
    })
})

describe('功能门禁：文案不再自相矛盾、不再重复标题', () => {
    it('键缺失分支不再出现「没有这一项」却让用户「去那里确认」', () => {
        prefs.rows = [row(FUSION_PREF_KEYS.picker, true, true)]
        const html = renderGate(FUSION_PREF_KEYS.batch)
        expect(html).toContain('该功能不可用')
        expect(html).not.toContain('去那里确认')
        expect(html).not.toContain('请稍后在')
        expect(html).toContain('重试')
    })

    it('关闭分支的正文不重复标题，只给出口', () => {
        FEATURE_KEYS.concat(GATE_KEYS).forEach(key => {
            const body = closedBody(key)
            expect(body).not.toContain('你已在本账号关闭该功能')
            expect(body).not.toContain('本账号关掉')
            expect(body).toMatch(/^需要时在「.+」里重新打开。$/)
        })
    })
})
