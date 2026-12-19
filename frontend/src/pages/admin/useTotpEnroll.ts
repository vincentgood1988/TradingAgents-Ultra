import { MutableRefObject, useState } from 'react'

import { adminApi, type AdminTotpIssue } from '@/services/adminApi'

export const OTP_LENGTH = 6
export const OTP_INCOMPLETE = '请输入完整的 6 位动态码'
/** 没有当次签发的种子就不提交：把空串或上一次的种子发回后端，扫的和存下来的会变成两个。 */
export const OTP_ISSUE_MISSING = '二维码没有取到，请重新点「刷新二维码」再扫码'

/** 申请种子与校验启用走同一个端点：带 code 的那一次才算「启用」。 */
export function isTotpIssue(value: unknown): value is AdminTotpIssue {
    return Boolean(value && typeof value === 'object' && 'secret' in (value as Record<string, unknown>))
}

/** 六格动态码的空值；初始状态与每次作废都从这里取，只有一份。 */
const emptyDigits = () => Array.from({ length: OTP_LENGTH }, () => '')

interface TotpEnrollOptions {
    /** 提交失败且没人接手时的兜底文案。 */
    fallback: string
    /** 返回 true 表示调用方已经处理过（例如 401 回登录页），这一处不再显示错误。 */
    onFailure?: (err: unknown) => boolean
    /** 启用成功后刷新账号状态，让徽标跟着变。 */
    onDone?: () => void | Promise<void>
    /** 六格输入的光标推进；不传就只做取值，不移动焦点。 */
    inputs?: MutableRefObject<Array<HTMLInputElement | null>>
}

/**
 * 动态验证器的「申请种子 → 扫码 → 输码启用」一条链路。
 *
 * 首登引导与个人中心用的是同一套动作，只有失败后往哪走不同，因此状态与请求都收在这里，
 * 页面只负责摆放二维码、六格输入和按钮。
 */
export function useTotpEnroll({ fallback, onFailure, onDone, inputs }: TotpEnrollOptions) {
    const [issue, setIssue] = useState<AdminTotpIssue | null>(null)
    const [digits, setDigits] = useState<string[]>(emptyDigits)
    const [error, setError] = useState<string | null>(null)
    const [busy, setBusy] = useState(false)

    /** 作废当次签发：种子、六格输入与错误一起清掉，界面上不再留上一次的二维码与密钥。 */
    const reset = () => {
        setIssue(null)
        setError(null)
        setDigits(emptyDigits())
    }

    /** 申请（或刷新）一个种子：二维码与手抄密钥都取自这一次签发，失败路径一个种子都不留。 */
    const start = async () => {
        reset()
        setBusy(true)
        try {
            const issued = await adminApi.bindTotp({})
            if (isTotpIssue(issued)) setIssue(issued)
            else setError(OTP_ISSUE_MISSING)
        } catch (err) {
            setIssue(null)
            if (!onFailure?.(err)) setError(err instanceof Error ? err.message : '二维码申请失败，请稍后重试')
        } finally {
            setBusy(false)
        }
    }

    const onDigit = (index: number, value: string) => {
        const digit = value.replace(/\D/g, '').slice(-1)
        setDigits((items) => items.map((item, position) => (position === index ? digit : item)))
        if (digit && index + 1 < OTP_LENGTH) inputs?.current[index + 1]?.focus()
    }

    /** 用当次签发的种子加 6 位动态码启用；成功后清空这一轮，并回调刷新账号状态。返回值给调用方决定收尾。 */
    const submit = async (): Promise<boolean> => {
        if (busy) return false
        if (!issue) {
            setError(OTP_ISSUE_MISSING)
            return false
        }
        const code = digits.join('')
        if (code.length !== OTP_LENGTH) {
            setError(OTP_INCOMPLETE)
            return false
        }
        setBusy(true)
        setError(null)
        try {
            await adminApi.bindTotp({ secret: issue.secret, code })
            reset()
            await onDone?.()
            return true
        } catch (err) {
            if (!onFailure?.(err)) setError(err instanceof Error ? err.message : fallback)
            return false
        } finally {
            setBusy(false)
        }
    }

    return { issue, digits, error, busy, setError, start, submit, onDigit }
}
