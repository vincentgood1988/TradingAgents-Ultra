import { readFileSync } from 'node:fs'

import { describe, expect, it, vi } from 'vitest'
import { renderToStaticMarkup } from 'react-dom/server'
import { MemoryRouter } from 'react-router-dom'

import { apiStatus, callFusionApi, isLoginExpired } from '@/services/fusionApi'
import Trading from '@/pages/fusion/Trading'
import {
    ConfirmFailureNotice,
    LOGIN_EXPIRED_HINT,
    LOGIN_PATH,
    applySubmitFailure,
    describeSubmitFailure,
    goToLogin,
} from '@/pages/fusion/tradingSubmit'

async function captureFailure(status: number, body: unknown): Promise<unknown> {
    vi.stubGlobal('fetch', async () => new Response(JSON.stringify(body), {
        status,
        headers: { 'Content-Type': 'application/json' },
    }))
    try {
        await callFusionApi('/v1/fusion/trading/order', { method: 'POST' })
        return null
    } catch (exc) {
        return exc
    } finally {
        vi.unstubAllGlobals()
    }
}

describe('下单失败的上屏口径', () => {
    it('401 判成登录过期，弹窗留在原地并换成重新登录的提示', async () => {
        const exc = await captureFailure(401, { detail: '未登录或登录已过期' })
        expect(apiStatus(exc)).toBe(401)
        expect(isLoginExpired(exc)).toBe(true)
        const view = describeSubmitFailure(exc)
        expect(view.keepConfirmOpen).toBe(true)
        expect(view.message).toBe(LOGIN_EXPIRED_HINT)
        expect(view.message).toContain('登录已过期')
    })

    it('弹窗内渲染登录过期提示与去登录入口', () => {
        const html = renderToStaticMarkup(
            <ConfirmFailureNotice message={LOGIN_EXPIRED_HINT} onLogin={() => {}} />,
        )
        expect(html).toContain('登录已过期，请重新登录')
        expect(html).toContain('去登录')
        expect(html).toContain('role="alert"')
    })

    it('非 401 的业务拒绝沿用后端原因并照旧关弹窗', async () => {
        const exc = await captureFailure(400, { detail: '数量需为 100 股的整数倍' })
        const view = describeSubmitFailure(exc)
        expect(apiStatus(exc)).toBe(400)
        expect(view.keepConfirmOpen).toBe(false)
        expect(view.message).toBe('数量需为 100 股的整数倍')
    })

    it('没有状态码的普通错误也照旧关弹窗，文案不变', () => {
        const view = describeSubmitFailure(new Error('网络中断'))
        expect(view.keepConfirmOpen).toBe(false)
        expect(view.message).toBe('网络中断')
        expect(apiStatus(new Error('网络中断'))).toBeNull()
        expect(describeSubmitFailure(undefined).message).toBe('下单失败')
    })
})

const TRADING_SOURCE = readFileSync(new URL('../../../src/pages/fusion/Trading.tsx', import.meta.url), 'utf8')

describe('下单页接上失败判定', () => {
    it('失败分支交给统一的收尾函数，判定不再写在页面里', () => {
        expect(TRADING_SOURCE).toContain('await applySubmitFailure(exc, {')
        expect(TRADING_SOURCE).toContain('<ConfirmFailureNotice')
        expect(TRADING_SOURCE).not.toContain("exc instanceof Error ? exc.message : '下单失败'")
        expect(TRADING_SOURCE).not.toContain('const failure = describeSubmitFailure')
    })
})

/** 替身只记账：这四个动作就是 submitOrder 出错分支对页面做的全部改动。 */
function failureSink() {
    return {
        setPageError: vi.fn<(message: string) => void>(),
        setConfirmError: vi.fn<(message: string) => void>(),
        setConfirmOpen: vi.fn<(open: boolean) => void>(),
        reloadAccount: vi.fn<() => Promise<void>>(async () => {}),
    }
}

describe('401 的收尾：错误只进弹窗', () => {
    it('401 时页面级错误不被写成登录过期文案', async () => {
        const exc = await captureFailure(401, { detail: '未登录或登录已过期' })
        const sink = failureSink()
        await applySubmitFailure(exc, sink)
        expect(sink.setPageError).not.toHaveBeenCalled()
        expect(sink.setConfirmError).toHaveBeenCalledWith(LOGIN_EXPIRED_HINT)
        expect(sink.setConfirmOpen).not.toHaveBeenCalledWith(false)
    })

    it('401 时不再去拉账户，也就不会二次 401', async () => {
        const exc = await captureFailure(401, { detail: '未登录或登录已过期' })
        const sink = failureSink()
        await applySubmitFailure(exc, sink)
        expect(sink.reloadAccount).not.toHaveBeenCalled()
    })

    it('非 401 的错误照旧：页面级错误有值、弹窗关闭、账户重拉一次', async () => {
        const exc = await captureFailure(400, { detail: '数量需为 100 股的整数倍' })
        const sink = failureSink()
        await applySubmitFailure(exc, sink)
        expect(sink.setPageError).toHaveBeenCalledWith('数量需为 100 股的整数倍')
        expect(sink.setConfirmError).toHaveBeenCalledWith('')
        expect(sink.setConfirmOpen).toHaveBeenCalledWith(false)
        expect(sink.reloadAccount).toHaveBeenCalledTimes(1)
    })

    it('没有状态码的普通错误也照旧走页面级错误并重拉账户', async () => {
        const sink = failureSink()
        await applySubmitFailure(new Error('网络中断'), sink)
        expect(sink.setPageError).toHaveBeenCalledWith('网络中断')
        expect(sink.reloadAccount).toHaveBeenCalledTimes(1)
    })
})

