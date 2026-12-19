import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { createRenderHarness, withHarnessHooks } from '../../test/renderHarness'

/**
 * 仓位上限的落库口径：与后端 watch.validate() 同口径，非法值在保存期就拒，不夹取、不回落默认值。
 * 输入框空着、填了非数字、≤ 0 或 > 100，一个写请求都不发，提示里写明合法区间。
 */
const RENDER = createRenderHarness()

vi.mock('react', async (importOriginal) => withHarnessHooks(await importOriginal<typeof import('react')>(), RENDER))

const { default: Monitor } = await import('@/pages/fusion/Monitor')
const { default: Btn } = await import('@/components/ui/Btn')
const fusion = await import('@/services/fusionApi')
const {
    checkPositionSizePct,
    POSITION_SIZE_REQUIRED,
    POSITION_SIZE_OUT_OF_RANGE,
    POSITION_SIZE_NOT_DECIMAL,
    MIN_POSITION_SIZE_PCT,
    MAX_POSITION_SIZE_PCT,
} = await import('@/pages/fusion/monitorWatch')

const SETTINGS = {
    change_up: 3,
    change_down: 3,
    cross_up: null,
    cross_down: null,
    custom_price_1: null,
    custom_price_2: null,
    custom_price_3: null,
    volume_ratio: 1.5,
    turnover_rate: 2,
    combine: 'and',
    cooldown_minutes: 30,
    switches: {},
}

/**
 * 底座自选股派生出来的兜底标的：库里没有行，只能改条件，删不掉也停不了。
 * 仓位上限取 30 这种「既不是预填 20 也不是边界」的数，提交体一旦被改写立刻看得出来。
 */
const ROW = {
    symbol: '600519',
    entry_low: 1680.5,
    entry_high: 1720,
    take_profit: 1800,
    stop_loss: 1650,
    enabled: true,
    auto_execute: false,
    position_size_pct: 30,
    conditions: SETTINGS,
    condition_text: '涨跌幅 ≥ 3%',
    persisted: false,
}

const BODY = { events: [], watches: [ROW], auto_execute: false, count: 0 }

type El = { type: unknown; props: Record<string, unknown> }
type Call = { url: string; init?: RequestInit }

const isEl = (node: unknown): node is El =>
    typeof node === 'object' && node !== null && '$$typeof' in node && 'props' in node

function textOf(node: unknown): string {
    if (typeof node === 'string') return node
    if (typeof node === 'number') return String(node)
    if (Array.isArray(node)) return node.map(textOf).join('')
    return isEl(node) ? textOf(node.props.children) : ''
}

function walk(node: unknown, out: El[] = []): El[] {
    if (Array.isArray(node)) return node.reduce((acc, item) => walk(item, acc), out)
    if (!isEl(node)) return out
    Object.values(node.props).forEach(value => walk(value, out))
    out.push(node)
    return out
}

const nodes = () => walk(RENDER.tree())

const buttonLabeled = (label: string): El => {
    const found = nodes().filter(el => el.type === Btn && String(el.props['aria-label'] ?? '') === label)
    expect(found, `页面上找不到「${label}」按钮`).toHaveLength(1)
    return found[0]
}

const buttonTitled = (text: string): El => {
    const found = nodes().filter(el => el.type === Btn && textOf(el.props.children).trim() === text)
    expect(found, `页面上找不到「${text}」按钮`).toHaveLength(1)
    return found[0]
}

const customPriceField = (label: string): El => {
    const found = nodes().filter(el => el.type === 'input' && String(el.props['aria-label'] ?? '') === label)
    expect(found, `页面上找不到「${label}」输入框`).toHaveLength(1)
    return found[0]
}

/** 条件弹窗里的仓位上限输入框：整页只有它带 max={100}。 */
const positionField = (): El => {
    const found = nodes().filter(el => el.type === 'input' && el.props.type === 'number' && el.props.max === 100)
    expect(found, '条件弹窗里找不到仓位上限输入框').toHaveLength(1)
    return found[0]
}

const typeInto = (target: El, value: string) => {
    ;(target.props.onChange as (ev: { target: { value: string } }) => void)({ target: { value } })
    RENDER.round()
}

const click = (target: El) => {
    ;(target.props.onClick as () => void)()
    RENDER.round()
}

let calls: Call[] = []

async function settle() {
    for (let turn = 0; turn < 20; turn += 1) {
        await Promise.resolve()
        if (RENDER.dirty()) RENDER.round()
    }
}

