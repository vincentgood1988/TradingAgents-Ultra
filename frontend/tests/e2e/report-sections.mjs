/**
 * 报告章节与空态文案的浏览器回归断言（Playwright）。
 *
 * 覆盖七条：
 *   1) 报告只含 game_theory_report 时，该章节能被自动选中并在报告区渲染，
 *      说明 REPORT_SECTIONS 收录了这个字段（漏收则会停在空态）。
 *   2) 空态：卡头提示与空态正文必须同一口径，没有任何章节正文时两处都只陈述事实。
 *   3) 有报告 → 自动选中 → 点 debate 卡片（激进）→ 报告区切到最终交易决策。
 *   4) 再点同一张分析师卡片取消选中 → 停在空态，不被自动补选回填。
 *   5) 聊天面板「查看报告」不带章节 → 报告区照旧渲染非空正文（不清选择、不锁死自动补选）。
 *   6) 导出与界面显示同一口径：机器标记不外泄，只含机器标记的章节不被导出成空节。
 *   7) 当前章节正文只含机器标记时显示「正在生成报告…」，不渲染空容器、不挂免责声明。
 *
 * 断流回查 `/v1/jobs/*` 按已完成返回（含 `/result` 的结果形状），恢复路径走成功分支，
 * 不会把「分析失败」插进对话把后续文案断言带进失败态；`/v1/reports` 返回空清单，
 * 未 mock 的接口一律 404 并在控制台告警，避免"假成功"掩盖契约变化。
 *
 * 运行方式（前端仓库没有 e2e 基础设施，本脚本自带 mock 后端）：
 *   cd frontend
 *   npm run dev -- --port 4321 --strictPort &
 *   PLAYWRIGHT_MODULE=/path/to/node_modules/playwright \
 *   BASE_URL=http://localhost:4321 node tests/e2e/report-sections.mjs
 *
 * PLAYWRIGHT_MODULE 要指向「包版本与 ~/.cache/ms-playwright 里的浏览器 revision 对得上」的那份安装，
 * 否则 launch 会报 Executable doesn't exist（本机实测 1.62.1 缺 chromium_headless_shell-1234）。
 *
 * 退出码 0 = 全部断言通过；1 = 有断言失败（失败明细打印到 stdout）。
 */

import { createRequire } from 'node:module'
import { readFileSync } from 'node:fs'

const BASE_URL = process.env.BASE_URL || 'http://localhost:4321'

// playwright 库没有随前端依赖安装，用 NODE_PATH / PLAYWRIGHT_MODULE 指向任意一份已装好的 playwright
const playwrightModule = process.env.PLAYWRIGHT_MODULE || 'playwright'
const { chromium } = createRequire(import.meta.url)(playwrightModule)

const AGENTS = [
    ['Analyst Team', 'Market Analyst'],
    ['Analyst Team', 'Social Analyst'],
    ['Analyst Team', 'News Analyst'],
    ['Analyst Team', 'Fundamentals Analyst'],
    ['Analyst Team', 'Macro Analyst'],
    ['Analyst Team', 'Smart Money Analyst'],
    ['Analyst Team', 'Volume Price Analyst'],
    ['Research Team', 'Bull Researcher'],
    ['Research Team', 'Bear Researcher'],
    ['Research Team', 'Research Manager'],
    ['Trading Team', 'Trader'],
    ['Risk Management', 'Aggressive Analyst'],
    ['Risk Management', 'Neutral Analyst'],
    ['Risk Management', 'Conservative Analyst'],
    ['Portfolio Management', 'Portfolio Manager'],
]

const GAME_THEORY_BODY = '主力与散户的预期差正文，用于验证博弈裁判章节渲染。'
const MARKET_BODY = '市场分析正文，用于验证自动选中第一章节。'
const FINAL_BODY = '最终交易决策正文，用于验证 debate 点击后的章节切换。'

