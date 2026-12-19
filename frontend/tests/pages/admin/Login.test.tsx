import { readFileSync } from 'node:fs'

import { describe, expect, it, vi } from 'vitest'
import { renderToStaticMarkup } from 'react-dom/server'
import { MemoryRouter } from 'react-router-dom'

import { AdminApiError } from '@/services/adminApi'
import { createRenderHarness, withHarnessHooks } from '../../test/renderHarness'
import AdminLogin, { buildLoginPayload, totpRequired } from '@/pages/admin/Login'
import AdminOnboarding from '@/pages/admin/Onboarding'

const LOGIN_SOURCE = readFileSync(new URL('../../../src/pages/admin/Login.tsx', import.meta.url), 'utf8')

function render(ui: JSX.Element) {
    return renderToStaticMarkup(<MemoryRouter>{ui}</MemoryRouter>)
}

describe('运营端登录页', () => {
    const html = render(<AdminLogin />)

    it('keeps the static reference class names', () => {
        for (const className of [
            'admin-login-wrap',
            'admin-login-card',
            'admin-login-brand',
            'admin-brand-mark',
            'admin-login-title',
            'admin-login-sub',
            'card-head',
            'card-title',
            'icon-chip chip-amber',
            'card-hint',
            'field-label',
            'input-wrap w-full',
            'input-clear',
            'admin-captcha-row',
            'admin-captcha',
            'icon-btn tip',
            'btn btn-primary w-full mt-16',
            'login-foot',
            'foot-note',
        ]) {
            expect(html).toContain(className)
        }
    })

    it('renders the captcha input with the reference copy and tooltip', () => {
        expect(html).toContain('placeholder="请输入右侧 4 位字符"')
        expect(html).toContain('data-tip="换一张"')
        expect(html).toContain('验证码由服务端生成，120 秒有效，输错或超时请点击刷新')
        expect(html).toContain('连续 5 次密码错误，账号将锁定 15 分钟')
    })

    it('points the captcha image at the admin captcha endpoint', () => {
        expect(html).toContain('/admin/api/login/captcha')
        expect(html).toContain('width="108"')
        expect(html).toContain('height="38"')
    })

    it('shows no demo data', () => {
        expect(html).not.toContain('admin***@example.com')
        expect(html).not.toContain('captcha-sample.png')
        expect(html).not.toContain('演示数据')
    })
})

describe('运营端登录页 · 动态码区', () => {
    const html = render(<AdminLogin />)

    it('未登录时默认不渲染六格动态码（账号没启用就不能被要求填）', () => {
        expect(html).not.toContain('admin-otp')
        expect(html).not.toContain('该账号已开启动态验证器')
    })

    it('不再提供手动切动态码的入口：按钮已删，第二步只由后端 required 触发', () => {
        expect(html).not.toContain('已开启动态验证器')
        expect(LOGIN_SOURCE).not.toContain('openTotp')
    })

    it('动态码为空时不上行该字段，填了才带上去', () => {
        const blank = buildLoginPayload('ops@example.com', 'pw', 'ABCD', '')
        expect(blank).toEqual({ email: 'ops@example.com', password: 'pw', captcha: 'ABCD' })
        expect('totp' in blank).toBe(false)

        const filled = buildLoginPayload('ops@example.com', 'pw', 'ABCD', ' 123456 ')
        expect(filled.totp).toBe('123456')
    })

    it('只有后端明确标了 required 才把动态码区亮出来', () => {
        expect(totpRequired(new AdminApiError('动态码不正确，请重新输入', 401, 'required'))).toBe(true)
        expect(totpRequired(new AdminApiError('账号或密码不正确，请核对后重试', 401))).toBe(false)
        expect(totpRequired(new AdminApiError('验证码不正确，请重新输入', 400))).toBe(false)
        expect(totpRequired(new Error('动态码不正确，请重新输入'))).toBe(false)
    })

    it('三类失败的文案互不相同，不共用一句笼统话术', () => {
        const messages = [
            new AdminApiError('动态码不正确，请重新输入', 401, 'required').message,
            new AdminApiError('账号或密码不正确，请核对后重试', 401).message,
            new AdminApiError('验证码不正确，请重新输入', 400).message,
        ]
        expect(new Set(messages).size).toBe(3)
    })

    it('验证码：图片尺寸不变，图片自身不再绑刷新，刷新只走「换一张」', () => {
        const at = LOGIN_SOURCE.indexOf('className="admin-captcha"')
        const tag = LOGIN_SOURCE.slice(at - 40, at + 160)
        expect(tag).toContain('width={108}')
        expect(tag).toContain('height={38}')
        expect(tag).not.toContain('onClick')
        expect(LOGIN_SOURCE).toContain('data-tip="换一张"')
        expect(LOGIN_SOURCE).not.toContain('style={{ width: 216')
    })
})

