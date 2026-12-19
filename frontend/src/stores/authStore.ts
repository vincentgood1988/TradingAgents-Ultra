import { create } from 'zustand'
import type { AuthUser } from '@/types'
import { api } from '@/services/api'
import { useAnalysisStore } from '@/stores/analysisStore'
import { resetSiteNotifications } from '@/components/NotificationCenter'
import { resetFusionPrefs } from '@/hooks/useFusionPrefs'

interface AuthState {
    user: AuthUser | null
    token: string | null
    loading: boolean
    hydrated: boolean
    setAuth: (token: string, user: AuthUser) => void
    logout: () => void
    hydrate: () => Promise<void>
}

export const useAuthStore = create<AuthState>((set) => ({
    user: null,
    token: null,
    loading: false,
    hydrated: false,

    setAuth: (token, user) => {
        localStorage.setItem('ta-access-token', token)
        localStorage.setItem('ta-user', JSON.stringify(user))
        useAnalysisStore.getState().clearSession()
        resetFusionPrefs()
        // 这条路上也可能换人：会话还没过期就直接登另一个账号，不经过 logout。
        // 队列是模块级的，不清就原样留给下一个登录的人，所以每个身份变更出口都清一次。
        resetSiteNotifications()
        set({ token, user, hydrated: true })
    },

    logout: () => {
        localStorage.removeItem('ta-access-token')
        localStorage.removeItem('ta-user')
        useAnalysisStore.getState().clearSession()
        resetFusionPrefs()
        // 站内通知是进程内队列，清在这里而不是清在某个按钮上：哪一处调的 logout
        // （头像菜单、登录失效、确认失败跳登录）都会清掉。换账号登录与令牌失效不走这里，
        // 那两处各自清（见 setAuth 与 hydrate 的失败分支）：不清就会出现
        // 「A 退出或直接换号、B 登录，顶栏抽屉里还是 A 的分析完成」。
        resetSiteNotifications()
        set({ token: null, user: null, hydrated: true })
    },

    hydrate: async () => {
        const token = localStorage.getItem('ta-access-token')
        const userRaw = localStorage.getItem('ta-user')
        if (!token || !userRaw) {
            set({ token: null, user: null, hydrated: true })
            return
        }

        set({ loading: true })
        try {
            const user = await api.getMe()
            localStorage.setItem('ta-user', JSON.stringify(user))
            set({ token, user, hydrated: true, loading: false })
        } catch {
            localStorage.removeItem('ta-access-token')
            localStorage.removeItem('ta-user')
            // 令牌无效即丢会话：这也是一次身份变更（上一个身份 → 未登录），队列跟着清
            resetSiteNotifications()
            set({ token: null, user: null, hydrated: true, loading: false })
        }
    },
}))
