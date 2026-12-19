import { readFileSync } from 'node:fs'

import { describe, expect, it, vi } from 'vitest'
import { renderToStaticMarkup } from 'react-dom/server'
import { createRenderHarness, withHarnessHooks } from '../../test/renderHarness'

import type { WalletCard } from '@/services/billingApi'

/**
 * 页面级用例要把钱包页真的挂起来跑：前端测试环境没有 jsdom，hooks 交给受控脚手架，
 * 接口用一张可改的假数据（刷新一次就能让「已绑卡」出现/消失）。
 */
const RENDER = createRenderHarness()
vi.mock('react', async (importOriginal) => withHarnessHooks(await importOriginal<typeof import('react')>(), RENDER))

const apiState = vi.hoisted(() => ({ cards: [] as unknown[], fail: false }))

// 页面模块要在脚手架与接口桩就位之后再加载，否则 react 的桩会在 RENDER 初始化前被取用。
const {
    BoundCardField,
    HEAD_HEIGHT,
    RECENT_ROWS,
    ROW_HEIGHT,
    ROW_WINDOW_MAX_HEIGHT,
    WindowTable,
    pickedCardId,
} = await import('@/pages/fusion/Wallet')
const { default: Field } = await import('@/components/ui/Field')

vi.mock('@/services/billingApi', () => ({
    billingApi: {
        wallet: () => (apiState.fail ? Promise.reject(new Error('钱包接口读取失败')) : Promise.resolve({
            balance_cents: 0,
            frozen_cents: 0,
            total_cents: 0,
            updated_at: null,
            limits: { min_cents: 10000, max_cents: 500000, large_threshold_cents: 50000 },
            cards: apiState.cards,
            realname: { status: 'approved', status_label: '已通过' },
        })),
        ledger: () => Promise.resolve({ items: [], total: 0, page: 1, page_size: 20, pages: 0 }),
        withdrawals: () => Promise.resolve({ items: [], total: 0, page: 1, page_size: 20, pages: 0 }),
        withdraw: () => Promise.resolve({ ok: true, message: '提现申请已提交', withdraw: {} }),
    },
}))

const PAGE = readFileSync(new URL('../../../src/pages/fusion/Wallet.tsx', import.meta.url), 'utf8')

/** 接口回来的那张卡：只有尾号与脱敏户名，不含任何密文列。 */
function cardOf(overrides: Partial<WalletCard> = {}): WalletCard {
    return {
        id: 'CARD-1',
        card_tail: '1111',
        card_display: '**** 1111',
        holder_masked: '张*',
        bank_name: '招商银行',
        created_at: '2026-11-01T02:00:00+00:00',
        ...overrides,
    }
}

describe('钱包 · 银行卡回填与脱敏', () => {
    it('已绑卡时回填这张卡，删掉回填值后回到二次绑定', () => {
        expect(pickedCardId([cardOf()], null)).toBe('CARD-1')
        expect(pickedCardId([cardOf()], '')).toBe('')
        expect(pickedCardId([], null)).toBe('')
        expect(pickedCardId([cardOf(), cardOf({ id: 'CARD-2' })], 'CARD-2')).toBe('CARD-2')
    })

    it('选的卡已不在列表里（刷新后旧 id 消失）：退回未选择，有卡就默认第一张', () => {
        // 提交后 load() 重取、别处换卡覆盖同一行：旧 id 在列表里查不到，不能原样返回
        expect(pickedCardId([cardOf({ id: 'CARD-NEW' })], 'CARD-9')).toBe('CARD-NEW')
        expect(pickedCardId([], 'CARD-9')).toBe('')
    })

    it('删掉回填值是「未选择」的意思，不会被列表刷新拉回第一张', () => {
        expect(pickedCardId([cardOf()], '')).toBe('')
    })

    it('回填两个只读框：脱敏户名 + 脱敏卡号，不出现完整卡号', () => {
        const html = renderToStaticMarkup(<BoundCardField card={cardOf()} />)

        expect(html).toContain('持卡人姓名')
        expect(html).toContain('银行卡号')
        expect(html).toContain('张*')
        expect(html).toContain('**** 1111')
        expect(html).toContain('readonly')
        expect(html).not.toContain('6222')
    })

    it('没有回填值时整块不渲染，表单回到填写新卡', () => {
        expect(renderToStaticMarkup(<BoundCardField card={undefined} />)).toBe('')
    })

    it('页面只读脱敏字段，密文列名一个字都不出现', () => {
        expect(PAGE).toContain('pickedCardId(cards, cardChoice)')
        expect(PAGE).toContain('onClick={clearBackfill}')
        expect(PAGE).toContain('payload.card_id = cardId')
        expect(PAGE).toContain('payload.card = { holder_name: holder.trim(), card_no: cardNo.trim() }')
        expect(PAGE).not.toContain('card.card_no')
        expect(PAGE).not.toContain('card.holder_name')
        expect(PAGE).not.toContain('holder_name_enc')
        expect(PAGE).not.toContain('card_no_enc')
    })

    it('页面不再有「已绑定银行卡」表，脱敏值只在两个只读框里出现', () => {
        expect(PAGE).not.toContain('已绑定银行卡')
        expect(PAGE).toContain('{card.holder_masked}')
        expect(PAGE).toContain('{card.card_display}')
        expect(PAGE).not.toContain('card.card_tail}')
        expect(PAGE).toContain('一人一张')
    })
})

