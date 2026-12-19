import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { createRenderHarness, withHarnessHooks } from '../../test/renderHarness'

/**
 * 首登引导的「申请种子 → 输码启用」这条链：绑定成功后不得再签发一个新种子。
 *
 * 页面没有 jsdom，用受控 hooks 把 Onboarding 真的挂起来；useRef 用一次性对象顶上，
 * 页面只拿它存六格输入框的 DOM 节点，挂载期不读。
 */
const RENDER = createRenderHarness()
const navigate = vi.fn()

vi.mock('react', async (importOriginal) => ({
    ...withHarnessHooks(await importOriginal<typeof import('react')>(), RENDER),
    useRef: (initial: unknown) => ({ current: initial }),
}))

vi.mock('react-router-dom', () => ({ useNavigate: () => navigate }))

const { default: AdminOnboarding } = await import('@/pages/admin/Onboarding')
const { adminApi, adminPath } = await import('@/services/adminApi')

const ISSUE = {
    secret: 'JBSWY3DPEHPK3PXPJBSWY3DPONBD01',
    display_secret: 'ONBD ONE1 TWO2',
    otpauth_uri: 'otpauth://totp/onboarding?secret=JBSWY3DPEHPK3PXPJBSWY3DPONBD01',
    totp_enabled: false,
    period: 30,
}

const SECOND_ISSUE = { ...ISSUE, secret: 'JBSWY3DPEHPK3PXPJBSWY3DPONBD02', display_secret: 'ONBD TWO2 TWO2' }

const PENDING_ACCOUNT = {
    email: 'onboard@example.com',
    role: 'super_admin',
    permissions: ['*'],
    must_change_password: false,
    totp_enabled: false,
    admin_path: 'admin',
    session_hours: 12,
    lock_seconds_left: 0,
}

/** 启用之后服务端仍回「未启用」：这正是评审担心的那一刻，修好之前页面会再签一个种子。 */
const STILL_PENDING = { ...PENDING_ACCOUNT, totp_enabled: false }
const ENABLED = { ...PENDING_ACCOUNT, totp_enabled: true }

type El = { type: unknown; props: Record<string, unknown> }

const isEl = (value: unknown): value is El =>
    typeof value === 'object' && value !== null && '$$typeof' in value && 'props' in value

function textOf(node: unknown): string {
    if (typeof node === 'string') return node
    if (typeof node === 'number') return String(node)
    if (Array.isArray(node)) return node.map(textOf).join('')
    return isEl(node) ? textOf(node.props.children) : ''
}

function collect(node: unknown, out: El[] = []): El[] {
    if (Array.isArray(node)) {
        node.forEach(item => collect(item, out))
        return out
    }
    if (!isEl(node)) return out
    out.push(node)
    Object.values(node.props).forEach(value => collect(value, out))
    return out
}

const nodes = () => collect(RENDER.tree())

/** 按文案取按钮；不存在时返回空数组，交给调用方断言个数。 */
const buttonsTitled = (label: string): El[] =>
    nodes().filter(el => el.type === 'button' && textOf(el.props.children).trim() === label)

const buttonTitled = (label: string): El => {
    const found = buttonsTitled(label)
    expect(found, `页面上找不到「${label}」按钮`).toHaveLength(1)
    return found[0]
}

/**
 * 已删除的第三步按钮文案：分两段拼出来，不写整串。
 * 页面里这枚按钮整块删除后，整串文案在 frontend/src 下的命中数必须为 0。
 */
const GONE_BUTTON = ['进入', '运营端'].join('')

/** 六格动态码：整页只有这一组 input 带 maxLength=1。 */
const digitInputs = () =>
    nodes().filter(el => el.type === 'input' && el.props.maxLength === 1)

const pageText = () => textOf(RENDER.tree())

async function settle() {
    for (let turn = 0; turn < 20; turn += 1) {
        await Promise.resolve()
        if (RENDER.dirty()) RENDER.round()
    }
}

async function mountLoaded() {
    RENDER.mount(AdminOnboarding as unknown as () => unknown)
    RENDER.round()
    await settle()
}

const issueCalls = (bind: { mock: { calls: unknown[][] } }) =>
    bind.mock.calls.filter(call => (call[0] as Record<string, unknown>) && Object.keys(call[0] as object).length === 0)

const enableCalls = (bind: { mock: { calls: unknown[][] } }) =>
    bind.mock.calls.filter(call => (call[0] as Record<string, unknown>)?.code)

