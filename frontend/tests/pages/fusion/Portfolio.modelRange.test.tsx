import { readFileSync } from 'node:fs'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { renderToStaticMarkup } from 'react-dom/server'
import { MemoryRouter } from 'react-router-dom'

import Portfolio, {
    ModelRangeCompare,
    applyModelRange,
    asNumber,
    hasAnyModelRange,
    hasModelRange,
    holdingSymbols,
    loadModelRange,
    mergeModelRange,
    shouldFetchRound,
    show,
    symbolsSignature,
} from '@/pages/fusion/Portfolio'
import { api } from '@/services/api'
import { navItems } from '@/components/sidebarNav'
import type { TrackingBoardItem } from '@/types'

function render(ui: JSX.Element): string {
    return renderToStaticMarkup(<MemoryRouter initialEntries={['/portfolio-jobs']}>{ui}</MemoryRouter>)
}

/** 一只标的的看板条目：默认现价 1500 落在模型区间 1400~1600 之内。 */
function boardItem(overrides: Partial<TrackingBoardItem> = {}): TrackingBoardItem {
    return {
        symbol: '600519',
        name: '贵州茅台',
        live_price: 1500,
        day_low: 1480,
        day_high: 1520,
        analysis: {
            report_id: 'report-1',
            trade_date: '2026-10-30',
            is_previous_trade_day: false,
            low_price: 1400,
            high_price: 1600,
        },
        ...overrides,
    }
}

describe('持仓跟踪页的模型区间对照', () => {
    it('1. 没有持仓也没有区间时，整张模型区间卡连标题一起不渲染', () => {
        const html = render(<Portfolio />)
        // 没有标的可对照：卡片连标题一起收掉，不给空表也不给一句「暂无数据」
        expect(html).not.toContain('模型区间对照')
        expect(html).toContain('还没有导入持仓')
        expect(html).not.toContain('<table')
        // 该名称已从产品中移除，不得再出现在页面里
        expect(html).not.toContain('跟踪看板')
    })

    it('2. 模型高低与当日高低按原值显示，并标注区间来源', () => {
        const html = render(<ModelRangeCompare items={[boardItem()]} />)
        expect(html).toContain('贵州茅台')
        expect(html).toContain('600519')
        expect(html).toContain('1480.00')
        expect(html).toContain('1520.00')
        expect(html).toContain('1400.00')
        expect(html).toContain('1600.00')
        expect(html).toContain('最近报告高低位 · 2026-10-30')
        expect(html).toContain('/reports?report=report-1')
        expect(html).toContain('查看报告')
    })

    it('2b. 上一交易日的报告标注为昨日报告高低位', () => {
        const item = boardItem()
        item.analysis = { ...item.analysis!, is_previous_trade_day: true }
        const html = render(<ModelRangeCompare items={[item]} />)
        expect(html).toContain('昨日报告高低位')
        expect(html).not.toContain('最近报告高低位')
    })

    it('3. 现价低于模型低位出 danger 预警', () => {
        const html = render(<ModelRangeCompare items={[boardItem({ live_price: 1300 })]} />)
        expect(html).toContain('预警：已跌破模型低位')
        expect(html).toContain('badge-rose')
        expect(html).not.toContain('预警：已突破模型高位')
    })

    it('4. 现价高于模型高位出 warning 预警', () => {
        const html = render(<ModelRangeCompare items={[boardItem({ live_price: 1700 })]} />)
        expect(html).toContain('预警：已突破模型高位')
        expect(html).toContain('badge-amber')
        expect(html).not.toContain('预警：已跌破模型低位')
    })

    it('5. 现价落在区间内不出任何预警', () => {
        const html = render(<ModelRangeCompare items={[boardItem({ live_price: 1500 })]} />)
        expect(html).not.toContain('已跌破模型低位')
        expect(html).not.toContain('已突破模型高位')
        expect(html).toContain('在区间内')
    })

    it('5b. 现价为空或非有限数时不预警', () => {
        for (const live of [null, Number.NaN, undefined]) {
            const html = render(<ModelRangeCompare items={[boardItem({ live_price: live as number | null })]} />)
            expect(html).not.toContain('已跌破模型低位')
            expect(html).not.toContain('已突破模型高位')
        }
    })

    it('6. 没有条目时整卡不渲染：不给空表，也不留一句「暂无数据」', () => {
        const html = render(<ModelRangeCompare items={[]} />)
        expect(html).toBe('')
        expect(html).not.toContain('<table')
        expect(html).not.toContain('<tbody')
        expect(html).not.toContain('在区间内')
        expect(html).not.toContain('跟踪看板')
    })

    it('6b. 只有一侧有区间时照旧展示，缺的那一侧写 --', () => {
        const item = boardItem()
        item.analysis = { ...item.analysis!, high_price: null }
        const html = render(<ModelRangeCompare items={[item]} />)
        expect(html).toContain('600519')
        expect(html).toMatch(/1400\.00[^<]*~[^<]*--/)
        expect(html).not.toContain('暂无模型区间')
    })

    it('7. 侧边栏条目数为 14（六项已搬到右上角用户菜单）', () => {
        expect(navItems).toHaveLength(14)
    })
})