function sseBody({ report, chunks }) {
    const events = [
        { event: 'job.ready', data: { job_id: 'job-e2e' } },
        { event: 'job.created', data: { job_id: 'job-e2e', symbol: report.symbol } },
        { event: 'job.running', data: {} },
        { event: 'agent.snapshot', data: { agents: AGENTS.map(([team, agent]) => ({ team, agent, status: 'completed' })) } },
        // 先发一条 is_complete:false 的分片，再发完成帧：正文只经分片累积进 buffer，
        // store 的完成帧不再读 chunk（`addReportChunk` 用 buffer 覆盖 displayed），
        // 这样断言的才是真实的流式路径，而不是 job.completed 里的兜底正文
        ...chunks.flatMap(([section, chunk]) => [
            { event: 'agent.report.chunk', data: { section, chunk, is_complete: false } },
            { event: 'agent.report.chunk', data: { section, chunk: '', is_complete: true } },
        ]),
        {
            event: 'job.completed',
            data: {
                result: report,
                direction: '中性',
                decision: 'HOLD',
                risk_items: [],
                key_metrics: [],
                confidence: 60,
                target_price: null,
                stop_loss_price: null,
            },
        },
    ]
    return [
        ...events.map(e => `event: ${e.event}\ndata: ${JSON.stringify(e.data)}\n\n`),
        'event: done\ndata: [DONE]\n\n',
    ].join('')
}

function assertLocalOrigin() {
    const { hostname } = new URL(BASE_URL)
    if (!['localhost', '127.0.0.1', '::1'].includes(hostname)) {
        throw new Error(`拒绝向非本机地址写入测试凭据：BASE_URL=${BASE_URL}`)
    }
}

async function mockBackend(page, scenario) {
    await page.route('**/*', async (route) => {
        const request = route.request()
        const url = request.url()
        // 按 pathname 判断，BASE_URL / VITE_API_URL 带路径前缀（如 https://host/proxy/api）也能拦住
        const path = new URL(url).pathname
        if (!/(^|\/)(v1|api)\//.test(path)) {
            await route.fallback()
            return
        }
        const json = (body) => route.fulfill({
            status: 200,
            headers: { 'content-type': 'application/json' },
            body: JSON.stringify(body),
        })

        if (path.endsWith('/v1/chat/completions')) {
            await route.fulfill({
                status: 200,
                headers: { 'content-type': 'text/event-stream', 'cache-control': 'no-cache' },
                body: sseBody(scenario),
            })
            return
        }
        if (path.endsWith('/v1/auth/me')) {
            await json({ id: 'e2e-user', email: 'e2e@example.com' })
            return
        }
        if (path.endsWith('/v1/watchlist')) {
            await json({ items: [] })
            return
        }
        if (path.endsWith('/v1/fusion/prefs')) {
            // 侧栏读功能开关，缺这条会抛错把整页打掉
            await json([
                'FUSION_ENABLE_PICKER', 'FUSION_ENABLE_LONGHUBANG', 'FUSION_ENABLE_SECTOR',
                'FUSION_ENABLE_MACRO', 'FUSION_ENABLE_NEWSFLOW', 'FUSION_ENABLE_MONITOR',
                'FUSION_ENABLE_BATCH', 'FUSION_ENABLE_TRADING', 'FUSION_AUTO_EXECUTE',
            ].map(key => ({ key, operator_enabled: true, user_enabled: true, effective: true })))
            return
        }
        if (path.includes('/v1/market/kline')) {
            await json({ symbol: scenario.report.symbol, candles: [] })
            return
        }
        if (path.endsWith('/v1/announcements/latest')) {
            await json({ announcement: null })
            return
        }
        if (path.endsWith('/v1/feedbacks/unread-count')) {
            await json({ unread_count: 0 })
            return
        }
        if (path.endsWith('/v1/reports')) {
            // 真实返回体两段：total 与 reports
            await json({ total: 0, reports: [] })
            return
        }
        if (path.endsWith('/v1/reports/latest-by-symbols')) {
            await json({ reports: [] })
            return
        }
        if (path.includes('/v1/jobs/')) {
            // 流中断后的任务回查：按已完成返回，断流恢复路径落到「已恢复」分支，
            // 不会往对话里插「分析失败」文案把后续断言带进失败态。
            // /result 单独给结果形状，恢复流程不会把状态对象当结果读
            if (path.endsWith('/result')) {
                await json({ job_id: 'job-e2e', status: 'completed', decision: 'HOLD', result: scenario.report })
                return
            }
            await json({ job_id: 'job-e2e', status: 'completed' })
            return
        }
        // 未覆盖的接口：404 + 控制台告警。响应体故意不含中文——api 层会把中文 detail 原样上屏，
        // 那会污染页面文案并让断言误判成真实回归
        console.warn(`[mock] 未覆盖的接口: ${request.method()} ${path}`)
        await route.fulfill({
            status: 404,
            headers: { 'content-type': 'application/json' },
            body: JSON.stringify({ detail: 'not mocked in e2e' }),
        })
    })
}

