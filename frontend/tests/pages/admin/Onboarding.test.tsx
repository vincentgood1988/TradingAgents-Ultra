import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { createRenderHarness, withHarnessHooks } from '../../test/renderHarness'

/**
 * 首登引导的两步「做完就消失」与完成后的自动跳转。
 *
 * 页面没有 jsdom，用受控 hooks 把 Onboarding 真的挂起来看渲染出来的元素树：
 * 做完的步骤卡片必须从树上消失，两步都完成后只剩跳转占位，不留空白页。
 */
const RENDER = createRenderHarness()
const navigate = vi.fn()

vi.mock('react', async (importOriginal) => ({
    ...withHarnessHooks(await importOriginal<typeof import('react')>(), RENDER),
    useRef: (initial: unknown) => ({ current: initial }),
}))

vi.mock('react-router-dom', () => ({ useNavigate: () => navigate }))

const { default: AdminOnboarding } = await import('@/pages/admin/Onboarding')
const { default: AdminQr } = await import('@/pages/admin/AdminQr')
const { adminApi, adminPath } = await import('@/services/adminApi')

const ISSUE = {
    secret: 'JBSWY3DPEHPK3PXPJBSWY3DPONBD01',
    display_secret: 'ONBD ONE1 TWO2',
    otpauth_uri: 'otpauth://totp/onboarding?secret=JBSWY3DPEHPK3PXPJBSWY3DPONBD01',
    totp_enabled: false,
    period: 30,
}

const BASE_ACCOUNT = {
    email: 'onboard@example.com',
    role: 'super_admin',
    permissions: ['*'],
    must_change_password: false,
    totp_enabled: false,
    admin_path: 'admin',
    session_hours: 12,
    lock_seconds_left: 0,
}

/** 刚登录的新账号：初始密码还没换。 */
const MUST_CHANGE = { ...BASE_ACCOUNT, must_change_password: true }
/** 改密完成、还没绑验证器。 */
const PASSWORD_DONE = { ...BASE_ACCOUNT, must_change_password: false, totp_enabled: false }
/** 两步都完成。 */
const FINISHED = { ...BASE_ACCOUNT, must_change_password: false, totp_enabled: true, admin_path: 'ta' }
/** 全局二次验证开关关掉（me().totp_required=false）：账号没绑验证器，这一步也该算完成。 */
const TOTP_OFF = { ...BASE_ACCOUNT, totp_required: false }
/** 同上，但初始密码还没换：只有绑验证器这一步被免掉，改密仍要拦。 */
const TOTP_OFF_MUST_CHANGE = { ...MUST_CHANGE, totp_required: false }

const NEW_PASSWORD = 'Str0ng-Passw0rd!'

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
const pageText = () => textOf(RENDER.tree())

const inputById = (id: string): El => {
    const found = nodes().filter(el => el.type === 'input' && el.props.id === id)
    expect(found, `页面上找不到输入框 #${id}`).toHaveLength(1)
    return found[0]
}

const typeInto = (id: string, value: string) => {
    ;(inputById(id).props.onChange as (ev: { target: { value: string } }) => void)({ target: { value } })
    RENDER.round()
}

const submitPasswordForm = () => {
    const form = nodes().filter(el => el.type === 'form')
    expect(form, '页面上找不到改密表单').toHaveLength(1)
    ;(form[0].props.onSubmit as (ev: { preventDefault: () => void }) => void)({ preventDefault: () => {} })
    RENDER.round()
}

/** 六格动态码：整页只有这一组 input 带 maxLength=1。 */
const digitInputs = () => nodes().filter(el => el.type === 'input' && el.props.maxLength === 1)

/** 二维码：AdminQr 组件元素，或它自己会画出来的 svg / img，或外壳节点 admin-qr。 */
const qrNodes = () =>
    nodes().filter(
        el =>
            el.type === AdminQr ||
            el.type === 'svg' ||
            el.type === 'img' ||
            (typeof el.props.className === 'string' && el.props.className.split(' ').includes('admin-qr'))
    )

/** 步骤条的一项：类名只有未开始 / 进行中 / 已完成三种真实形态。 */
const stepItems = () =>
    nodes().filter(
        el =>
            typeof el.props.className === 'string' &&
            ['admin-step', 'admin-step active', 'admin-step done'].includes(el.props.className as string)
    )

/** 没拿到签发结果时密钥位的占位文案，第一步不该出现。 */
const SECRET_PLACEHOLDER = '———— ———— ————'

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