const PORTFOLIO_SOURCE = readFileSync(new URL('../../../src/pages/fusion/Portfolio.tsx', import.meta.url), 'utf8')

afterEach(() => {
    vi.restoreAllMocks()
})

describe('取数失败不再静默降级成空数据', () => {
    it('8. 请求失败时给可辨识的失败状态，与「无数据」空态结构不同', async () => {
        vi.spyOn(api, 'getDashboardTrackingBoard').mockRejectedValue(new Error('500 读取持仓失败'))
        const logged = vi.spyOn(console, 'error').mockImplementation(() => {})

        const failed = await loadModelRange()

        // 原始异常进控制台，不吞掉
        expect(logged).toHaveBeenCalledTimes(1)
        expect(logged.mock.calls[0][1]).toBeInstanceOf(Error)
        expect(failed.error).toBe('500 读取持仓失败')

        const failedHtml = render(<ModelRangeCompare items={failed.items} error={failed.error} />)
        const emptyHtml = render(<ModelRangeCompare items={[]} />)
        // 失败态：role=alert + 失败文案，条目为空也照样出错误块，不被空态吞掉
        expect(failedHtml).toContain('role="alert"')
        expect(failedHtml).toContain('模型区间数据读取失败：500 读取持仓失败')
        expect(failedHtml).not.toContain('<table')
        // 空态：整卡不渲染，既无告警块也无任何文案
        expect(emptyHtml).toBe('')
        expect(emptyHtml).not.toContain('role="alert"')
        expect(emptyHtml).not.toContain('模型区间数据读取失败')
        // 失败态与空态结构必须不同：出错要看得见，空数据要无痕
        expect(failedHtml).not.toBe(emptyHtml)
    })

    it('8b. 失败但有旧数据时，告警块与表格同时在，价格不因失败被清空', async () => {
        vi.spyOn(console, 'error').mockImplementation(() => {})
        const html = render(<ModelRangeCompare items={[boardItem({ live_price: 1500 })]} error="503 服务不可用" />)
        expect(html).toContain('role="alert"')
        expect(html).toContain('503 服务不可用')
        expect(html).toContain('600519')
        expect(html).toContain('1500.00')
        expect(html).toContain('<table')
    })

    it('8c. 非 Error 的异常也有可读文案，不落成空白', async () => {
        vi.spyOn(api, 'getDashboardTrackingBoard').mockRejectedValue('boom')
        vi.spyOn(console, 'error').mockImplementation(() => {})
        const failed = await loadModelRange()
        expect(failed.error).toBe('读取模型区间失败')
    })
})

/** 故意把非数值塞进价格字段：接口真会给出空串。 */
function fakeNumber(value: unknown): number {
    return value as number
}