async function openAnalysis(page, scenario) {
    // 只允许把假 token 种进本机 origin：BASE_URL 被改成远端地址时直接失败，不往真环境写东西
    assertLocalOrigin()
    await page.addInitScript(() => {
        localStorage.setItem('ta-access-token', 'e2e-token')
        localStorage.setItem('ta-user', JSON.stringify({ id: 'e2e-user', email: 'e2e@example.com' }))
    })
    await mockBackend(page, scenario)
    await page.goto(`${BASE_URL}/analysis?symbol=600519.SH`, { waitUntil: 'domcontentloaded' })
    await page.locator('input[placeholder="直接描述你的分析需求..."]').first().waitFor({ state: 'visible', timeout: 30000 })
}

async function runAnalysis(page, prompt) {
    const input = page.locator('input[placeholder="直接描述你的分析需求..."]').first()
    await input.fill(prompt)
    await page.getByRole('button', { name: '发送' }).first().click()
    await page.getByText('分析完成', { exact: false }).first().waitFor({ state: 'visible', timeout: 30000 })
}

function reportPanel(page) {
    return page.locator('[data-testid="report-panel"]').last()
}

let currentScenario = '启动'

// 点协作图上的节点：按 React Flow 的 node id（= Agent 英文名）定位，避免按中文标签做子串匹配；
// 先等挂载、滚进可视区再点，点不动时退回事件派发并留下原因
async function clickGraphNode(page, nodeId, label) {
    const node = page.locator(`.react-flow__node[data-id="${nodeId}"]`).first()
    await node.waitFor({ state: 'attached', timeout: 20000 })
    await node.scrollIntoViewIfNeeded().catch(() => {})
    try {
        await node.click({ timeout: 8000 })
        return
    } catch (error) {
        console.warn(`[e2e] ${label} 卡片常规点击失败，改用事件派发：${error instanceof Error ? error.message : error}`)
    }
    await node.dispatchEvent('click')
}

// 节点可见性的确定性等待：读文案前先等目标节点挂上，不靠调用顺序赌渲染时机
async function waitTestId(page, testId) {
    await page.locator(`[data-testid="${testId}"]`).last().waitFor({ state: 'visible', timeout: 15000 })
}

// 卡头文案的确定性等待：等到报告区卡头出现目标文字再读，不用固定 sleep 赌渲染时机
async function waitPanelTitle(page, expected) {
    await page.waitForFunction(
        (text) => {
            const panels = Array.from(document.querySelectorAll('[data-testid="report-panel"]'))
            const panel = panels[panels.length - 1]
            const title = panel?.querySelector('h2.card-title')
            return !!title && (title.textContent || '').trim() === text
        },
        expected,
        { timeout: 15000 },
    )
}

