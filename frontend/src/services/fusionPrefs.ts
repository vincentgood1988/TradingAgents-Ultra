import { callFusionApi } from '@/services/fusionApi'

/**
 * 开关双层模型的前端契约（与后端 GET /v1/fusion/prefs 一一对应）。
 *
 * - operator_enabled：运营层是否上线该功能（运营端在配置页决定）
 * - user_enabled：当前用户是否启用
 * - effective：运营层开 且 用户层开 —— 前端**只读不推导**
 */
export type FusionPrefRow = {
    key: string
    operator_enabled: boolean
    user_enabled: boolean
    effective: boolean
}

/** 9 个双层键（7 个功能上线开关 + 闸门内 2 个）。 */
export const FUSION_PREF_KEYS = {
    picker: 'FUSION_ENABLE_PICKER',
    longhubang: 'FUSION_ENABLE_LONGHUBANG',
    sector: 'FUSION_ENABLE_SECTOR',
    macro: 'FUSION_ENABLE_MACRO',
    newsflow: 'FUSION_ENABLE_NEWSFLOW',
    monitor: 'FUSION_ENABLE_MONITOR',
    batch: 'FUSION_ENABLE_BATCH',
    trading: 'FUSION_ENABLE_TRADING',
    autoExecute: 'FUSION_AUTO_EXECUTE',
} as const

/** 设置页「功能开关」区块的 7 行：实盘交易与自动执行只在闸门弹窗出现，不在此列。 */
export const FEATURE_SWITCH_ROWS: ReadonlyArray<{ key: string; label: string; desc: string }> = [
    { key: FUSION_PREF_KEYS.picker, label: '问财选股', desc: '用自然语言条件串筛选候选池。' },
    { key: FUSION_PREF_KEYS.longhubang, label: '龙虎榜席位', desc: '查看当日活跃席位与净买入排行。' },
    { key: FUSION_PREF_KEYS.sector, label: '板块轮动', desc: '板块热力、轮动趋势与资金流向。' },
    { key: FUSION_PREF_KEYS.macro, label: '宏观周期', desc: '周期阶段定位与宏观指标跟踪。' },
    { key: FUSION_PREF_KEYS.newsflow, label: '新闻流量', desc: '已启用平台的加权新闻流与情绪热度。' },
    { key: FUSION_PREF_KEYS.monitor, label: 'AI 盯盘与告警', desc: '自定义触发条件并按时间线推送。' },
    { key: FUSION_PREF_KEYS.batch, label: '批量分析', desc: '对候选池或自选池一次发起多标的分析。' },
]

export function fetchFusionPrefs(): Promise<FusionPrefRow[]> {
    return callFusionApi<FusionPrefRow[]>('/v1/fusion/prefs')
}

export function saveFusionPref(key: string, enabled: boolean): Promise<FusionPrefRow> {
    return callFusionApi<FusionPrefRow>('/v1/fusion/prefs', {
        method: 'POST',
        body: JSON.stringify({ key, enabled }),
    })
}