describe('首登引导页', () => {
    const html = render(<AdminOnboarding />)

    it('keeps the wide card and step strip of the static reference', () => {
        expect(html).toContain('admin-login-card admin-login-card-wide')
        expect(html).toContain('admin-steps')
        expect(html).toContain('admin-step active')
        expect(html).toContain('admin-step-no')
        expect(html).toContain('当前第 1 步')
    })

    it('renders the step strip and the first step card with its badge', () => {
        expect(html).toContain('① 修改初始密码')
        // 首登只有两步：第三步卡片整块删除后，页面上不再有这一步
        expect(html).not.toContain('③ 完成')
        expect(html).not.toContain('card card-soft is-pending mt-16')
        expect(html).toContain('badge badge-amber')
        expect((html.match(/admin-step-no/g) || []).length).toBe(2)
        // 第二步卡片按 step === 2 才画：首屏还停在第一步，整块不该出现
        expect(html).not.toContain('② 绑定动态验证器')
        // 步骤条不属于要隐藏的内容：第 2 项在，只是还没开始
        expect(html).toContain('<div class="admin-step"><span class="admin-step-no">2</span>绑定验证器</div>')
    })

    it('第一步不画 TOTP 区块：没有二维码位、没有占位密钥、没有六格动态码', () => {
        expect(html).not.toContain('admin-qr')
        expect(html).not.toContain('密钥读取中…')
        expect(html).not.toContain('———— ———— ————')
        expect(html).not.toContain('admin-otp')
        expect(html).not.toContain('maxLength="1"')
        expect(html).not.toContain('TOTP · 30 秒刷新')
        expect((html.match(/class="input" type="text" inputMode="numeric"/g) || []).length).toBe(0)
    })

    it('renders the strength bar and the password grid', () => {
        expect(html).toContain('grid-2')
        expect(html).toContain('bar mt-8')
        expect(html).toContain('需 ≥ 12 位')
    })
})

/**
 * 上面那几组读的是静态 SSR 字符串：跑不了 effect，也跨不了步。
 * 「跨到第 2 步才画 TOTP 区块」要在 node 里把页面真挂起来，因此这一组只在用例内部替换 react
 * （doMock + resetModules），不碰前面按 SSR 出字符串的断言。
 */
const ACCOUNT = {
    email: 'onboard@example.com',
    role: 'super_admin',
    permissions: ['*'],
    must_change_password: false,
    totp_enabled: false,
    admin_path: 'admin',
    session_hours: 12,
    lock_seconds_left: 0,
}

const TOTP_ISSUE = {
    secret: 'JBSWY3DPEHPK3PXPJBSWY3DPONBD01',
    display_secret: 'ONBD ONE1 TWO2',
    otpauth_uri: 'otpauth://totp/onboarding?secret=JBSWY3DPEHPK3PXPJBSWY3DPONBD01',
    totp_enabled: false,
    period: 30,
}

type HarnessNode = { type: unknown; props: Record<string, unknown> }
type Harness = ReturnType<typeof createRenderHarness>

