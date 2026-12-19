/**
 * 运营端 API 客户端。
 *
 * 令牌与用户端分开存放（运营端 `ta-admin-token`、用户端 `ta-access-token`），
 * 同一浏览器可同时登录两端，互不登出；令牌 `aud` 由后端校验，前端只负责带上。
 *
 * 入口前缀不写死：优先读构建期变量，其次从当前地址栏的 `/{前缀}/login` 反推，
 * 这样运营参数改了前缀、服务重启后前端无需重新构建。
 */

import { ADMIN_PAGE_SLUGS } from './adminPages'
import { USER_ROUTE_PATHS } from './userRoutes'

const TOKEN_KEY = 'ta-admin-token'

/** 厂商预设一项：字段与运营端配置中心下发的 ``model_presets`` 同形。 */
export interface ModelProviderPreset {
    id: string
    label: string
    provider: string
    baseUrl: string
    protocol: string
    /** 自定义厂商这一项才为 true：只有它允许运营手填 Base URL，其余都是预设自带且只读。 */
    editableBaseUrl: boolean
}

/**
 * 九个厂商预设：真源是后端 ``fusion/config/registry.py`` 的 ``MODEL_PROVIDER_PRESETS``。
 *
 * 运营端优先用配置接口下发的 ``model_presets``（改后端一处 BaseURL，运营端跟着变）；
 * 用户端 Settings 拿不到那个接口，用这份同一张表——两页共用这一份，不再各抄一遍。
 * ``tests/fusion/test_model_access.py`` 会逐项比对这张表与后端那份，漂移即红。
 */
export const MODEL_PROVIDER_PRESETS: ModelProviderPreset[] = [
    { id: 'openai', label: 'OpenAI', provider: 'openai', baseUrl: 'https://api.openai.com/v1', protocol: 'OpenAI', editableBaseUrl: false },
    { id: 'anthropic', label: 'Anthropic', provider: 'anthropic', baseUrl: '', protocol: 'Anthropic', editableBaseUrl: false },
    { id: 'google', label: 'Google Gemini', provider: 'google', baseUrl: '', protocol: 'Google', editableBaseUrl: false },
    { id: 'dashscope', label: '阿里云百炼（DashScope）', provider: 'openai', baseUrl: 'https://dashscope.aliyuncs.com/compatible-mode/v1', protocol: 'OpenAI 兼容', editableBaseUrl: false },
    { id: 'deepseek', label: 'DeepSeek', provider: 'openai', baseUrl: 'https://api.deepseek.com/v1', protocol: 'OpenAI 兼容', editableBaseUrl: false },
    { id: 'moonshot', label: 'Moonshot AI（Kimi）', provider: 'openai', baseUrl: 'https://api.moonshot.cn/v1', protocol: 'OpenAI 兼容', editableBaseUrl: false },
    { id: 'zhipu', label: '智谱 AI', provider: 'openai', baseUrl: 'https://open.bigmodel.cn/api/paas/v4', protocol: 'OpenAI 兼容', editableBaseUrl: false },
    { id: 'siliconflow', label: '硅基流动', provider: 'openai', baseUrl: 'https://api.siliconflow.cn/v1', protocol: 'OpenAI 兼容', editableBaseUrl: false },
    { id: 'custom-openai', label: '自定义 OpenAI 兼容', provider: 'openai', baseUrl: '', protocol: 'OpenAI 兼容', editableBaseUrl: true },
]

export interface AdminAccountInfo {
    email: string
    role: string
    permissions: string[]
    must_change_password: boolean
    totp_enabled: boolean
}

export interface AdminLoginPayload {
    email: string
    password: string
    captcha: string
    totp?: string
}

export interface AdminSession {
    token: string
    token_type: string
    expires_in: number
    admin_path: string
    account: AdminAccountInfo
}

export interface AdminMe extends AdminAccountInfo {
    admin_path: string
    session_hours: number
    lock_seconds_left: number
}

export interface AdminTotpIssue {
    secret: string
    display_secret: string
    otpauth_uri: string
    totp_enabled: boolean
    period: number
}

/** 后端在该账号需要动态码时回带的响应头；有它前端才知道要亮出 6 位动态码输入。 */
export const ADMIN_TOTP_HEADER = 'x-ta-totp'

/** 动态码要求的标记值；与响应头配套，不看文案判断。 */
export const ADMIN_TOTP_REQUIRED = 'required'

export class AdminApiError extends Error {
    status: number
    /** 后端给的机器可读标记（如动态码要求）；没有时为空串。 */
    code: string

    constructor(message: string, status: number, code = '') {
        super(message)
        this.name = 'AdminApiError'
        this.status = status
        this.code = code
    }
}

/** 用户端路由按整条路径比对，尾斜杠不影响判定。 */
function isUserRoute(path: string, userRoutes: readonly string[]): boolean {
    const target = path.replace(/\/+$/, '')
    return userRoutes.some((route) => route.replace(/\/+$/, '') === target)
}

/**
 * 从地址栏反推运营端前缀：地址须是「/{前缀}/{页面}」，页面要在清单里，且该地址不属于用户端已注册路由。
 * 页面清单就是路由表本身，加页面不必动这里；认不出就返回 null。
 */
export function adminPathFrom(
    pathname: string,
    pages: readonly string[] = ADMIN_PAGE_SLUGS,
    userRoutes: readonly string[] = USER_ROUTE_PATHS,
): string | null {
    const segments = String(pathname || '').split('/').filter((part) => part !== '')
    if (segments.length !== 2) return null
    const [prefix, page] = segments
    if (!pages.includes(page)) return null
    // 用户端已注册路由优先于运营端前缀推断，否则刷新 /wallet/realname 会被判成运营端前缀。
    if (isUserRoute(`/${prefix}/${page}`, userRoutes)) return null
    return prefix
}

export function adminPath(
    pages: readonly string[] = ADMIN_PAGE_SLUGS,
    userRoutes: readonly string[] = USER_ROUTE_PATHS,
): string {
    const fromEnv = String((import.meta.env.VITE_TA_ADMIN_PATH as string) || '').replace(/^\/+|\/+$/g, '')
    if (fromEnv) return fromEnv
    if (typeof window !== 'undefined' && window.location?.pathname) {
        return adminPathFrom(window.location.pathname, pages, userRoutes) ?? 'admin'
    }
    return 'admin'
}

export function adminBase(): string {
    return `/${adminPath()}/api`
}

