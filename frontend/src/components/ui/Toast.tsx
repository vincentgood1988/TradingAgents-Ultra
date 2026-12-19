/**
 * Toast · 右下角轻提示（设计系统里没有现成的 toast）
 *
 * 只做三件事：右下角浮层、3 秒自动消失、三种语气（success / error / info）。
 * 不引第三方库、不发请求；容器直接用设计系统的 .card，颜色只取设计系统变量，
 * 不发明新类名、不写死色值。
 * 调用方按「文案 + key」驱动：key 变化即重新计时，短时间连续提示不会被前一条吞掉。
 */
import { useEffect } from 'react'

export type ToastTone = 'success' | 'error' | 'info'

export interface ToastProps {
    /** 提示文案；空串时整块不渲染 */
    message: string
    /** 语气：success / error / info，分别对应绿 / 红 / 蓝三种左边框 */
    tone?: ToastTone
    /** 自动消失时间（毫秒），默认 3000 */
    duration?: number
    /** 计时结束（或被调用方主动收起）时回调 */
    onClose: () => void
}

/** 语气 → 设计系统色值变量（只用于左侧 3px 边框） */
const TONE_COLOR: Record<ToastTone, string> = {
    success: 'var(--emerald-400)',
    error: 'var(--rose-400)',
    info: 'var(--blue-400)',
}

export default function Toast({ message, tone = 'info', duration = 3000, onClose }: ToastProps) {
    useEffect(() => {
        if (!message) return
        const timer = window.setTimeout(onClose, duration)
        return () => window.clearTimeout(timer)
    }, [message, duration, onClose])

    if (!message) return null

    return (
        <div
            className="card"
            role={tone === 'error' ? 'alert' : 'status'}
            aria-live={tone === 'error' ? 'assertive' : 'polite'}
            data-toast-tone={tone}
            style={{
                position: 'fixed',
                right: 24,
                bottom: 24,
                zIndex: 60,
                maxWidth: 320,
                margin: 0,
                borderLeft: `3px solid ${TONE_COLOR[tone]}`,
            }}
        >
            <p className="small" style={{ margin: 0, color: 'var(--text-primary)' }}>{message}</p>
        </div>
    )
}