// 报告区正文的确定性等待：等到报告区文本里出现目标字符串再读，不靠固定时序
async function waitPanelContains(page, expected) {
    await page.waitForFunction(
        (text) => {
            const panels = Array.from(document.querySelectorAll('[data-testid="report-panel"]'))
            const panel = panels[panels.length - 1]
            return !!panel && (panel.textContent || '').includes(text)
        },
        expected,
        { timeout: 15000 },
    )
}

const results = []
function check(name, ok, detail) {
    results.push({ name, ok, detail })
    console.log(`${ok ? 'PASS' : 'FAIL'}  ${name}${detail ? ` :: ${detail}` : ''}`)
}

let browser
let shuttingDown = false

// 退出前先关浏览器，避免超时/异常路径把 Chromium 留成孤儿进程；重复调用只生效一次
async function shutdown(code) {
    if (shuttingDown) return
    shuttingDown = true
    try {
        await browser?.close()
    } catch {
        // 关闭失败不影响退出码
    }
    process.exit(code)
}

// 异常路径也要留下一条失败记录，不能只退出 1 而汇总里仍是「全部通过」
function recordFailure(name, detail) {
    results.push({ name, ok: false, detail })
    console.error(`FAIL  ${name} :: ${detail}`)
}

function printSummary() {
    const failed = results.filter(r => !r.ok)
    console.log(`\n${results.length - failed.length}/${results.length} 断言通过`)
    return failed.length
}

// 看门狗与未捕获拒绝无法回落到主流程，自行打印汇总后再退出
function abort(reason) {
    recordFailure('脚本异常终止', reason)
    printSummary()
    void shutdown(1)
}

// 整轮预算要大于「7 个场景 × 每步 30s 超时」的最坏情况，否则慢机器上会被看门狗误杀
const RUN_TIMEOUT_MS = Number(process.env.RUN_TIMEOUT_MS || 12 * 60 * 1000)
const watchdog = setTimeout(() => {
    abort(`断言运行超过 ${RUN_TIMEOUT_MS}ms 未结束（停在「${currentScenario}」），按失败退出`)
}, RUN_TIMEOUT_MS)
process.on('unhandledRejection', (reason) => {
    abort(`未捕获的 Promise 拒绝：${reason}`)
})

