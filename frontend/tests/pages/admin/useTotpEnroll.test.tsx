import { afterEach, describe, expect, it, vi } from 'vitest'

import { createRenderHarness, withHarnessHooks } from '../../test/renderHarness'

/**
 * 绑定动态验证器的状态机没有 jsdom：用受控 hooks 把 useTotpEnroll 真的挂起来，
 * 「申请 → 失败 / 刷新 → 提交」全靠渲染回合驱动，读到的是 hook 真正返回的状态。
 */
const RENDER = createRenderHarness()

vi.mock('react', async (importOriginal) => withHarnessHooks(await importOriginal<typeof import('react')>(), RENDER))

const { OTP_INCOMPLETE, OTP_ISSUE_MISSING, useTotpEnroll } = await import('@/pages/admin/useTotpEnroll')
const { adminApi } = await import('@/services/adminApi')

type Enroll = ReturnType<typeof useTotpEnroll>

const ISSUE_OLD = {
    secret: 'JBSWY3DPEHPK3PXPJBSWY3DPOLDSECR',
    display_secret: 'OLD1 OLD2',
    otpauth_uri: 'otpauth://totp/old',
    totp_enabled: false,
    period: 30,
}

const ISSUE_NEW = {
    secret: 'JBSWY3DPEHPK3PXPJBSWY3DPNEWSEC',
    display_secret: 'NEW1 NEW2',
    otpauth_uri: 'otpauth://totp/new',
    totp_enabled: false,
    period: 30,
}

const FALLBACK = '兜底文案'

function view(): Enroll {
    return RENDER.tree() as Enroll
}

function mount(options: { onFailure?: (err: unknown) => boolean; onDone?: () => void } = {}) {
    RENDER.mount(() => useTotpEnroll({ fallback: FALLBACK, ...options }))
    RENDER.round()
    return view()
}

/** 跑完一次异步动作，再把置脏的 state 渲染出来。 */
async function drive<T>(action: () => Promise<T>): Promise<T> {
    const result = await action()
    if (RENDER.dirty()) RENDER.round()
    return result
}

function typeCode(code = '123456') {
    code.split('').forEach((digit, index) => view().onDigit(index, digit))
    if (RENDER.dirty()) RENDER.round()
}

const bindTotp = () => vi.spyOn(adminApi, 'bindTotp')