const isNode = (value: unknown): value is HarnessNode =>
    typeof value === 'object' && value !== null && '$$typeof' in value && 'props' in value

function walk(node: unknown, out: HarnessNode[] = []): HarnessNode[] {
    if (Array.isArray(node)) {
        node.forEach((item) => walk(item, out))
        return out
    }
    if (!isNode(node)) return out
    out.push(node)
    Object.values(node.props).forEach((value) => walk(value, out))
    return out
}

const markupOf = (harness: Harness) => renderToStaticMarkup(harness.tree() as JSX.Element)

async function settleHarness(harness: Harness) {
    for (let turn = 0; turn < 20; turn += 1) {
        await Promise.resolve()
        if (harness.dirty()) harness.round()
    }
}

function nodeById(harness: Harness, id: string): HarnessNode {
    const found = walk(harness.tree()).filter((el) => el.type === 'input' && el.props.id === id)
    expect(found, `页面上找不到输入框 #${id}`).toHaveLength(1)
    return found[0]
}

function nodeByType(harness: Harness, type: string): HarnessNode {
    const found = walk(harness.tree()).filter((el) => el.type === type)
    expect(found, `页面上找不到 <${type}>`).toHaveLength(1)
    return found[0]
}

describe('首登引导页 · 第二步才画 TOTP 区块', () => {
    it('改密成功跨到第 2 步后，二维码位与六格动态码出现', async () => {
        vi.resetModules()
        const harness = createRenderHarness()
        const navigate = vi.fn()
        vi.doMock('react', async (importOriginal) => ({
            ...withHarnessHooks(await importOriginal<typeof import('react')>(), harness),
            useRef: (initial: unknown) => ({ current: initial }),
        }))
        vi.doMock('react-router-dom', () => ({ useNavigate: () => navigate }))

        const { adminApi } = await import('@/services/adminApi')
        vi.spyOn(adminApi, 'me')
            .mockResolvedValueOnce({ ...ACCOUNT, must_change_password: true } as never)
            .mockResolvedValue({ ...ACCOUNT, must_change_password: false } as never)
        vi.spyOn(adminApi, 'changePassword').mockResolvedValue({ ok: true } as never)
        vi.spyOn(adminApi, 'bindTotp').mockResolvedValue(TOTP_ISSUE as never)

        const { default: OnboardingPage } = await import('@/pages/admin/Onboarding')
        harness.mount(OnboardingPage as unknown as () => unknown)
        harness.round()
        await settleHarness(harness)

        // 第一步：TOTP 区块整块不在，页面上只剩改密
        const first = markupOf(harness)
        expect(first).toContain('当前第 1 步')
        expect(first).not.toContain('admin-qr')
        expect(first).not.toContain('———— ———— ————')
        expect(first).not.toContain('maxLength="1"')

        // 改密成功 → 第二步
        const typeInto = (id: string, value: string) => {
            ;(nodeById(harness, id).props.onChange as (ev: { target: { value: string } }) => void)({
                target: { value },
            })
            harness.round()
        }
        typeInto('admin-new-password', 'Str0ng-Passw0rd!')
        typeInto('admin-confirm-password', 'Str0ng-Passw0rd!')
        ;(nodeByType(harness, 'form').props.onSubmit as (ev: { preventDefault: () => void }) => void)({
            preventDefault: () => {},
        })
        harness.round()
        await settleHarness(harness)

        const second = markupOf(harness)
        expect(second).toContain('当前第 2 步')
        expect(second).toContain('② 绑定动态验证器')
        expect(second).toContain('<div class="admin-qr">')
        expect(second).toContain('aria-label="动态验证器绑定二维码"')
        expect(second).toContain(TOTP_ISSUE.display_secret)
        expect(second).not.toContain('———— ———— ————')
        expect(second).toContain('admin-otp')
        expect((second.match(/maxLength="1"/g) || []).length).toBe(6)
    })
})