describe('首登引导：做完的步骤不再渲染，两步完成后自动跳转', () => {
    beforeEach(() => {
        vi.restoreAllMocks()
        vi.spyOn(console, 'error').mockImplementation(() => {})
        vi.spyOn(adminApi, 'bindTotp').mockResolvedValue(ISSUE as never)
        navigate.mockReset()
    })

    afterEach(() => {
        RENDER.reset()
        vi.restoreAllMocks()
    })

    it('⓪ 首登第一步：不画二维码、不留占位密钥、没有 6 位动态码，步骤条第 2 项仍在', async () => {
        vi.spyOn(adminApi, 'me').mockResolvedValue(MUST_CHANGE as never)
        const bind = vi.spyOn(adminApi, 'bindTotp')

        await mountLoaded()

        expect(pageText()).toContain('当前第 1 步')
        // ① 页面上没有二维码元素；② 没有占位密钥；③ 没有 6 格动态码输入框
        expect(qrNodes(), '第一步不该画二维码').toHaveLength(0)
        expect(pageText(), '第一步不该出现占位密钥').not.toContain(SECRET_PLACEHOLDER)
        expect(digitInputs(), '第一步不该有 6 位动态码输入框').toHaveLength(0)
        // ④ 步骤条不属于要隐藏的内容：第 2 项还在，只是还没开始
        const strip = stepItems()
        expect(strip, '步骤条仍按两档显示').toHaveLength(2)
        expect(textOf(strip[1].props.children)).toContain('绑定验证器')
        expect(strip[1].props.className, '第 2 步是未开始态').toBe('admin-step')
        expect(bind, '第一步不申请种子').not.toHaveBeenCalled()
    })

    it('⓪b 改密成功后第二步渲染出二维码与 6 位动态码输入框', async () => {
        vi.spyOn(adminApi, 'me')
            .mockResolvedValueOnce(MUST_CHANGE as never)
            .mockResolvedValue(PASSWORD_DONE as never)
        vi.spyOn(adminApi, 'changePassword').mockResolvedValue({ ok: true } as never)
        const bind = vi.spyOn(adminApi, 'bindTotp').mockResolvedValue(ISSUE as never)

        await mountLoaded()
        expect(qrNodes(), '改密前不该画二维码').toHaveLength(0)

        typeInto('admin-new-password', NEW_PASSWORD)
        typeInto('admin-confirm-password', NEW_PASSWORD)
        submitPasswordForm()
        await settle()

        expect(pageText()).toContain('当前第 2 步')
        expect(qrNodes(), '第二步要画出二维码').toHaveLength(1)
        expect(digitInputs(), '第二步要给出 6 格动态码').toHaveLength(6)
        expect(pageText()).toContain(ISSUE.display_secret)
        expect(pageText(), '拿到种子后不再留占位密钥').not.toContain(SECRET_PLACEHOLDER)
        expect(bind, '跨进第 2 步才申请种子').toHaveBeenCalledTimes(1)
    })

    it('① 改密成功后第一步卡片不在 DOM，页面直接进第二步', async () => {
        vi.spyOn(adminApi, 'me')
            .mockResolvedValueOnce(MUST_CHANGE as never)
            .mockResolvedValue(PASSWORD_DONE as never)
        vi.spyOn(adminApi, 'changePassword').mockResolvedValue({ ok: true } as never)

        await mountLoaded()
        expect(pageText()).toContain('① 修改初始密码')
        expect(pageText()).toContain('当前第 1 步')
        // 步骤条只剩两档：列数要跟着卡片数走，不能留第三列空格
        const strip = nodes().filter(el => el.props.className === 'admin-steps')
        expect(strip, '页面上找不到步骤条').toHaveLength(1)
        expect((strip[0].props.style as { gridTemplateColumns: string }).gridTemplateColumns).toBe(
            'repeat(2, minmax(0, 1fr))'
        )

        typeInto('admin-new-password', NEW_PASSWORD)
        typeInto('admin-confirm-password', NEW_PASSWORD)
        submitPasswordForm()
        await settle()

        expect(pageText(), '改密完成后第一步卡片应当整块消失').not.toContain('① 修改初始密码')
        expect(nodes().filter(el => el.props.id === 'admin-new-password')).toHaveLength(0)
        expect(pageText()).toContain('② 绑定动态验证器')
        expect(pageText()).toContain('当前第 2 步')
    })

    it('② 绑定验证器成功后第二步卡片不在 DOM', async () => {
        vi.spyOn(adminApi, 'me')
            .mockResolvedValueOnce(PASSWORD_DONE as never)
            .mockResolvedValue(FINISHED as never)
        vi.spyOn(adminApi, 'bindTotp')
            .mockResolvedValueOnce(ISSUE as never)
            .mockResolvedValueOnce({ ok: true, totp_enabled: true } as never)

        await mountLoaded()
        expect(pageText()).toContain('② 绑定动态验证器')

        typeCode('123456')
        clickBind()
        await settle()

        expect(pageText(), '绑定成功后第二步卡片应当整块消失').not.toContain('② 绑定动态验证器')
        expect(digitInputs(), '六格动态码跟着卡片一起卸载').toHaveLength(0)
    })

    it('④ 验证器已启用但密码还没改：第二步卡片不在 DOM，也不抢跳转', async () => {
        vi.spyOn(adminApi, 'me').mockResolvedValue({ ...MUST_CHANGE, totp_enabled: true } as never)

        await mountLoaded()

        expect(pageText()).toContain('① 修改初始密码')
        expect(pageText(), '已绑好的账号不该再出现绑定卡片').not.toContain('② 绑定动态验证器')
        expect(digitInputs()).toHaveLength(0)
        expect(navigate, '两步没都完成就不该跳').not.toHaveBeenCalled()
    })

    it('③ 两步完成后出现「跳转中」占位，不留空白页', async () => {
        vi.spyOn(adminApi, 'me').mockResolvedValue(FINISHED as never)

        await mountLoaded()

        expect(pageText()).toContain('跳转中')
        expect(pageText()).toContain('账号初始化已完成，正在打开运营端')
        // 不是空白页：外壳卡片还在，页面上有字
        expect(pageText().length).toBeGreaterThan(0)
        const cards = nodes().filter(el => el.props.className === 'card')
        expect(cards, '占位态仍要有一块卡片').toHaveLength(1)
        expect(pageText()).not.toContain('① 修改初始密码')
        expect(pageText()).not.toContain('② 绑定动态验证器')
        // 自动跳转：零点击，路径由 adminPath() 推出来
        expect(navigate).toHaveBeenCalledTimes(1)
        expect(navigate, '前缀优先取会话里的 admin_path').toHaveBeenCalledWith(`/${FINISHED.admin_path}`, { replace: true })
    })

    it('⑤ 会话没给 admin_path 时退回 adminPath() 推出的前缀', async () => {
        vi.spyOn(adminApi, 'me').mockResolvedValue({ ...FINISHED, admin_path: '' } as never)

        await mountLoaded()

        expect(navigate).toHaveBeenCalledTimes(1)
        expect(navigate).toHaveBeenCalledWith(`/${adminPath()}`, { replace: true })
        expect(adminPath()).not.toBe(FINISHED.admin_path)
    })
})

