import { Component, Fragment, type CSSProperties, type ErrorInfo, type ReactNode } from 'react'

/**
 * 渲染兜底：子树抛错时只换掉这一块，侧栏与顶栏留着，用户仍能点别的入口或重试。
 *
 * 两层同时存在、互不替代：全局那层（main.tsx）兜住整棵树，运营端 <main> 里那层兜住块级，
 * 后者出错时侧栏不会被一起打掉。重试不是清空错误就完事——attempt 换 key，子树整体重新挂载。
 *
 * 兜底的样式写在本文件里，不借用 .empty 一类页面样式：全局这层在运营端样式还没加载时就要能看，
 * 也避免用户端页面出错时兜底界面裸奔成没有间距的裸 HTML。
 * 兜底只说固定的一句中文，错误原文只进上报通道（默认控制台），不落到用户可见文本里。
 */
export interface ErrorBoundaryProps {
    children: ReactNode
    /** 兜底标题：块级与全局用不同的说法，便于用户判断坏的是哪一块。 */
    title?: string
    /** 出错上报口：调用方接了就走调用方，没接就照旧写控制台。 */
    onError?: (error: unknown, info: ErrorInfo) => void
}

interface ErrorBoundaryState {
    failed: boolean
    attempt: number
    retries: number
}

/** 重试上限：确定性错误（坏数据、渲染期间抛错）重试多少次都还是错，到顶就改口让人刷新整页。 */
export const MAX_RETRIES = 2

const FALLBACK_STYLE: CSSProperties = {
    display: 'flex',
    flexDirection: 'column',
    alignItems: 'center',
    gap: 6,
    padding: '30px 16px',
    border: '1px dashed var(--border-color, #334155)',
    borderRadius: 12,
    background: 'var(--bg-surface-3, rgba(15, 23, 42, .40))',
    color: 'var(--text-muted, #94a3b8)',
    fontSize: 13,
    lineHeight: 1.7,
    textAlign: 'center',
}

const FALLBACK_TITLE_STYLE: CSSProperties = {
    fontSize: 13,
    fontWeight: 600,
    color: 'var(--text-primary, #f1f5f9)',
}

const FALLBACK_BUTTON_STYLE: CSSProperties = {
    marginTop: 12,
    padding: '6px 14px',
    border: '1px solid var(--border-color, #334155)',
    borderRadius: 8,
    background: 'transparent',
    color: 'var(--text-primary, #f1f5f9)',
    fontSize: 13,
    cursor: 'pointer',
}

export default class ErrorBoundary extends Component<ErrorBoundaryProps, ErrorBoundaryState> {
    state: ErrorBoundaryState = { failed: false, attempt: 0, retries: 0 }

    static getDerivedStateFromError(): Partial<ErrorBoundaryState> {
        return { failed: true }
    }

    componentDidCatch(error: unknown, info: ErrorInfo) {
        // 兜底只负责不让页面白屏，出错原因必须留出去，否则线上无从排查。
        // 控制台这一份永远写：调用方接的 onError 是补充上报，不许把它顶掉——
        // 上报口自己吞掉或抛错时，至少还有这一条能查到。
        console.error('[ErrorBoundary] 子树渲染失败', error, info?.componentStack)
        if (!this.props.onError) return
        try {
            this.props.onError(error, info)
        } catch (reportError) {
            console.error('[ErrorBoundary] onError 上报口自身失败', reportError)
        }
    }

    /**
     * 子树重新渲染成功（failed 由 true 落回 false）说明这一次是真恢复：把重试计数清零，
     * 否则一次早期崩溃把两次额度用光之后，这个实例此后任何新错误一进来就直接是「已到顶」，
     * 按钮永久禁用、提示还是「重试 2 次仍是同样的错」，而实际一次都没让它试。
     * 渲染抛错的那一次不会提交，所以「恢复到 false」只有真渲染成功才会走到这里。
     */
    componentDidUpdate(_prevProps: ErrorBoundaryProps, prevState: ErrorBoundaryState) {
        if (prevState.failed && !this.state.failed && this.state.retries !== 0) {
            this.setState({ retries: 0 })
        }
    }

    /** 到顶之后不再往下数：再来一次只会让用户在崩溃与兜底之间来回循环。 */
    private retry = () => {
        this.setState((prev) =>
            prev.retries >= MAX_RETRIES ? null : { failed: false, attempt: prev.attempt + 1, retries: prev.retries + 1 }
        )
    }

    render() {
        const { title = '这一块没有渲染出来', children } = this.props
        if (this.state.failed) {
            const exhausted = this.state.retries >= MAX_RETRIES
            return (
                <div role="alert" style={FALLBACK_STYLE}>
                    <div style={FALLBACK_TITLE_STYLE}>{title}</div>
                    <div>页面出了点问题，请重试。</div>
                    {exhausted ? (
                        <div>重试 {MAX_RETRIES} 次仍是同样的错，请刷新整个页面再试。</div>
                    ) : null}
                    <button style={FALLBACK_BUTTON_STYLE} type="button" disabled={exhausted} onClick={this.retry}>
                        重试
                    </button>
                </div>
            )
        }
        return <Fragment key={this.state.attempt}>{children}</Fragment>
    }
}