export function adminPageUrl(page: 'login' | 'onboarding'): string {
    return `/${adminPath()}/${page}`
}

export function readAdminToken(): string | null {
    try {
        return localStorage.getItem(TOKEN_KEY)
    } catch {
        return null
    }
}

export function writeAdminToken(token: string | null): void {
    try {
        if (token) localStorage.setItem(TOKEN_KEY, token)
        else localStorage.removeItem(TOKEN_KEY)
    } catch {
        // 隐私模式下 localStorage 不可写：本次会话仍可用内存里的令牌完成登录
    }
}

/** 后端没给业务原因时的兜底话术；技术状态码只进控制台，不上屏。 */
function fallbackMessage(status: number): string {
    if (status === 401) return '运营端登录状态已失效，请重新登录'
    if (status === 403) return '当前账号没有该权限'
    if (status === 404) return '运营端入口不存在，请联系超级管理员核对入口路径'
    if (status === 423) return '账号已锁定，请稍后再试'
    if (status === 429) return '操作太频繁，请稍后再试'
    if (status >= 500) return '服务暂时不可用，请稍后重试'
    return '请求没有成功，请稍后重试'
}

async function parseFailure(response: Response): Promise<string> {
    console.error(`[adminApi] ${response.url} 返回 HTTP ${response.status}`)
    try {
        const body = await response.json()
        const detail = body?.detail
        if (typeof detail === 'string' && detail.trim()) return detail.trim()
        if (detail && typeof detail === 'object' && typeof detail.message === 'string') return detail.message
        // 兼容融合层统一错误体 {error: {message}}（与既有 {detail} 并存）
        const envelope = body?.error
        if (envelope && typeof envelope.message === 'string' && envelope.message.trim()) return envelope.message.trim()
    } catch {
        // 非 JSON 响应体：交给兜底话术
    }
    return fallbackMessage(response.status)
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
    const token = readAdminToken()
    const response = await fetch(`${adminBase()}${path}`, {
        credentials: 'include',
        ...init,
        headers: {
            'Content-Type': 'application/json',
            ...(token ? { Authorization: `Bearer ${token}` } : {}),
            ...(init?.headers || {}),
        },
    })
    if (!response.ok) {
        const message = await parseFailure(response)
        if (response.status === 401) writeAdminToken(null)
        throw new AdminApiError(message, response.status, response.headers.get(ADMIN_TOTP_HEADER) || '')
    }
    if (response.status === 204) return undefined as T
    return (await response.json()) as T
}

export type AdminUserStatus = 'normal' | 'disabled' | 'deleted'

export interface AdminUserRow {
    id: string
    email: string
    phone: string | null
    nickname: string | null
    role: string
    role_label: string
    permissions: string[]
    status: AdminUserStatus
    status_label: string
    is_active: boolean
    is_deleted: boolean
    registered_at: string | null
    created_at: string | null
    last_login_at: string | null
    last_login_ip: string | null
    invite_code: string | null
    inviter_user_id: string | null
    must_change_password: boolean
    totp_enabled: boolean
    token_version: number
    subscription_status?: string | null
}

export interface AdminPermissionItem {
    key: string
    label: string
    granted: boolean
}

export interface AdminUserList {
    items: AdminUserRow[]
    total: number
    page: number
    page_size: number
    pages: number
    subscription: { available: boolean; reason: string | null }
    viewer: { email: string }
}

export interface AdminSection {
    available: boolean
    reason: string | null
    [key: string]: unknown
}

export interface AdminOperatorRow extends AdminUserRow {
    permission_items: AdminPermissionItem[]
    finance_zone: boolean
}

export interface AdminOperatorList {
    items: AdminOperatorRow[]
    total: number
    page: number
    page_size: number
    pages: number
    super_admin_count: number
    viewer: { email: string }
}

export interface AdminUserDetail {
    account: {
        id: string
        email: string
        phone: string | null
        nickname: string | null
        register_channel: string | null
        registered_at: string | null
        created_at: string | null
        last_login_at: string | null
        last_login_ip: string | null
        status: AdminUserStatus
        status_label: string
    }
    role: {
        role: string
        role_label: string
        permissions: string[]
        permission_items: AdminPermissionItem[]
        finance_zone: boolean
        data_scope: string
        token_version: number
        must_change_password: boolean
        totp_enabled: boolean
    }
    subscription: AdminSection
    wallet: AdminSection
    commission: AdminSection
    withdrawals: AdminSection & { items: Array<Record<string, unknown>> }
    realname: AdminSection
    invites: AdminSection & {
        invite_code: string | null
        inviter: { id: string; email: string; nickname: string | null } | null
        invitee_count: number
    }
    /** 用户级佣金比例（百分比）；null 表示未设置，走分档规则。 */
    commission_ratio_override: number | null
    viewer: { email: string }
}

export interface AdminUserQuery {
    keyword?: string
    email?: string
    phone?: string
    nickname?: string
    status?: string
    page?: number
    page_size?: number
}

export type PlanPeriodUnit = 'day' | 'month' | 'year'

export interface AdminPlan {
    id: string
    name: string
    period_unit: PlanPeriodUnit
    period_count: number
    period_days: number
    price_cents: number
    sort_order: number
    enabled: boolean
    description: string | null
    created_at: string
    updated_at: string
    active_subscriptions: number
}

export interface AdminPlanList {
    items: AdminPlan[]
    total: number
    viewer: { email: string }
}

export type SubscriptionStatus = 'active' | 'expired' | 'revoked'

export interface AdminSubscription {
    id: string
    user_id: string
    email: string
    plan_id: string
    plan_name: string | null
    plan_price_cents: number
    status: SubscriptionStatus
    status_label: string
    source: string
    source_label: string
    started_at: string
    expires_at: string
    revoked_at: string | null
    created_at: string
    superseded?: number
    watches_disabled?: number
    reason?: string
}

export interface AdminSubscriptionList {
    items: AdminSubscription[]
    total: number
    page: number
    page_size: number
    pages: number
    viewer: { email: string }
}

export interface AdminSubscriptionQuery {
    email?: string
    plan_id?: string
    status?: string
    expires_from?: string
    expires_to?: string
    page?: number
    page_size?: number
}

export type OrderStatus = 'pending' | 'paid' | 'expired' | 'refunded' | 'failed'