/**
 * 登录两段式：账号卡 → （后端回 X-TA-Totp: required）→ 独立的动态码卡。
 * 这一组要和真状态机打交道，因此和首登引导页那组一样，在用例内部替换 react 的 hooks。
 */
describe('运营端登录页 · 两段式（账号卡 → 动态码卡）', () => {
    type Node = { type: unknown; props: Record<string, unknown> }

    const ACCOUNT_INFO = {
        email: 'ops@example.com',
        role: 'super_admin',
        permissions: ['*'],
        must_change_password: false,
        totp_enabled: true,
    }

    const SESSION = {
        token: 'token-value',
        token_type: 'bearer',
        expires_in: 3600,
        admin_path: 'admin',
        account: ACCOUNT_INFO,
    }

    const otpCount = (markup: string) => (markup.match(/aria-label="动态码第 /g) || []).length
    const inputCount = (markup: string, id: string) => (markup.match(new RegExp(`id="${id}"`, 'g')) || []).length

    async function mountLogin() {
        vi.resetModules()
        const harness = createRenderHarness()
        const navigate = vi.fn()
        vi.doMock('react', async (importOriginal) => ({
            ...withHarnessHooks(await importOriginal<typeof import('react')>(), harness),
            useRef: (initial: unknown) => ({ current: initial }),
        }))
        vi.doMock('react-router-dom', () => ({ useNavigate: () => navigate }))

        // resetModules 之后要用**这一份**模块实例里的 AdminApiError：
        // 文件顶部的静态导入属于重置前那份，拿它 instanceof 判不进页面里的 totpRequired。
        const { adminApi, AdminApiError: ApiError } = await import('@/services/adminApi')
        const login = vi.spyOn(adminApi, 'login')
        const { default: LoginPage } = await import('@/pages/admin/Login')
        harness.mount(LoginPage as unknown as () => unknown)
        harness.round()
        await settleHarness(harness)
        return { harness, navigate, login, ApiError }
    }

    /** 走真实的第一段：后端回 required 后页面自己切到第二张卡。 */
    async function enterSecondStep(mounted: Awaited<ReturnType<typeof mountLogin>>) {
        mounted.login.mockRejectedValueOnce(new mounted.ApiError('动态码不正确，请重新输入', 401, 'required'))
        typeInto(mounted.harness, 'admin-email', 'ops@example.com')
        typeInto(mounted.harness, 'admin-password', 'Init-Passw0rd!2026')
        typeInto(mounted.harness, 'admin-captcha', 'ABCD')
        submitForm(mounted.harness)
        await settleHarness(mounted.harness)
    }

    function typeInto(harness: ReturnType<typeof createRenderHarness>, id: string, value: string) {
        const found = walk(harness.tree()).filter((el) => el.type === 'input' && el.props.id === id)
        expect(found, `页面上找不到输入框 #${id}`).toHaveLength(1)
        ;(found[0].props.onChange as (ev: { target: { value: string } }) => void)({ target: { value } })
        harness.round()
    }

    function submitForm(harness: ReturnType<typeof createRenderHarness>) {
        const forms = walk(harness.tree()).filter((el) => el.type === 'form')
        expect(forms).toHaveLength(1)
        ;(forms[0].props.onSubmit as (ev: { preventDefault: () => void }) => void)({ preventDefault: () => {} })
        harness.round()
    }

    function clickButton(harness: ReturnType<typeof createRenderHarness>, text: string) {
        const found = walk(harness.tree()).filter(
            (el) => el.type === 'button' && String(el.props.children) === text,
        ) as Node[]
        expect(found, `页面上找不到按钮「${text}」`).toHaveLength(1)
        ;(found[0].props.onClick as () => void)()
        harness.round()
    }

    function fillOtp(harness: ReturnType<typeof createRenderHarness>, code: string) {
        const inputs = walk(harness.tree()).filter(
            (el) => el.type === 'input' && String(el.props['aria-label'] || '').startsWith('动态码第'),
        )
        expect(inputs).toHaveLength(6)
        code.split('').forEach((digit, index) => {
            ;(inputs[index].props.onChange as (ev: { target: { value: string } }) => void)({ target: { value: digit } })
            harness.round()
        })
    }

    it('未开二验的账号：一次提交直接拿 token，页面上一个动态码输入框都没有', async () => {
        const { harness, navigate, login } = await mountLogin()
        login.mockResolvedValueOnce(SESSION as never)

        const first = markupOf(harness)
        expect(first).toContain('运营账号登录')
        expect(inputCount(first, 'admin-email')).toBe(1)
        expect(inputCount(first, 'admin-password')).toBe(1)
        expect(inputCount(first, 'admin-captcha')).toBe(1)
        expect(otpCount(first)).toBe(0)

        typeInto(harness, 'admin-email', 'ops@example.com')
        typeInto(harness, 'admin-password', 'Init-Passw0rd!2026')
        typeInto(harness, 'admin-captcha', 'ABCD')
        submitForm(harness)
        await settleHarness(harness)

        expect(login).toHaveBeenCalledTimes(1)
        expect(login.mock.calls[0][0]).toEqual({
            email: 'ops@example.com',
            password: 'Init-Passw0rd!2026',
            captcha: 'ABCD',
        })
        expect(navigate).toHaveBeenCalled()
        expect(otpCount(markupOf(harness))).toBe(0)
    })

    it('已开二验的账号：第一卡没有动态码框，后端回 required 后切第二张卡且账号框收起', async () => {
        const { harness, navigate, login, ApiError } = await mountLogin()
        login.mockRejectedValueOnce(new ApiError('动态码不正确，请重新输入', 401, 'required'))

        typeInto(harness, 'admin-email', 'ops@example.com')
        typeInto(harness, 'admin-password', 'Init-Passw0rd!2026')
        typeInto(harness, 'admin-captcha', 'ABCD')
        expect(otpCount(markupOf(harness))).toBe(0)
        submitForm(harness)
        await settleHarness(harness)

        // 第一段只交账号口令与验证码，不带 totp
        expect(login.mock.calls[0][0]).toEqual({
            email: 'ops@example.com',
            password: 'Init-Passw0rd!2026',
            captcha: 'ABCD',
        })
        expect(navigate).not.toHaveBeenCalled()

        const second = markupOf(harness)
        expect(second).toContain('动态码验证')
        expect(second).toContain('返回上一步')
        expect(inputCount(second, 'admin-email')).toBe(0)
        expect(inputCount(second, 'admin-password')).toBe(0)
        expect(otpCount(second)).toBe(6)
        // 第一段的 401 是「要动态码」，不是一次失败：不摆错误文案
        expect(second).not.toContain('admin-alert')
    })

    it('第二张卡提交时带上填好的动态码，第二步不再有验证码输入框', async () => {
        const mounted = await mountLogin()
        const { harness, navigate, login } = mounted
        await enterSecondStep(mounted)

        const second = markupOf(harness)
        expect(inputCount(second, 'admin-captcha')).toBe(0)
        expect(second).not.toContain('admin-captcha-row')
        expect(second).not.toContain('验证码由服务端生成')

        login.mockResolvedValueOnce(SESSION as never)
        fillOtp(harness, '123456')
        submitForm(harness)
        await settleHarness(harness)

        expect(login).toHaveBeenCalledTimes(2)
        expect(login.mock.calls[1][0]).toEqual({
            email: 'ops@example.com',
            password: 'Init-Passw0rd!2026',
            captcha: '',
            totp: '123456',
        })
        expect(navigate).toHaveBeenCalled()
    })

    it('第二张卡输错码：留在第二张卡并显示动态码文案，动态码框仍是 6 个', async () => {
        const mounted = await mountLogin()
        const { harness, login } = mounted
        await enterSecondStep(mounted)

        login.mockRejectedValueOnce(new mounted.ApiError('动态码不正确，请重新输入', 401, 'required'))
        fillOtp(harness, '000000')
        submitForm(harness)
        await settleHarness(harness)

        const markup = markupOf(harness)
        expect(markup).toContain('动态码验证')
        expect(markup).toContain('admin-alert')
        expect(markup).toContain('动态码不正确，请重新输入')
        expect(otpCount(markup)).toBe(6)
        // 第二步不再画验证码：重试不会出现第二个输入框，也不会再被验证码拦住
        expect(inputCount(markup, 'admin-captcha')).toBe(0)
    })

    it('第二张卡遇到 400 验证码错误：回到账号卡，验证码可重新填写', async () => {
        const mounted = await mountLogin()
        const { harness, login } = mounted
        await enterSecondStep(mounted)

        login.mockRejectedValueOnce(new mounted.ApiError('验证码已失效，请点击刷新后重试', 400))
        fillOtp(harness, '123456')
        submitForm(harness)
        await settleHarness(harness)

        const markup = markupOf(harness)
        expect(markup).toContain('运营账号登录')
        expect(inputCount(markup, 'admin-captcha')).toBe(1)
        expect(markup).toContain('验证码已失效，请点击刷新后重试')
        expect(otpCount(markup)).toBe(0)
    })

    it('第二张卡的其它 400 不误退回第一步：留在动态码卡上显示原因', async () => {
        const mounted = await mountLogin()
        const { harness, login } = mounted
        await enterSecondStep(mounted)

        login.mockRejectedValueOnce(new mounted.ApiError('邮箱格式不正确', 400))
        fillOtp(harness, '123456')
        submitForm(harness)
        await settleHarness(harness)

        const markup = markupOf(harness)
        expect(markup).toContain('动态码验证')
        expect(markup).toContain('邮箱格式不正确')
        expect(inputCount(markup, 'admin-captcha')).toBe(0)
        expect(otpCount(markup)).toBe(6)
    })

    it('返回上一步：回到账号卡，动态码框归零，验证码重解', async () => {
        const mounted = await mountLogin()
        const { harness } = mounted
        await enterSecondStep(mounted)
        expect(otpCount(markupOf(harness))).toBe(6)

        clickButton(harness, '返回上一步')
        await settleHarness(harness)

        const back = markupOf(harness)
        expect(back).toContain('运营账号登录')
        expect(inputCount(back, 'admin-email')).toBe(1)
        expect(otpCount(back)).toBe(0)
        expect(back).not.toContain('返回上一步')
        // 账号与口令保留，验证码清空（一次性，必须重解）
        expect(back).toContain('value="ops@example.com"')
        expect((back.match(/id="admin-captcha"[^>]*value=""/g) || []).length).toBe(1)
    })

    /** 六格动态码：位序按 aria-label 排。 */
    const otpInputsOf = (harness: ReturnType<typeof createRenderHarness>) =>
        walk(harness.tree()).filter(
            (el) => el.type === 'input' && String(el.props['aria-label'] || '').startsWith('动态码第'),
        )

    const otpValue = (harness: ReturnType<typeof createRenderHarness>) =>
        otpInputsOf(harness).map((el) => String(el.props.value ?? '')).join('')

    /** 真粘贴：浏览器会先按 maxLength=1 把内容截成 1 位，页面必须自己在 onPaste 里取原文。 */
    function pasteInto(harness: ReturnType<typeof createRenderHarness>, index: number, text: string) {
        const inputs = otpInputsOf(harness)
        expect(inputs).toHaveLength(6)
        const prevented = vi.fn()
        ;(inputs[index].props.onPaste as (ev: unknown) => void)({
            clipboardData: { getData: () => text },
            preventDefault: prevented,
        })
        harness.round()
        return prevented
    }

    function pressBackspace(harness: ReturnType<typeof createRenderHarness>, index: number) {
        const inputs = otpInputsOf(harness)
        expect(inputs).toHaveLength(6)
        const prevented = vi.fn()
        ;(inputs[index].props.onKeyDown as (ev: unknown) => void)({ key: 'Backspace', preventDefault: prevented })
        harness.round()
        return prevented
    }

    it('整串数字从 change 进来时逐格分发，不是只剩最后一位', async () => {
        const mounted = await mountLogin()
        const { harness } = mounted
        await enterSecondStep(mounted)

        const inputs = otpInputsOf(harness)
        expect(inputs).toHaveLength(6)
        // 自动填充 / 一次性把整串塞进第一个格子的路径
        ;(inputs[0].props.onChange as (ev: { target: { value: string } }) => void)({ target: { value: '123456' } })
        harness.round()

        expect(otpValue(harness), '6 位码要按格填满').toBe('123456')
    })

    it('把验证器里的 6 位码粘进第一格：自己接管粘贴并逐格填满，超长截断', async () => {
        const mounted = await mountLogin()
        const { harness } = mounted
        await enterSecondStep(mounted)

        const prevented = pasteInto(harness, 0, '123456')
        expect(prevented, '整串粘贴必须自己接管，否则浏览器按 1 格截断').toHaveBeenCalled()
        expect(otpValue(harness)).toBe('123456')

        // 粘错重来：返回第一步后再由 required 切回第二张卡，从第 3 格粘，只填 4 格，不越界
        clickButton(harness, '返回上一步')
        await enterSecondStep(mounted)
        pasteInto(harness, 2, '123456')
        expect(otpValue(harness), '超出 6 格的位截断，不从第 7 格溢出').toBe('1234')
    })

    it('粘进来的码能直接提交上行，不用再逐格补', async () => {
        const mounted = await mountLogin()
        const { harness, login, navigate } = mounted
        await enterSecondStep(mounted)
        login.mockResolvedValueOnce(SESSION as never)

        pasteInto(harness, 0, '123 456')
        submitForm(harness)
        await settleHarness(harness)

        expect(login.mock.calls[1][0]).toEqual({
            email: 'ops@example.com',
            password: 'Init-Passw0rd!2026',
            captcha: '',
            totp: '123456',
        })
        expect(navigate).toHaveBeenCalled()
    })

    it('退格在格间回退：先清本格，本格空了再清上一格', async () => {
        const mounted = await mountLogin()
        const { harness } = mounted
        await enterSecondStep(mounted)
        fillOtp(harness, '123456')
        expect(otpValue(harness)).toBe('123456')

        const prevented = pressBackspace(harness, 5)
        expect(prevented, '退格由页面自己接管，状态只走一份').toHaveBeenCalled()
        expect(otpValue(harness), '第 6 格清空').toBe('12345')

        pressBackspace(harness, 5)
        expect(otpValue(harness), '本格已空 → 退回上一格并清掉它').toBe('1234')

        // 焦点位置在元素树里读不到（ref 回调不在脚手架里跑），按源码判据核对：退格把焦点移到上一格
        expect(LOGIN_SOURCE).toContain('otpInputs.current[index - 1]?.focus()')
        expect(LOGIN_SOURCE).toContain('onKeyDown={(event) => onDigitKeyDown(index, event)}')
        expect(LOGIN_SOURCE).toContain("if (event.key !== 'Backspace') return")
    })

    it('账号卡上没有手动切动态码的入口：未登录 0 个动态码框，只有后端 required 才切卡', async () => {
        const mounted = await mountLogin()
        const { harness } = mounted
        expect(otpCount(markupOf(harness))).toBe(0)
        expect(markupOf(harness)).not.toContain('已开启动态验证器')
        await enterSecondStep(mounted)
        const markup = markupOf(harness)
        expect(markup).toContain('动态码验证')
        expect(otpCount(markup)).toBe(6)
        expect(inputCount(markup, 'admin-email')).toBe(0)
    })
})
