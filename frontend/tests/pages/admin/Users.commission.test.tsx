import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import AdminUsers from '@/pages/admin/Users'
import { ActionButton, SectionCard } from '@/pages/admin/adminUi'
import { adminApi, type AdminUserDetail, type AdminUserList, type AdminUserRow } from '@/services/adminApi'
import { createRenderHarness } from '../../test/renderHarness'

/** 受控 hooks：本包没有 jsdom，页面级用例靠它在 node 里真的挂起来跑。 */
const RENDER = createRenderHarness()

vi.mock('react', async (importOriginal) => {
    const actual = await importOriginal<typeof import('react')>()
    return {
        ...actual,
        useState: (initial: unknown) => RENDER.hooks.useState(initial),
        useMemo: (factory: () => unknown, deps: unknown[]) => RENDER.hooks.useMemo(factory, deps),
        useCallback: (fn: unknown, deps: unknown[]) => RENDER.hooks.useCallback(fn, deps),
        useEffect: (run: () => void | (() => void), deps?: unknown[]) => RENDER.hooks.useEffect(run, deps),
        useRef: (initial: unknown) => RENDER.hooks.useRef(initial),
    }
})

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
        node.forEach((item) => collect(item, out))
        return out
    }
    if (!isEl(node)) return out
    out.push(node)
    Object.values(node.props).forEach((value) => collect(value, out))
    return out
}

const nodes = () => collect(RENDER.tree())

async function settle() {
    for (let turn = 0; turn < 40; turn += 1) {
        await Promise.resolve()
        if (RENDER.dirty()) RENDER.round()
    }
}

const ROW: AdminUserRow = {
    id: 'U-1',
    email: 'buyer@example.com',
    phone: null,
    nickname: '回撤控制爱好者',
    role: 'user',
    role_label: '普通用户',
    permissions: [],
    status: 'normal',
    status_label: '正常',
    is_active: true,
    is_deleted: false,
    registered_at: '2026-03-12T09:41:00',
    created_at: '2026-03-12T09:41:00',
    last_login_at: null,
    last_login_ip: null,
    invite_code: null,
    inviter_user_id: null,
    must_change_password: false,
    totp_enabled: false,
    token_version: 0,
}

const LIST: AdminUserList = {
    items: [ROW],
    total: 1,
    page: 1,
    page_size: 20,
    pages: 1,
    subscription: { available: false, reason: '该业务表尚未建立' },
}

function detail(override: number | null): AdminUserDetail {
    const missing = { available: false, reason: '该业务表尚未建立' }
    return {
        account: {
            id: ROW.id,
            email: ROW.email,
            phone: null,
            nickname: ROW.nickname,
            register_channel: null,
            registered_at: ROW.registered_at,
            created_at: ROW.created_at,
            last_login_at: null,
            last_login_ip: null,
            status: 'normal',
            status_label: '正常',
        },
        role: {
            role: 'user',
            role_label: '普通用户',
            permissions: [],
            permission_items: [],
            finance_zone: false,
            data_scope: '本人数据（行级隔离）',
            token_version: 0,
            must_change_password: false,
            totp_enabled: false,
        },
        subscription: missing,
        wallet: missing,
        commission: missing,
        withdrawals: { ...missing, items: [] },
        realname: missing,
        invites: {
            available: true,
            reason: null,
            invite_code: '5F3K2A',
            inviter: null,
            invitee_count: 0,
        },
        commission_ratio_override: override,
        viewer: { email: 'ops@example.com' },
    }
}

async function mountPage() {
    RENDER.mount(AdminUsers as unknown as () => unknown)
    RENDER.round()
    await settle()
}

async function openDetail(override: number | null) {
    vi.spyOn(adminApi, 'listUsers').mockResolvedValue(LIST)
    vi.spyOn(adminApi, 'userDetail').mockResolvedValue(detail(override))
    await mountPage()
    const open = nodes().find((el) => el.type === ActionButton && el.props.tip === '详情')
    expect(open, '列表里应有详情按钮').toBeTruthy()
    ;(open!.props.onClick as () => void)()
    RENDER.round()
    await settle()
}

