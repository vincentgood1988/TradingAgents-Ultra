/**
 * 顶栏标题映射：路由 → 页面标题 + 副标题
 *
 * 16 条取值逐字来自设计稿 `UI-prime/*.html` 的 `body[data-title]` / `body[data-subtitle]`
 * （设计稿 app-shell.js 的 renderTopbar 直接读这两个属性）。改任一条前先回设计稿 grep 核对。
 * 逐字要点：`/portfolio` 标题是「自选 & 定时」（& 两侧有空格）；`/analysis` 副标题含英文与斜杠，照抄。
 */
export interface TopbarMeta {
    title: string
    subtitle: string
}

export const TOPBAR_META: Record<string, TopbarMeta> = {
    '/': { title: '控制台', subtitle: '账户总览 · 最近分析 · 快捷入口' },
    '/analysis': { title: '智能分析', subtitle: '15 Agent 协作 · chat / K线 / 工作流 / 风险雷达 / 关键指标 / 报告' },
    '/reports': { title: '分析报告', subtitle: '个人分析记录 · 检索与详情' },
    '/portfolio': { title: '自选 & 定时', subtitle: '自选池 · 每日定时分析任务' },
    '/portfolio-jobs': { title: '持仓跟踪', subtitle: '持仓跟踪 · 实时行情 · 交易建议' },
    '/feedback': { title: '反馈留言', subtitle: '提交建议与问题 · 跟进回复' },
    '/settings': { title: '设置', subtitle: '模型 · 分析 · 数据源 · 通知 · 功能开关' },
    '/picker': { title: '选股中心', subtitle: '自然语言条件串 · 候选池 · 批量分析' },
    '/longhubang': { title: '龙虎榜', subtitle: '游资席位 · 榜单表格 · 席位明细' },
    '/sector': { title: '板块轮动', subtitle: '板块热力 · 轮动趋势 · 资金流向' },
    '/macro': { title: '宏观周期', subtitle: '周期阶段 · 宏观指标 · 统计局数据直连' },
    '/news-flow': { title: '新闻流量', subtitle: '平台权重 · 新闻流 · 情绪热度' },
    '/monitor': { title: '盯盘中心', subtitle: '盯盘标的 · 触发条件 · 告警时间线' },
    '/trading': { title: '实盘交易', subtitle: '账户概览 · 下单 · 二次确认 · 委托与成交' },
    '/backtest': { title: '回测', subtitle: '历史复盘 · 命中率 · 逐笔记录' },
    '/review': { title: '复盘', subtitle: '绩效概览 · 归因分组 · 单笔回溯 · 反哺建议' },
}

/** 设计稿 renderTopbar 的兜底值：未在表内的路由显示「个人投研系统」 */
export const TOPBAR_FALLBACK: TopbarMeta = { title: '个人投研系统', subtitle: '' }

/**
 * 按当前路由取顶栏标题。
 * 未登记的路由（含侧栏没有的设计外页面）回退到「个人投研系统」；
 * 已登记路由的更深子路径沿用父级页面的标题。
 */
export function resolveTopbarMeta(pathname: string): TopbarMeta {
    const key = pathname.replace(/\/+$/, '') || '/'
    const exact = TOPBAR_META[key]
    if (exact) return exact
    const head = key.split('/').filter(Boolean)[0]
    if (head) {
        const inherited = TOPBAR_META[`/${head}`]
        if (inherited) return inherited
    }
    return TOPBAR_FALLBACK
}
