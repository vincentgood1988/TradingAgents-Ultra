import { NavLink } from 'react-router-dom'
import { TrendingUp } from 'lucide-react'

import { navItems } from '@/components/sidebarNav'
import { useFusionPrefs } from '@/hooks/useFusionPrefs'
import { FUSION_PREF_KEYS } from '@/services/fusionPrefs'

/**
 * 入口只看运营端的开关键：运营端上线即可见；用户在自己账号里关掉也保留入口，
 * 页面照常可达，由页面就地禁用受影响的区块（实盘交易页即如此）。
 */
const OPERATOR_ENTRY_KEYS: ReadonlySet<string> = new Set([FUSION_PREF_KEYS.trading])

export default function Sidebar() {
    const { operatorOn, effectiveOn } = useFusionPrefs()

    // 有开关的菜单项按各自入口口径过滤：默认读合并生效值（运营端没上线，或本账号自己关了），
    // OPERATOR_ENTRY_KEYS 里的项只看运营端。是条件渲染不是 CSS 隐藏。
    const visibleItems = navItems.filter(item => {
        if (!item.switchKey) return true
        return OPERATOR_ENTRY_KEYS.has(item.switchKey)
            ? operatorOn(item.switchKey)
            : effectiveOn(item.switchKey)
    })

    return (
        <aside className="layout-sidebar">
            <div className="sidebar-logo" title="个人投研系统">
                <span className="icon-chip chip-blue">
                    <TrendingUp />
                </span>
            </div>

            <nav className="sidebar-nav">
                {visibleItems.map((item) => (
                    <NavLink
                        key={item.path}
                        to={item.path}
                        end={item.path === '/'}
                        title={item.label}
                        className={({ isActive }) => 'sidebar-item' + (isActive ? ' active' : '')}
                    >
                        <item.icon />
                        <span>{item.label}</span>
                    </NavLink>
                ))}
            </nav>
        </aside>
    )
}