const commissionInput = () => nodes().find((el) => el.type === 'input' && el.props.id === 'commission-ratio')
const confirmButton = () => nodes().find((el) => el.type === 'button' && textOf(el.props.children).trim() === '确定')
const pageText = () => textOf(RENDER.tree())

describe('用户详情 · 佣金比例', () => {
    beforeEach(() => {
        RENDER.reset()
    })

    afterEach(() => {
        vi.restoreAllMocks()
    })

    it('renders the commission section with an empty default when the user has no override', async () => {
        await openDetail(null)
        const card = nodes().find((el) => el.type === SectionCard && el.props.title === '佣金比例')
        expect(card, '详情弹窗应有佣金比例区块').toBeTruthy()
        const input = commissionInput()
        expect(input, '区块里应有佣金比例输入框').toBeTruthy()
        expect(input!.props.value).toBe('')
        expect(input!.props.placeholder).toBe('留空则按分档规则')
        expect(pageText()).toContain('留空即按分档规则；最多 50%，超过按 50 计。')
    })

    it('shows the saved override as the input default', async () => {
        await openDetail(20)
        expect(commissionInput()!.props.value).toBe('20')
    })

    it('submits the typed percent when 确定 is clicked', async () => {
        await openDetail(null)
        const save = vi.spyOn(adminApi, 'setUserCommissionRatio').mockResolvedValue({
            ok: true,
            commission_ratio_override: 20,
        })
        ;(commissionInput()!.props.onChange as (event: unknown) => void)({ target: { value: '20' } })
        RENDER.round()
        ;(confirmButton()!.props.onClick as () => void)()
        await settle()
        expect(save).toHaveBeenCalledWith(ROW.id, 20)
        expect(pageText()).toContain('佣金比例已设为 20%。')
    })

    it('submits 50 when the typed percent is above the cap', async () => {
        await openDetail(null)
        const save = vi.spyOn(adminApi, 'setUserCommissionRatio').mockResolvedValue({
            ok: true,
            commission_ratio_override: 50,
        })
        ;(commissionInput()!.props.onChange as (event: unknown) => void)({ target: { value: '75' } })
        RENDER.round()
        ;(confirmButton()!.props.onClick as () => void)()
        await settle()
        expect(save).toHaveBeenCalledWith(ROW.id, 50)
        expect(commissionInput()!.props.value).toBe('50')
        expect(pageText()).toContain('佣金比例已设为 50%。')
    })

    it('submits null when the input is left empty', async () => {
        await openDetail(20)
        const save = vi.spyOn(adminApi, 'setUserCommissionRatio').mockResolvedValue({
            ok: true,
            commission_ratio_override: null,
        })
        ;(commissionInput()!.props.onChange as (event: unknown) => void)({ target: { value: '' } })
        RENDER.round()
        ;(confirmButton()!.props.onClick as () => void)()
        await settle()
        expect(save).toHaveBeenCalledWith(ROW.id, null)
        expect(pageText()).toContain('佣金比例已恢复为分档规则。')
    })

    it('shows the failure reason instead of a silent failure', async () => {
        await openDetail(null)
        vi.spyOn(adminApi, 'setUserCommissionRatio').mockRejectedValue(new Error('接口 502'))
        ;(commissionInput()!.props.onChange as (event: unknown) => void)({ target: { value: '20' } })
        RENDER.round()
        ;(confirmButton()!.props.onClick as () => void)()
        await settle()
        expect(pageText()).toContain('接口 502')
    })

    it('disables 确定 while the save is in flight so a double click cannot submit twice', async () => {
        await openDetail(null)
        let resolve!: (value: { ok: boolean; commission_ratio_override: number | null }) => void
        const pending = new Promise<{ ok: boolean; commission_ratio_override: number | null }>((go) => {
            resolve = go
        })
        const save = vi.spyOn(adminApi, 'setUserCommissionRatio').mockReturnValue(pending)
        ;(commissionInput()!.props.onChange as (event: unknown) => void)({ target: { value: '20' } })
        RENDER.round()
        ;(confirmButton()!.props.onClick as () => void)()
        RENDER.round()
        expect(confirmButton()!.props.disabled).toBe(true)
        resolve({ ok: true, commission_ratio_override: 20 })
        await settle()
        expect(save).toHaveBeenCalledTimes(1)
        expect(confirmButton()!.props.disabled).toBe(false)
    })
})
