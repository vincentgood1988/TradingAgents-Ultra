import type { ReactNode } from 'react'

import '@/styles/admin.css'

/** 两页共用的外壳：品牌区 + 居中卡片，层级与静态稿一致。 */
export function AdminBrand({ icon, title }: { icon: ReactNode; title: string }) {
    return (
        <div className="admin-login-brand">
            <span className="admin-brand-mark">{icon}</span>
            <h1 className="admin-login-title">{title}</h1>
            <div className="admin-login-sub">运营管理端</div>
        </div>
    )
}

export function AdminPage({ wide = false, children }: { wide?: boolean; children: ReactNode }) {
    return (
        <main className="admin-login-wrap">
            <div className={wide ? 'admin-login-card admin-login-card-wide' : 'admin-login-card'}>{children}</div>
        </main>
    )
}
