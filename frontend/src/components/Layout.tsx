import { ReactNode } from 'react'
import Sidebar from './Sidebar'
import Header from './Header'
import ExpiredGate from './fusion/ExpiredGate'

interface LayoutProps {
    children: ReactNode
}

export default function Layout({ children }: LayoutProps) {
    return (
        <div className="min-h-screen bg-[color:var(--bg-page)] text-[color:var(--text-primary)]">
            <Sidebar />
            <div className="ml-16 min-h-screen flex flex-col">
                <Header />
                <main className="flex-1 p-6 bg-[color:var(--bg-page)] dark:bg-gradient-to-br dark:from-[color:var(--slate-900)] dark:via-[color:var(--slate-900)]/95 dark:to-[color:var(--slate-800)]">
                    {/* 订阅到期只读引导：只在禁用清单内换主区内容，侧边栏菜单照旧展开 */}
                    <ExpiredGate>{children}</ExpiredGate>
                </main>
            </div>
        </div>
    )
}