export interface AdminOrder {
    id: string
    trade_id: string
    user_id: string
    email: string
    plan_id: string | null
    plan_name: string | null
    channel_code: string
    channel_txn_id: string | null
    amount_cents: number
    currency: string
    status: OrderStatus
    status_label: string
    paid_at: string | null
    refunded_at: string | null
    created_at: string
    revoked_subscriptions?: string[]
    watches_disabled?: number
    commission_revoked?: boolean
    reason?: string
}

export interface AdminOrderList {
    items: AdminOrder[]
    total: number
    page: number
    page_size: number
    pages: number
    today_count: number
    today_cents: number
    viewer: { email: string }
}

export interface AdminOrderQuery {
    trade_id?: string
    email?: string
    channel?: string
    status?: string
    created_from?: string
    created_to?: string
    page?: number
    page_size?: number
}

export interface AdminChannelCredential {
    key: string
    label: string
    masked: string
    filled: boolean
}

export interface AdminChannel {
    code: string
    name: string
    note: string
    requires_credentials: boolean
    credentials: AdminChannelCredential[]
    configured: boolean
    enabled: boolean
    updated_at: string | null
}

export interface AdminChannelList {
    items: AdminChannel[]
    total: number
    unconfigured: number
    unconfigured_codes: string[]
    masked: string
    viewer: { email: string }
}

export type CommissionStatus = 'pending' | 'frozen' | 'settled' | 'revoked'

export interface AdminCommissionTier {
    tier: number
    min_invitee: number
    max_invitee: number | null
    ratio_bp: number
    ratio_percent: string
}

export interface AdminCommissionSettings {
    unlock_days: number
    trial_counted: boolean
    refund_revokes: boolean
    settle_batch: string
    min_withdraw_cents: number
    max_withdraw_cents: number
    large_threshold_cents: number
}

export interface AdminCommissionRules {
    tiers: AdminCommissionTier[]
    unlock_days: number
    updated_at: string | null
    updated_by: string | null
    settings: AdminCommissionSettings
    viewer: { email: string }
}

export interface AdminCommissionRecord {
    id: string
    inviter_user_id: string
    inviter_email: string
    invitee_user_id: string
    invitee_email: string
    order_id: string
    order_amount_cents: number
    ratio_bp: number
    ratio_percent: string
    amount_cents: number
    status: CommissionStatus
    status_label: string
    unlock_at: string | null
    settled_at: string | null
    created_at: string
    profile?: { locked_tier: number; effective_invitee: number }
}

export interface AdminCommissionRecordList {
    items: AdminCommissionRecord[]
    total: number
    page: number
    page_size: number
    pages: number
    viewer: { email: string }
}

export interface AdminCommissionQuery {
    inviter?: string
    order_id?: string
    status?: string
    created_from?: string
    created_to?: string
    unlock_from?: string
    unlock_to?: string
    page?: number
    page_size?: number
}

export interface AdminCommissionSettle {
    accrued_count: number
    settled_count: number
    total_cents: number
    settled: string[]
    accrued: Array<{ id: string; order_id: string; amount_cents: number }>
}

export type InviteState = 'effective' | 'trial' | 'unpaid'

export interface AdminInvite {
    id: string
    inviter_user_id: string
    inviter_email: string
    invitee_user_id: string
    bound_at: string
    first_paid_at: string | null
    is_effective: number
    state: InviteState
    state_label: string
}

export interface AdminInviteList {
    items: AdminInvite[]
    total: number
    page: number
    page_size: number
    pages: number
    summary: { effective: number; trial: number; unpaid: number; total: number }
    viewer: { email: string }
}

export interface AdminInviteQuery {
    inviter?: string
    invitee_user_id?: string
    page?: number
    page_size?: number
}

export type WithdrawStatus = 'pending' | 'reviewing' | 'large_review' | 'approved' | 'paid' | 'rejected'

export interface AdminWithdrawStep {
    step: string
    actor: string
    at: string | null
    result: string
}

export interface AdminWithdrawal {
    id: string
    user_id: string
    email: string
    amount_cents: number
    amount_yuan: string
    card_id: string
    card_tail: string
    card_display: string
    bank_name: string | null
    realname_status: string
    approval_level: 'single' | 'two_grade'
    approval_label: string
    status: WithdrawStatus
    status_label: string
    reviewer_id: string | null
    large_reviewer_id: string | null
    reject_reason: string | null
    voucher_path: string | null
    created_at: string
    reviewed_at: string | null
    paid_at: string | null
    approval_chain: AdminWithdrawStep[]
}

export interface AdminWithdrawalList {
    items: AdminWithdrawal[]
    total: number
    page: number
    page_size: number
    pages: number
    summary: { pending_count: number; large_review_count: number; paid_count: number; total: number }
    viewer: { email: string }
}

export interface AdminWithdrawalQuery {
    keyword?: string
    status?: string
    amount_min?: string
    amount_max?: string
    created_from?: string
    created_to?: string
    page?: number
    page_size?: number
}

export interface AdminChannelTest {
    ok: boolean
    status: string
    detail: string
    checked_at: string
}

export type RealnameStatus = 'pending' | 'approved' | 'rejected'

export interface AdminRealnameRow {
    id: string
    user_id: string
    name_masked: string
    id_card_tail: string
    id_card_masked: string
    status: RealnameStatus
    status_label: string
    reject_reason: string | null
    reviewer_id: string | null
    reviewed_at: string | null
    created_at: string
}

export interface AdminRealnameList {
    items: AdminRealnameRow[]
    total: number
    page: number
    page_size: number
    pages: number
    summary: { pending: number; approved: number; rejected: number; total: number }
    viewer: { email: string }
}

export interface AdminRealnameQuery {
    status?: string
    keyword?: string
    created_from?: string
    created_to?: string
    page?: number
    page_size?: number
}

/** 详情才有明文：姓名与身份证号在点开时解密，服务端同时写一条审计。 */
export interface AdminRealnameDetail extends AdminRealnameRow {
    real_name: string
    id_card_no: string
    audited: boolean
    audit_action: string
    viewer: { email: string }
}

export type ConfigFieldType =
    | 'text'
    | 'password'
    | 'integer'
    | 'number'
    | 'boolean'
    | 'select'
    | 'multiselect'

export interface AdminConfigOption {
    value: string
    label: string
}

