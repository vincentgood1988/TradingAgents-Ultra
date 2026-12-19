import type { ReactNode } from 'react'

/** 运营端页面用到的图标：线宽与视觉稿一致，路径逐条照抄静态稿。 */
function Stroke({ children, width = 1.8 }: { children: ReactNode; width?: number }) {
    return (
        <svg
            viewBox="0 0 24 24"
            fill="none"
            stroke="currentColor"
            strokeWidth={width}
            strokeLinecap="round"
            strokeLinejoin="round"
        >
            {children}
        </svg>
    )
}

export function IconChart() {
    return (
        <Stroke>
            <path d="M4 20V10M10 20V4M16 20v-7M22 20H2" />
        </Stroke>
    )
}

export function IconLock() {
    return (
        <Stroke>
            <rect x="4" y="10" width="16" height="11" rx="2" />
            <path d="M8 10V7a4 4 0 0 1 8 0v3" />
        </Stroke>
    )
}

export function IconClear() {
    return (
        <Stroke width={2.4}>
            <path d="M6 6l12 12M18 6L6 18" />
        </Stroke>
    )
}

export function IconRefresh() {
    return (
        <Stroke>
            <path d="M21 12a9 9 0 1 1-3-6.7" />
            <path d="M21 4v5h-5" />
        </Stroke>
    )
}

export function IconEnter() {
    return (
        <Stroke>
            <path d="M9 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h4" />
            <path d="M16 17l5-5-5-5" />
            <path d="M21 12H9" />
        </Stroke>
    )
}

export function IconShield() {
    return (
        <Stroke>
            <path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z" />
            <path d="M9 12l2 2 4-4" />
        </Stroke>
    )
}

export function IconCheck() {
    return (
        <Stroke>
            <path d="M20 6L9 17l-5-5" />
        </Stroke>
    )
}

export function IconKey() {
    return (
        <Stroke>
            <circle cx="8" cy="15" r="4" />
            <path d="M11 12l9-9" />
            <path d="M17 6l2 2" />
            <path d="M19 4l2 2" />
        </Stroke>
    )
}

export function IconBolt() {
    return (
        <Stroke>
            <path d="M13 2L4 14h7l-1 8 9-12h-7z" />
        </Stroke>
    )
}

export function IconAlert() {
    return (
        <Stroke>
            <path d="M12 3l9 16H3z" />
            <path d="M12 9v5M12 17h.01" />
        </Stroke>
    )
}