try {
    browser = await chromium.launch()
    // ── 场景 1：报告只含 game_theory_report ────────────────────────────────
    {
        currentScenario = '场景 1：博弈裁判章节自动选中'
        const scenario = {
            report: { symbol: '600519.SH', trade_date: '2026-10-28', game_theory_report: GAME_THEORY_BODY },
            chunks: [['game_theory_report', GAME_THEORY_BODY]],
        }
        const page = await browser.newPage()
        await openAnalysis(page, scenario)
        await runAnalysis(page, '分析 600519.SH 今日走势')
        const panel = reportPanel(page)
        await waitPanelTitle(page, '博弈裁判报告')
        const title = (await panel.locator('h2.card-title').first().innerText()).trim()
        const bodyText = await panel.innerText()
        check(
            'game_theory_report 章节被自动选中并渲染',
            title.includes('博弈裁判报告') && bodyText.includes(GAME_THEORY_BODY),
            `卡头=${title}`,
        )
        await page.close()
    }

    // ── 场景 2：空态卡头与正文同一口径（只有元数据、没有任何章节正文）──────
    {
        currentScenario = '场景 2：空态卡头与正文口径'
        const scenario = {
            report: { symbol: '600519.SH', trade_date: '2026-10-28' },
            chunks: [],
        }
        const page = await browser.newPage()
        await openAnalysis(page, scenario)
        await runAnalysis(page, '分析 600519.SH 今日走势')
        const panel = reportPanel(page)
        // 两个节点都等可见再读，不靠 runAnalysis 返回与渲染的先后顺序
        await waitTestId(page, 'report-header-hint')
        await waitTestId(page, 'report-empty-hint')
        const headerHint = (await panel.locator('[data-testid="report-header-hint"]').first().innerText()).trim()
        const emptyText = (await panel.locator('[data-testid="report-empty-hint"]').first().innerText()).trim()
        check(
            '空态：卡头与正文都说「本次分析暂无报告正文」',
            headerHint === emptyText && emptyText === '本次分析暂无报告正文',
            `卡头=${headerHint} / 正文=${emptyText}`,
        )
        await page.close()
    }

    // ── 场景 3：自动选中 → 点 debate 卡片（激进）→ 章节跟着切换 ────────────
    {
        currentScenario = '场景 3：debate 点击切换章节'
        const scenario = {
            report: {
                symbol: '600519.SH',
                trade_date: '2026-10-28',
                market_report: MARKET_BODY,
                final_trade_decision: FINAL_BODY,
            },
            chunks: [['market_report', MARKET_BODY], ['final_trade_decision', FINAL_BODY]],
        }
        const page = await browser.newPage()
        await openAnalysis(page, scenario)
        await runAnalysis(page, '分析 600519.SH 今日走势')
        const panel = reportPanel(page)
        await waitPanelTitle(page, '市场分析报告')
        const before = (await panel.locator('h2.card-title').first().innerText()).trim()

        await clickGraphNode(page, 'Aggressive Analyst', '激进')
        await waitPanelTitle(page, '最终交易决策')

        const after = (await panel.locator('h2.card-title').first().innerText()).trim()
        const bodyText = await panel.innerText()
        check(
            'debate 卡片点击后报告区切到最终交易决策',
            before === '市场分析报告' && after === '最终交易决策' && bodyText.includes(FINAL_BODY),
            `点击前=${before} / 点击后=${after}`,
        )
        await page.close()
    }

    // ── 场景 4：取消选中后不回填（自动补选每轮只发生一次）────────────────────
    {
        currentScenario = '场景 4：取消选中后不回填'
        const scenario = {
            report: {
                symbol: '600519.SH',
                trade_date: '2026-10-28',
                market_report: MARKET_BODY,
                final_trade_decision: FINAL_BODY,
            },
            chunks: [['market_report', MARKET_BODY], ['final_trade_decision', FINAL_BODY]],
        }
        const page = await browser.newPage()
        await openAnalysis(page, scenario)
        await runAnalysis(page, '分析 600519.SH 今日走势')
        const panel = reportPanel(page)
        await waitPanelTitle(page, '市场分析报告')
        const before = (await panel.locator('h2.card-title').first().innerText()).trim()

        await clickGraphNode(page, 'Market Analyst', '技术面')
        await waitPanelTitle(page, '分析报告')
        await waitTestId(page, 'report-empty-hint')

        const after = (await panel.locator('h2.card-title').first().innerText()).trim()
        const emptyText = (await panel.locator('[data-testid="report-empty-hint"]').first().innerText()).trim()
        check(
            '取消选中后停在空态，不被自动补选回填',
            before === '市场分析报告'
                && after === '分析报告'
                && emptyText === '点击上方智能体卡片查看完整报告',
            `点击前=${before} / 点击后=${after}`,
        )
        await page.close()
    }

    // ── 场景 5：聊天面板「查看报告」只定位不改选择，报告区必须仍有正文 ─────────
    {
        currentScenario = '场景 5：查看报告后报告区不为空'
        const scenario = {
            report: { symbol: '600519.SH', trade_date: '2026-10-28', market_report: MARKET_BODY },
            chunks: [['market_report', MARKET_BODY]],
        }
        const page = await browser.newPage()
        await openAnalysis(page, scenario)
        await runAnalysis(page, '分析 600519.SH 今日走势')
        const panel = reportPanel(page)
        await waitPanelTitle(page, '市场分析报告')

        // 按钮不带章节：只把报告区滚进视口，不许清空用户的选择、也不许把自动选中锁死
        await page.getByRole('button', { name: '查看报告', exact: true }).first().click()
        // 等待本身也当断言：等不到正文就记一条失败，不把整轮打成脚本异常
        const bodyArrived = await waitPanelContains(page, MARKET_BODY).then(() => true).catch(() => false)

        const title = (await panel.locator('h2.card-title').first().innerText()).trim()
        const bodyText = await panel.innerText()
        const emptyCount = await panel.locator('[data-testid="report-empty-hint"]').count()
        check(
            '点「查看报告」后报告区仍渲染非空正文',
            bodyArrived && bodyText.includes(MARKET_BODY) && emptyCount === 0,
            `卡头=${title} / 空态节点=${emptyCount}`,
        )
        await page.close()
    }
    // ── 场景 6：导出与显示同一口径（机器标记不外泄、空节不导出）──────────────
    {
        currentScenario = '场景 6：导出与显示同口径'
        const RAW_MARKET_BODY = `${MARKET_BODY}<!-- VERDICT:BUY-->\n\nFINAL TRANSACTION PROPOSAL: BUY`
        const scenario = {
            report: {
                symbol: '600519.SH',
                trade_date: '2026-10-28',
                market_report: RAW_MARKET_BODY,
                // 只含机器标记：界面上按空处理，导出里也不许出现空节
                sentiment_report: '<!-- VERDICT:BUY-->',
            },
            chunks: [['market_report', RAW_MARKET_BODY]],
        }
        const page = await browser.newPage()
        await openAnalysis(page, scenario)
        await runAnalysis(page, '分析 600519.SH 今日走势')
        const panel = reportPanel(page)
        await waitPanelTitle(page, '市场分析报告')

        const [download] = await Promise.all([
            page.waitForEvent('download', { timeout: 20000 }),
            page.getByRole('button', { name: '导出全部' }).first().click(),
        ])
        const exported = readFileSync(await download.path(), 'utf8')
        const panelText = await panel.innerText()
        check(
            '导出与显示同口径：无机器标记、无空节',
            !exported.includes('<!--')
                && !exported.includes('FINAL TRANSACTION PROPOSAL')
                && exported.includes('最终交易建议：买入')
                && !exported.includes('## 舆情分析报告')
                && !panelText.includes('<!--'),
            `导出含机器标记=${exported.includes('<!--')} / 导出空节=${exported.includes('## 舆情分析报告')}`,
        )
        await page.close()
    }

    // ── 场景 7：只含机器标记的正文按空处理，不许渲染空容器 ────────────────────
    {
        currentScenario = '场景 7：机器标记正文按空处理'
        const scenario = {
            report: {
                symbol: '600519.SH',
                trade_date: '2026-10-28',
                market_report: MARKET_BODY,
                sentiment_report: '<!-- VERDICT:BUY-->\n\n',
            },
            chunks: [['market_report', MARKET_BODY]],
        }
        const page = await browser.newPage()
        await openAnalysis(page, scenario)
        await runAnalysis(page, '分析 600519.SH 今日走势')
        const panel = reportPanel(page)
        await waitPanelTitle(page, '市场分析报告')

        await clickGraphNode(page, 'Social Analyst', '舆情')
        await waitPanelTitle(page, '舆情分析报告')
        const waiting = await waitPanelContains(page, '正在生成报告').then(() => true).catch(() => false)
        const panelText = await panel.innerText()
        check(
            '只含机器标记的正文显示「正在生成报告…」而不是空容器',
            waiting && panelText.includes('正在生成报告') && !panelText.includes('免责声明'),
            `等待提示=${waiting} / 免责声明=${panelText.includes('免责声明')}`,
        )
        await page.close()
    }
} catch (error) {
    // 记录后继续走下面的汇总，保证失败明细与汇总一定打印出来
    recordFailure('脚本异常终止', `（${currentScenario}）${error instanceof Error ? error.message : error}`)
} finally {
    clearTimeout(watchdog)
}

// 显式退出：断言全绿也必须返回 0，不能靠事件循环自然排空（残留句柄会让调用方一直挂着）
await shutdown(printSummary() ? 1 : 0)
