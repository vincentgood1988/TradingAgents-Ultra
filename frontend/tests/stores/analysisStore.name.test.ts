import { beforeEach, describe, expect, it } from 'vitest'

// analysisStore 用 localStorage 持久化；node 测试环境没有它，先补一个内存实现再导入。
const memory = new Map<string, string>()
Object.defineProperty(globalThis, 'localStorage', {
    configurable: true,
    value: {
        getItem: (key: string) => memory.get(key) ?? null,
        setItem: (key: string, value: string) => { memory.set(key, value) },
        removeItem: (key: string) => { memory.delete(key) },
        clear: () => memory.clear(),
        key: (index: number) => Array.from(memory.keys())[index] ?? null,
        get length() { return memory.size },
    },
})

const { useAnalysisStore } = await import('@/stores/analysisStore')

describe('analysisStore 股票名', () => {
    beforeEach(() => {
        memory.clear()
        useAnalysisStore.setState({
            report: null,
            currentSymbol: '000031.SZ',
            streamingSections: {},
        })
    })

    it('报告分片带 name 时写入 report.name', () => {
        useAnalysisStore.getState().addReportChunk({
            section: 'market_report',
            chunk: '第一段',
            index: 0,
            is_complete: false,
            name: '大悦城',
        })

        expect(useAnalysisStore.getState().report?.name).toBe('大悦城')
    })

    it('后续分片不带 name 时不清空已有名字', () => {
        const store = useAnalysisStore.getState()
        store.addReportChunk({
            section: 'market_report',
            chunk: '第一段',
            index: 0,
            is_complete: false,
            name: '大悦城',
        })
        store.addReportChunk({
            section: 'market_report',
            chunk: '第二段',
            index: 1,
            is_complete: false,
        })

        expect(useAnalysisStore.getState().report?.name).toBe('大悦城')
    })

    it('报告事件带 name 时写入 report.name', () => {
        useAnalysisStore.getState().addAgentReport({
            section: 'market_report',
            content: '正文',
            name: '大悦城',
        })

        expect(useAnalysisStore.getState().report?.name).toBe('大悦城')
    })

    it('完成结果不带 name 时，同一只股票保留流事件里的名字', () => {
        useAnalysisStore.getState().addReportChunk({
            section: 'market_report',
            chunk: '第一段',
            index: 0,
            is_complete: false,
            name: '大悦城',
        })
        useAnalysisStore.getState().setReport({
            symbol: '000031.SZ',
            trade_date: '2026-11-29',
        })

        expect(useAnalysisStore.getState().report?.name).toBe('大悦城')
    })
})