async function mountLoaded() {
    RENDER.mount(Monitor as unknown as () => unknown)
    RENDER.round()
    await settle()
}

async function openConditions() {
    await mountLoaded()
    click(buttonTitled('条件'))
    await settle()
}

const postBodies = () =>
    calls
        .filter(call => call.init?.method === 'POST')
        .map(call => JSON.parse(String(call.init?.body)) as Record<string, unknown>)

/** 打开条件弹窗 → 把仓位上限改成 typed → 保存，返回这次保存真正发出去的请求体。 */
async function saveWithTyped(typed: string) {
    await openConditions()
    typeInto(positionField(), typed)
    click(buttonTitled('保存条件'))
    await settle()
    return postBodies()
}

/** 条件弹窗里那条提示：非法输入必须当场说清合法区间，而不是把值改成合法的再提交。 */
const positionNotice = (): string =>
    nodes()
        .filter(el => el.type === 'p' && el.props.role === 'alert')
        .map(el => textOf(el.props.children))
        .join('')

describe('盯盘条件弹窗 · 仓位上限的落库口径', () => {
    beforeEach(() => {
        vi.restoreAllMocks()
        calls = []
        vi.spyOn(fusion, 'callFusionApi').mockImplementation((async (url: string, init?: RequestInit) => {
            calls.push({ url, init })
            if (init?.method === 'POST') return { status: 'success' }
            return structuredClone(BODY)
        }) as never)
    })

    afterEach(() => {
        RENDER.reset()
        vi.restoreAllMocks()
    })

    it('清空输入框时表单存的是「未填」，不会当场变成 0', async () => {
        await openConditions()

        expect(positionField().props.value).toBe(ROW.position_size_pct)
        typeInto(positionField(), '')

        expect(positionField().props.value).toBe('')
        expect(postBodies()).toHaveLength(0)
    })

    it('清空仓位上限后保存：不写库，提示写明合法区间', async () => {
        const sent = await saveWithTyped('')

        expect(sent, '非法值不许替用户改成默认值再提交').toHaveLength(0)
        expect(positionNotice()).toContain(POSITION_SIZE_REQUIRED)
        expect(positionNotice()).toContain('不超过 100')
        expect(positionField().props['aria-invalid']).toBe(true)
    })

    /** 写法认识、只是数不在区间里：提示说区间。 */
    const OUT_OF_RANGE_TYPED: [string, string][] = [
        ['负数', '-5'],
        ['零', '0'],
        ['超过上限', '150'],
    ]

    for (const [name, typed] of OUT_OF_RANGE_TYPED) {
        it(`输入${name}「${typed}」→ 保存期直接拒绝，不发请求并提示区间`, async () => {
            const sent = await saveWithTyped(typed)

            expect(sent, `${name} 不许被悄悄改成合法值再提交`).toHaveLength(0)
            expect(positionNotice()).toContain(POSITION_SIZE_OUT_OF_RANGE)
            expect(positionNotice(), '数不在区间里，别改口成格式问题').not.toContain(POSITION_SIZE_NOT_DECIMAL)
            expect(positionField().props.value, '非法输入原样留在输入框里，不被改写成别的数').toBe(typed)
        })
    }

    /** 写法不认识：要报格式，不能拿「太大 / 太小」搪塞一个压根没解析出来的输入。 */
    const NOT_DECIMAL_TYPED: [string, string][] = [
        ['非数字', 'abc'],
        ['科学计数法', '1e3'],
        ['进制前缀', '0x14'],
        ['带正号', '+5'],
        ['无整数位的小数', '.5'],
    ]

    for (const [name, typed] of NOT_DECIMAL_TYPED) {
        it(`输入${name}「${typed}」→ 拒绝时提示格式（十进制数字），不是提示区间`, async () => {
            const sent = await saveWithTyped(typed)

            expect(sent, `${name} 不许被悄悄改成合法值再提交`).toHaveLength(0)
            expect(positionNotice()).toContain(POSITION_SIZE_NOT_DECIMAL)
            expect(positionNotice(), `${typed} 不是「太大 / 太小」，不该说成区间问题`).not.toContain(
                POSITION_SIZE_OUT_OF_RANGE,
            )
            expect(positionField().props['aria-invalid']).toBe(true)
            expect(positionField().props.value, '非法输入原样留在输入框里，不被改写成别的数').toBe(typed)
        })
    }

    it('原因码分桶：看不懂的写法归 not-decimal，认得懂但越界的归 out-of-range', () => {
        for (const typed of ['abc', '0x14', '1e1', '+5', '.5', '1_0']) {
            const verdict = checkPositionSizePct(typed)
            expect(verdict.ok, `${typed} 应被拒`).toBe(false)
            if (verdict.ok) continue
            expect(verdict.reason, `${typed} 是写法问题`).toBe('not-decimal')
            expect(verdict.message, `${typed} 的提示不该是区间那句`).toBe(POSITION_SIZE_NOT_DECIMAL)
            expect(verdict.message).not.toContain(POSITION_SIZE_OUT_OF_RANGE)
        }

        for (const typed of [0, '0', -3, '-3', 150, '150', 120]) {
            const verdict = checkPositionSizePct(typed)
            expect(verdict.ok, `${typed} 应被拒`).toBe(false)
            if (verdict.ok) continue
            expect(verdict.reason, `${typed} 是区间问题`).toBe('out-of-range')
            expect(verdict.message, `${typed} 的提示该是区间那句`).toBe(POSITION_SIZE_OUT_OF_RANGE)
            expect(verdict.message).not.toContain(POSITION_SIZE_NOT_DECIMAL)
        }

        const empty = checkPositionSizePct('')
        expect(empty.ok).toBe(false)
        if (!empty.ok) {
            expect(empty.reason).toBe('required')
            expect(empty.message).toBe(POSITION_SIZE_REQUIRED)
        }
    })

    const ACCEPTED: [string, string, number][] = [
        ['正常值', '35', 35],
        ['上限本身', '100', 100],
        ['合法小数', '0.5', 0.5],
    ]

    for (const [name, typed, expected] of ACCEPTED) {
        it(`输入${name}「${typed}」→ 请求体是 ${expected}`, async () => {
            const sent = await saveWithTyped(typed)

            expect(sent, '保存条件应当只发一次写请求').toHaveLength(1)
            expect(sent[0].position_size_pct).toBe(expected)
            expect(positionNotice()).toBe('')
        })
    }

    it('被拒之后改成合法值再保存：只发一次请求，带的是改后的数', async () => {
        await openConditions()
        typeInto(positionField(), '150')
        click(buttonTitled('保存条件'))
        await settle()
        expect(postBodies()).toHaveLength(0)
        expect(positionNotice()).not.toBe('')

        typeInto(positionField(), '35')
        expect(positionNotice(), '重新输入时提示立刻收起').toBe('')
        click(buttonTitled('保存条件'))
        await settle()

        const sent = postBodies()
        expect(sent).toHaveLength(1)
        expect(sent[0].position_size_pct).toBe(35)
    })

    it('被拒后关掉弹窗再打开另一行：上一轮那句提示不会跟着跑到新行上', async () => {
        await openConditions()
        typeInto(positionField(), '150')
        click(buttonTitled('保存条件'))
        await settle()
        expect(positionNotice()).not.toBe('')

        click(buttonTitled('关闭'))
        await settle()
        expect(nodes().filter(el => el.props.id === 'monitor-position-size-hint')).toHaveLength(0)

        click(buttonTitled('条件'))
        await settle()
        expect(positionField().props.value).toBe(ROW.position_size_pct)
        expect(positionNotice(), '重新打开时提示必须是空的').toBe('')
        expect(positionField().props['aria-invalid']).toBeUndefined()
    })

    it('点「恢复默认」把整行换回库里的值，提示同时撤掉', async () => {
        await openConditions()
        typeInto(positionField(), '150')
        click(buttonTitled('保存条件'))
        await settle()
        expect(positionNotice()).not.toBe('')

        click(buttonTitled('恢复默认'))
        await settle()

        expect(positionField().props.value).toBe(ROW.position_size_pct)
        expect(positionNotice()).toBe('')
    })

    it('提示只在真的有错时挂到输入框上：aria-invalid 与 aria-describedby 同时出现、同时撤掉', async () => {
        await openConditions()
        expect(positionField().props['aria-invalid']).toBeUndefined()
        expect(positionField().props['aria-describedby'], '没有提示时不许指向不存在的 id').toBeUndefined()

        typeInto(positionField(), '150')
        click(buttonTitled('保存条件'))
        await settle()

        expect(positionField().props['aria-invalid']).toBe(true)
        expect(positionField().props['aria-describedby']).toBe('monitor-position-size-hint')
        expect(nodes().filter(el => el.props.id === 'monitor-position-size-hint')).toHaveLength(1)
    })

    it('提示文案里不出现「0–100」：0 本身是被拒的', async () => {
        await saveWithTyped('150')

        expect(POSITION_SIZE_OUT_OF_RANGE).not.toContain('0–100')
        expect(POSITION_SIZE_OUT_OF_RANGE).toContain('大于 0')
        expect(positionNotice()).toBe(POSITION_SIZE_OUT_OF_RANGE)
        expect(checkPositionSizePct(0).ok, '0 必须被拒').toBe(false)
    })

    it('新增监控被拒后关掉再打开：上一轮那句提示不会跟着进来', async () => {
        await mountLoaded()
        click(buttonTitled('新增监控'))
        await settle()
        const draftFields = nodes().filter(el => el.type === 'input' && el.props.className === 'input w-40')
        typeInto(draftFields[0], '000001')
        typeInto(draftFields[5], '150')
        click(buttonTitled('保存'))
        await settle()
        expect(textOf(RENDER.tree())).toContain(POSITION_SIZE_OUT_OF_RANGE)

        click(buttonTitled('关闭'))
        await settle()
        click(buttonTitled('新增监控'))
        await settle()

        expect(textOf(RENDER.tree())).not.toContain(POSITION_SIZE_OUT_OF_RANGE)
    })

    it('输入框声明的 min/max 只是步进边界，保存期判据与后端拒绝集合逐值对齐', () => {
        return openConditions().then(() => {
            expect(positionField().props.min).toBe(MIN_POSITION_SIZE_PCT)
            expect(positionField().props.max).toBe(MAX_POSITION_SIZE_PCT)
            expect(positionField().props.step, 'step=any 才与「允许小数」的判据一致').toBe('any')

            const rejected = [0, -1, 120, Number.NaN, 1e9, '0x14', '1e1', '1_0', '.5', '+5']
            for (const value of rejected) expect(checkPositionSizePct(value).ok, `${value} 应被拒`).toBe(false)
            const accepted: (number | string)[] = [0.5, 1, 20, 100, '0.5', '35', '100']
            for (const value of accepted) expect(checkPositionSizePct(value).ok, `${value} 应通过`).toBe(true)
        })
    })

    it('新增监控的草稿里仓位上限填了非数字：拒绝保存，一个请求都不发', async () => {
        await mountLoaded()
        click(buttonTitled('新增监控'))
        await settle()

        const draftFields = nodes().filter(el => el.type === 'input' && el.props.className === 'input w-40')
        expect(draftFields, '新增监控弹窗应有 9 个输入框（6 项原字段 + 3 个自定义价格）').toHaveLength(9)
        typeInto(draftFields[0], '000001')
        typeInto(draftFields[5], 'abc')

        click(buttonTitled('保存'))
        await settle()

        expect(postBodies(), '非法值不许回落成默认 20 再提交').toHaveLength(0)
        expect(textOf(RENDER.tree())).toContain(POSITION_SIZE_NOT_DECIMAL)
        expect(textOf(RENDER.tree())).not.toContain(POSITION_SIZE_OUT_OF_RANGE)
    })

    it('新增监控的草稿里仓位上限填了 150：拒绝保存，不夹到 100', async () => {
        await mountLoaded()
        click(buttonTitled('新增监控'))
        await settle()

        const draftFields = nodes().filter(el => el.type === 'input' && el.props.className === 'input w-40')
        typeInto(draftFields[0], '000001')
        typeInto(draftFields[5], '150')

        click(buttonTitled('保存'))
        await settle()

        expect(postBodies(), '150 不许被夹成 100 再提交').toHaveLength(0)
        expect(textOf(RENDER.tree())).toContain(POSITION_SIZE_OUT_OF_RANGE)
    })

    it('新增监控的草稿里仓位上限填了 35：照填照发', async () => {
        await mountLoaded()
        click(buttonTitled('新增监控'))
        await settle()

        const draftFields = nodes().filter(el => el.type === 'input' && el.props.className === 'input w-40')
        typeInto(draftFields[0], '000001')
        typeInto(draftFields[5], '35')

        click(buttonTitled('保存'))
        await settle()

        const sent = postBodies()
        expect(sent).toHaveLength(1)
        expect(sent[0].position_size_pct).toBe(35)
    })

    describe('自定义价格三槽', () => {
        async function openDraftModal() {
            await mountLoaded()
            click(buttonTitled('新增监控'))
            await settle()
        }

        /** 新增监控弹窗里按渲染顺序取输入框：0 标的代码、5 仓位上限，6/7/8 是三个价格槽。 */
        const draftField = (index: number): El => {
            const found = nodes().filter(el => el.type === 'input' && el.props.className === 'input w-40')
            expect(found[index], `新增监控弹窗第 ${index} 个输入框不存在`).toBeDefined()
            return found[index]
        }

        it('新增监控弹窗在仓位上限之后渲染三个价格输入框，初始为空', async () => {
            await openDraftModal()

            for (const label of ['自定义价格1', '自定义价格2', '自定义价格3']) {
                expect(customPriceField(label).props.type).toBe('number')
                expect(customPriceField(label).props.value).toBe('')
            }
            const page = textOf(RENDER.tree())
            const size = page.indexOf('仓位上限（%）')
            const first = page.indexOf('自定义价格1')
            const last = page.indexOf('自定义价格3')
            expect(size, '弹窗里应有仓位上限标签').toBeGreaterThan(-1)
            expect(first, '三个价格槽应排在仓位上限之后').toBeGreaterThan(size)
            expect(last).toBeGreaterThan(first)
        })

        it('触发条件弹窗不再出现自定义价格三槽与说明', async () => {
            await openConditions()

            for (const label of ['自定义价格1', '自定义价格2', '自定义价格3']) {
                expect(
                    nodes().filter(el => el.type === 'input' && String(el.props['aria-label'] ?? '') === label),
                    `触发条件弹窗不该再有「${label}」输入框`,
                ).toHaveLength(0)
            }
            expect(textOf(RENDER.tree())).not.toContain('自定义价格（双向触及）')
        })

        it('空串按未填、0 按关闭、正数照填，三个值随请求写进 conditions', async () => {
            await openDraftModal()
            typeInto(draftField(0), '000001')
            typeInto(customPriceField('自定义价格1'), '10')
            typeInto(customPriceField('自定义价格2'), '0')
            typeInto(customPriceField('自定义价格3'), '')

            click(buttonTitled('保存'))
            await settle()

            const sent = postBodies()
            expect(sent, '保存应当只发一次写请求').toHaveLength(1)
            const conditions = sent[0].conditions as Record<string, unknown>
            expect(conditions.custom_price_1).toBe(10)
            expect(conditions.custom_price_2).toBe(0)
            expect(conditions.custom_price_3).toBeNull()
        })

        it('负数在提交期拒绝：不写库，只把那一个槽位判红', async () => {
            await openDraftModal()
            typeInto(draftField(0), '000001')
            typeInto(customPriceField('自定义价格2'), '-5')

            click(buttonTitled('保存'))
            await settle()

            expect(postBodies(), '负数不许被悄悄改成 0 再提交').toHaveLength(0)
            expect(positionNotice()).toContain('自定义价格2不能为负数')
            expect(customPriceField('自定义价格2').props['aria-invalid']).toBe(true)
            expect(customPriceField('自定义价格1').props['aria-invalid']).toBeUndefined()
        })

        it('非数字在提交期拒绝：不写库，提示格式问题', async () => {
            await openDraftModal()
            typeInto(draftField(0), '000001')
            typeInto(customPriceField('自定义价格1'), 'abc')

            click(buttonTitled('保存'))
            await settle()

            expect(postBodies(), '非数字不许被当成 0 再提交').toHaveLength(0)
            expect(positionNotice()).toContain('自定义价格1不是有效数字')
            expect(customPriceField('自定义价格1').props['aria-invalid']).toBe(true)
        })

        it('改成合法值再保存：提示收起，只发一次请求', async () => {
            await openDraftModal()
            typeInto(draftField(0), '000001')
            typeInto(customPriceField('自定义价格1'), '-1')
            click(buttonTitled('保存'))
            await settle()
            expect(postBodies()).toHaveLength(0)

            typeInto(customPriceField('自定义价格1'), '12.5')
            expect(positionNotice(), '重新输入时提示立刻收起').toBe('')
            click(buttonTitled('保存'))
            await settle()

            const sent = postBodies()
            expect(sent).toHaveLength(1)
            expect((sent[0].conditions as Record<string, unknown>).custom_price_1).toBe(12.5)
        })
    })
})
