import { ShieldAlert } from 'lucide-react'

import Btn from '@/components/ui/Btn'
import { isLoginExpired } from '@/services/fusionApi'

export const LOGIN_EXPIRED_HINT = '登录已过期，请重新登录'

export type SubmitFailure = {
    message: string
    keepConfirmOpen: boolean
}

/** 登录过期时弹窗不关：提示与「去登录」就地给出，用户不必自己找回失去的界面。 */
export function describeSubmitFailure(exc: unknown): SubmitFailure {
    if (isLoginExpired(exc)) return { message: LOGIN_EXPIRED_HINT, keepConfirmOpen: true }
    const message = exc instanceof Error && exc.message ? exc.message : '下单失败'
    return { message, keepConfirmOpen: false }
}

export type SubmitFailureSink = {
    setPageError: (message: string) => void
    setConfirmError: (message: string) => void
    setConfirmOpen: (open: boolean) => void
    reloadAccount: () => Promise<void>
}

/** 登录过期只走弹窗：页面顶部留给业务错误，账户也不再重拉一遍（拉一次还是 401）。 */
export async function applySubmitFailure(exc: unknown, sink: SubmitFailureSink): Promise<void> {
    const failure = describeSubmitFailure(exc)
    if (failure.keepConfirmOpen) {
        sink.setConfirmError(failure.message)
        return
    }
    sink.setPageError(failure.message)
    sink.setConfirmError('')
    sink.setConfirmOpen(false)
    await sink.reloadAccount()
}

export const LOGIN_PATH = '/login'

/** 先清登录态再跳：旧 token 留在本地会让 RequireAuth 拿它再试一次，白跑一遍 401。 */
export function goToLogin(
    navigate: (to: string, options?: { replace?: boolean }) => void,
    clearSession: () => void,
): void {
    clearSession()
    navigate(LOGIN_PATH, { replace: true })
}

export function ConfirmFailureNotice({ message, onLogin }: { message: string; onLogin: () => void }) {
    return (
        <div className="modal-warn" role="alert">
            <ShieldAlert />
            <div>
                <p className="tiny">{message}</p>
                <Btn variant="secondary" size="sm" onClick={onLogin}>
                    去登录
                </Btn>
            </div>
        </div>
    )
}