describe('去登录走 router 导航', () => {
    it('先清登录态再用 replace 跳 /login，不整页跳转', () => {
        const assign = vi.fn()
        vi.stubGlobal('window', { location: { assign } })
        try {
            const navigate = vi.fn()
            const clearSession = vi.fn()
            goToLogin(navigate, clearSession)
            expect(LOGIN_PATH).toBe('/login')
            expect(clearSession).toHaveBeenCalledTimes(1)
            expect(navigate).toHaveBeenCalledWith('/login', { replace: true })
            expect(assign).not.toHaveBeenCalled()
            expect(clearSession.mock.invocationCallOrder[0])
                .toBeLessThan(navigate.mock.invocationCallOrder[0])
        } finally {
            vi.unstubAllGlobals()
        }
    })

    it('页面接的是 auth store 的 logout，并照旧渲染去登录按钮', () => {
        expect(TRADING_SOURCE).toContain('goToLogin(navigate, logout)')
        expect(TRADING_SOURCE).toContain('useAuthStore')
        expect(TRADING_SOURCE).not.toContain('window.location.assign')
        expect(TRADING_SOURCE).not.toContain('localStorage.removeItem')
    })
})

// ── 模拟盘初始资金已迁到设置页（走查 V4 条15）──────────────────────────────
//
// 交易页第 1 张卡不再画这一行；GET/PUT `/v1/fusion/trading/sim-capital` 没删，只是调用点换到
// Settings.tsx 的 SimCapitalCard。读取失败清旧数字、保存成功回读等行为用例跟着这块 UI 一起
// 迁到 tests/pages/Settings.notify.test.tsx（挂的就是设置页那张卡）。
/** 从 SSR 结果里取四看板容器：按 <div / </div> 配平，不靠字符串猜结尾。 */
function gridBlock(html: string): string {
    const start = html.indexOf('<div class="grid-4 mt-16">')
    expect(start, '交易页找不到四看板容器').toBeGreaterThan(-1)
    let cursor = html.indexOf('>', start) + 1
    let depth = 1
    while (depth > 0) {
        const open = html.indexOf('<div', cursor)
        const close = html.indexOf('</div>', cursor)
        expect(close, '四看板容器没有闭合').toBeGreaterThan(-1)
        if (open !== -1 && open < close) {
            depth += 1
            cursor = open + 4
        } else {
            depth -= 1
            cursor = close + 6
        }
    }
    return html.slice(start, cursor)
}

const TRADING_HTML = renderToStaticMarkup(
    <MemoryRouter>
        <Trading />
    </MemoryRouter>,
)

describe('交易页四看板 · 初始资金已迁出且不用固定高度凑等齐', () => {
    it('① 初始资金那一行（含分隔线、金额、提示与 [修改] 按钮）一行都不留', () => {
        expect(TRADING_SOURCE).not.toContain('模拟盘初始资金')
        expect(TRADING_SOURCE).not.toContain('data-sim-capital')
        expect(TRADING_SOURCE).not.toContain('capitalBusy')
        expect(TRADING_SOURCE).not.toContain('/v1/fusion/trading/sim-capital')
        expect(TRADING_HTML).not.toContain('模拟盘初始资金')
    })

    /**
     * 测试环境没有布局引擎（仓库测试不装 jsdom）：等高改断「同一 grid 行 + 没有高度覆盖」这条
     * CSS 契约 —— `.grid-4` 是 display:grid、未设 align-items，默认 stretch 会把一行内各项拉成
     * 同一高度。真浏览器实测见最终证据（Chromium 1440px，四个 getBoundingClientRect().height
     * 全为 121.96875）。这里再把「四张卡是同一容器的直接子项、且没有固定高度」钉住。
     */
    it('④ 四张卡都是 .grid-4 的直接子项，没有 min-height / 固定 px 硬凑', () => {
        const grid = gridBlock(TRADING_HTML)
        expect(grid.split('class="card card-hover"').length - 1).toBe(4)
        expect(grid).not.toContain('min-height')
        expect(grid).not.toMatch(/style="[^"]*height/)
        expect(TRADING_SOURCE).not.toContain('minHeight')
    })
})
