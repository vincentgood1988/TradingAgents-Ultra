/**
 * MacroSkeleton · 宏观周期页加载骨架（U3）
 *
 * 形态照视觉稿 docs/ui-preview/u3-skeleton.html：标题位 + 副标题位 + 120px 骨架区 + 六格指标。
 * 颜色全部取 design-system.css 既有 token（--bg-chart / --border-color / --border-soft / --radius-8），
 * 动画复用既有 keyframes pulseSlow；六格高度由 .sk-grid 的 align-items:stretch 自动等高，
 * 单元内条高度按真实标签/数值的行盒推导，不抄视觉稿的 67px 死值，也不新增任何 CSS 变量。
 * 视觉稿底部的「视觉口径说明」只留在视觉稿里，本组件不复制。
 */
/** 与真实宏观指标同一数量：六维（增长/通胀/流动性/信用）共 6 格 */
const SKELETON_CELLS = 6

export default function MacroSkeleton() {
    return (
        <div aria-busy="true">
            <span className="sr-only">宏观周期数据加载中…</span>
            <div className="card mt-16" aria-hidden="true">
                <div className="skeleton sk-line title" />
                <div className="skeleton sk-line sm" style={{ width: '60%' }} />
                <div className="skeleton sk-block" />
                <div className="sk-grid">
                    {Array.from({ length: SKELETON_CELLS }).map((_, index) => (
                        <div key={index} className="skeleton sk-cell">
                            <span className="sk-bar sk-bar-label" />
                            <span className="sk-bar sk-bar-value" />
                        </div>
                    ))}
                </div>
            </div>
        </div>
    )
}