describe('钱包 · 提现记录与流水按 5 行开窗，多出来的滚', () => {
    const rows = (count: number) => Array.from({ length: count }, (_, index) => ({ id: `ROW-${index}` }))

    function renderWindow(count: number): string {
        return renderToStaticMarkup(
            <WindowTable
                items={rows(count)}
                rowKey={(row) => row.id}
                head={<th>金额（元）</th>}
                row={(row) => (
                    <tr>
                        <td>{row.id}</td>
                    </tr>
                )}
            />,
        )
    }

    it('7 条记录全部进 DOM（7 行），容器只开 5 行高的窗口并带纵向滚动', () => {
        const html = renderWindow(7)

        expect(html.match(/<tr/g)).toHaveLength(8) // 1 行表头 + 7 行数据
        expect(html).toContain('ROW-0')
        expect(html).toContain('ROW-6')
        expect(html).not.toContain('ROW-7')
        expect(html).toContain('data-row-window="scroll"')
        expect(html).toContain('data-row-window-rows="7"')
        expect(html).toContain(`max-height:${ROW_WINDOW_MAX_HEIGHT}px`)
        expect(html).toContain('overflow-y:auto')
    })

    it('4 条记录 4 行全渲染，且不出滚动条', () => {
        const html = renderWindow(4)

        expect(html.match(/<tr/g)).toHaveLength(5)
        expect(html).toContain('ROW-3')
        expect(html).toContain('data-row-window="fit"')
        expect(html).toContain('overflow-y:visible')
        expect(html).not.toContain('overflow-y:auto')
    })

    it('正好 5 条不算超限，5 行全渲染且不出滚动条', () => {
        const html = renderWindow(5)

        expect(html.match(/<tr/g)).toHaveLength(6)
        expect(html).toContain('data-row-window="fit"')
        expect(html).toContain('ROW-4')
    })

    it('窗口高度＝表头 + 5 行，且是实测行高算出来的，不是拍脑袋的常数', () => {
        expect(RECENT_ROWS).toBe(5)
        expect(ROW_WINDOW_MAX_HEIGHT).toBe(HEAD_HEIGHT + ROW_HEIGHT * RECENT_ROWS)
        expect((ROW_WINDOW_MAX_HEIGHT - HEAD_HEIGHT) / ROW_HEIGHT).toBe(5)
        expect(PAGE).toContain('ROW_WINDOW_MAX_HEIGHT = HEAD_HEIGHT + ROW_HEIGHT * RECENT_ROWS')
        expect(PAGE).not.toContain('items.slice(0, RECENT_ROWS)')
    })

    it('提现记录与钱包流水都走这个窗口，不再整表铺开', () => {
        expect(PAGE).toContain('items={withdrawals.items}')
        expect(PAGE).toContain('items={ledger.items}')
        expect(PAGE).not.toContain('withdrawals.items.map')
        expect(PAGE).not.toContain('ledger.items.map')
        expect(PAGE).toContain('overflowY: scroll ? \'auto\' : \'visible\'')
    })
})

type El = { type: unknown; props: Record<string, unknown> }

const isEl = (value: unknown): value is El =>
    typeof value === 'object' && value !== null && '$$typeof' in value && 'props' in value

