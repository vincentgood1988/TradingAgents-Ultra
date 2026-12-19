import { indices, SkTableRows } from './skeleton'

/**
 * SectorSkeleton · 板块轮动页加载骨架（U3，§11.5.2）
 *
 * 只替换卡体，卡头（标题 / 图例 / 提示）仍由 Card 静态渲染，故本组件只产出 4 种卡体形态：
 *   热力 18 格 / 趋势 6 行 / 资金 表头+6 行 / 信号 3 行（定长占位，接受轻微回流）。
 * 颜色与动效全部来自 design-system.css 既有类，零新增变量、不写死像素。
 * a11y：容器 `aria-busy` + `sr-only` 文案，内部视觉块整体 `aria-hidden`（§11.6）。
 */

export type SectorSkeletonVariant = 'heat' | 'trend' | 'flow' | 'signal'

/** 各形态的定长占位条数：热力 6 列 × 3 行 = 18，趋势 6，资金 6，信号 3（§11.5.2）。 */
const HEAT_CELLS = 18
const LIST_ROWS = 6
const SIGNAL_ROWS = 3

/** 容器内 `sr-only` 文案用的卡片名，与各卡标题逐字一致。 */
const LABELS: Record<SectorSkeletonVariant, string> = {
    heat: '板块热力矩阵',
    trend: '轮动趋势',
    flow: '资金流向榜',
    signal: '轮动信号解读',
}

/** ① 板块热力矩阵：`.heat-grid` 内 18 格，每格名称 bar + 数值 bar。 */
function HeatBody() {
    return (
        <div className="heat-grid">
            {indices(HEAT_CELLS).map(index => (
                <div key={index} className="skeleton sk-heat">
                    <span className="sk-bar name" />
                    <span className="sk-bar val" />
                </div>
            ))}
        </div>
    )
}

/** ② 轮动趋势：6 行，复用镜像 `.trend-row` 网格的 `.sk-row`。 */
function TrendBody() {
    return (
        <div>
            {indices(LIST_ROWS).map(index => (
                <div key={index} className="sk-row">
                    <span className="sk-bar name" />
                    <span className="sk-bar track" />
                    <span className="sk-bar val" />
                </div>
            ))}
        </div>
    )
}

/** ④ 轮动信号解读：3 行 `.panel-row`，左列 title / desc 两行，右列数值位。 */
function SignalBody() {
    return (
        <div className="stack">
            {indices(SIGNAL_ROWS).map(index => (
                <div key={index} className="panel-row">
                    <div>
                        <span className="sk-bar title" />
                        <span className="sk-bar desc" />
                    </div>
                    <span className="sk-bar amount" />
                </div>
            ))}
        </div>
    )
}

export default function SectorSkeleton({ variant }: { variant: SectorSkeletonVariant }) {
    return (
        <div aria-busy="true">
            <span className="sr-only">{LABELS[variant]}加载中…</span>
            <div aria-hidden="true">
                {variant === 'heat' && <HeatBody />}
                {variant === 'trend' && <TrendBody />}
                {variant === 'flow' && <SkTableRows columns={4} rows={LIST_ROWS} />}
                {variant === 'signal' && <SignalBody />}
            </div>
        </div>
    )
}