describe('asNumber 不伪造 0', () => {
    it('9. 只认有限数：空串 / false / NaN / Infinity / 缺失一律 null', () => {
        expect(asNumber(1500)).toBe(1500)
        expect(asNumber(0)).toBe(0)
        expect(asNumber(-2.5)).toBe(-2.5)
        expect(asNumber(fakeNumber(''))).toBeNull()
        expect(asNumber(fakeNumber(false))).toBeNull()
        expect(asNumber(fakeNumber('1500'))).toBeNull()
        expect(asNumber(Number.NaN)).toBeNull()
        expect(asNumber(Number.POSITIVE_INFINITY)).toBeNull()
        expect(asNumber(Number.NEGATIVE_INFINITY)).toBeNull()
        expect(asNumber(null)).toBeNull()
        expect(asNumber(undefined)).toBeNull()
    })

    it('9b. 既有展示口径不变：取不到数仍旧写「—」，数字照常两位小数', () => {
        expect(show(null)).toBe('—')
        expect(show(undefined)).toBe('—')
        expect(show(fakeNumber(''))).toBe('—')
        expect(show(fakeNumber(false))).toBe('—')
        expect(show(1500)).toBe('1500.00')
        expect(show(0)).toBe('0.00')
    })

    it('9c. 接口给空串价格时偏差列显示 --，不出现 0.00 / 百分比', () => {
        const html = render(<ModelRangeCompare items={[boardItem({ live_price: fakeNumber('') })]} />)
        expect(html).toContain('--')
        expect(html).not.toContain('%')
        expect(html).not.toContain('在区间内')
        // 预警判据同样不吃空串：伪造出的 0 会误报「跌破模型低位」
        expect(html).not.toContain('已跌破模型低位')
        expect(html).not.toContain('已突破模型高位')
    })
})

describe('模型区间与行情同频刷新', () => {
    it('10. 页面只有一处 60 秒轮询，没有第二份定时器', () => {
        expect(PORTFOLIO_SOURCE.match(/setInterval\(/g) ?? []).toHaveLength(1)
    })

    it('10b. 取数 effect 挂在 holdings 变化上，行情一刷新就带着模型区间一起重取', () => {
        expect(PORTFOLIO_SOURCE).toMatch(/void loadModelRange\(\)\.then\([\s\S]{0,200}?\}, \[holdings\]\)/)
    })

    it('10c. 每次刷新都重新取数，不复用首次结果', async () => {
        const board = vi.spyOn(api, 'getDashboardTrackingBoard')
        board.mockResolvedValueOnce({ items: [boardItem({ live_price: 1500 })] } as never)
        const first = await loadModelRange()
        board.mockResolvedValueOnce({ items: [boardItem({ live_price: 1234 })] } as never)
        const second = await loadModelRange()
        expect(first.items[0].live_price).toBe(1500)
        expect(second.items[0].live_price).toBe(1234)
        expect(board).toHaveBeenCalledTimes(2)
    })
})

