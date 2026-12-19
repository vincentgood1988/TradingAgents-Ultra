import { indices, SkChip, SkKvRow, SkLine, SkTableRows } from './skeleton'

/**
 * NewsFlowSkeleton · 新闻流量页加载骨架（U3，§11.5.3）
 *
 * 只替换卡体，卡头静态渲染。四种形态：
 *   新闻流 4 行 / 左列情绪卡 5 行键值 / 话题聚合 表头+6 行 / 高置信告警 3 行键值。
 * 颜色与动效全部来自 design-system.css 既有类，零新增变量、不写死像素。
 * a11y：容器 `aria-busy` + `sr-only` 文案，内部视觉块整体 `aria-hidden`（§11.6）。
 */

export type NewsFlowSkeletonVariant = 'stream' | 'sentiment' | 'topics' | 'alerts'

/** 定长占位条数：新闻流 4、情绪卡 5 行键值、话题 6 行、告警 3 行（§11.5.3）。 */
const STREAM_ROWS = 4
const SENTIMENT_ROWS = 5
const TOPIC_ROWS = 6
const ALERT_ROWS = 3

/** 容器内 `sr-only` 文案用的区块名。 */
const LABELS: Record<NewsFlowSkeletonVariant, string> = {
    stream: '新闻流',
    sentiment: '情绪数据',
    topics: '话题聚合',
    alerts: '高置信告警',
}

/** 右列新闻流：每行镜像真实 DOM —— 徽标行（平台 / 时间 / 情绪三枚胶囊）+ 标题位。 */
function StreamBody() {
    return (
        <div>
            {indices(STREAM_ROWS).map(index => (
                <div key={index} className="panel-row">
                    <div style={{ minWidth: 0 }}>
                        <div className="row" style={{ gap: 8 }}>
                            <SkChip />
                            <SkChip />
                            <SkChip />
                        </div>
                        <div className="panel-row-title mt-8">
                            <SkLine style={{ width: '88%' }} />
                        </div>
                    </div>
                </div>
            ))}
        </div>
    )
}

/** 左列两张情绪卡：5 行键值 + Bar 占位 + 末尾 tiny 文案占位。 */
function SentimentBody() {
    return (
        <div>
            {indices(SENTIMENT_ROWS).map(index => (
                <SkKvRow key={index} />
            ))}
            <span className="sk-bar sk-range" />
            <span className="sk-bar sk-tiny" />
        </div>
    )
}

export default function NewsFlowSkeleton({ variant }: { variant: NewsFlowSkeletonVariant }) {
    return (
        <div aria-busy="true">
            <span className="sr-only">{LABELS[variant]}加载中…</span>
            <div aria-hidden="true">
                {variant === 'stream' && <StreamBody />}
                {variant === 'sentiment' && <SentimentBody />}
                {variant === 'topics' && <SkTableRows columns={5} rows={TOPIC_ROWS} />}
                {variant === 'alerts' &&
                    indices(ALERT_ROWS).map(index => <SkKvRow key={index} />)}
            </div>
        </div>
    )
}