describe('动态验证器的种子只在当次签发内有效', () => {
    afterEach(() => {
        RENDER.reset()
        vi.restoreAllMocks()
    })

    it('申请种子失败：没有二维码也没有密钥，只剩错误', async () => {
        const bind = bindTotp().mockRejectedValue(new Error('网络断了'))
        mount()

        await drive(() => view().start())

        expect(bind).toHaveBeenCalledTimes(1)
        expect(view().issue).toBeNull()
        expect(view().error).toBe('网络断了')
        expect(view().digits.join('')).toBe('')
        expect(view().busy).toBe(false)
    })

    it('后端没给种子就当失败：不留任何可扫的东西', async () => {
        const bind = bindTotp()
        bind.mockResolvedValueOnce(ISSUE_OLD).mockResolvedValueOnce({ ok: true, totp_enabled: false })
        mount()

        await drive(() => view().start())
        expect(view().issue).toEqual(ISSUE_OLD)

        await drive(() => view().start())
        expect(view().issue).toBeNull()
        expect(view().error).toBe(OTP_ISSUE_MISSING)
    })

    it('刷新二维码时旧种子当场作废：请求还没回来，界面上已经没有可扫的二维码', async () => {
        const bind = bindTotp().mockResolvedValueOnce(ISSUE_OLD)
        mount()
        await drive(() => view().start())

        let release: (value: unknown) => void = () => {}
        bind.mockImplementationOnce(() => new Promise((resolve) => { release = resolve }) as never)
        const inflight = view().start()
        RENDER.round()

        expect(view().issue).toBeNull()
        expect(view().busy).toBe(true)
        expect(view().digits.join('')).toBe('')

        release(ISSUE_NEW)
        await inflight
        RENDER.round()
        expect(view().issue).toEqual(ISSUE_NEW)
        expect(view().busy).toBe(false)
    })

    it('已有种子时刷新失败：上一次的二维码与密钥不残留', async () => {
        const bind = bindTotp().mockResolvedValueOnce(ISSUE_OLD)
        mount()
        await drive(() => view().start())
        expect(view().issue).toEqual(ISSUE_OLD)

        bind.mockRejectedValueOnce(new Error('刷新失败'))
        await drive(() => view().start())

        expect(view().issue).toBeNull()
        expect(view().error).toBe('刷新失败')
    })

    it('调用方接手失败（例如回登录页）：这一处不重复报错，但种子同样不留', async () => {
        const onFailure = vi.fn(() => true)
        const bind = bindTotp().mockResolvedValueOnce(ISSUE_OLD)
        mount({ onFailure })
        await drive(() => view().start())

        bind.mockRejectedValueOnce(new Error('登录状态已失效'))
        await drive(() => view().start())

        expect(onFailure).toHaveBeenCalledTimes(1)
        expect(view().issue).toBeNull()
        expect(view().error).toBeNull()
    })

    it('没有种子时不提交：一个请求都不发，也不回传空串或上一次的种子', async () => {
        const bind = bindTotp()
        mount()
        typeCode()

        const ok = await drive(() => view().submit())

        expect(ok).toBe(false)
        expect(bind).not.toHaveBeenCalled()
        expect(view().error).toBe(OTP_ISSUE_MISSING)
    })

    it('刷新失败之后再提交：旧种子不会被发回后端', async () => {
        const bind = bindTotp().mockResolvedValueOnce(ISSUE_OLD)
        mount()
        await drive(() => view().start())

        bind.mockRejectedValueOnce(new Error('刷新失败'))
        await drive(() => view().start())
        bind.mockClear()

        typeCode()
        expect(await drive(() => view().submit())).toBe(false)
        expect(bind).not.toHaveBeenCalled()
        expect(view().error).toBe(OTP_ISSUE_MISSING)
    })

    it('六格没填满时不提交', async () => {
        const bind = bindTotp().mockResolvedValueOnce(ISSUE_OLD)
        mount()
        await drive(() => view().start())
        bind.mockClear()

        typeCode('12')
        expect(await drive(() => view().submit())).toBe(false)

        expect(bind).not.toHaveBeenCalled()
        expect(view().error).toBe(OTP_INCOMPLETE)
    })

    it('提交带的是当次签发的种子；成功后这一轮种子与六格一起清空', async () => {
        const onDone = vi.fn()
        const bind = bindTotp().mockResolvedValueOnce(ISSUE_OLD)
        mount({ onDone })
        await drive(() => view().start())
        typeCode()

        bind.mockResolvedValueOnce({ ok: true, totp_enabled: true })
        const ok = await drive(() => view().submit())

        expect(ok).toBe(true)
        expect(bind).toHaveBeenLastCalledWith({ secret: ISSUE_OLD.secret, code: '123456' })
        expect(onDone).toHaveBeenCalledTimes(1)
        expect(view().issue).toBeNull()
        expect(view().digits.join('')).toBe('')
        expect(view().error).toBeNull()
    })

    it('提交失败：种子留着、错误上屏、回调不触发，还能再试一次', async () => {
        const onDone = vi.fn()
        const fallbackOnFailure = vi.fn(() => false)
        const bind = bindTotp().mockResolvedValueOnce(ISSUE_OLD)
        mount({ onDone, onFailure: fallbackOnFailure })
        await drive(() => view().start())
        typeCode()

        bind.mockRejectedValueOnce(new Error('动态码不正确，请重新输入'))
        expect(await drive(() => view().submit())).toBe(false)

        expect(view().issue).toEqual(ISSUE_OLD)
        expect(view().error).toBe('动态码不正确，请重新输入')
        expect(onDone).not.toHaveBeenCalled()
        expect(view().busy).toBe(false)
    })
})