export interface AdminConfigItem {
    key: string
    label: string
    type: ConfigFieldType
    secret: boolean
    /** 非密项按声明类型回 bool/number/string；密文项恒为掩码串。 */
    value: string | number | boolean
    configured: boolean | null
    description: string
    options: AdminConfigOption[]
    min: number | null
    max: number | null
    pending: boolean
    readonly: boolean
    unavailable: boolean
    unavailable_reason: string | null
    aliases: string[]
    default: string
    /** 「库里那条 Base URL 为什么被判成未配置」的原因原文：只有 Base URL 项带，合法时是 null。 */
    base_url_problem?: string | null
}

export interface AdminConfigGroup {
    key: string
    label: string
    hint: string
    kind: string
    items: AdminConfigItem[]
}

export interface AdminConfigCenter {
    groups: AdminConfigGroup[]
    masked: string
    echo_enabled: boolean
    secret_count: number
    updated_at: string | null
    /** 厂商预设（后端 registry 下发）：有它就用它，页面不再自带一份。 */
    model_presets?: ModelProviderPreset[]
    viewer: { email: string }
}

/** 「测试连接」逐模型的读数：与 /config/model/test 的 results 同形。 */
export interface AdminModelProbeItem {
    model: string
    targets: string[]
    content: string | null
    error: string | null
    http_status: number | null
}

/**
 * POST /config/model/test 的实际返回体（后端 ``probe_model`` + viewer）：
 * 只带探测用的提示词、厂商口径与逐模型读数——模型名不在这里，逐模型读数里各带一份。
 */
export interface AdminModelProbeResult {
    ok: boolean
    prompt: string
    preset: string
    protocol: string
    /** 真正交给模型客户端的 provider（openai / anthropic / google）。 */
    provider: string
    base_url: string
    api_key_source: string
    results: AdminModelProbeItem[]
    viewer: { email: string }
}

export interface AdminConfigSaveResult {
    ok: boolean
    message: string
    saved: number
    skipped: string[]
    group: AdminConfigGroup
    viewer: { email: string }
}

export interface AdminConfigReveal {
    ok: boolean
    key: string
    label: string
    value: string
    revealed_at: string
    message: string
    viewer: { email: string }
}

export interface AdminConfigExport {
    ok: boolean
    format: string
    file_name: string
    content: string
    keys: number
    excluded_secrets: number
    viewer: { email: string }
}

export interface AdminConfigImport {
    ok: boolean
    message: string
    saved: number
    skipped: string[]
    ignored: string[]
    groups: AdminConfigGroup[]
    viewer: { email: string }
}


export interface AdminTaskWindow {
    start: string
    end: string
}

export interface AdminTaskSchedule {
    task_type: string
    label: string
    enabled: boolean
    time_window: string | null
    interval_sec: number | null
    trading_day_only: boolean
    updated_at: string | null
    updated_by: string | null
    source: string
    windows: AdminTaskWindow[]
    schedule_text: string
}

export interface AdminTaskItem {
    task_type: string
    label: string
    schedule: AdminTaskSchedule
    enabled: boolean
    last_run_at: string | null
    last_status: string | null
    last_status_label: string
    last_status_key: string
    last_message: string | null
    last_duration_ms: number | null
    last_record_at: string | null
    next_run_at: string | null
}

export interface AdminTaskList {
    items: AdminTaskItem[]
    count: number
    task_types: string[]
    running: number
    viewer: { email: string }
}

export interface AdminTaskRun {
    id: string
    task_type: string
    status: string
    status_label: string
    label: string
    started_at: string
    finished_at: string | null
    duration_ms: number | null
    message: string | null
}

export interface AdminTaskRunQuery {
    task_type?: string
    status?: string
    date_from?: string
    date_to?: string
    page?: number
    page_size?: number
}

export interface AdminTaskRunList {
    items: AdminTaskRun[]
    total: number
    page: number
    page_size: number
    pages: number
    statuses: string[]
    viewer: { email: string }
}

export interface AdminTaskScheduleQuery {
    time_window?: string
    interval_sec?: number | null
    trading_day_only?: boolean
    enabled?: boolean
}

export interface AdminOpsStatus {
    service: { status: string; version: string; pid: number; started_at: string; uptime_sec: number }
    database: {
        status: string
        pool: { size: number | null; checked_out: number | null; overflow: number | null }
        tables: number
        size_bytes: number
        size_mb: number
        slow_queries: number
    }
    security: { login_failures: number; locked: number; alerts: number }
    alerts: AdminSystemLogRow[]
    generated_at: string
    viewer: { email: string }
}

export interface AdminDatasourceItem {
    name: string
    configured: boolean
    priority: number | null
    healthy: boolean
    degraded: boolean
}

export interface AdminDatasourceHealth {
    status: string
    items: AdminDatasourceItem[]
    degraded: string[]
    note: string
    viewer: { email: string }
}

export interface AdminNotifyChannel {
    name: string
    enabled: boolean
    switched_on: boolean
    configured: boolean
    degraded: boolean
}

export interface AdminNotifyHealth {
    status: string
    channels: AdminNotifyChannel[]
    enabled: string[]
    degraded: string[]
    viewer: { email: string }
}

export interface AdminFailureCategory {
    reason: string
    count: number
    share: number
}

/** 失败明细的一行：同一句失败原文落在同一个用户上算一行。 */
export interface AdminFailureDetailRow {
    error: string | null
    count: number
    first_seen: string | null
    last_seen: string | null
    user_id: string | null
    user_email: string | null
}

/**
 * 失败明细接口的响应体：`count` 恒等于该分类在聚合接口里的 `count`——它是窗口内的真实次数，由聚合
 * 侧单独统计，不随明细扫描的上限退化，可以直接拿来做占比。明细实际扫到多少条看 `scanned`：后端只取
 * 最近若干行原始失败记录，`scanned` 是其中落在本分类的次数，扫描上限咬住时它小于 `count`；
 * `limit` 是本次最多回几组，组数多过它算另一个方向的截断，`truncated` 两个方向都算。
 */
export interface AdminFailureDetail {
    reason: string
    window_hours: number
    count: number
    scanned: number
    limit: number
    truncated: boolean
    items: AdminFailureDetailRow[]
    viewer: { email: string }
}

export interface AdminFailureList {
    window_hours: number
    total: number
    categories: AdminFailureCategory[]
    sources: { reports: number; scheduled_analyses: number }
    viewer: { email: string }
}