function collect(node: unknown, out: El[] = []): El[] {
    if (Array.isArray(node)) {
        node.forEach((item) => collect(item, out))
        return out
    }
    if (!isEl(node)) return out
    out.push(node)
    Object.values(node.props).forEach((value) => collect(value, out))
    return out
}

async function settle() {
    for (let turn = 0; turn < 20; turn += 1) {
        await Promise.resolve()
        if (RENDER.dirty()) RENDER.round()
    }
}

describe('钱包 · 清空回填后不残留旧输入', () => {
    it('填过值 → 有卡回填 → 点「换卡」→ 两个输入框为空', async () => {
        const { default: WalletPage } = await import('@/pages/fusion/Wallet')
        const { default: Field } = await import('@/components/ui/Field')
        const { default: UserPageHead } = await import('@/components/fusion/UserPageHead')

        apiState.cards = []
        RENDER.reset()
        RENDER.mount(WalletPage as unknown as () => unknown)
        RENDER.round()
        await settle()

        const nodes = () => collect(RENDER.tree())
        const fieldOf = (label: string): El => {
            const found = nodes().filter((el) => el.type === Field && el.props.label === label)
            expect(found, `表单里找不到「${label}」`).toHaveLength(1)
            return found[0]
        }
        const type = (label: string, value: string) => {
            const handler = fieldOf(label).props.onChange as (event: { target: { value: string } }) => void
            handler({ target: { value } })
            RENDER.round()
        }

        // ① 还没有卡：在新卡分支里填两个值
        type('持卡人姓名', '张三')
        type('银行卡号', '6222020000001111')
        expect(fieldOf('持卡人姓名').props.value).toBe('张三')
        expect(fieldOf('银行卡号').props.value).toBe('6222020000001111')

        // ② 别处绑了卡，刷新一次页面：表单换成回填那张卡
        apiState.cards = [cardOf()]
        const head = nodes().filter((el) => el.type === UserPageHead)
        expect(head).toHaveLength(1)
        ;(head[0].props.onRefresh as () => void)()
        await settle()
        expect(nodes().filter((el) => el.type === BoundCardField)).toHaveLength(1)

        // ③ 点「换卡」回到新卡分支，输入框必须是空的，不是上次的残留
        const reroll = nodes().find((el) => el.props['aria-label'] === '删除已回填的银行卡')
        expect(reroll, '找不到「换卡」入口').toBeDefined()
        ;(reroll!.props.onClick as () => void)()
        RENDER.round()

        expect(fieldOf('持卡人姓名').props.value).toBe('')
        expect(fieldOf('银行卡号').props.value).toBe('')
    })
})