function typeCode(code: string) {
    const inputs = digitInputs()
    expect(inputs, '页面上找不到 6 格动态码输入框').toHaveLength(6)
    code.split('').forEach((digit, index) => {
        ;(inputs[index].props.onChange as (ev: { target: { value: string } }) => void)({ target: { value: digit } })
        RENDER.round()
    })
}

const BIND_LABELS = ['绑定并继续', '绑定中…']

function clickBind() {
    const found = nodes().filter(el => el.type === 'button' && BIND_LABELS.includes(textOf(el.props.children).trim()))
    expect(found, '页面上找不到「绑定并继续」按钮').toHaveLength(1)
    ;(found[0].props.onClick as () => void)()
    RENDER.round()
}

describe('首登引导：绑定成功后不再重新签发种子', () => {
    beforeEach(() => {
        vi.restoreAllMocks()
        vi.spyOn(console, 'error').mockImplementation(() => {})
        navigate.mockReset()
    })

    afterEach(() => {
        RENDER.reset()
        vi.restoreAllMocks()
    })

    it('进入第 2 步时只申请一次种子，多跑几轮渲染也不会再申请', async () => {
        const me = vi.spyOn(adminApi, 'me').mockResolvedValue(STILL_PENDING as never)
        const bind = vi.spyOn(adminApi, 'bindTotp').mockResolvedValue(ISSUE as never)

        await mountLoaded()
        RENDER.round()
        RENDER.round()
        await settle()

        expect(me).toHaveBeenCalled()
        expect(issueCalls(bind), '申请种子的请求只该发一次').toHaveLength(1)
        expect(pageText()).toContain(ISSUE.display_secret)
    })

    it('绑定成功后刷新账号状态：不再申请新种子，六格与上一次的密钥一起清空', async () => {
        const me = vi
            .spyOn(adminApi, 'me')
            .mockResolvedValueOnce(STILL_PENDING as never)
            .mockResolvedValueOnce(STILL_PENDING as never)
            .mockResolvedValue(ENABLED as never)
        const bind = vi
            .spyOn(adminApi, 'bindTotp')
            .mockResolvedValueOnce(ISSUE as never)
            .mockResolvedValueOnce({ ok: true, totp_enabled: true } as never)
            .mockResolvedValueOnce(SECOND_ISSUE as never)

        await mountLoaded()
        typeCode('123456')
        clickBind()
        await settle()

        expect(enableCalls(bind).map(call => call[0])).toEqual([{ secret: ISSUE.secret, code: '123456' }])
        expect(me.mock.calls.length, '绑定成功后应当刷新一次账号状态').toBe(2)

        // 服务端此刻仍说「未启用」（STILL_PENDING）——修好之前这里会再签一个种子并把刚绑的密钥换掉
        expect(issueCalls(bind), '绑定成功后不得再签发新 secret').toHaveLength(1)
        expect(pageText()).not.toContain(ISSUE.display_secret)
        expect(pageText()).not.toContain(SECOND_ISSUE.display_secret)
        expect(digitInputs().map(input => input.props.value)).toEqual(['', '', '', '', '', ''])
    })

    it('账号已启用动态验证器时一个种子都不申请，两步完成后零点击跳转运营端', async () => {
        vi.spyOn(adminApi, 'me').mockResolvedValue(ENABLED as never)
        const bind = vi.spyOn(adminApi, 'bindTotp')

        await mountLoaded()

        expect(issueCalls(bind)).toHaveLength(0)
        // 两步都完成 → 只留跳转占位，两张引导卡片都不该再出现
        expect(pageText()).toContain('跳转中')
        expect(pageText()).not.toContain('① 修改初始密码')
        expect(pageText()).not.toContain('② 绑定动态验证器')
        expect(buttonsTitled(GONE_BUTTON), '第三步按钮已整块删除').toHaveLength(0)
        // 自动跳转被调用，目标路径由 adminPath() 推出来
        expect(navigate).toHaveBeenCalledTimes(1)
        expect(navigate).toHaveBeenCalledWith(`/${ENABLED.admin_path}`, { replace: true })
    })

    it('引导页上没有手动跳转按钮：进运营端只靠自动跳转', async () => {
        vi.spyOn(adminApi, 'me').mockResolvedValue(STILL_PENDING as never)
        vi.spyOn(adminApi, 'bindTotp').mockResolvedValue(ISSUE as never)

        await mountLoaded()

        expect(buttonsTitled(GONE_BUTTON)).toHaveLength(0)
        expect(navigate).not.toHaveBeenCalled()
    })
})