export interface AdminVersionStats {
    window_hours: number
    total: number
    versions: Array<{ version: string; count: number; share: number }>
    ip_segments: Array<{ segment: string; count: number }>
    active_ips: number
    viewer: { email: string }
}

export interface AdminMaintenance {
    enabled: boolean
    started_at: string | null
    expected_end: string | null
    scope: string
    scope_label: string
    scopes?: Array<{ value: string; label: string }>
    allow_list?: string[]
    allow_count?: number
    notice: string
    max_notice?: number
    default_notice: string
    updated_at: string | null
    updated_by?: string | null
    can_edit: boolean
    note?: string
    viewer: { email: string } | null
}

export interface AdminMaintenanceQuery {
    enabled?: boolean
    started_at?: string | null
    expected_end?: string | null
    scope?: string
    allow_list?: string[] | string
    notice?: string
}

export interface AdminSystemLogRow {
    id: string
    level: string
    source: string
    message: string
    detail: string | null
    created_at: string
}

export interface AdminSystemLogQuery {
    level?: string
    source?: string
    keyword?: string
    date_from?: string
    date_to?: string
    page?: number
    page_size?: number
}

export interface AdminSystemLogList {
    items: AdminSystemLogRow[]
    total: number
    page: number
    page_size: number
    pages: number
    summary: Record<string, number>
    levels: string[]
    viewer: { email: string }
}

export interface AdminAuditRow {
    id: number
    actor: string | null
    action: string
    target: string | null
    before_json: string | null
    after_json: string | null
    before: unknown
    after: unknown
    ip: string | null
    created_at: string
}

export interface AdminAuditQuery {
    actor?: string
    action?: string
    keyword?: string
    date_from?: string
    date_to?: string
    page?: number
    page_size?: number
}

export interface AdminAuditList {
    items: AdminAuditRow[]
    total: number
    page: number
    page_size: number
    pages: number
    masked_fields: string[]
    mask: string
    viewer: { email: string }
}

export interface AdminLoginRow {
    id: number
    email: string | null
    ip: string | null
    ua: string | null
    result: string
    reason: string | null
    result_label: string
    created_at: string
}

export interface AdminLoginQuery {
    email?: string
    result?: string
    keyword?: string
    date_from?: string
    date_to?: string
    page?: number
    page_size?: number
}

export interface AdminLoginList {
    items: AdminLoginRow[]
    total: number
    page: number
    page_size: number
    pages: number
    results: Array<{ value: string; label: string }>
    viewer: { email: string }
}

export interface AdminLogExportQuery {
    view: string
    format: string
    level?: string
    source?: string
    actor?: string
    action?: string
    email?: string
    result?: string
    keyword?: string
    date_from?: string
    date_to?: string
}

export interface AdminLogExport {
    ok: boolean
    view: string
    format: string
    file_name: string
    rows: number
    content: string
    masked_fields: string[]
    mask: string
    viewer: { email: string }
}

export interface AdminPasswordResult {
    ok: boolean
    must_change_password: boolean
    token_version: number
    token?: string
    expires_in?: number
    message?: string
}

export interface AdminDashboardUsers {
    total: number
    today: number
    week: number
}

export interface AdminDashboardSubscriptions {
    active: number
    paid: number
    granted: number
    week_new: number
    week_net: number
}

export interface AdminDashboardRevenue {
    today_cents: number
    yesterday_cents: number
    orders: number
    delta_ratio: number | null
}

export interface AdminDashboardPending {
    total: number
    withdraw: number
    realname: number
}

export interface AdminTrendPoint {
    date: string
    label: string
    users: number
    subscriptions: number
}

export interface AdminDashboard {
    generated_at: string
    timezone: string
    metrics: {
        users: AdminDashboardUsers
        subscriptions: AdminDashboardSubscriptions
        revenue: AdminDashboardRevenue
        pending: AdminDashboardPending
    }
    trend: { days: number; items: AdminTrendPoint[] }
    warnings: string[]
    viewer: { email: string }
}

export interface AdminProfileAccount {
    id: string
    email: string
    role: string
    role_label: string
    permissions: string[]
    permission_items: AdminPermissionItem[]
    totp_enabled: boolean
    must_change_password: boolean
    token_version: number
    credential_source: string
    last_login_at: string | null
    last_login_ip: string | null
}

export interface AdminProfile {
    account: AdminProfileAccount
    viewer: { email: string }
}

export interface AdminProfileLogin {
    id: number
    created_at: string
    ip: string
    device: string
    result: string
    result_label: string
    reason: string
}

export interface AdminProfileLoginList {
    items: AdminProfileLogin[]
    total: number
    limit: number
    viewer: { email: string }
}

function queryString(params: Record<string, unknown> | undefined): string {
    const search = new URLSearchParams()
    Object.entries(params || {}).forEach(([key, value]) => {
        if (value === undefined || value === null || value === '') return
        search.set(key, String(value))
    })
    const text = search.toString()
    return text ? `?${text}` : ''
}

/** 运营端反馈留言：与用户端同一条记录，字段名与 ``/v1/feedbacks`` 对齐。 */
export interface AdminFeedbackItem {
    id: string
    user_id: string
    user_email: string
    subject: string
    content: string
    admin_reply: string | null
    replied_at: string | null
    is_read: boolean
    created_at: string | null
    updated_at: string | null
}

export interface AdminFeedbackQuery {
    status?: string
    page?: number
    page_size?: number
}

export interface AdminFeedbackList {
    items: AdminFeedbackItem[]
    total: number
    page: number
    page_size: number
    pages: number
    unread: number
    viewer: { email: string }
}

export interface AdminFeedbackDetail {
    feedback: AdminFeedbackItem
    viewer: { email: string }
}

