/**
 * 分析页 / 决策卡片测试共用的 analysisStore mock。
 *
 * 两份用例都 mock '@/stores/analysisStore'，共享这一份默认状态与复位逻辑；
 * 报告对象的字段由调用方按需声明（决策卡片用例还要写 decision / final_trade_decision），
 * 默认值统一是 null，两份用例不再各留一份。
 */
export interface AnalysisStoreMockState<TReport> {
    report: TReport | null
    currentSymbol: string
    jobConfidence: number | null
    jobTargetPrice: number | null
    jobStopLoss: number | null
    riskItems: unknown[]
    keyMetrics: unknown[]
    agents: unknown[]
    isAnalyzing: boolean
    streamingSections: Record<string, { displayed?: string }>
}

export function createAnalysisStoreMock<TReport = Record<string, unknown>>() {
    const state: AnalysisStoreMockState<TReport> = {
        report: null,
        currentSymbol: '000001.SH',
        jobConfidence: null,
        jobTargetPrice: null,
        jobStopLoss: null,
        riskItems: [],
        keyMetrics: [],
        agents: [],
        isAnalyzing: false,
        streamingSections: {},
    }
    const reset = () => {
        state.report = null
        state.currentSymbol = '000001.SH'
        state.jobConfidence = null
        state.jobTargetPrice = null
        state.jobStopLoss = null
        state.riskItems = []
        state.keyMetrics = []
        state.agents = []
        state.isAnalyzing = false
        state.streamingSections = {}
    }
    return { state, reset }
}