/**
 * 全局开关（``FUSION_ADMIN_TOTP_REQUIRED``）关掉时，登录已经跳过动态码，
 * 首登引导这一页不能还拿账号自己的 totp_enabled 当门槛，否则「全局不要求」等于白关。
 */
describe('首登引导：全局不要求二次验证时，绑定验证器不算门槛', () => {
    beforeEach(() => {
        vi.restoreAllMocks()
        vi.spyOn(console, 'error').mockImplementation(() => {})
        navigate.mockReset()
    })

    afterEach(() => {
        RENDER.reset()
        vi.restoreAllMocks()
    })

    it('⑥ 全局开关关闭 + 账号没绑验证器：两步直接算完成，自动进运营端', async () => {
        vi.spyOn(adminApi, 'me').mockResolvedValue(TOTP_OFF as never)

        await mountLoaded()

        expect(pageText(), '开关关掉后不该再停在这一步').toContain('跳转中')
        expect(pageText()).not.toContain('② 绑定动态验证器')
        expect(digitInputs()).toHaveLength(0)
        expect(navigate).toHaveBeenCalledTimes(1)
        expect(navigate).toHaveBeenCalledWith(`/${TOTP_OFF.admin_path}`, { replace: true })
    })

    it('⑦ 全局开关关闭但初始密码还没换：仍停在第一步，不放行', async () => {
        vi.spyOn(adminApi, 'me').mockResolvedValue(TOTP_OFF_MUST_CHANGE as never)

        await mountLoaded()

        expect(pageText()).toContain('当前第 1 步')
        expect(pageText()).toContain('① 修改初始密码')
        expect(navigate, '改密没做完就不该跳').not.toHaveBeenCalled()
    })

    it('⑧ 开关字段缺失（老后端）：仍按「要求绑定」判定，不放行', async () => {
        vi.spyOn(adminApi, 'me').mockResolvedValue({ ...BASE_ACCOUNT, must_change_password: false } as never)

        await mountLoaded()

        expect(pageText()).toContain('当前第 2 步')
        expect(navigate, '开关取不到时不能把安全步骤默认放开').not.toHaveBeenCalled()
    })
})