export const adminApi = {
    /** 验证码是图片字节流，直接作为 img 的 src；每次带时间戳，避免浏览器复用旧图。 */
    captchaUrl(): string {
        return `${adminBase()}/login/captcha?t=${Date.now()}`
    },

    async login(payload: AdminLoginPayload): Promise<AdminSession> {
        const session = await request<AdminSession>('/login', { method: 'POST', body: JSON.stringify(payload) })
        writeAdminToken(session.token)
        return session
    },

    async logout(): Promise<void> {
        try {
            await request<{ ok: boolean }>('/logout', { method: 'POST' })
        } finally {
            writeAdminToken(null)
        }
    },

    me(): Promise<AdminMe> {
        return request<AdminMe>('/me')
    },

    /** 改完口令服务端会换发新令牌，这里顺手换掉，当前设备的会话才不会被自己的改动踢下线。 */
    async changePassword(current: string, next: string): Promise<AdminPasswordResult> {
        const body = await request<AdminPasswordResult>('/password', {
            method: 'POST',
            body: JSON.stringify({ current_password: current, new_password: next }),
        })
        if (body.token) writeAdminToken(body.token)
        return body
    },

    dashboard(): Promise<AdminDashboard> {
        return request('/dashboard')
    },

    profile(): Promise<AdminProfile> {
        return request('/profile')
    },

    profileLogins(): Promise<AdminProfileLoginList> {
        return request('/profile/logins')
    },

    async changeProfilePassword(current: string, next: string, confirm: string): Promise<AdminPasswordResult> {
        const body = await request<AdminPasswordResult>('/profile/password', {
            method: 'POST',
            body: JSON.stringify({ current_password: current, new_password: next, confirm_password: confirm }),
        })
        if (body.token) writeAdminToken(body.token)
        return body
    },

    bindTotp(payload: { secret?: string; code?: string }): Promise<AdminTotpIssue | { ok: boolean; totp_enabled: boolean }> {
        return request('/totp/bind', { method: 'POST', body: JSON.stringify(payload) })
    },

    /** 关闭动态验证器：二次校验（当前密码或动态码）通过后置未启用并清掉种子。 */
    disableTotp(payload: { password?: string; code?: string }): Promise<{ ok: boolean; totp_enabled: boolean }> {
        return request('/totp/disable', { method: 'POST', body: JSON.stringify(payload) })
    },

    listUsers(query?: AdminUserQuery): Promise<AdminUserList> {
        return request(`/users${queryString(query as Record<string, unknown>)}`)
    },

    userDetail(userId: string): Promise<AdminUserDetail> {
        return request(`/users/${encodeURIComponent(userId)}`)
    },

    disableUser(userId: string): Promise<{ ok: boolean; message: string; status: AdminUserStatus }> {
        return request(`/users/${encodeURIComponent(userId)}/disable`, { method: 'POST' })
    },

    enableUser(userId: string): Promise<{ ok: boolean; message: string; status: AdminUserStatus }> {
        return request(`/users/${encodeURIComponent(userId)}/enable`, { method: 'POST' })
    },

    deleteUser(userId: string): Promise<{ ok: boolean; message: string; status: AdminUserStatus }> {
        return request(`/users/${encodeURIComponent(userId)}/delete`, { method: 'POST' })
    },

    forceLogout(userId: string): Promise<{ ok: boolean; message: string; token_version: number }> {
        return request(`/users/${encodeURIComponent(userId)}/force-logout`, { method: 'POST' })
    },

    setUserCommissionRatio(
        userId: string,
        ratioPercent: number | null,
    ): Promise<{ ok: boolean; commission_ratio_override: number | null }> {
        return request(`/users/${encodeURIComponent(userId)}/commission-ratio`, {
            method: 'PUT',
            body: JSON.stringify({ ratio_percent: ratioPercent }),
        })
    },

    /** 导出走带令牌的请求再落地成文件：静态链接带不上 Authorization 头。 */
    async exportUsers(query?: AdminUserQuery): Promise<Blob> {
        const token = readAdminToken()
        const response = await fetch(`${adminBase()}/users/export${queryString(query as Record<string, unknown>)}`, {
            headers: token ? { Authorization: `Bearer ${token}` } : {},
        })
        if (!response.ok) {
            const message = await parseFailure(response)
            if (response.status === 401) writeAdminToken(null)
            throw new AdminApiError(message, response.status)
        }
        return response.blob()
    },

    listOperators(query?: { status?: string; page?: number; page_size?: number }): Promise<AdminOperatorList> {
        return request(`/operators${queryString(query)}`)
    },

    operatorDetail(userId: string): Promise<AdminOperatorRow> {
        return request(`/operators/${encodeURIComponent(userId)}`)
    },

    createOperator(payload: {
        email: string
        role: string
        permissions: string[]
    }): Promise<{
        ok: boolean
        message: string
        id: string
        email: string
        role: string
        temp_password: string
        must_change_password: boolean
    }> {
        return request('/operators', { method: 'POST', body: JSON.stringify(payload) })
    },

    disableOperator(userId: string): Promise<{ ok: boolean; message: string }> {
        return request(`/operators/${encodeURIComponent(userId)}/disable`, { method: 'POST' })
    },

    resetOperatorPassword(userId: string): Promise<{ ok: boolean; message: string; temp_password: string }> {
        return request(`/operators/${encodeURIComponent(userId)}/reset-password`, { method: 'POST' })
    },

    resetOperatorTotp(userId: string): Promise<{ ok: boolean; message: string; totp_enabled: boolean }> {
        return request(`/operators/${encodeURIComponent(userId)}/reset-totp`, { method: 'POST' })
    },

    listPlans(): Promise<AdminPlanList> {
        return request('/plans')
    },

    createPlan(payload: {
        name: string
        period_unit: PlanPeriodUnit
        period_count: number
        price_cents: number
        sort_order: number
        enabled: boolean
        description?: string | null
    }): Promise<{ ok: boolean; message: string; plan: AdminPlan }> {
        return request('/plans', { method: 'POST', body: JSON.stringify(payload) })
    },

    updatePlan(
        planId: string,
        payload: Partial<{
            name: string
            period_unit: PlanPeriodUnit
            period_count: number
            price_cents: number
            sort_order: number
            enabled: boolean
            description: string | null
        }>
    ): Promise<{ ok: boolean; message: string; plan: AdminPlan }> {
        return request(`/plans/${encodeURIComponent(planId)}`, { method: 'PATCH', body: JSON.stringify(payload) })
    },

    togglePlan(planId: string, enabled?: boolean): Promise<{ ok: boolean; message: string; plan: AdminPlan }> {
        return request(`/plans/${encodeURIComponent(planId)}/toggle`, {
            method: 'POST',
            body: JSON.stringify(enabled === undefined ? {} : { enabled }),
        })
    },

    listSubscriptions(query?: AdminSubscriptionQuery): Promise<AdminSubscriptionList> {
        return request(`/subscriptions${queryString(query as Record<string, unknown>)}`)
    },

    subscriptionDetail(subscriptionId: string): Promise<AdminSubscription & { viewer: { email: string } }> {
        return request(`/subscriptions/${encodeURIComponent(subscriptionId)}`)
    },

    grantSubscription(payload: {
        email: string
        plan_id: string
        start_at?: string
        expires_at?: string
        source?: string
        note?: string
    }): Promise<{ ok: boolean; message: string; subscription: AdminSubscription }> {
        return request('/subscriptions/grant', { method: 'POST', body: JSON.stringify(payload) })
    },

    revokeSubscription(subscriptionId: string, reason: string): Promise<{ ok: boolean; message: string; subscription: AdminSubscription }> {
        return request(`/subscriptions/${encodeURIComponent(subscriptionId)}/revoke`, {
            method: 'POST',
            body: JSON.stringify({ reason }),
        })
    },

    listOrders(query?: AdminOrderQuery): Promise<AdminOrderList> {
        return request(`/orders${queryString(query as Record<string, unknown>)}`)
    },

    orderDetail(orderId: string): Promise<AdminOrder & { viewer: { email: string } }> {
        return request(`/orders/${encodeURIComponent(orderId)}`)
    },

    refundOrder(orderId: string, reason: string): Promise<{ ok: boolean; message: string; order: AdminOrder }> {
        return request(`/orders/${encodeURIComponent(orderId)}/refund`, {
            method: 'POST',
            body: JSON.stringify({ reason }),
        })
    },

    redeemOrder(
        orderId: string,
        payload: { channel_txn_id?: string; note: string }
    ): Promise<{ ok: boolean; message: string; order: AdminOrder }> {
        return request(`/orders/${encodeURIComponent(orderId)}/redeem`, {
            method: 'POST',
            body: JSON.stringify(payload),
        })
    },

    listChannels(): Promise<AdminChannelList> {
        return request('/channels')
    },

    updateChannel(code: string, credentials: Record<string, string>): Promise<{ ok: boolean; message: string; channel: AdminChannel }> {
        return request(`/channels/${encodeURIComponent(code)}`, {
            method: 'PUT',
            body: JSON.stringify({ credentials }),
        })
    },

    toggleChannel(code: string, enabled?: boolean): Promise<{ ok: boolean; message: string; channel: AdminChannel }> {
        return request(`/channels/${encodeURIComponent(code)}/toggle`, {
            method: 'POST',
            body: JSON.stringify(enabled === undefined ? {} : { enabled }),
        })
    },

    testChannel(code: string): Promise<{ ok: boolean; message: string; result: AdminChannelTest; channel: AdminChannel }> {
        return request(`/channels/${encodeURIComponent(code)}/test`, { method: 'POST' })
    },

    commissionRules(): Promise<AdminCommissionRules> {
        return request('/commission/rules')
    },

    saveCommissionRules(payload: {
        tiers: Array<{ min_invitee: number; max_invitee: number | null; ratio_bp: number }>
        unlock_days?: number | null
    }): Promise<{ ok: boolean; message: string; rules: AdminCommissionRules }> {
        return request('/commission/rules', { method: 'PUT', body: JSON.stringify(payload) })
    },

    listCommissionRecords(query?: AdminCommissionQuery): Promise<AdminCommissionRecordList> {
        return request(`/commission/records${queryString(query as Record<string, unknown>)}`)
    },

    commissionRecord(recordId: string): Promise<AdminCommissionRecord & { viewer: { email: string } }> {
        return request(`/commission/records/${encodeURIComponent(recordId)}`)
    },

    settleCommission(): Promise<{ ok: boolean; message: string; result: AdminCommissionSettle }> {
        return request('/commission/settle', { method: 'POST' })
    },

    listInvites(query?: AdminInviteQuery): Promise<AdminInviteList> {
        return request(`/invites${queryString(query as Record<string, unknown>)}`)
    },

    listWithdrawals(query?: AdminWithdrawalQuery): Promise<AdminWithdrawalList> {
        return request(`/withdrawals${queryString(query as Record<string, unknown>)}`)
    },

    withdrawalDetail(requestId: string): Promise<AdminWithdrawal & { viewer: { email: string } }> {
        return request(`/withdrawals/${encodeURIComponent(requestId)}`)
    },

    approveWithdrawal(requestId: string): Promise<{ ok: boolean; message: string; withdrawal: AdminWithdrawal }> {
        return request(`/withdrawals/${encodeURIComponent(requestId)}/approve`, { method: 'POST' })
    },

    largeReviewWithdrawal(requestId: string): Promise<{ ok: boolean; message: string; withdrawal: AdminWithdrawal }> {
        return request(`/withdrawals/${encodeURIComponent(requestId)}/large-review`, { method: 'POST' })
    },

    rejectWithdrawal(
        requestId: string,
        reason: string
    ): Promise<{ ok: boolean; message: string; withdrawal: AdminWithdrawal }> {
        return request(`/withdrawals/${encodeURIComponent(requestId)}/reject`, {
            method: 'POST',
            body: JSON.stringify({ reason }),
        })
    },

    uploadWithdrawalVoucher(
        requestId: string,
        voucherPath: string
    ): Promise<{ ok: boolean; message: string; withdrawal: AdminWithdrawal }> {
        return request(`/withdrawals/${encodeURIComponent(requestId)}/voucher`, {
            method: 'POST',
            body: JSON.stringify({ voucher_path: voucherPath }),
        })
    },

    markWithdrawalPaid(requestId: string): Promise<{ ok: boolean; message: string; withdrawal: AdminWithdrawal }> {
        return request(`/withdrawals/${encodeURIComponent(requestId)}/paid`, { method: 'POST' })
    },

    listRealname(query?: AdminRealnameQuery): Promise<AdminRealnameList> {
        return request(`/realname${queryString(query as Record<string, unknown>)}`)
    },

    realnameDetail(rowId: string): Promise<AdminRealnameDetail> {
        return request(`/realname/${encodeURIComponent(rowId)}`)
    },

    approveRealname(rowId: string): Promise<{ ok: boolean; message: string; item: AdminRealnameRow }> {
        return request(`/realname/${encodeURIComponent(rowId)}/approve`, { method: 'POST' })
    },

    rejectRealname(rowId: string, reason: string): Promise<{ ok: boolean; message: string; item: AdminRealnameRow }> {
        return request(`/realname/${encodeURIComponent(rowId)}/reject`, {
            method: 'POST',
            body: JSON.stringify({ reason }),
        })
    },

    configCenter(): Promise<AdminConfigCenter> {
        return request('/config')
    },

    configGroup(group: string): Promise<{ group: AdminConfigGroup; viewer: { email: string } }> {
        return request(`/config/${encodeURIComponent(group)}`)
    },

    /** 模型接入连通性自检：用页面当前表单值各发一条最小调用，不写库、不改配置。 */
    testModelConfig(values: Record<string, string>, prompt = '你好'): Promise<AdminModelProbeResult> {
        return request('/config/model/test', {
            method: 'POST',
            body: JSON.stringify({ values, prompt }),
        })
    },

    saveConfigGroup(group: string, values: Record<string, string>): Promise<AdminConfigSaveResult> {
        return request(`/config/${encodeURIComponent(group)}`, {
            method: 'PUT',
            body: JSON.stringify({ values }),
        })
    },

    revealConfig(key: string): Promise<AdminConfigReveal> {
        return request(`/config/${encodeURIComponent(key)}/reveal`, { method: 'POST' })
    },

    exportConfig(): Promise<AdminConfigExport> {
        return request('/config/export', { method: 'POST', body: JSON.stringify({}) })
    },

    importConfig(content: string): Promise<AdminConfigImport> {
        return request('/config/import', { method: 'POST', body: JSON.stringify({ content }) })
    },

    listTasks(): Promise<AdminTaskList> {
        return request('/tasks')
    },

    taskSchedule(taskType: string): Promise<{ schedule: AdminTaskSchedule; viewer: { email: string } }> {
        return request(`/tasks/${encodeURIComponent(taskType)}/schedule`)
    },

    saveTaskSchedule(
        taskType: string,
        payload: AdminTaskScheduleQuery
    ): Promise<{ ok: boolean; message: string; schedule: AdminTaskSchedule; viewer: { email: string } }> {
        return request(`/tasks/${encodeURIComponent(taskType)}/schedule`, {
            method: 'PUT',
            body: JSON.stringify(payload),
        })
    },

    toggleTask(
        taskType: string,
        enabled: boolean
    ): Promise<{ ok: boolean; message: string; schedule: AdminTaskSchedule; viewer: { email: string } }> {
        return request(`/tasks/${encodeURIComponent(taskType)}/toggle`, {
            method: 'POST',
            body: JSON.stringify({ enabled }),
        })
    },

    runTaskNow(
        taskType: string
    ): Promise<{ ok: boolean; message: string; run: AdminTaskRun; viewer: { email: string } }> {
        return request(`/tasks/${encodeURIComponent(taskType)}/run-now`, { method: 'POST' })
    },

    listTaskRuns(query?: AdminTaskRunQuery): Promise<AdminTaskRunList> {
        return request(`/tasks/runs${queryString(query as Record<string, unknown>)}`)
    },

    opsStatus(): Promise<AdminOpsStatus> {
        return request('/ops/status')
    },

    datasourceHealth(): Promise<AdminDatasourceHealth> {
        return request('/ops/datasource-health')
    },

    notifyHealth(): Promise<AdminNotifyHealth> {
        return request('/ops/notify-health')
    },

    failureCategories(hours?: number): Promise<AdminFailureList> {
        return request(`/ops/failures${queryString({ hours })}`)
    },

    /**
     * 某个失败分类的明细：走同一条 `request()`，所以 401 清令牌与错误文案跟别的接口一回事。
     * `hours` 必填：窗口是明细与聚合行对齐的唯一依据，传 undefined 会被 `queryString` 丢掉、静默落回
     * 后端默认窗口，弹窗里的 N 就跟聚合行的 N 是两个数。窗口没读到，调用方不该发这个请求。
     */
    failureDetail(reason: string, hours: number, limit?: number): Promise<AdminFailureDetail> {
        return request(`/ops/failures/detail${queryString({ reason, hours, limit })}`)
    },

    versionStats(hours?: number): Promise<AdminVersionStats> {
        return request(`/ops/version-stats${queryString({ hours })}`)
    },

    maintenance(): Promise<AdminMaintenance> {
        return request('/maintenance')
    },

    saveMaintenance(payload: AdminMaintenanceQuery): Promise<{ ok: boolean; message: string; maintenance: AdminMaintenance }> {
        return request('/maintenance', { method: 'PUT', body: JSON.stringify(payload) })
    },

    systemLogs(query?: AdminSystemLogQuery): Promise<AdminSystemLogList> {
        return request(`/logs/system${queryString(query as Record<string, unknown>)}`)
    },

    auditLogs(query?: AdminAuditQuery): Promise<AdminAuditList> {
        return request(`/logs/audit${queryString(query as Record<string, unknown>)}`)
    },

    loginLogs(query?: AdminLoginQuery): Promise<AdminLoginList> {
        return request(`/logs/login${queryString(query as Record<string, unknown>)}`)
    },

    exportLogs(query: AdminLogExportQuery): Promise<AdminLogExport> {
        return request(`/logs/export${queryString(query as unknown as Record<string, unknown>)}`)
    },

    feedbacks(query?: AdminFeedbackQuery): Promise<AdminFeedbackList> {
        return request(`/feedbacks${queryString(query as Record<string, unknown>)}`)
    },

    feedbackDetail(feedbackId: string): Promise<AdminFeedbackDetail> {
        return request(`/feedbacks/${encodeURIComponent(feedbackId)}`)
    },

    feedbackUnread(): Promise<{ unread: number; viewer: { email: string } }> {
        return request('/feedbacks/unread-count')
    },

    replyFeedback(
        feedbackId: string,
        content: string
    ): Promise<{ ok: boolean; message: string; feedback: AdminFeedbackItem; viewer: { email: string } }> {
        return request(`/feedbacks/${encodeURIComponent(feedbackId)}/reply`, {
            method: 'POST',
            body: JSON.stringify({ content }),
        })
    },
}

/** 前端强度条口径与后端一致：长度占一份，四类字符各占一份。 */
export function passwordStrength(plain: string): number {
    const text = plain || ''
    let score = Math.min(text.length / 12, 1) * 0.2
    if (/[A-Z]/.test(text)) score += 0.2
    if (/[a-z]/.test(text)) score += 0.2
    if (/[0-9]/.test(text)) score += 0.2
    if (/[^A-Za-z0-9]/.test(text)) score += 0.2
    return Math.round(score * 100)
}

export function strengthLabel(percent: number): string {
    if (percent >= 90) return '强'
    if (percent >= 55) return '中'
    return '弱'
}