describe('同一轮只取一次，失败不清表', () => {
    it('16. 同一轮里 holdings 只换引用不重复取；轮次或内容变了才取', () => {
        const settled = { mark: { signature: '600519', round: 1 }, settled: true }
        // 没有记录：取
        expect(shouldFetchRound(null, { signature: '600519', round: 1 })).toBe(true)
        // 同一轮、同一份内容（holdings 换了新数组）：跳过，不重复请求
        expect(shouldFetchRound(settled, { signature: '600519', round: 1 })).toBe(false)
        // 显式刷新把轮次 +1：新的一轮，取
        expect(shouldFetchRound(settled, { signature: '600519', round: 2 })).toBe(true)
        // 持仓内容变了：取
        expect(shouldFetchRound(settled, { signature: '000001,600519', round: 1 })).toBe(true)
        // 上一次请求被取消（挂载重跑 / 卸载）还没落地：同一轮也要重取，不能留空表
        expect(shouldFetchRound({ mark: { signature: '600519', round: 1 }, settled: false }, { signature: '600519', round: 1 })).toBe(true)
    })

    it('17. 取数失败保留上一次成功的条目，成功才整体替换', () => {
        const first = { items: [boardItem({ live_price: 1500 })], error: '' }
        const failed = mergeModelRange(first, { items: [], error: '503 服务不可用' })
        // 失败：条目留在原地，只换错误文案
        expect(failed.items[0].live_price).toBe(1500)
        expect(failed.error).toBe('503 服务不可用')
        // 成功：条目与文案一起替换
        const refreshed = mergeModelRange(failed, { items: [boardItem({ live_price: 1600 })], error: '' })
        expect(refreshed.items[0].live_price).toBe(1600)
        expect(refreshed.error).toBe('')
    })

    it('17b. 保留旧条目的状态在页面上同时有告警块与表格', () => {
        const kept = mergeModelRange({ items: [boardItem()], error: '' }, { items: [], error: '503 服务不可用' })
        const html = render(<ModelRangeCompare items={kept.items} error={kept.error} />)
        expect(html).toContain('role="alert"')
        expect(html).toContain('503 服务不可用')
        expect(html).toContain('600519')
        expect(html).toContain('1500.00')
        expect(html).toContain('<table')
    })

    it('18. 行情与区间在同一个 effect 里取，共用一个 holdings 依赖与一个 active 取消标志', () => {
        const block = PORTFOLIO_SOURCE.slice(
            PORTFOLIO_SOURCE.lastIndexOf('useEffect(() => {', PORTFOLIO_SOURCE.indexOf('void Promise.all(')),
            PORTFOLIO_SOURCE.indexOf('}, [holdings])'),
        )
        expect(block).toContain('.getKline(')
        expect(block).toContain('void loadModelRange().then(')
        // 同一个 effect、同一个取消标志：取消时两个请求一起作废
        expect(block.match(/let active = true/g) ?? []).toHaveLength(1)
        expect(block).toContain('if (active) settle(next)')
        // 全页只有一处发出模型区间请求，没有第二个轮询入口
        expect(PORTFOLIO_SOURCE.match(/void loadModelRange\(\)\.then\(/g) ?? []).toHaveLength(1)
    })
})

describe('空标的路径与合并语义同源', () => {
    it('19. 空标的把列表与错误一起清空；失败只换文案，成功才整体替换', () => {
        const loaded = applyModelRange({ items: [], error: '' }, { kind: 'loaded', items: [boardItem()] })
        expect(loaded.items).toHaveLength(1)
        expect(loaded.error).toBe('')

        const failed = applyModelRange(loaded, { kind: 'failed', error: '503 服务不可用' })
        // 瞬时失败：条目留在原地，只换文案
        expect(failed.items).toHaveLength(1)
        expect(failed.error).toBe('503 服务不可用')

        // 没有标的可对照：列表与上一轮的错误文案一起清空 ——
        // 空持仓时没有任何标的可供重试，留着那条告警就是一句永远等不到重试的陈旧提示。
        const cleared = applyModelRange(failed, { kind: 'no-symbols' })
        expect(cleared.items).toHaveLength(0)
        expect(cleared.error).toBe('')
    })

    it('19b. 空标的时页面什么都不渲染：陈旧告警消失，整卡也不出', () => {
        const cleared = applyModelRange({ items: [boardItem()], error: '503 服务不可用' }, { kind: 'no-symbols' })
        const html = render(<ModelRangeCompare items={cleared.items} error={cleared.error} />)
        // 陈旧告警必须消失，卡片也随之收掉 —— 几条一起断言，少一条都会放走原缺陷
        expect(html).toBe('')
        expect(html).not.toContain('role="alert"')
        expect(html).not.toContain('503 服务不可用')
        expect(html).not.toContain('模型区间数据读取失败')
        expect(html).not.toContain('<table')
        // 调用处的挂载条件同样判 false：没有区间就没有这张卡
        expect(hasAnyModelRange(cleared)).toBe(false)
    })

    it('19c. 合并规则只有一处：页面不再整体重置成 EMPTY_MODEL_RANGE', () => {
        expect(PORTFOLIO_SOURCE).not.toMatch(/setModelRange\(EMPTY_MODEL_RANGE\)/)
        // 空标的那条路径走的是同一套落状态规则
        expect(PORTFOLIO_SOURCE).toContain("applyModelRange(current, { kind: 'no-symbols' })")
        expect(PORTFOLIO_SOURCE).toContain('setModelRange(current => mergeModelRange(current, next))')
    })
})

describe('标的集合签名不撞键', () => {
    it('20. 顺序、大小写与空白的差异不算集合变化', () => {
        expect(symbolsSignature(['600519', '000001'])).toBe(symbolsSignature(['000001', ' 600519 ']))
        expect(symbolsSignature(['sh600519'])).toBe(symbolsSignature([' SH600519']))
        expect(symbolsSignature(['600519'])).toBe(symbolsSignature(['600519', '600519']))
    })

    it('20b. 标的名里带逗号也拼不出与另一组相同的串', () => {
        // 旧写法 symbols.join(',') 下这些组合会得到同一个串，签名被误判成「本轮无变化」
        expect(symbolsSignature(['600519,600520'])).not.toBe(symbolsSignature(['600519', '600520']))
        expect(symbolsSignature(['600519,600520'])).not.toBe(symbolsSignature(['600519,', '600520']))
        expect(symbolsSignature(['600519,600520'])).not.toBe(symbolsSignature(['600519', ',600520']))
    })

    it('20c. 集合真的变了签名必然变；没有标的时签名为空串', () => {
        expect(symbolsSignature(['600519'])).not.toBe(symbolsSignature(['600519', '000001']))
        expect(symbolsSignature(['600519'])).not.toBe(symbolsSignature(['000001']))
        expect(symbolsSignature(['600519'])).not.toBe(symbolsSignature([]))
        expect(symbolsSignature([])).toBe('')
        expect(symbolsSignature(['  '])).toBe('')
    })

    it('20d. 归一化后去重：大小写与空白重复的标的只取一次', () => {
        expect(holdingSymbols([{ symbol: '600519' }, { symbol: ' 600519 ' }, { symbol: '000001' }]))
            .toEqual(['600519', '000001'])
        expect(holdingSymbols([{ symbol: 'sh600519' }, { symbol: 'SH600519 ' }])).toEqual(['sh600519'])
        expect(holdingSymbols([{ symbol: '' }, { symbol: '   ' }])).toEqual([])
    })

    it('20e. 归一化后的签名接进 shouldFetchRound：差异判同一轮，集合真变判要取', () => {
        const settled = { mark: { signature: symbolsSignature(['600519']), round: 1 }, settled: true }
        expect(shouldFetchRound(settled, { signature: symbolsSignature([' 600519 ']), round: 1 })).toBe(false)
        expect(shouldFetchRound(settled, { signature: symbolsSignature(['600519', '000001']), round: 1 })).toBe(true)
        expect(shouldFetchRound(settled, { signature: symbolsSignature(['000002']), round: 1 })).toBe(true)
        expect(shouldFetchRound(settled, { signature: symbolsSignature(['600519']), round: 2 })).toBe(true)
    })
})

describe('无模型区间的标的不渲染，全部无区间时整卡隐藏', () => {
    /** 报告存在但没有目标价 / 止损价：走查账号那 7 份报告就是这个形状。 */
    function noRangeItem(overrides: Partial<TrackingBoardItem> = {}): TrackingBoardItem {
        return boardItem({
            symbol: '000001',
            name: '平安银行',
            live_price: 11.2,
            day_low: 11,
            day_high: 11.4,
            analysis: { report_id: '', trade_date: '', is_previous_trade_day: false, low_price: null, high_price: null },
            ...overrides,
        })
    }

    it('21. 有区间的行照常渲染，无区间的行整行不出现，也不留「暂无模型区间」', () => {
        const html = render(<ModelRangeCompare items={[boardItem(), noRangeItem()]} />)
        expect(html).toContain('600519')
        expect(html).toContain('1400.00')
        expect(html).not.toContain('000001')
        expect(html).not.toContain('平安银行')
        expect(html).not.toContain('暂无模型区间')
        // 表头一行 + 有区间的那一行，无区间那条没有占位行
        expect(html.match(/<tr/g) ?? []).toHaveLength(2)
    })

    it('22. 全部标的都没有区间且无错误时，整卡返回空', () => {
        const html = render(
            <ModelRangeCompare items={[noRangeItem(), noRangeItem({ symbol: '600036', name: '招商银行' })]} />,
        )
        expect(html).toBe('')
    })

    it('23. 整卡显隐只看两条：有错误一定出卡，否则至少一条带区间才出卡', () => {
        expect(hasAnyModelRange({ items: [], error: '' })).toBe(false)
        expect(hasAnyModelRange({ items: [noRangeItem()], error: '' })).toBe(false)
        expect(hasAnyModelRange({ items: [noRangeItem(), boardItem()], error: '' })).toBe(true)
        expect(hasAnyModelRange({ items: [], error: '503 服务不可用' })).toBe(true)
    })

    it('23b. 单条判据：high 与 low 均空才算没有区间，只空一侧仍有区间', () => {
        expect(hasModelRange(noRangeItem())).toBe(false)
        expect(hasModelRange(boardItem({ analysis: null }))).toBe(false)
        expect(hasModelRange(boardItem())).toBe(true)
        const oneSide = boardItem()
        oneSide.analysis = { ...oneSide.analysis!, high_price: null }
        expect(hasModelRange(oneSide)).toBe(true)
    })
})
