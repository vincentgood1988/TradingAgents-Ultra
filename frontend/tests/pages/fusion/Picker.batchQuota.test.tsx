import { readFileSync } from 'node:fs'

import { describe, expect, it, vi } from 'vitest'
import { renderToStaticMarkup } from 'react-dom/server'

// 功能门禁读的是开关 hook：用受控桩把「偏好读完、行集合里有没有这个键」这两种态造出来。
// 本文件其余用例只读源码字符串，不受这个 mock 影响。
type Row = { key: string; operator_enabled: boolean; user_enabled: boolean; effective: boolean }
const prefs = vi.hoisted(() => ({ rows: null as Row[] | null, reloads: 0 }))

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
            reload: async () => {
                prefs.reloads += 1
            },
            setEnabled: async () => {
                throw new Error('用例不写开关')
            },
        }),
    }
})

import FeatureGate from '@/components/FeatureGate'
import EmptyState from '@/components/ui/EmptyState'

const PICKER_SOURCE = readFileSync(new URL('../../../src/pages/fusion/Picker.tsx', import.meta.url), 'utf8')

/** 免费期配额超限（429）时后端给的原文：前端只负责把它上屏，不改一个字。 */
const QUOTA_TEXT = '今日分析次数已用完（5/5），明日 00:00 重置；配置自己的模型 Key 可解除限制'

const POOL_CARD_AT = PICKER_SOURCE.indexOf('title="候选池"')
const PICKER_CARD_AT = PICKER_SOURCE.indexOf('title="选股条件"')