describe('钱包 · 加载中不出新卡表单，数据回来才定形态', () => {
    /** 页面上所有表单标签：新卡分支会多出户名与卡号两个框，用标签名认分支最直接。 */
    const formLabels = () => collect(RENDER.tree())
        .filter((el) => el.type === Field)
        .map((el) => el.props.label)

    it('首帧 wallet 还没到（服务端其实有卡）：银行卡区域是加载态，DOM 里没有户名 / 卡号输入框', async () => {
        const { default: WalletPage } = await import('@/pages/fusion/Wallet')
        const { default: EmptyState } = await import('@/components/ui/EmptyState')
        const { default: Card } = await import('@/components/ui/Card')

        apiState.cards = [cardOf()]
        RENDER.reset()
        RENDER.mount(WalletPage as unknown as () => unknown)
        // 只走一轮渲染：首帧的 wallet 还是 null，load() 的 Promise 尚未回来
        RENDER.round()

        const labels = formLabels()
        expect(labels).not.toContain('持卡人姓名')
        expect(labels).not.toContain('银行卡号')
        expect(labels).toContain('提现金额（元）') // 只有银行卡区域在等数据

        const form = collect(RENDER.tree()).filter((el) => el.type === Card && el.props.title === '申请提现')
        expect(form, '找不到「申请提现」卡片').toHaveLength(1)
        const states = collect(form[0].props.children)
            .filter((el) => el.type === EmptyState)
            .map((el) => el.props.state)
        expect(states).toContain('loading')
        expect(states).not.toContain('empty')
        // 占位格带「收款银行卡」标题：与 BoundCardField 换进换出时格子高度与对齐都不跳
        const cellLabels = collect(form[0].props.children)
            .filter((el) => el.type === 'span' && el.props.className === 'field-label')
            .map((el) => el.props.children)
        expect(cellLabels).toEqual(['收款银行卡'])
    })

    it('数据回来且带卡：两框回填脱敏值且只读，新卡输入框退场', async () => {
        const { default: WalletPage } = await import('@/pages/fusion/Wallet')

        apiState.cards = [cardOf()]
        RENDER.reset()
        RENDER.mount(WalletPage as unknown as () => unknown)
        RENDER.round()
        await settle()

        const bound = collect(RENDER.tree()).filter((el) => el.type === BoundCardField)
        expect(bound).toHaveLength(1)
        expect(bound[0].props.card).toMatchObject({ id: 'CARD-1' })
        // 回填块渲染成两个真输入框：脱敏值写进 value，readOnly 让用户改不了
        const html = renderToStaticMarkup(bound[0] as unknown as Parameters<typeof renderToStaticMarkup>[0])
        expect(html).toContain('持卡人姓名')
        expect(html).toContain('银行卡号')
        expect(html).toContain('**** 1111')
        expect(html).toContain('张*')
        expect(html).toContain('readonly')
        expect(html).not.toContain('6222')

        // 页面直接渲染的 Field 只剩金额：可编辑的「新卡」两个框已经退场（回填框在 BoundCardField 内部）
        expect(formLabels()).toEqual(['提现金额（元）'])
    })

    it('用户点「换卡」后（选中值为空串）才渲染可编辑的新卡输入框', async () => {
        const { default: WalletPage } = await import('@/pages/fusion/Wallet')

        apiState.cards = [cardOf()]
        RENDER.reset()
        RENDER.mount(WalletPage as unknown as () => unknown)
        RENDER.round()
        await settle()

        const bound = collect(RENDER.tree()).filter((el) => el.type === BoundCardField)
        expect(bound).toHaveLength(1)
        const reroll = collect(RENDER.tree()).find((el) => el.props['aria-label'] === '删除已回填的银行卡')
        expect(reroll, '找不到「换卡」入口').toBeDefined()
        ;(reroll!.props.onClick as () => void)()
        RENDER.round()

        const nodes = collect(RENDER.tree())
        expect(nodes.filter((el) => el.type === BoundCardField)).toHaveLength(0)
        expect(formLabels()).toEqual(['提现金额（元）', '持卡人姓名', '银行卡号'])
    })

    it('数据回来且没有卡：加载态收起，回到填写新卡', async () => {
        const { default: WalletPage } = await import('@/pages/fusion/Wallet')

        apiState.cards = []
        RENDER.reset()
        RENDER.mount(WalletPage as unknown as () => unknown)
        RENDER.round()
        await settle()

        expect(formLabels()).toEqual(['提现金额（元）', '持卡人姓名', '银行卡号'])
        expect(collect(RENDER.tree()).filter((el) => el.type === BoundCardField)).toHaveLength(0)
    })

    it('读取失败时不再挂着「加载中」：银行卡格子报失败态，也照旧不渲染新卡输入框', async () => {
        const { default: WalletPage } = await import('@/pages/fusion/Wallet')
        const { default: EmptyState } = await import('@/components/ui/EmptyState')
        const { default: Card } = await import('@/components/ui/Card')

        apiState.fail = true
        apiState.cards = [cardOf()]
        RENDER.reset()
        RENDER.mount(WalletPage as unknown as () => unknown)
        RENDER.round()
        await settle()

        const form = collect(RENDER.tree()).filter((el) => el.type === Card && el.props.title === '申请提现')
        expect(form, '找不到「申请提现」卡片').toHaveLength(1)
        const states = collect(form[0].props.children)
            .filter((el) => el.type === EmptyState)
            .map((el) => el.props.state)
        expect(states).toEqual(['error'])
        // 文案不点名单一路请求：error 是 wallet / ledger / withdrawals 共用的，只可能是哪一路挂了分不出来
        const titles = collect(form[0].props.children)
            .filter((el) => el.type === EmptyState)
            .map((el) => el.props.title)
        expect(titles).toEqual(['数据读取失败'])
        expect(formLabels()).toEqual(['提现金额（元）'])

        apiState.fail = false
        apiState.cards = []
    })
})
