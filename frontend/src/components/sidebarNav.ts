import type { LucideIcon } from 'lucide-react'
import {
    Activity,
    Briefcase,
    Eye,
    FileText,
    Globe2,
    History,
    LayoutDashboard,
    Layers,
    Newspaper,
    RotateCcw,
    Search,
    Sliders,
    Trophy,
    Wallet,
} from 'lucide-react'

export interface SidebarNavItem {
    path: string
    icon: LucideIcon
    label: string
    /** 双层开关键：有值的菜单项只在运营层开启时渲染（开关双层模型） */
    switchKey?: string
}

// 侧边栏只列工作区菜单；反馈留言 / 我的邀请 / 钱包与提现 / 实名认证 / 订阅与续费 / 设置
// 这六项账号入口在右上角用户菜单里（Header 的 USER_MENU_ITEMS），不要加回这张表。
export const navItems: SidebarNavItem[] = [
    { path: '/', icon: LayoutDashboard, label: '控制台' },
    { path: '/picker', switchKey: 'FUSION_ENABLE_PICKER', icon: Search, label: '选股中心' },
    { path: '/analysis', icon: Activity, label: '智能分析' },
    { path: '/reports', icon: FileText, label: '分析报告' },
    { path: '/longhubang', switchKey: 'FUSION_ENABLE_LONGHUBANG', icon: Trophy, label: '龙虎榜' },
    { path: '/sector', switchKey: 'FUSION_ENABLE_SECTOR', icon: Layers, label: '板块轮动' },
    { path: '/macro', switchKey: 'FUSION_ENABLE_MACRO', icon: Globe2, label: '宏观周期' },
    { path: '/news-flow', switchKey: 'FUSION_ENABLE_NEWSFLOW', icon: Newspaper, label: '新闻流量' },
    { path: '/monitor', switchKey: 'FUSION_ENABLE_MONITOR', icon: Eye, label: '盯盘中心' },
    { path: '/trading', switchKey: 'FUSION_ENABLE_TRADING', icon: Sliders, label: '实盘交易' },
    { path: '/portfolio-jobs', icon: Wallet, label: '持仓跟踪' },
    { path: '/portfolio', icon: Briefcase, label: '自选&定时' },
    { path: '/backtest', icon: RotateCcw, label: '回测' },
    { path: '/review', icon: History, label: '复盘' },
]