describe('选股中心批量分析的失败提示', () => {
    it('批量分析的提示有自己的状态，不再借用「开始选股」那条提示', () => {
        expect(PICKER_SOURCE).toContain('const [batchMessage, setBatchMessage] = useState(\'\')')
        // 提交失败与「没勾选标的」都写在批量分析自己的提示里
        expect(PICKER_SOURCE).toContain("setBatchMessage('先勾选候选标的再发起批量分析')")
        expect(PICKER_SOURCE).toContain("setBatchMessage(error instanceof Error ? error.message : '批量分析提交失败')")
        expect(PICKER_SOURCE).not.toContain("setMessage(error instanceof Error ? error.message : '批量分析提交失败')")
    })

    it('提示渲染在候选池那张卡里，不在上方的选股条件卡片', () => {
        const rendered = PICKER_SOURCE.indexOf('{batchMessage && <p className="tiny muted mt-8">{batchMessage}</p>}')
        expect(rendered).toBeGreaterThan(0)
        expect(PICKER_CARD_AT).toBeGreaterThan(-1)
        expect(POOL_CARD_AT).toBeGreaterThan(PICKER_CARD_AT)
        expect(rendered).toBeGreaterThan(POOL_CARD_AT)
    })

    it('超限原文由后端下发，前端不另写一份文案', () => {
        expect(PICKER_SOURCE).not.toContain('今日分析次数已用完')
        expect(PICKER_SOURCE).not.toContain('今日选股次数已用完')
        // 前端只上屏 error.message：文案真源在 api/fusion 的配额闸
        expect(QUOTA_TEXT).toContain('配置自己的模型 Key 可解除限制')
    })

    it('换选即清掉上一条批量分析提示，勾选只有一个写入口', () => {
        // 提示过期只有一种来源：勾选变了，而提示还在说上一轮的事
        expect(PICKER_SOURCE).toContain('const applySelection = useCallback')
        expect(PICKER_SOURCE).toContain("setBatchMessage('')")
        // setSelected 只剩声明与 applySelection 里那一次调用，调用点不许绕过它换选
        const writes = PICKER_SOURCE.match(/setSelected\(/g) ?? []
        expect(writes).toHaveLength(1)
    })

    it('每次提交先清掉上一条提示，重试成功后不会留着旧的失败文案', () => {
        const batch = PICKER_SOURCE.slice(
            PICKER_SOURCE.indexOf('const runBatch'),
            PICKER_SOURCE.indexOf('const exportCsv'),
        )
        const cleared = batch.indexOf("setBatchMessage('')")
        expect(cleared).toBeGreaterThan(-1)
        // 清提示必须在发请求之前：重试那一轮一开始就清，成功路径不会留下上一轮的 429 文案
        expect(cleared).toBeLessThan(batch.indexOf('callFusionApi'))
    })
})

function row(key: string, operatorEnabled: boolean, userEnabled: boolean): Row {
    return { key, operator_enabled: operatorEnabled, user_enabled: userEnabled, effective: operatorEnabled && userEnabled }
}

type El = { type: unknown; props: Record<string, unknown> }

const isEl = (value: unknown): value is El =>
    typeof value === 'object' && value !== null && '$$typeof' in value && 'props' in value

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

function renderGate(switchKey: string): string {
    return renderToStaticMarkup(
        <FeatureGate switchKey={switchKey}>
            <div data-testid="gate-body">批量分析正文</div>
        </FeatureGate>,
    )
}

/**
 * 功能门禁的第三种落法：偏好读完了、没有报错，但行集合里没有请求的那个键
 * （后端键集合变短 / 新键还没上线 / 返回空集合）。以前这一态会掉进「运营端未开启」，
 * 等于替运营端背了一个它没做的事；现在只许给中性的「该功能不可用」，且不许留白。
 */
describe('功能门禁：偏好读完但键缺失', () => {
    it('键在且生效：照常渲染业务内容', () => {
        prefs.rows = [row('FUSION_ENABLE_BATCH', true, true)]
        const html = renderGate('FUSION_ENABLE_BATCH')
        expect(html).toContain('批量分析正文')
        expect(html).not.toContain('该功能不可用')
    })

    it('运营层为假仍是「运营端未开启该功能」，与键缺失不是一回事', () => {
        prefs.rows = [row('FUSION_ENABLE_BATCH', false, true)]
        const html = renderGate('FUSION_ENABLE_BATCH')
        expect(html).toContain('运营端未开启该功能')
        expect(html).not.toContain('该功能不可用')
        expect(html).not.toContain('批量分析正文')
    })

    it('用户层为假仍是「你已在本账号关闭该功能」', () => {
        prefs.rows = [row('FUSION_ENABLE_BATCH', true, false)]
        const html = renderGate('FUSION_ENABLE_BATCH')
        expect(html).toContain('你已在本账号关闭该功能')
        expect(html).not.toContain('该功能不可用')
    })

    it('键缺失：落中性的「该功能不可用」，不套用任何一方的归属', () => {
        // 集合里只有别的键：请求的那一个没回来
        prefs.rows = [row('FUSION_ENABLE_PICKER', true, true)]
        const html = renderGate('FUSION_ENABLE_BATCH')
        expect(html).toContain('该功能不可用')
        expect(html).not.toContain('运营端未开启')
        expect(html).not.toContain('你已在本账号关闭')
        expect(html).not.toContain('批量分析正文')
    })

    it('键缺失这一支给一个可点的重试：与错误分支同源，点一下重新拉一次偏好', async () => {
        prefs.rows = [row('FUSION_ENABLE_PICKER', true, true)]
        prefs.reloads = 0
        // 卡片上真的有一个按钮（静态渲染里就在），不是一句「去设置里看看」的空话
        expect(renderGate('FUSION_ENABLE_BATCH')).toContain('重试')

        const tree = FeatureGate({ switchKey: 'FUSION_ENABLE_BATCH' }) as unknown
        const retry = collect(tree).find(el => el.type === EmptyState && el.props.actionLabel === '重试')
        expect(retry, '缺键卡片里找不到重试按钮').toBeTruthy()
        ;(retry?.props.onAction as () => void)()
        await Promise.resolve()
        expect(prefs.reloads).toBe(1)
    })

    it('后端返回空集合同样落中性兜底，不是空白一块', () => {
        prefs.rows = []
        const html = renderGate('FUSION_ENABLE_BATCH')
        expect(html.trim()).not.toBe('')
        expect(html).toContain('该功能不可用')
        expect(html).not.toContain('运营端未开启')
        expect(html).not.toContain('你已在本账号关闭')
    })
})
