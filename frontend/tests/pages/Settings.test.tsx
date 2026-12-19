import { readFileSync } from 'node:fs'
import { describe, expect, it } from 'vitest'
import { renderToStaticMarkup } from 'react-dom/server'
import { MemoryRouter } from 'react-router-dom'

import FusionSecurityCard from '@/components/settings/FusionSecurityCard'
import { migrateLegacyPrompt } from '@/components/ChatCopilotPanel'
import Settings, {
    PromptDirtyMark,
    analystsForSave,
    analystTogglePayload,
    buildRuntimeConfigUpdate,
    createAnalystToggleLedger,
    createPromptSource,
    createSerialChannel,
    handleAnalystChannelRejection,
    hasPromptColumn,
    isPromptDirty,
    isPromptUnsaved,
    legacyDropAfterSave,
    legacyPromptDisposition,
    promptPayloadFields,
    readBackPrompt,
    saveFeedback,
    shouldAdoptReadBack,
    shouldRecordConfirmedAnalysts,
    shouldRollbackAnalyst,
    type AnalystMirror,
} from '@/pages/Settings'

const html = renderToStaticMarkup(
    <MemoryRouter>
        <Settings />
    </MemoryRouter>
)
const source = readFileSync(new URL('../../src/pages/Settings.tsx', import.meta.url), 'utf8')

describe('设置页 · 运营专属配置已下架', () => {
    it('does not render the data source card', () => {
        expect(html).not.toContain('数据源与稳定性')
        expect(html).not.toContain('告警分发')
    })

    it('keeps the cards that belong to the user', () => {
        for (const title of ['模型接入', '默认分析配置', '通知与推送', '功能开关', '安全与凭据']) {
            expect(html).toContain(title)
        }
    })

    it('keeps one save entry and it never posts to the operator endpoint', () => {
        expect(html).toContain('保存配置')
        expect(html).not.toContain('保存全部设置')
        expect(source).not.toContain('/v1/fusion/config')
        expect(source).not.toContain('fusionChanges')
    })

    it('keeps the feature switches on the user-level prefs endpoint', () => {
        expect(source).toContain('useFusionPrefs')
        expect(source).toContain('toggleFeatureSwitch')
    })
})

const count = (text: string, needle: string): number => text.split(needle).length - 1

describe('设置页 · 模拟盘初始资金卡（V4 条15）', () => {
    it('是「输入框 + 保存按钮」的卡，不是弹窗；账号隔离那句已按 V5-条7 删掉', () => {
        expect(count(html, '模拟盘初始资金')).toBe(1)
        expect(count(html, '本账号自己设的，别的账号看不到也改不动')).toBe(0)
        expect(html).toContain('id="sim-capital"')
        expect(html).toContain('初始资金（元）')
        expect(html, '迁过来的是卡片，不是原来那个弹窗').not.toContain('改模拟盘初始资金')
    })

    it('③ 渲染顺序紧跟在「功能开关」卡之后', () => {
        const titles = [...html.matchAll(/<h2 class="card-title">([\s\S]*?)<\/h2>/g)].map((match) =>
            match[1].replace(/<[^>]+>/g, '').trim(),
        )
        expect(titles).toContain('模拟盘初始资金')
        expect(titles.indexOf('模拟盘初始资金'), '新卡应排在功能开关卡下方').toBe(
            titles.indexOf('功能开关') + 1,
        )
    })
})

/** 取「创建令牌」那个按钮的开标签：有没有 disabled 写在标签上。 */
function buttonTagOf(pageHtml: string, label: string): string {
    const at = pageHtml.indexOf(label)
    expect(at, `页面上找不到「${label}」`).toBeGreaterThan(-1)
    const open = pageHtml.lastIndexOf('<button', at)
    expect(open).toBeGreaterThan(-1)
    return pageHtml.slice(open, pageHtml.indexOf('>', open) + 1)
}

function securityCard(tokenName: string): string {
    return renderToStaticMarkup(
        <FusionSecurityCard
            tokens={[]}
            tokensLoading={false}
            tokenBusy={false}
            tokenName={tokenName}
            onTokenNameChange={() => undefined}
            issuedToken=""
            onCreateToken={() => undefined}
            onRevokeToken={() => undefined}
        />,
    )
}

describe('设置页 · 「安全与凭据」不再是只读说明块', () => {
    it('凭据显示策略与它那三格写死的值都不在页面上', () => {
        expect(count(html, '凭据显示策略')).toBe(0)
        expect(count(html, '一律掩码')).toBe(0)
        expect(count(html, '掩码后写入')).toBe(0)
        expect(count(html, '默认排除凭据')).toBe(0)
    })

    it('卡片标题与令牌区照旧：标题、令牌区标题、创建令牌按钮都在', () => {
        expect(count(html, '安全与凭据')).toBe(1)
        expect(count(html, 'API 访问令牌')).toBe(1)
        expect(count(html, '创建令牌')).toBe(1)
        expect(html).toContain('最多创建 10 个')
    })

    it('卡片标题下面直接是内容块，没有孤立的分隔线', () => {
        const card = securityCard('')
        expect(count(card, 'role="separator"'), '删掉只读块后卡片内没有需要分隔的相邻板块').toBe(0)
        const head = card.indexOf('class="card-head"')
        expect(head, '卡片头没有渲染出来').toBeGreaterThan(-1)
        const body = card.slice(card.indexOf('</div>', head) + '</div>'.length)
        expect(body.slice(0, 25), '卡头之后第一个元素应是令牌区标题，不是分隔线').toBe('<div class="row-between">')
    })

    it('创建令牌按钮的行为没被这次删减带坏：填了名字就可点，空名字仍禁用', () => {
        expect(buttonTagOf(securityCard(''), '创建令牌')).toContain('disabled')
        const ready = buttonTagOf(securityCard('Open Claw'), '创建令牌')
        expect(ready).toContain('btn-primary')
        expect(ready).not.toContain('disabled')
    })
})

const panelSource = readFileSync(new URL('../../src/components/ChatCopilotPanel.tsx', import.meta.url), 'utf8')

/** 取某个 `const <name> = ... => { ... }` 的函数体文本：花括号配平，不是正则猜结束位置。 */
function functionBody(sourceText: string, name: string): string {
    const start = sourceText.indexOf(`const ${name} = `)
    expect(start, `源码里找不到 ${name}`).toBeGreaterThan(-1)
    const arrow = sourceText.indexOf('=>', start)
    expect(arrow, `${name} 不是箭头函数`).toBeGreaterThan(-1)
    const open = sourceText.indexOf('{', arrow)
    let depth = 0
    for (let i = open; i < sourceText.length; i += 1) {
        if (sourceText[i] === '{') depth += 1
        else if (sourceText[i] === '}') {
            depth -= 1
            if (depth === 0) return sourceText.slice(open, i + 1)
        }
    }
    throw new Error(`${name} 的函数体没有闭合`)
}

describe('设置页 · 分析师切换即保存（T2-10）', () => {
    const toggleBody = functionBody(source, 'toggleAnalyst')

    it('切换时自己发一次 PATCH，只带分析师与两个 warmup 开关', () => {
        expect(toggleBody).toContain('api.updateConfig(')
        expect(toggleBody).toContain('default_analysts: next')
        expect(toggleBody).toContain('warmup: false')
        expect(toggleBody).toContain('force_warmup: false')
    })

    it('先本地置灰、再落库、失败退回这一格并给提示条', () => {
        const optimistic = toggleBody.indexOf('applyAnalystChange(analyst, !wasOn)')
        const request = toggleBody.indexOf('api.updateConfig(')
        const rollback = toggleBody.indexOf('applyAnalystChange(analyst, wasOn)')
        expect(optimistic, '切换没有先动本地状态').toBeGreaterThan(-1)
        expect(request, '先本地置灰，再发请求').toBeGreaterThan(optimistic)
        expect(rollback, '失败分支要退回这一格').toBeGreaterThan(request)
        expect(toggleBody).toContain('setAnalystError(')
        // 回滚只动自己这一格，另一个开关同时在飞时互不覆盖
        const applyBody = functionBody(source, 'applyAnalystChange')
        // 状态与同步镜像走同一个推进口（那里才写 setDefaultAnalysts，见返修三 ②）
        expect(applyBody).toContain('adoptAnalysts(next)')
        expect(applyBody).toContain('defaultAnalystsMirror.current')
        const adoptBody = functionBody(source, 'adoptAnalysts')
        expect(adoptBody).toContain('setDefaultAnalysts(next)')
        expect(adoptBody).toContain('defaultAnalystsMirror.current = next')
        // 失败提示条要真的渲染在页面上，不能只存进 state
        expect(source).toContain('{analystError ? <div className="modal-warn">{analystError}</div> : null}')
    })

    it('仍然只有一个保存入口，没有为分析师再加按钮', () => {
        expect(count(html, '保存配置')).toBe(1)
        expect(count(html, '保存分析师')).toBe(0)
        expect(count(html, '保存默认分析师')).toBe(0)
    })

    it('本地缓存只在服务端确认之后写', () => {
        const submitBody = functionBody(source, 'submitConfig')
        const request = submitBody.indexOf('api.updateConfig(')
        const persist = submitBody.indexOf('persistLocalSettings(')
        expect(request, 'submitConfig 里没有保存请求').toBeGreaterThan(-1)
        expect(persist, 'persistLocalSettings 必须挪到 await 之后').toBeGreaterThan(request)
    })
})

describe('设置页 · 自定义提示落库（T2-10）', () => {
    it('空数组是「全部取消」这个合法状态，回读不再要求长度大于 0', () => {
        expect(source).not.toContain('cfg.default_analysts.length > 0')
        expect(source).toContain('if (Array.isArray(cfg.default_analysts)) {')
    })

    it('提示从配置接口回读、随保存写回', () => {
        // 读回读值按「这一列在不在回包里」判：null（没存过/被清空）算读到了，缺键才算没读到
        expect(source).toContain('hasPromptColumn(configWithPrompt)')
        expect(source).toContain('readBackPrompt(configWithPrompt)')
        expect(source).toContain('custom_prompt: input.customPrompt')
    })

    it('提示不再进 localStorage：缓存的只有分析师', () => {
        const persistBody = functionBody(source, 'persistLocalSettings')
        expect(persistBody).toContain('defaultAnalysts: analysts')
        expect(persistBody).not.toContain('customPrompt')
        // 不许再把提示写成新的本地缓存；读只允许一处——旧版残留的迁移读点，去处由服务端值决定
        expect(source).not.toContain("localStorage.setItem('ta-custom-prompt'")
        expect(count(source, "localStorage.getItem('ta-custom-prompt')")).toBe(1)
        const readAt = source.indexOf("localStorage.getItem('ta-custom-prompt')")
        expect(source.slice(source.lastIndexOf('function ', readAt), readAt)).toContain('function readLegacyPrompt')
    })

    it('对话副驾不再自己拼一份提示（改由后端按用户配置注入）', () => {
        expect(panelSource).not.toContain("localStorage.getItem('ta-custom-prompt')")
        expect(panelSource).not.toContain('[分析要求]')
        expect(panelSource).not.toContain('fullPrompt')
    })
})

describe('设置页 · 旧版本地那份提示不许在读到服务端之前被删（2D-3 返修五）', () => {
    const legacy = '盯住毛利率与经营现金流'

    it('服务端为空、本地有内容：判成留作草稿，本地这份先不删', () => {
        expect(legacyPromptDisposition('', legacy)).toBe('keep-as-draft')
        expect(legacyPromptDisposition('  ', `\n${legacy}\n`)).toBe('keep-as-draft')
    })

    it('抬成草稿后页面就是「未保存」，这段内容看得见也改得动', () => {
        const disposition = legacyPromptDisposition('', legacy)
        const draft = disposition === 'keep-as-draft' ? legacy : ''
        const stored = readBackPrompt({ custom_prompt: '' })
        expect(draft, '本地这份必须变成输入框里的内容').toBe(legacy)
        expect(isPromptDirty(draft, stored)).toBe(true)
        expect(renderToStaticMarkup(<PromptDirtyMark dirty={isPromptDirty(draft, stored)} />)).toContain('未保存')
    })

    it('服务端已有内容：以服务端为准，本地残留照常清理，不覆盖服务端', () => {
        expect(legacyPromptDisposition('盯住毛利率', legacy)).toBe('drop-local')
        expect(readBackPrompt({ custom_prompt: '盯住毛利率' })).toBe('盯住毛利率')
    })

    it('本地本来就空：没有要保的内容，清理照常（removeItem 对不存在的键是空操作）', () => {
        expect(legacyPromptDisposition('', '')).toBe('drop-local')
        expect(legacyPromptDisposition('', '   ')).toBe('drop-local')
    })

    it('删除点在读到回读值之后：挂载清理段不再提前删本地那份', () => {
        const removeAt = source.indexOf("localStorage.removeItem('ta-custom-prompt')")
        expect(removeAt, '源码里找不到这次唯一的删除点').toBeGreaterThan(-1)
        expect(count(source, "localStorage.removeItem('ta-custom-prompt')")).toBe(1)
        // 唯一的删除点包在 dropLegacyPrompt 里，页面一律经它删
        expect(source.slice(source.lastIndexOf('function ', removeAt), removeAt)).toContain('function dropLegacyPrompt')
        // 挂载清理段整段不许再碰这个键：这时还没读到服务端有没有内容
        const mountBody = source.slice(
            source.indexOf("const stored = localStorage.getItem('tradingagents-settings')"),
            source.indexOf('void loadConfig()'),
        )
        expect(mountBody, '挂载时无条件删掉就是这条缺陷本身').not.toContain("removeItem('ta-custom-prompt')")
        expect(mountBody, '挂载清理段也不许把它读出来当运行期来源').not.toContain("getItem('ta-custom-prompt')")
        const loadBody = functionBody(source, 'loadConfig')
        expect(loadBody.indexOf('const readBack = readBackPrompt(configWithPrompt)')).toBeGreaterThan(-1)
        expect(loadBody, '去处按回读值判，不按本地有没有内容判').toContain('legacyPromptDisposition(readBack, legacyPrompt)')
        expect(loadBody.indexOf('dropLegacyPrompt()')).toBeGreaterThan(
            loadBody.indexOf('const readBack = readBackPrompt(configWithPrompt)'),
        )
        // 草稿与基线一起落、算读到过：输入框里有内容、基线仍是服务端空值，所以显示「未保存」
        expect(loadBody).toContain('promptSource.promoteLegacy(legacyPrompt, readBack, promptTicket)')
    })
})

/** 载荷入参的基线：只让每条用例改它自己要验的那几项。 */
const payloadInput = {
    llmProvider: 'openai',
    backendUrl: '',
    deepThinkLlm: 'deep-model',
    quickThinkLlm: 'quick-model',
    maxDebateRounds: 1,
    maxRiskRounds: 1,
    apiKey: '',
    defaultAnalysts: ['market'],
    includeEmail: true,
    includeWecom: true,
    wecomWebhook: '',
    wecomReportEnabled: true,
    emailReportEnabled: true,
    customPromptLoaded: true,
    customPrompt: '',
}

describe('设置页 · 配置没读到时不覆盖已存提示（2D-3 ④）', () => {
    it('配置没读到（或还没回来）：载荷里不出现 custom_prompt 这个字段', () => {
        const payload = buildRuntimeConfigUpdate({
            ...payloadInput,
            customPromptLoaded: false,
            customPrompt: '',
        })
        expect('custom_prompt' in payload).toBe(false)
        expect(Object.keys(payload)).not.toContain('custom_prompt')
    })

    it('配置读到了、用户把提示清空：字段在、值是空串（这是合法操作，不许一起挡掉）', () => {
        const payload = buildRuntimeConfigUpdate({
            ...payloadInput,
            customPromptLoaded: true,
            customPrompt: '',
        })
        expect('custom_prompt' in payload).toBe(true)
        expect(payload.custom_prompt).toBe('')
    })

    it('配置读到了、用户也写了提示：原样上送', () => {
        const payload = buildRuntimeConfigUpdate({
            ...payloadInput,
            customPromptLoaded: true,
            customPrompt: '盯住毛利率与经营现金流',
        })
        expect(payload.custom_prompt).toBe('盯住毛利率与经营现金流')
    })

    it('载荷真正发出去的 JSON 里也没有这个键（undefined 也会被丢掉，这里按线格式钉）', () => {
        const payload = buildRuntimeConfigUpdate({
            ...payloadInput,
            customPromptLoaded: false,
            customPrompt: '',
        })
        const wire = JSON.parse(JSON.stringify(payload)) as Record<string, unknown>
        expect(Object.keys(wire)).not.toContain('custom_prompt')
        expect('custom_prompt' in wire).toBe(false)
    })

    it('重构后的载荷没丢其他字段：模型、分析师、两个通知开关照旧', () => {
        const payload = buildRuntimeConfigUpdate({
            ...payloadInput,
            customPromptLoaded: true,
            customPrompt: '盯住毛利率',
        })
        expect(payload.llm_provider).toBe('openai')
        expect(payload.deep_think_llm).toBe('deep-model')
        expect(payload.quick_think_llm).toBe('quick-model')
        expect(payload.max_debate_rounds).toBe(1)
        expect(payload.max_risk_discuss_rounds).toBe(1)
        expect(payload.default_analysts).toEqual(['market'])
        expect(payload.email_report_enabled).toBe(true)
        expect(payload.wecom_report_enabled).toBe(true)
        // 空 Key / 空 base url 不覆盖服务端已存值：线上发出去的 JSON 里没有这两个键
        const wire = JSON.parse(JSON.stringify(payload)) as Record<string, unknown>
        expect('api_key' in wire).toBe(false)
        expect('backend_url' in wire).toBe(false)
    })

    it('页面把「读到过没有」这一位交给载荷，且回读成功才置真', () => {
        const builderBody = functionBody(source, 'buildRuntimeConfigPayload')
        expect(builderBody, '载荷构造这一刻从源里取快照').toContain('const promptNow = promptSource.read()')
        expect(builderBody, '草稿与回包判据取同一个源').toContain('...promptPayloadFields(promptNow),')
        // 两项出自同一份快照：不存在「值新、标志位旧」或反过来的窗口
        expect(promptPayloadFields({ loaded: true, draft: '盯住毛利率', stored: '' }))
            .toEqual({ customPromptLoaded: true, customPrompt: '盯住毛利率' })
        expect(promptPayloadFields({ loaded: false, draft: '', stored: '' }).customPromptLoaded).toBe(false)
        // 无条件带上这一列就是这条意见本身
        expect(source).not.toContain('custom_prompt: customPrompt')
    })
})

describe('设置页 · 分析师开关的在飞状态按开关记（2D-3 ③）', () => {
    it('第一个开关还在飞时，第二个开关的请求照样发得出去', () => {
        const ledger = createAnalystToggleLedger()
        expect(ledger.begin('market')).toBe(true)
        expect(ledger.begin('social'), '一个开关在飞不该把别的开关一起挡掉').toBe(true)
        expect(ledger.inFlight()).toEqual(['market', 'social'])
    })

    it('同一个开关连点两下只发一个请求', () => {
        const ledger = createAnalystToggleLedger()
        expect(ledger.begin('market')).toBe(true)
        expect(ledger.begin('market'), '同一格第二次点击不许再发').toBe(false)
        ledger.end('market')
        expect(ledger.begin('market'), '上一次回来之后同一个开关可以再点').toBe(true)
    })

    it('某一格收尾只撤掉自己，别的开关还在飞', () => {
        const ledger = createAnalystToggleLedger()
        ledger.begin('market')
        ledger.begin('news')
        ledger.end('market')
        expect(ledger.inFlight()).toEqual(['news'])
    })

    it('守卫走的是同步台账，不是渲染闭包里的单个布尔', () => {
        const toggleBody = functionBody(source, 'toggleAnalyst')
        expect(toggleBody).toContain('analystLedger.current.begin(analyst)')
        expect(toggleBody).not.toContain('if (analystSaving) return')
        expect(source).not.toContain('const [analystSaving, setAnalystSaving]')
    })

    it('七个开关在渲染结果里各自带着自己的在飞标记，闲时谁也不额外禁用', () => {
        expect(count(html, 'aria-busy="false"')).toBe(7)
        const group = html.indexOf('aria-label="默认启用分析师"')
        expect(group).toBeGreaterThan(-1)
        const block = html.slice(group, html.indexOf('</div>', group))
        expect(count(block, '<button')).toBe(7)
        // 首屏配置还没读回来（见「读数期间不许写」那组）：七格一并禁用，理由只有一个——没读到
        expect(count(block, 'disabled=""')).toBe(7)
        // 禁用理由只有一个：`!configRead`（在飞标记在闲时全为 false），七格都由它把关
        expect(count(source, '|| !configRead}')).toBe(7)
    })

    it('正在保存的那一格在界面上有可见的进行中状态，且只挡自己', () => {
        for (const key of ['market', 'social', 'news', 'fundamentals', 'macro', 'smart_money', 'volume_price']) {
            // 在飞只挡自己这一格；`!configRead` 与在飞无关，它挡的是「配置还没读回来」（见读数期间那一组）
            expect(source).toContain(`disabled={isAnalystSaving('${key}') || !configRead}`)
            expect(source).toContain(`aria-busy={isAnalystSaving('${key}')}`)
            expect(source).toContain(`{isAnalystSaving('${key}') ? <Loader2 className="animate-spin" /> : null}`)
        }
        expect(source).not.toContain('disabled={analystSaving}')
    })
})

describe('设置页 · 保存取同步镜像而不是渲染态（2D-3 返修二 ①）', () => {
    it('点开关后重渲染还没发生：保存取到的是镜像里的新值，含刚点的那个分析师', () => {
        // 用户点了 news：事件里同步改了镜像，而这一轮跑着的闭包里分析师还是旧的一份
        const mirror = { current: ['market'] }
        const renderedAnalysts = ['market']
        mirror.current = ['market', 'news']
        expect(analystsForSave(mirror)).toEqual(['market', 'news'])
        expect(analystsForSave(mirror)).toContain('news')
        expect(analystsForSave(mirror)).not.toEqual(renderedAnalysts)
    })

    it('载荷里的分析师列表取自这个动作，裸的渲染态不再上送', () => {
        const payloadBody = functionBody(source, 'buildRuntimeConfigPayload')
        expect(payloadBody).toContain('defaultAnalysts: analystsForSave(defaultAnalystsMirror)')
        expect(payloadBody).not.toMatch(/defaultAnalysts,\n/)
    })

    it('载荷真正发出去的字段是新的那份：镜像推进后 default_analysts 跟着变', () => {
        const mirror = { current: ['market'] }
        const before = buildRuntimeConfigUpdate({ ...payloadInput, defaultAnalysts: analystsForSave(mirror) })
        mirror.current = [...mirror.current, 'news'] // 用户点了 news，重渲染还没发生
        const after = buildRuntimeConfigUpdate({ ...payloadInput, defaultAnalysts: analystsForSave(mirror) })
        expect(before.default_analysts).toEqual(['market'])
        expect(after.default_analysts).toEqual(['market', 'news'])
        const wire = JSON.parse(JSON.stringify(after)) as { default_analysts: string[] }
        expect(wire.default_analysts).toContain('news')
    })

    it('本地缓存也取镜像：保存成功后落的是新值', () => {
        const submitBody = functionBody(source, 'submitConfig')
        const request = submitBody.indexOf('api.updateConfig(')
        const persist = submitBody.indexOf('persistLocalSettings(')
        expect(persist, '本地缓存要挪到 await 之后').toBeGreaterThan(request)
        // 旧断言断的是「缓存取渲染外的镜像」（C-14 口径）。镜像里还含着别笔没上送的乐观值，
        // 写进缓存等于把没人确认过的状态当成服务端值（C-19 ②），所以现在写的是这一笔落地后
        // 服务端那一份：带回回显就按回显，没带回就是这一笔真正发出去的数组。
        expect(submitBody.slice(persist)).toContain('persistLocalSettings(confirmedAnalysts)')
        expect(submitBody).toContain('const confirmedAnalysts = echoedAnalysts ?? sentAnalysts')
        expect(submitBody).not.toContain('persistLocalSettings(defaultAnalysts)')
    })

    it('开关保存仍读镜像，没有为了「对齐」把方向改成读渲染态', () => {
        const toggleBody = functionBody(source, 'toggleAnalyst')
        expect(toggleBody).toContain('defaultAnalystsMirror.current')
        expect(toggleBody).not.toContain('defaultAnalysts.includes(analyst)')
    })
})

describe('设置页 · 提示的未保存状态（2D-3 返修二 ②）', () => {
    it('输入框与服务端确认值不一致就是未保存；一致就不是', () => {
        expect(isPromptDirty('盯住毛利率', '')).toBe(true)
        expect(isPromptDirty('', '旧提示')).toBe(true)
        expect(isPromptDirty('', '')).toBe(false)
        expect(isPromptDirty('旧提示', '旧提示')).toBe(false)
    })

    it('未保存时界面上有可断言的标记，干净时什么都没有', () => {
        const dirtyMark = renderToStaticMarkup(<PromptDirtyMark dirty />)
        expect(dirtyMark).toContain('未保存')
        expect(dirtyMark).toContain('data-unsaved="true"')
        expect(dirtyMark).toContain('badge-amber')
        expect(renderToStaticMarkup(<PromptDirtyMark dirty={false} />)).toBe('')
    })

    it('干净页面上没有待保存标记：输入框与保存按钮都报干净', () => {
        expect(html).toContain('data-unsaved="false"')
        expect(html).toContain('data-pending-save="false"')
        expect(html).not.toContain('data-unsaved="true"')
        expect(html).not.toContain('data-pending-save="true"')
    })

    it('页面把标记挂在提示输入框与保存按钮上', () => {
        expect(source).toContain('<PromptDirtyMark dirty={promptDirty} />')
        expect(source).toContain("data-unsaved={promptDirty ? 'true' : 'false'}")
        expect(source).toContain("data-pending-save={promptDirty ? 'true' : 'false'}")
        const field = source.slice(
            source.indexOf('id="settings-custom-prompt"'),
            source.indexOf('placeholder="例如：更关注估值安全边际'),
        )
        expect(field, '输入框自己也要看得出来没落库').toContain("borderColor: 'var(--amber-400)'")
    })

    it('保存成功后标记消失：回读把输入框与基线一起换成回读值', () => {
        const acceptBody = bracedBlockAfter(source, 'acceptServer(value, ticket)')
        expect(acceptBody).toContain('commit({ loaded: true, draft: value, stored: value })')
        // 三项一起落，不存在只换其中一两处、让标记消不掉的路径
        const promptSourceSample = createPromptSource()
        promptSourceSample.acceptServer('盯住毛利率', promptSourceSample.ticket())
        const landed = promptSourceSample.read()
        expect(landed).toEqual({ loaded: true, draft: '盯住毛利率', stored: '盯住毛利率' })
        expect(isPromptDirty(landed.draft, landed.stored)).toBe(false)
        expect(source).toContain('const promptDirty = isPromptUnsaved(prompt)')
    })

    it('不用说明文案解释保存方式：没有「请点击」「点击上方」这类字句', () => {
        for (const copy of ['请点击', '点击上方', '记得保存', '别忘了保存', '保存后生效']) {
            expect(source, `禁写解释保存机制的文案：${copy}`).not.toContain(copy)
        }
    })
})

describe('设置页 · 保存后把提示回读进输入框（2D-3 返修二 ③）', () => {
    it('服务端把纯空白规整成空值：回读是空串，不是那段空白', () => {
        expect(readBackPrompt({ custom_prompt: null })).toBe('')
        expect(readBackPrompt({ custom_prompt: '   ' })).toBe('')
        expect(readBackPrompt(undefined)).toBe('')
    })

    it('正常内容按服务端回读值显示', () => {
        expect(readBackPrompt({ custom_prompt: '盯住毛利率与经营现金流' })).toBe('盯住毛利率与经营现金流')
        // 服务端存的是 strip 之后的值，回读也不再带首尾空白
        expect(readBackPrompt({ custom_prompt: '  盯住毛利率  ' })).toBe('盯住毛利率')
    })

    it('存进去的是纯空白：服务端规整成空值，回读之后输入框为空且标记消失', () => {
        const draft = '   '
        // 比较与回读同一口径（去首尾空白）：纯空白草稿在服务端就是空值，与空基线同值，所以不算未保存
        expect(isPromptDirty(draft, '')).toBe(false)
        // 基线上有内容时，敲空白就是要把它改掉，仍然算未保存
        expect(isPromptDirty(draft, '旧提示')).toBe(true)
        const afterSave = readBackPrompt({ custom_prompt: null }) // 服务端把纯空白规整成空值
        expect(afterSave).toBe('')
        expect(isPromptDirty(afterSave, afterSave)).toBe(false)
    })

    it('回读之后未保存标记消失，且这一列算读到过、下一次保存会带上它', () => {
        const kept = readBackPrompt({ custom_prompt: '盯住毛利率' })
        expect(isPromptDirty(kept, kept)).toBe(false)
        const cleared = readBackPrompt({ custom_prompt: null })
        expect(isPromptDirty(cleared, cleared)).toBe(false)
        const payload = buildRuntimeConfigUpdate({
            ...payloadInput,
            customPromptLoaded: true,
            customPrompt: cleared,
        })
        expect('custom_prompt' in payload).toBe(true)
        expect(payload.custom_prompt).toBe('')
    })

    it('页面在保存成功后回读，并把「已加载」一并置真', () => {
        const submitBody = functionBody(source, 'submitConfig')
        const reportToggle = submitBody.indexOf('setWecomReportEnabled(')
        const readback = submitBody.indexOf('promptSource.acceptServer(readBackPrompt(')
        expect(readback, '保存成功后要按服务端返回值刷新提示').toBeGreaterThan(reportToggle)
        // 采纳服务端值这一步就把「读到过没有」置真：同一个提交里落，不再另开一条置真路径
        const settled = createPromptSource()
        expect(settled.read().loaded).toBe(false)
        settled.acceptServer(readBackPrompt({ custom_prompt: '盯住毛利率' }), settled.ticket())
        expect(settled.read().loaded, '回读之后这一列就算读到过').toBe(true)
        expect(submitBody).toContain('response.current as RuntimeConfigWithPrompt')
    })
})

describe('设置页 · 连切两个不同分析师不互相覆盖（2D-3 返修三 ①）', () => {
    it('后一笔等上一笔落地才发，载荷在发送这一刻取：两笔不是同一份旧快照', async () => {
        const mirror: AnalystMirror = { current: ['market'] }
        const channel = createSerialChannel()
        const sent: string[][] = []
        let server: string[] = [...mirror.current]
        let releaseFirst = () => {}
        const firstGate = new Promise<void>((resolve) => { releaseFirst = () => resolve() })

        // 用户点了 social：事件里同步改镜像，重渲染还没发生
        mirror.current = ['market', 'social']
        const first = channel.run(async () => {
            const next = analystTogglePayload(mirror)
            sent.push(next)
            await firstGate
            server = [...next]
        })
        // 队列在微任务里启动第一笔：让它出去
        await Promise.resolve()
        await Promise.resolve()
        expect(sent, '第一笔已经发出去、还挂在网上').toHaveLength(1)

        // 第一个请求还在飞时又点了 news
        mirror.current = ['market', 'social', 'news']
        const second = channel.run(async () => {
            const next = analystTogglePayload(mirror)
            sent.push(next)
            server = [...next]
        })
        await Promise.resolve()
        await Promise.resolve()
        expect(sent, '上一笔还在飞时，第二笔不许跟着出去').toHaveLength(1)

        releaseFirst()
        await Promise.all([first, second])

        expect(sent).toHaveLength(2)
        expect(sent[0]).toEqual(['market', 'social'])
        expect(sent[1], '后一笔要带着前一笔刚点的那个分析师').toEqual(['market', 'social', 'news'])
        // 服务端整体覆盖写：最后落地的那份把两个开关都留着
        expect(server).toEqual(['market', 'social', 'news'])
        expect(server).toContain('social')
        expect(server).toContain('news')
    })

    it('对照：两笔都按点击那一刻的旧快照各算各的，先点的那格会被后到的整份覆盖掉', () => {
        // 这就是串行之前的老写法：点 social 与点 news 用的是同一份 ['market']
        const snapshotAtClick = ['market']
        const wireSocial = [...snapshotAtClick, 'social']
        const wireNews = [...snapshotAtClick, 'news']
        // 后到的整份覆盖先到的：social 在服务端丢了
        expect(wireNews).not.toContain('social')
        expect(wireSocial).not.toContain('news')
    })

    it('队列不挡后一笔：上一笔失败也照样放行下一笔', async () => {
        const channel = createSerialChannel()
        const done: string[] = []
        const first = channel.run(async () => {
            done.push('first')
            throw new Error('第一笔失败')
        })
        await expect(first).rejects.toThrow('第一笔失败')
        await channel.run(async () => { done.push('second') })
        expect(done).toEqual(['first', 'second'])
    })

    it('失败回滚按服务端事实判：服务端已经有这个值就不回滚，没有就退回', () => {
        // 旧断言断的是「只有最后一次写入（myWork === analystWorkSeq.current）才回滚自己那一格」（C-14 的序号口径）。
        // C-19 ① 之后判据是「服务端确认过的数组里有没有我这次要的值」：序号只能说明有没有更晚的写入，
        // 说不清那一笔到底有没有把这个值写进服务端，于是「更晚那笔自己失败」时会永久留下未落库的开关。
        const toggleBody = functionBody(source, 'toggleAnalyst')
        expect(toggleBody).toContain('const myWork = analystWorkSeq.current + 1')
        expect(toggleBody).toContain('shouldRollbackAnalyst({ analyst, wasOn, confirmed: analystConfirmed.current })')
        expect(source).toContain('const analystConfirmed = useRef<string[] | null>(null)')

        // 判据本身：服务端确认过的那份里有我这次要的值 → 不回滚；没有 → 退回
        expect(shouldRollbackAnalyst({ analyst: 'market', wasOn: true, confirmed: ['social'] }), '服务端已经是关：不用退').toBe(false)
        expect(shouldRollbackAnalyst({ analyst: 'market', wasOn: true, confirmed: ['market', 'social'] }), '服务端还是开：退回').toBe(true)
        expect(shouldRollbackAnalyst({ analyst: 'news', wasOn: false, confirmed: ['social', 'news'] }), '服务端已经是开：不用退').toBe(false)
        expect(shouldRollbackAnalyst({ analyst: 'news', wasOn: false, confirmed: ['social'] }), '服务端没有它：退回').toBe(true)
        expect(shouldRollbackAnalyst({ analyst: 'news', wasOn: false, confirmed: null }), '还没有任何服务端读数：退回').toBe(true)
    })

    it('开关请求真的走了这条通道，载荷在任务内部取', () => {
        const toggleBody = functionBody(source, 'toggleAnalyst')
        const queued = toggleBody.indexOf('analystChannel.current.run(')
        const payload = toggleBody.indexOf('analystTogglePayload(defaultAnalystsMirror)')
        const request = toggleBody.indexOf('api.updateConfig(')
        expect(queued, '开关请求要排队，不许两笔并发各算各的').toBeGreaterThan(-1)
        expect(payload, '载荷在轮到这一笔时才取').toBeGreaterThan(queued)
        expect(request).toBeGreaterThan(payload)
        expect(source).toContain('const analystChannel = useRef(createSerialChannel())')
    })
})

describe('设置页 · 镜像不由渲染态回写（2D-3 返修三 ②）', () => {
    it('镜像只有一处写入，且不在渲染后的 effect 里', () => {
        expect(count(source, 'defaultAnalystsMirror.current ='), '镜像写入点只能有一处（推进口）').toBe(1)
        expect(source).not.toContain('defaultAnalystsMirror.current = defaultAnalysts')
        expect(source, '不许再有「渲染后把渲染态抄进镜像」的 effect').not.toContain('}, [defaultAnalysts])')
        const adoptBody = functionBody(source, 'adoptAnalysts')
        expect(adoptBody).toContain('defaultAnalystsMirror.current = next')
        expect(adoptBody).toContain('setDefaultAnalysts(next)')
    })

    it('一次迟到的旧提交之后，紧接着的保存发出去的仍是新值', () => {
        const mirror: AnalystMirror = { current: ['market', 'news'] }
        const staleRendered = ['market'] // 旧渲染闭包里的那一份，已经过期
        expect(staleRendered).not.toContain('news')
        expect(analystsForSave(mirror)).toEqual(['market', 'news'])
        const payload = buildRuntimeConfigUpdate({ ...payloadInput, defaultAnalysts: analystsForSave(mirror) })
        expect(payload.default_analysts).toContain('news')
    })

    it('配置回读比开关操作晚到时不许把数组倒回去', () => {
        const loadBody = functionBody(source, 'loadConfig')
        // 判据是「这一次 GET 之后有没有新的开关编辑」，不是「用户动过没有」：
        // 请求之前动过的那次已经写进服务端，回读到的就是它的结果，照常采用
        expect(loadBody).toContain('if (analystEditSeq.current === editSeqAtRequest) {')
        expect(loadBody).toContain('adoptAnalysts(cfg.default_analysts)')
        expect(loadBody).toContain('const editSeqAtRequest = analystEditSeq.current')
        expect(functionBody(source, 'applyAnalystChange')).toContain('analystEditSeq.current += 1')
        // 配置回读与本地缓存回填走同一个推进口：不存在第二条写镜像的路
        expect(source).toContain('adoptAnalysts(s.defaultAnalysts)')
    })
})

describe('设置页 · 配置没读到时提示不许装成已保存（2D-3 返修三 ③）', () => {
    const promptFieldTag = html.slice(
        html.indexOf('id="settings-custom-prompt"'),
        html.indexOf('placeholder="例如：更关注估值安全边际'),
    )

    it('配置没读到时提示输入不可编辑，并明确标出未加载', () => {
        expect(promptFieldTag, '首屏（配置还没回来）输入框是禁用的，用户敲不进去，也就不会以为存上了').toContain('disabled=""')
        expect(promptFieldTag).toContain('data-prompt-state="unloaded"')
        expect(html).toContain('data-prompt-unloaded="true"')
        expect(source).toContain('disabled={!prompt.loaded}')
    })

    it('配置没读到时的保存反馈不把提示说成已保存', () => {
        expect(saveFeedback('设置已保存', false)).toBe('设置已保存（提示未保存）')
        expect(source).toContain("saveFeedback(saveMessage, promptState === 'saved')")
        const promptStateLine = source.slice(source.indexOf('const promptState'), source.indexOf('const promptState') + 200)
        expect(promptStateLine, '没读到这一列时状态就是「未加载」，不是「与服务端一致」').toContain('!prompt.loaded')
    })

    it('重试读回来的提示不覆盖未落库的草稿：只换基线', () => {
        const loadBody = functionBody(source, 'loadConfig')
        // 判脏用的是回包回来这一刻的草稿与基线（源里的当下那份），不是这份处理函数创建时的那份
        expect(loadBody).toContain('const promptNow = promptSource.read()')
        expect(loadBody).toContain('if (isPromptDirty(promptNow.draft, promptNow.stored)) {')
        expect(loadBody).toContain('promptSource.acceptBaseline(readBack, promptTicket)')
        // 草稿干净时照常采用回读值
        expect(loadBody).toContain('promptSource.acceptServer(readBack, promptTicket)')
    })

    it('读取失败后有重试入口，重试成功就能正常编辑与保存', () => {
        const warn = source.slice(source.indexOf('{configError ? ('), source.indexOf('{configError ? (') + 500)
        expect(warn, '错误条上要有重试按钮').toContain('重试')
        expect(warn).toContain('loadConfig()')
        const loadBody = functionBody(source, 'loadConfig')
        expect(loadBody, '重试成功这一列才算读到过，输入框随之可编辑').toContain('promptSource.acceptServer(readBack, promptTicket)')
        expect(source, '首次进页面与重试走同一个读取函数').toContain('void loadConfig()')
    })

    it('未加载也不退回「照发」：载荷里仍旧不出现这一列', () => {
        const payload = buildRuntimeConfigUpdate({ ...payloadInput, customPromptLoaded: false, customPrompt: '' })
        expect('custom_prompt' in payload).toBe(false)
        expect(source, '不许为了③把上一轮修掉的「未加载照发」改回来').not.toContain('custom_prompt: customPrompt')
    })
})

describe('设置页 · 开关落库不许盖住提示的草稿（2D-3 返修三 ④）', () => {
    it('开关保存这条路径不碰提示的草稿、基线与已加载标记', () => {
        const toggleBody = functionBody(source, 'toggleAnalyst')
        for (const forbidden of ['promptSource.', 'custom_prompt', 'acceptBaseline(', 'promoteLegacy(']) {
            expect(toggleBody, `开关保存不许改写提示状态：${forbidden}`).not.toContain(forbidden)
        }
    })

    it('页面的保存反馈只说这一次真正落库的那部分', () => {
        expect(saveFeedback('设置已保存', false)).toBe('设置已保存（提示未保存）')
        expect(saveFeedback('设置已保存', true)).toBe('设置已保存')
        const badge = html.length >= 0 ? source.slice(source.indexOf('data-prompt-settled'), source.indexOf('data-prompt-settled') + 240) : ''
        expect(badge).toContain('saveFeedback(saveMessage, promptState')
    })

    it('提示的未保存标记只取草稿与基线，与开关的在飞/成功状态互不相干', () => {
        expect(source).toContain('const promptDirty = isPromptUnsaved(prompt)')
        expect(source).toContain('<PromptDirtyMark dirty={promptDirty} />')
        expect(source).not.toContain('promptDirty = analystSavingKeys')
        expect(isPromptDirty('改了还没存', '')).toBe(true)
        expect(isPromptDirty('改了还没存', '改了还没存')).toBe(false)
    })
})

describe('设置页 · 回包不覆盖在飞期间的新输入（2D-3 返修三 ⑤）', () => {
    it('发出请求那一刻的草稿还在才回填；等待期间又敲了字就不回填', () => {
        expect(shouldAdoptReadBack('旧草稿', '旧草稿')).toBe(true)
        expect(shouldAdoptReadBack('旧草稿', '旧草稿 + 等待期间敲的字')).toBe(false)
    })

    it('有新输入时只换基线：新输入留着，未保存标记照旧亮着', () => {
        const sent = '旧草稿'
        const draftNow = '旧草稿 + 等待期间敲的字'
        const readBack = '旧草稿'
        const draftAfter = shouldAdoptReadBack(sent, draftNow) ? readBack : draftNow
        const storedAfter = readBack
        expect(draftAfter, '回包不许冲掉请求在飞期间的新输入').toBe('旧草稿 + 等待期间敲的字')
        expect(isPromptDirty(draftAfter, storedAfter), '新输入仍是脏的').toBe(true)
    })

    it('没有新输入时照旧回填：输入框与基线一起换成回读值，标记消失', () => {
        const sent = '旧草稿'
        const readBack = '旧草稿'
        const draftAfter = shouldAdoptReadBack(sent, sent) ? readBack : '不该走这里'
        expect(draftAfter).toBe('旧草稿')
        expect(isPromptDirty(draftAfter, readBack)).toBe(false)
    })

    it('页面按这个判据分叉，不是无条件覆盖', () => {
        const submitBody = functionBody(source, 'submitConfig')
        const sent = submitBody.indexOf('const promptTicket = promptSource.ticket()')
        const adopt = submitBody.indexOf('promptSource.acceptServer(readBackPrompt(')
        expect(sent, '发请求这一刻领票').toBeGreaterThan(-1)
        expect(adopt, '回包落地只走这一个入口').toBeGreaterThan(sent)
        // 「期间有没有新输入」的判据在源里：回包只认发出那一刻的草稿，变过就只换基线
        const acceptBody = bracedBlockAfter(source, 'acceptServer(value, ticket)')
        expect(acceptBody).toContain('shouldAdoptReadBack(ticket.draft, snapshot.draft)')
        expect(acceptBody).toContain('commit({ ...snapshot, loaded: true, stored: value })')
        // 每一次输入都同步进源：否则回包判不出期间有没有新输入
        expect(source).toContain('promptSource.type(e.target.value)')
        const typed = createPromptSource()
        const ticket = typed.ticket()
        typed.type('等待期间敲的字')
        expect(typed.acceptServer('回读值', ticket)).toBe('baseline-only')
        expect(typed.read().draft, '回包不冲掉在途输入').toBe('等待期间敲的字')
        expect(typed.read().stored, '基线换成服务端确认值').toBe('回读值')
    })
})

/** 取 `marker` 之后第一个 `{ ... }` 块的内容：花括号配平，用来断言某句必须写在这个 if 里面。 */
function bracedBlockAfter(sourceText: string, marker: string): string {
    const at = sourceText.indexOf(marker)
    expect(at, `源码里找不到 ${marker}`).toBeGreaterThan(-1)
    const open = sourceText.indexOf('{', at)
    let depth = 0
    for (let i = open; i < sourceText.length; i += 1) {
        if (sourceText[i] === '{') depth += 1
        else if (sourceText[i] === '}') {
            depth -= 1
            if (depth === 0) return sourceText.slice(open, i + 1)
        }
    }
    throw new Error(`${marker} 的块没有闭合`)
}

describe('设置页 · 回包缺提示列时不置「已加载」（2D-3 返修四 ①）', () => {
    it('缺键与空值分开：缺键不算拿到这一列', () => {
        expect(hasPromptColumn(undefined)).toBe(false)
        expect(hasPromptColumn(null)).toBe(false)
        expect(hasPromptColumn({})).toBe(false)
        expect(hasPromptColumn({ custom_prompt: undefined })).toBe(false)
        // 服务端把空提示存成 NULL：这是「拿到了、值为空」，不是「没拿到」
        expect(hasPromptColumn({ custom_prompt: null })).toBe(true)
        expect(hasPromptColumn({ custom_prompt: '' })).toBe(true)
        expect(hasPromptColumn({ custom_prompt: '盯住毛利率' })).toBe(true)
    })

    it('缺这一列时 readBackPrompt 只能读到空串：基线得靠 hasPromptColumn 挡在外面', () => {
        const missing = { custom_prompt: undefined }
        expect(readBackPrompt(missing)).toBe('')
        expect(hasPromptColumn(missing)).toBe(false)
    })

    it('回包正常带这一列：照常回读，也照常置「已加载」', () => {
        const ok = { custom_prompt: '  盯住毛利率  ' }
        expect(hasPromptColumn(ok)).toBe(true)
        expect(readBackPrompt(ok)).toBe('盯住毛利率')
        const guard = bracedBlockAfter(functionBody(source, 'submitConfig'), 'if (responseHasPrompt)')
        expect(guard, '正常回包走的就是这条分支').toContain('promptSource.acceptServer(readBackPrompt(')
        const landed = createPromptSource()
        landed.acceptServer(readBackPrompt(ok), landed.ticket())
        expect(landed.read(), '正常回包：草稿与基线一起换成回读值，并算读到过')
            .toEqual({ loaded: true, draft: '盯住毛利率', stored: '盯住毛利率' })
    })

    it('缺这一列时界面不报「已保存」：状态停在未加载，反馈追加「提示未保存」', () => {
        // 没置「已加载」，promptState 只能落到 'unloaded'；页面上报「已保存」的两处都读 promptState
        const stateLine = source.slice(source.indexOf("const promptState: 'unloaded'"), source.indexOf('const adoptAnalysts'))
        expect(stateLine).toContain('!prompt.loaded')
        expect(stateLine).toContain("? 'unloaded'")
        const promptState: string = 'unloaded'
        expect(saveFeedback('设置已保存', promptState === 'saved')).toBe('设置已保存（提示未保存）')
        expect(source).toContain("data-prompt-settled={promptState === 'saved' ? 'true' : 'false'}")
    })

    it('保存回包里「已加载」只在拿到这一列的分支内翻转，分支外不许再无条件置真', () => {
        const submitBody = functionBody(source, 'submitConfig')
        const guard = bracedBlockAfter(submitBody, 'if (responseHasPrompt)')
        expect(guard, '拿到这一列才回填输入框与基线').toContain('promptSource.acceptServer(readBackPrompt(')
        // 采纳服务端值这件事只有这一个入口：分支外面不许再有一处落地面
        const outside = submitBody.replace(guard, '')
        for (const forbidden of ['promptSource.acceptServer(', 'promptSource.acceptBaseline(', 'promptSource.promoteLegacy(', 'promptSource.type(']) {
            expect(outside, `分支外面不许再动提示状态：${forbidden}`).not.toContain(forbidden)
        }
        // 没置「已加载」时界面状态是「未加载」，不会显示成「与服务端一致」
        expect(source).toContain('= !prompt.loaded')
    })
})

describe('设置页 · 脏判定与回读同一口径（2D-3 返修四 ②）', () => {
    it('带首尾空白的草稿与服务端规整后的值不算未保存：保存成功后标记能消掉', () => {
        const stored = readBackPrompt({ custom_prompt: '盯住毛利率' })
        expect(isPromptDirty('盯住毛利率 ', stored), '带尾空格').toBe(false)
        expect(isPromptDirty('  盯住毛利率', stored), '带首空格').toBe(false)
        expect(isPromptDirty(' 盯住毛利率 ', stored), '两边都带').toBe(false)
    })

    it('真正的内容差异仍然判未保存：判据没放宽成永远相等', () => {
        const stored = readBackPrompt({ custom_prompt: '盯住毛利率' })
        expect(isPromptDirty('盯住毛利率与现金流', stored)).toBe(true)
        expect(isPromptDirty('盯住毛利', stored)).toBe(true)
        expect(isPromptDirty('', stored)).toBe(true)
        expect(isPromptDirty('盯住毛利率 ', '')).toBe(true)
    })

    it('两边都去首尾空白再比，回读那一侧不动', () => {
        expect(source).toContain('return draft.trim() !== stored.trim()')
        expect(readBackPrompt({ custom_prompt: '  盯住毛利率  ' })).toBe('盯住毛利率')
    })
})

describe('设置页 · 保存成功后本地旧版残留的去处（2D-3 返修六 ①）', () => {
    const legacy = '盯住毛利率与经营现金流'

    it('首次保存（配置尚未读到、标志位为假）：回包带这一列、服务端已有值 → 本地键被清掉', () => {
        // 配置没读到就点了保存：这一笔的载荷里根本没有 custom_prompt，标志位也是假的
        expect(legacyDropAfterSave({
            carriedPrompt: false,
            responseHasPrompt: true,
            serverPrompt: '盯住毛利率',
            legacyPrompt: legacy,
        }), '服务端已有内容，本地那份不是唯一一份').toBe(true)
    })

    it('这一笔带上并回了提示 → 本地键必须被清掉，不看上一次渲染时的标志位', () => {
        expect(legacyDropAfterSave({
            carriedPrompt: true,
            responseHasPrompt: true,
            serverPrompt: '',
            legacyPrompt: legacy,
        })).toBe(true)
    })

    it('回包里没有这一列、这一笔却把提示送上去了：本地那份不再是唯一一份，照常清掉', () => {
        // 清理的触发条件是「这份内容已经安全落到服务端」，不是「回包回显了这一列」：
        // 回包不带这一列只说明读不到服务端当前值，不能说明这一笔没存进去
        expect(legacyDropAfterSave({
            carriedPrompt: true,
            responseHasPrompt: false,
            serverPrompt: '',
            legacyPrompt: legacy,
        })).toBe(true)
    })

    it('回包里没有这一列、这一笔也没带提示：这时才是「什么都不知道」，本地这份不动', () => {
        expect(legacyDropAfterSave({
            carriedPrompt: false,
            responseHasPrompt: false,
            serverPrompt: '',
            legacyPrompt: legacy,
        })).toBe(false)
    })

    it('这一笔没带、服务端仍是空值：本地那份还是唯一一份，不许清', () => {
        // 配置没读到就保存时页面上显示「未加载」、输入框是禁用的，用户根本没看见过这段内容：
        // 这时清掉就是替用户删掉唯一一份（与「不许丢掉本地那份内容」直接冲突，见交付说明）
        expect(legacyDropAfterSave({
            carriedPrompt: false,
            responseHasPrompt: true,
            serverPrompt: '',
            legacyPrompt: legacy,
        })).toBe(false)
    })

    it('本地只剩空白也算没有内容：与 legacyPromptDisposition 同一口径，照常清掉', () => {
        expect(legacyDropAfterSave({
            carriedPrompt: false,
            responseHasPrompt: true,
            serverPrompt: '',
            legacyPrompt: '  \n  ',
        })).toBe(true)
        // 判据两边一致：纯空白残留本来就会被判成 drop-local
        expect(legacyPromptDisposition('', '  \n  ')).toBe('drop-local')
    })

    it('本地本来就没有：没有要保的内容，清理照常', () => {
        expect(legacyDropAfterSave({
            carriedPrompt: false,
            responseHasPrompt: true,
            serverPrompt: '',
            legacyPrompt: '',
        })).toBe(true)
    })

    it('清空后再进页面不会从本地抬回来：保存那一笔带上提示 → 本地键没了 → 再读也读不到内容', () => {
        // 保存：这一笔带着提示上送、回包也回了这一列 → 本地键被清
        expect(legacyDropAfterSave({
            carriedPrompt: true,
            responseHasPrompt: true,
            serverPrompt: legacy,
            legacyPrompt: legacy,
        })).toBe(true)
        // 用户随后把提示清空再保存一次：本地键已经不存在，回包里这一列是空值
        const legacyAfterClear = ''
        expect(legacyDropAfterSave({
            carriedPrompt: true,
            responseHasPrompt: true,
            serverPrompt: '',
            legacyPrompt: legacyAfterClear,
        })).toBe(true)
        // 再进页面：本地为空 → 判成 drop-local，不会抬成草稿
        expect(legacyPromptDisposition('', legacyAfterClear)).toBe('drop-local')
    })

    it('清本地不再读渲染闭包里的标志位：判据是这一笔的载荷与回包', () => {
        const submitBody = functionBody(source, 'submitConfig')
        expect(submitBody, '旧写法读的就是闭包旧值，清不掉').not.toContain('if (customPromptLoaded)')
        expect(submitBody, '这一笔带没带提示只认载荷本身').toContain("const carriedPrompt = 'custom_prompt' in payload")
        expect(submitBody, '回包有没有这一列按回包判').toContain('const responseHasPrompt = hasPromptColumn(readBackCurrent)')
        expect(submitBody).toContain('legacyDropAfterSave({')
        expect(submitBody, '服务端现在是什么也交给同一个判据').toContain('serverPrompt: readBackPrompt(readBackCurrent)')
        // 清理点与「回包带没带这一列」解绑：挂在分支里，别的路径就永远到不了清理
        const dropAt = submitBody.indexOf('legacyDropAfterSave({')
        const guard = bracedBlockAfter(submitBody, 'if (responseHasPrompt)')
        expect(guard, '采纳服务端值仍只在拿到这一列的分支里').toContain('promptSource.acceptServer(')
        expect(guard, '清理点不在这一条分支里').not.toContain('legacyDropAfterSave({')
        expect(submitBody.slice(dropAt, dropAt + 400)).toContain('dropLegacyPrompt()')
        expect(submitBody.slice(0, dropAt)).toContain('await api.updateConfig(')
    })
})

describe('设置页 · 读到配置时本地那份的去处（2D-3 返修六 ②）', () => {
    const legacy = '盯住毛利率与经营现金流'
    const loadBody = functionBody(source, 'loadConfig')
    const dirtyBlock = bracedBlockAfter(loadBody, 'if (isPromptDirty(promptNow.draft, promptNow.stored))')
    const promoteBlock = bracedBlockAfter(loadBody, "=== 'keep-as-draft'")

    it('有草稿：输入框一个字都不动、只换基线，本地那份就地清掉（不悬着）', () => {
        expect(dirtyBlock, '用户正在编辑的草稿不许被覆盖').not.toContain('promptSource.type(')
        expect(dirtyBlock, '草稿也不许被改写').not.toContain('promoteLegacy(')
        expect(dirtyBlock).toContain('promptSource.acceptBaseline(readBack, promptTicket)')
        expect(dirtyBlock, '本地那份要么被用上要么被清掉：这条路径落在清掉').toContain('dropLegacyPrompt()')
    })

    it('有草稿时草稿留着：这段内容仍然报「未保存」，用户接着改也还在', () => {
        expect(isPromptDirty(legacy, readBackPrompt({ custom_prompt: '' }))).toBe(true)
        expect(isPromptDirty('改了一半的草稿', readBackPrompt({ custom_prompt: '' }))).toBe(true)
    })

    it('没草稿、服务端空、本地有内容：照旧抬成草稿，本地这份先留着', () => {
        expect(legacyPromptDisposition('', legacy)).toBe('keep-as-draft')
        expect(promoteBlock).toContain('promptSource.promoteLegacy(legacyPrompt, readBack, promptTicket)')
        const promoted = createPromptSource()
        promoted.promoteLegacy(legacy, readBackPrompt({ custom_prompt: '' }), promoted.ticket())
        expect(promoted.read(), '草稿是本地那份、基线是服务端那份').toEqual({ loaded: true, draft: legacy, stored: '' })
        expect(isPromptDirty(promoted.read().draft, promoted.read().stored), '所以这一段看得见也报未保存').toBe(true)
        expect(promoteBlock, '保存成功之前删掉就找不回来').not.toContain('dropLegacyPrompt()')
    })

    it('没草稿、服务端已有内容（或本地本来就没有）：用服务端值，本地残留清掉', () => {
        expect(legacyPromptDisposition('盯住毛利率', legacy)).toBe('drop-local')
        expect(legacyPromptDisposition('', '')).toBe('drop-local')
        expect(loadBody).toContain('promptSource.acceptServer(readBack, promptTicket)')
        // 两条路径各有一处清点：没有任何一条把本地那份留成没人管的状态
        expect(count(loadBody, 'dropLegacyPrompt()')).toBe(2)
    })
})

describe('设置页 · 串行通道拒绝也要接住（2D-3 返修六 ③）', () => {
    function record() {
        const events: string[] = []
        return {
            events,
            hooks: {
                rollback: (analyst: string, on: boolean) => { events.push(`rollback ${analyst} ${on ? 'on' : 'off'}`) },
                report: (message: string) => { events.push(`error ${message}`) },
            },
        }
    }

    it('通道自己拒绝：退回这一格并给出可见错误，调用方不带着拒绝返回', async () => {
        const rejectedChannel = {
            run<T>(_task: () => Promise<T>): Promise<T> {
                return Promise.reject(new Error('通道已拒绝'))
            },
        }
        const { events, hooks } = record()
        // 这段就是页面的处置：内层 catch 只兜住请求，通道这一层的拒绝由 handleAnalystChannelRejection 接
        await (async () => {
            try {
                await rejectedChannel.run(async () => undefined)
            } catch (err) {
                handleAnalystChannelRejection(err, { analyst: 'market', wasOn: true, confirmed: ['market', 'social'] }, hooks)
            }
        })()
        expect(events, '退回这一格 + 一条可见错误，没有未处理的拒绝').toEqual(['rollback market on', 'error 通道已拒绝'])
    })

    it('服务端已经有我这次要的值时不回滚：只给错误（口径同请求失败）', () => {
        // 旧断言断的是「后面还排着别的开关（myWork !== workSeqNow）→ 不回滚」，用的是序号口径。
        // 新口径只看服务端确认过的那份：它已经是「关」了，退回反而让界面与服务端反着走。
        const { events, hooks } = record()
        handleAnalystChannelRejection(new Error('通道已拒绝'), { analyst: 'market', wasOn: true, confirmed: ['social'] }, hooks)
        expect(events).toEqual(['error 通道已拒绝'])
    })

    it('非 Error 的拒绝也给可见错误，不是空提示', () => {
        const { events, hooks } = record()
        handleAnalystChannelRejection('通道挂了', { analyst: 'market', wasOn: true, confirmed: ['market'] }, hooks)
        expect(events).toEqual(['rollback market on', 'error 分析师开关保存失败'])
    })

    it('页面把 run() 的拒绝接在通道这一层，不是只包住请求本身', () => {
        const toggleBody = functionBody(source, 'toggleAnalyst')
        const runAt = toggleBody.indexOf('analystChannel.current.run(')
        expect(runAt).toBeGreaterThan(-1)
        // 通道那一层的 catch（缩进 8 格）在 await run() 之后，不是内层那个（缩进 16 格）
        const outerCatch = toggleBody.indexOf('\n        } catch (err) {\n')
        expect(outerCatch, 'run() 外面没有 catch，拒绝会逃出去变成未处理的 promise 拒绝').toBeGreaterThan(runAt)
        const catchBody = toggleBody.slice(outerCatch)
        expect(catchBody).toContain('handleAnalystChannelRejection(')
        expect(catchBody, '退回这一格').toContain('rollback: applyAnalystChange')
        expect(catchBody, '给出可见的错误').toContain('report: setAnalystError')
        // 错误提示条真的渲染在页面上
        expect(source).toContain('{analystError ? <div className="modal-warn">{analystError}</div> : null}')
    })

    it('通道拒绝也照样放掉这一格的记账：否则这一格永久置灰，且拒绝不再往外抛', () => {
        const toggleBody = functionBody(source, 'toggleAnalyst')
        const outerCatch = toggleBody.indexOf('\n        } catch (err) {\n')
        const finallyAt = toggleBody.indexOf('\n        } finally {\n')
        expect(outerCatch).toBeGreaterThan(-1)
        expect(finallyAt, '收尾必须在 catch 之后，拒绝路径也要走到').toBeGreaterThan(outerCatch)
        const finallyBody = toggleBody.slice(finallyAt)
        expect(finallyBody, '在飞台账必须放掉这一格，否则这个开关再也点不动').toContain('analystLedger.current.end(analyst)')
        expect(finallyBody).toContain('setAnalystSavingKeys(analystLedger.current.inFlight())')
        // catch 里不许再往外抛：调用点都是 void，抛出去就是未处理的 promise 拒绝
        expect(toggleBody.slice(outerCatch, finallyAt)).not.toContain('throw')
    })
})

describe('设置页 · 提示只有一份真相（2D-3 返修七）', () => {
    /** 页面的载荷构造：与源码同一个动作——构造这一刻同步读源，再把两项交给载荷。 */
    function payloadOf(sourceNow: ReturnType<typeof createPromptSource>) {
        return buildRuntimeConfigUpdate({ ...payloadInput, ...promptPayloadFields(sourceNow.read()) })
    }

    it('三项装在同一份快照里：读到过没有、当前草稿、服务端基线一起读出来', () => {
        const promptSource = createPromptSource()
        expect(promptSource.read(), '没读到过的时候三项都是初始值').toEqual({ loaded: false, draft: '', stored: '' })
        promptSource.acceptServer('服务端那份', promptSource.ticket())
        expect(Object.keys(promptSource.read()).sort()).toEqual(['draft', 'loaded', 'stored'])
        expect(promptSource.read()).toEqual({ loaded: true, draft: '服务端那份', stored: '服务端那份' })
    })

    it('① 有未保存草稿时预热：载荷里的提示就是草稿，不是旧值也不是空', () => {
        const promptSource = createPromptSource()
        promptSource.acceptServer('服务端那份', promptSource.ticket())
        promptSource.type('手上还没存的草稿')
        const payload = payloadOf(promptSource)
        expect(payload.custom_prompt, '带上的是草稿本身').toBe('手上还没存的草稿')
        expect(payload.custom_prompt, '不是服务端那份旧值').not.toBe('服务端那份')
        expect(payload.custom_prompt).not.toBe('')
        // 预热与全量保存读的是同一个构造口：它构造这一刻从源里取，所以两条入口读到同一份
        const warmupBody = functionBody(source, 'handleWarmup')
        expect(warmupBody).toContain('buildRuntimeConfigPayload()')
        expect(functionBody(source, 'buildRuntimeConfigPayload')).toContain('promptSource.read()')
    })

    it('① 配置读到了、草稿一字未改的另一个方向：预热带的是服务端那份，不是空', () => {
        const promptSource = createPromptSource()
        promptSource.acceptServer('服务端那份', promptSource.ticket())
        expect(payloadOf(promptSource).custom_prompt).toBe('服务端那份')
    })

    it('② 先成功读取、再读取失败：回到「未读到」，此后的保存不带着过期内容上送', () => {
        const promptSource = createPromptSource()
        promptSource.acceptServer('服务端那份', promptSource.ticket())
        promptSource.type('用户改了一半')
        expect('custom_prompt' in payloadOf(promptSource)).toBe(true)
        promptSource.markUnloaded(promptSource.ticket())
        expect(promptSource.read().loaded, '失败要回到「未读到」，不留上一次的成功标志').toBe(false)
        const payload = payloadOf(promptSource)
        expect('custom_prompt' in payload, '未读到就不带这一列').toBe(false)
        expect(JSON.parse(JSON.stringify(payload))).not.toHaveProperty('custom_prompt')
        // 草稿与基线不动：一次读取失败不代表用户手里的草稿要没
        expect(promptSource.read().draft).toBe('用户改了一半')
        // 页面的读取失败分支真的走了这一步
        const loadBody = functionBody(source, 'loadConfig')
        const catchAt = loadBody.indexOf('} catch (err) {\n            setConfigError(')
        expect(catchAt, 'catch 分支没有接住这次失败').toBeGreaterThan(-1)
        expect(loadBody.slice(catchAt), '读取失败要落成「未读到」').toContain('promptSource.markUnloaded(promptTicket)')
    })

    it('② 失败也按发出序号判先后：更晚落地的服务端值不许被一次早先的失败抹掉', () => {
        const promptSource = createPromptSource()
        // 配置读取发出时领票（这时「未读到」）
        const loadTicket = promptSource.ticket()
        // 期间保存回包先落地：这一列算读到过，草稿与基线都是服务端那份
        promptSource.acceptServer('服务端当前那份', promptSource.ticket())
        // 那次读取随即失败：它比已落地的那份旧，不许把「读到过」抹回「未读到」
        expect(promptSource.markUnloaded(loadTicket)).toBe('stale')
        expect(promptSource.read()).toEqual({ loaded: true, draft: '服务端当前那份', stored: '服务端当前那份' })
        // 比已落地那份更晚的失败照常生效：这才是「读取失败回到未读到」的正常路径
        expect(promptSource.markUnloaded(promptSource.ticket())).toBe('unloaded')
        expect(promptSource.read().loaded).toBe(false)
        // 页面两个失败落点都带票
        const loadBody = functionBody(source, 'loadConfig')
        expect(count(loadBody, 'promptSource.markUnloaded(promptTicket)')).toBe(2)
    })

    it('③ 回包刚写入草稿、尚未重渲染时构造载荷：读到的是刚写入的值', () => {
        const promptSource = createPromptSource()
        // 回包落地与载荷构造之间没有任何渲染发生
        expect(promptSource.acceptServer('刚回包的值', promptSource.ticket())).toBe('adopted')
        expect(payloadOf(promptSource).custom_prompt, '读到的是刚写入的那一份').toBe('刚回包的值')
        // 用户输入同理：事件里写进源，紧接着的载荷读到的是新输入
        promptSource.type('刚敲进去的字')
        expect(payloadOf(promptSource).custom_prompt).toBe('刚敲进去的字')
        expect(promptSource.read().stored, '草稿推进不动基线').toBe('刚回包的值')
    })

    it('③ 载荷是逐次读源，不是把上一轮渲染的值存起来', () => {
        const promptSource = createPromptSource()
        const first = payloadOf(promptSource)
        promptSource.acceptServer('读到之后的提示', promptSource.ticket())
        const second = payloadOf(promptSource)
        expect('custom_prompt' in first).toBe(false)
        expect(second.custom_prompt).toBe('读到之后的提示')
        // 页面这一侧：载荷构造与草稿推进用的是同一个源对象，模板里也没有第二份草稿
        expect(source).not.toContain('promptDraftMirror')
        expect(count(source, 'useSyncExternalStore(promptSource.subscribe, promptSource.read')).toBe(1)
    })

    it('④ 第二次读取用当下的基线：更早发出的回包不许把基线写回旧值', () => {
        const promptSource = createPromptSource()
        // 第一次读取出发时就领了票，那时基线还是空的
        const firstLoadTicket = promptSource.ticket()
        // 期间保存回包先落地：基线成了服务端当前那份
        promptSource.acceptServer('服务端当前那份', promptSource.ticket())
        // 第一次读取的回包这时才回来：它比已落地的那份旧，一个字都不许改
        expect(promptSource.acceptServer('创建时那份', firstLoadTicket)).toBe('stale')
        expect(promptSource.read().stored, '基线是当下那份，不是创建时那份').toBe('服务端当前那份')
        expect(promptSource.read().draft).toBe('服务端当前那份')
    })

    it('④ 重试时判脏用的是回包回来这一刻的基线，不是处理函数创建时那份', () => {
        const promptSource = createPromptSource()
        const retryTicket = promptSource.ticket()
        // 用户手上的草稿与「当下」的基线一致（已保存过），而不是与创建时的空基线比
        promptSource.acceptServer('已保存的提示', promptSource.ticket())
        expect(isPromptDirty(promptSource.read().draft, promptSource.read().stored)).toBe(false)
        // 回包带回同一份值：草稿与基线一起落，页面报「与服务端一致」
        expect(promptSource.acceptServer('已保存的提示', retryTicket)).toBe('stale')
        // 页面这一侧：判脏取的是回包回来这一刻的 read()，且在那次 GET 之后取
        const loadBody = functionBody(source, 'loadConfig')
        const awaitAt = loadBody.indexOf('await api.getConfig()')
        const readAt = loadBody.indexOf('const promptNow = promptSource.read()')
        expect(readAt, '判脏要从源里现取').toBeGreaterThan(awaitAt)
        expect(loadBody).toContain('if (isPromptDirty(promptNow.draft, promptNow.stored)) {')
    })

    it('草稿在等待期间被改过：回包只换基线，新输入留着', () => {
        const promptSource = createPromptSource()
        promptSource.acceptServer('旧提示', promptSource.ticket())
        const ticket = promptSource.ticket()
        promptSource.type('等待期间又敲的字')
        expect(promptSource.acceptServer('旧提示', ticket)).toBe('baseline-only')
        expect(promptSource.read()).toEqual({ loaded: true, draft: '等待期间又敲的字', stored: '旧提示' })
        expect(isPromptDirty(promptSource.read().draft, promptSource.read().stored)).toBe(true)
    })

    it('三项只有一个写入点：源里没有第二条把值推进去的路径', () => {
        const sourceBody = bracedBlockAfter(source, 'createPromptSource()')
        expect(count(sourceBody, 'snapshot = next'), '快照只在一个地方被换掉').toBe(1)
        // 页面里不再有第二份「读到了没有 / 草稿 / 基线」：三样都只从源里派生
        for (const gone of ['promptDraftMirror', 'const [customPrompt', 'const [storedPrompt', 'const [customPromptLoaded']) {
            expect(source, `不该再有第二份：${gone}`).not.toContain(gone)
        }
        // 三个态由同一份快照派生，不再各自维护
        expect(source).toContain('const promptDirty = isPromptUnsaved(prompt)')
        expect(source).toContain('= !prompt.loaded')
    })
})

describe('设置页 · 后端把没存过的提示返回成 null（2D-3 返修八 H2）', () => {
    it('null 是「读到了、内容为空」：不是「这一列没回来」', () => {
        // 读到的判据是「这一列在回包里」：服务端对没存过/已清空返回 null，字段在、值为 null
        expect(hasPromptColumn({ custom_prompt: null }), '字段在、值为 null 算读到').toBe(true)
        expect(readBackPrompt({ custom_prompt: null }), '内容按空串显示').toBe('')
        const freshUser = createPromptSource()
        freshUser.acceptServer(readBackPrompt({ custom_prompt: null }), freshUser.ticket())
        expect(freshUser.read(), '新用户进来是「读到了、内容为空」，输入框可编辑').toEqual({
            loaded: true,
            draft: '',
            stored: '',
        })
    })

    it('页面按「这一列在不在回包里」分叉，不按值的类型分叉', () => {
        const loadBody = functionBody(source, 'loadConfig')
        const presentBlock = bracedBlockAfter(loadBody, 'if (hasPromptColumn(configWithPrompt))')
        // 只认字符串时 null 会掉进 else，新用户永远停在「未读到」，提示永远存不了
        expect(loadBody).toContain('if (hasPromptColumn(configWithPrompt)) {')
        expect(loadBody).not.toContain("typeof configWithPrompt.custom_prompt === 'string'")
        expect(presentBlock, 'null 也走「读到」这一条：采纳回读值').toContain('promptSource.acceptServer(readBack, promptTicket)')
        expect(presentBlock, 'null 不许落成「未读到」').not.toContain('promptSource.markUnloaded(')
    })

    it('清空之后重进页面：服务端存的是 NULL，界面照样算读到、保存得动', () => {
        const cleared = createPromptSource()
        cleared.acceptServer('原来的提示', cleared.ticket())
        cleared.acceptServer(readBackPrompt({ custom_prompt: null }), cleared.ticket())
        expect(cleared.read()).toEqual({ loaded: true, draft: '', stored: '' })
        expect(promptPayloadFields(cleared.read()), '读到过且内容为空：字段在、值是空串').toEqual({
            customPromptLoaded: true,
            customPrompt: '',
        })
    })

    it('这一列真的缺席：仍旧是「未读到」（上一笔的行为不许回退）', () => {
        const loadBody = functionBody(source, 'loadConfig')
        expect(hasPromptColumn({}), '缺键').toBe(false)
        expect(hasPromptColumn({ custom_prompt: undefined }), '键在但值是 undefined').toBe(false)
        expect(hasPromptColumn(undefined), '整份回包都没拿到').toBe(false)
        const absent = createPromptSource()
        absent.markUnloaded(absent.ticket())
        expect(absent.read().loaded).toBe(false)
        // 页面这一侧：缺这一列走的是 else，落成「未读到」，载荷此后不带这一项
        expect(loadBody).toContain('promptSource.markUnloaded(promptTicket)')
        expect('custom_prompt' in promptPayloadFields(absent.read())).toBe(false)
        expect('custom_prompt' in buildRuntimeConfigUpdate({
            ...payloadInput,
            ...promptPayloadFields(absent.read()),
        })).toBe(false)
    })
})

describe('设置页 · 配置没读到时不写分析师开关（2D-3 返修八 H3）', () => {
    it('没读到配置就点开关：这一笔根本发不出去', () => {
        const toggleBody = functionBody(source, 'toggleAnalyst')
        // 读到之前镜像里是本地硬编码那 7 项，PATCH 上去就是拿默认值覆盖服务端真实配置
        const guardAt = toggleBody.indexOf('if (!configReadRef.current) return')
        expect(guardAt, '处理器里没有「配置没读到就不发」的守卫').toBeGreaterThan(-1)
        expect(guardAt, '守卫必须在记账与请求之前').toBeLessThan(toggleBody.indexOf('analystLedger.current.begin(analyst)'))
        expect(guardAt).toBeLessThan(toggleBody.indexOf('api.updateConfig('))
        expect(guardAt).toBeLessThan(toggleBody.indexOf('analystChannel.current.run('))
    })

    it('守卫读的是同步值：渲染闭包里的旧值挡不住读数期间的那一下点击', () => {
        const toggleBody = functionBody(source, 'toggleAnalyst')
        expect(source).toContain('const configReadRef = useRef(false)')
        expect(toggleBody).not.toContain('if (!configRead) return')
        const markBody = functionBody(source, 'markConfigRead')
        expect(markBody, '同步值先翻：事件处理器立刻读得到').toContain('configReadRef.current = true')
        expect(markBody, '渲染值随后翻：开关的禁用态跟着变').toContain('setConfigRead(true)')
    })

    it('只在配置真的读回来、并且铺进页面之后才允许写', () => {
        const loadBody = functionBody(source, 'loadConfig')
        const awaitAt = loadBody.indexOf('await api.getConfig()')
        const markAt = loadBody.indexOf('markConfigRead()')
        expect(awaitAt).toBeGreaterThan(-1)
        expect(markAt, '读到配置这一刻才开门').toBeGreaterThan(awaitAt)
        // 中途抛出（回包没接住）时镜像里仍是本地那份：开门点必须在整份配置铺完之后
        expect(markAt, '开门点要在分析师数组铺回之后').toBeGreaterThan(
            loadBody.indexOf('adoptAnalysts(cfg.default_analysts)'),
        )
        expect(markAt, '开门点要在提示这一列的处置之后').toBeGreaterThan(
            loadBody.indexOf('promptSource.markUnloaded(promptTicket)'),
        )
        // 读取失败那一条路径不开门：回落到「未读到」，开关继续禁用（错误条上有重试入口）
        const catchAt = loadBody.indexOf('} catch (err) {')
        expect(catchAt).toBeGreaterThan(markAt)
        expect(loadBody.slice(catchAt), '失败不许把「读到了」置真').not.toContain('markConfigRead()')
    })

    it('读数期间七个开关一并禁用：界面上点不出那一笔', () => {
        expect(count(source, '|| !configRead}')).toBe(7)
        expect(source).toContain('const [configRead, setConfigRead] = useState(false)')
    })
})

describe('设置页 · 本地旧版残留按「已落库」清理，不绑分支（2D-3 返修八 M2）', () => {
    const legacy = '盯住毛利率与经营现金流'

    it('回包带这一列与不带这一列，两条路径都走到同一个清理点', () => {
        const submitBody = functionBody(source, 'submitConfig')
        const dropAt = submitBody.indexOf('legacyDropAfterSave({')
        expect(dropAt, '清理点不在回包分支里，两条路径都能到').toBeGreaterThan(-1)
        const guard = bracedBlockAfter(submitBody, 'if (responseHasPrompt)')
        expect(guard, '清理点不许挂在「回包带列」这一条分支里').not.toContain('legacyDropAfterSave({')
        // 落库为真的那一笔：带不带回显都清
        for (const responseHasPrompt of [true, false]) {
            expect(legacyDropAfterSave({
                carriedPrompt: true,
                responseHasPrompt,
                serverPrompt: '',
                legacyPrompt: legacy,
            }), `carried=${responseHasPrompt}`).toBe(true)
        }
    })

    it('判据是「内容已安全落到服务端」，不是「回包回显了这一列」', () => {
        // 这一笔把提示送上去了：服务端刚收下，本地那份不再唯一一份
        expect(legacyDropAfterSave({
            carriedPrompt: true,
            responseHasPrompt: false,
            serverPrompt: '',
            legacyPrompt: legacy,
        })).toBe(true)
        // 这一笔没带、回包也没这一列：服务端现在是什么都不知道，本地这份不许动
        expect(legacyDropAfterSave({
            carriedPrompt: false,
            responseHasPrompt: false,
            serverPrompt: '',
            legacyPrompt: legacy,
        })).toBe(false)
        // 这一笔没带、回包说服务端已有内容：本地那份是旧的，清掉
        expect(legacyDropAfterSave({
            carriedPrompt: false,
            responseHasPrompt: true,
            serverPrompt: '服务端已有',
            legacyPrompt: legacy,
        })).toBe(true)
    })
})

describe('设置页 · 未读状态再次标记，序号照常推进（2D-3 返修八 M3）', () => {
    it('已是「未读到」时，这一次请求的序号也要落地', () => {
        const promptSource = createPromptSource()
        const earlyLoad = promptSource.ticket()
        const lateLoad = promptSource.ticket()
        // 更晚发出的那次读取先失败：状态本来就没读到，快照不用改
        expect(promptSource.markUnloaded(lateLoad)).toBe('unloaded')
        // 更早发出的读取这时才回来：它比这次失败旧，一个字都不许改
        expect(promptSource.acceptServer('早期回包的值', earlyLoad)).toBe('stale')
        expect(promptSource.read(), '早先那份不许把「未读到」翻成「读到」').toEqual({
            loaded: false,
            draft: '',
            stored: '',
        })
    })

    it('反过来也成立：失败之后的更新一笔回包照常采纳', () => {
        const promptSource = createPromptSource()
        expect(promptSource.markUnloaded(promptSource.ticket())).toBe('unloaded')
        const newer = promptSource.ticket()
        expect(promptSource.acceptServer('更新的那份', newer)).toBe('adopted')
        expect(promptSource.read().loaded).toBe(true)
    })

    it('水位只前进：落后的票无论走哪条落地口都被判过期，快照一个字都不动', () => {
        // 三个采纳口与失败口都先过 preempted 再 land，所以 land 里的赋值不会把水位往回拨
        const promptSource = createPromptSource()
        const early = promptSource.ticket()
        const late = promptSource.ticket()
        expect(promptSource.acceptServer('更晚那份', late)).toBe('adopted')
        const settled = promptSource.read()
        expect(promptSource.acceptServer('早先那份', early)).toBe('stale')
        expect(promptSource.acceptBaseline('早先那份', early)).toBe('stale')
        expect(promptSource.promoteLegacy('早先那份', '早先那份', early)).toBe('stale')
        expect(promptSource.markUnloaded(early)).toBe('stale')
        expect(promptSource.read(), '四条落地口都没动快照').toBe(settled)
        // 更晚的票照常落地：水位前进之后仍然接受更新的那一份
        expect(promptSource.acceptServer('再晚一份', promptSource.ticket())).toBe('adopted')
        expect(promptSource.read().stored).toBe('再晚一份')
    })

    it('序号推进了，但快照没被换新：未读到的状态省掉一次重渲染', () => {
        const promptSource = createPromptSource()
        const before = promptSource.read()
        expect(promptSource.markUnloaded(promptSource.ticket())).toBe('unloaded')
        expect(promptSource.read(), '状态没变就不换快照对象').toBe(before)
        const markBody = bracedBlockAfter(source, 'markUnloaded(ticket)')
        const landAt = markBody.indexOf('land(ticket)')
        const earlyReturn = markBody.indexOf('if (!snapshot.loaded) return')
        expect(landAt).toBeGreaterThan(-1)
        expect(landAt, '先推进序号，再判状态').toBeLessThan(earlyReturn)
    })
})

describe('设置页 · 未读到但已经敲了内容时未保存可见（2D-3 返修八 M4）', () => {
    it('没读到且草稿有内容就是未保存：草稿与基线都是空串时也不许判成干净', () => {
        expect(isPromptUnsaved({ loaded: false, draft: '手上这段还没存', stored: '' })).toBe(true)
        // 边角：基线恰好等于草稿，只要没读到就必须报未保存——服务端眼下是什么并不知道
        expect(isPromptUnsaved({ loaded: false, draft: '同一段', stored: '同一段' })).toBe(true)
        expect(isPromptUnsaved({ loaded: false, draft: '   ', stored: '' }), '纯空白不算内容').toBe(false)
        expect(isPromptUnsaved({ loaded: false, draft: '', stored: '' })).toBe(false)
    })

    it('读到之后回到「草稿与基线不一致」这一个口径', () => {
        expect(isPromptUnsaved({ loaded: true, draft: '改了还没存', stored: '' })).toBe(true)
        expect(isPromptUnsaved({ loaded: true, draft: '已存', stored: '已存' })).toBe(false)
        expect(isPromptUnsaved({ loaded: true, draft: '已存 ', stored: '已存' }), '首尾空白不算改动').toBe(false)
    })

    it('页面与两个标记点取的都是这一份读数', () => {
        expect(source).toContain('const promptDirty = isPromptUnsaved(prompt)')
        expect(source).toContain('<PromptDirtyMark dirty={promptDirty} />')
        expect(source).toContain("data-unsaved={promptDirty ? 'true' : 'false'}")
    })

    it('读取失败把状态打回未读到时，手上那段草稿依旧报未保存', () => {
        const promptSource = createPromptSource()
        promptSource.acceptServer('服务端那份', promptSource.ticket())
        promptSource.type('用户改到一半')
        promptSource.markUnloaded(promptSource.ticket())
        expect(promptSource.read().loaded).toBe(false)
        expect(promptSource.read().draft).toBe('用户改到一半')
        expect(isPromptUnsaved(promptSource.read())).toBe(true)
    })
})

describe('设置页 · 读取失败把「配置已读到」打回未读到（2D-3 返修九 ②）', () => {
    const loadBody = functionBody(source, 'loadConfig')
    const catchAt = loadBody.indexOf('} catch (err) {')
    const catchBody = loadBody.slice(catchAt, loadBody.indexOf('} finally {'))

    it('失败分支同时打回同步值与渲染值：开关立刻回到不可写', () => {
        expect(catchBody, '失败分支没有把「读到了」打回').toContain('markConfigUnread()')
        const unreadBody = functionBody(source, 'markConfigUnread')
        expect(unreadBody, '同步值先打回：事件处理器立刻读得到').toContain('configReadRef.current = false')
        expect(unreadBody, '渲染值随后打回：开关的禁用态跟着变').toContain('setConfigRead(false)')
    })

    it('打回点在失败分支里，成功分支照旧开门（上一笔的两条口径都没回退）', () => {
        expect(catchBody, '失败不许把「读到了」置真').not.toContain('markConfigRead()')
        expect(catchBody, '失败也不许直接把这一位写成真').not.toContain('configReadRef.current = true')
        const successBody = loadBody.slice(0, catchAt)
        expect(successBody, '整份配置铺完之后照旧开门').toContain('markConfigRead()')
        expect(successBody.indexOf('markConfigRead()')).toBeGreaterThan(
            successBody.indexOf('adoptAnalysts(cfg.default_analysts)'),
        )
    })

    it('重试走同一个 loadConfig：成功后这一位重新翻真，开关恢复可写', () => {
        expect(source, '首次进页面与重试共用一个读取函数').toContain('void loadConfig()')
        // 错误条上的重试入口调的就是它：同一个函数里既打回又开门
        const warn = bracedBlockAfter(source, '{configError ? (')
        expect(warn, '错误条上要有重试按钮').toContain('重试')
        expect(warn, '重试调的就是同一个读取函数').toContain('void loadConfig()')
        expect(functionBody(source, 'markConfigRead')).toContain('configReadRef.current = true')
    })

    it('这一位同时挡住两处写入口：七格禁用 + 处理器里的同步守卫', () => {
        expect(count(source, '|| !configRead}')).toBe(7)
        expect(functionBody(source, 'toggleAnalyst')).toContain('if (!configReadRef.current) return')
    })
})

describe('聊天面板 · 没进过设置页也要把本地提示用上（2D-3 返修九 ③）', () => {
    const legacy = '盯住毛利率与经营现金流'

    function harness(options: {
        legacy: string
        config?: { custom_prompt?: string | null } | Error
        writeFails?: boolean
    }) {
        const asked = { config: 0, written: [] as string[], dropped: 0 }
        const outcome = migrateLegacyPrompt({
            readLegacy: () => options.legacy,
            dropLegacy: () => { asked.dropped += 1 },
            readServerConfig: async () => {
                asked.config += 1
                if (options.config instanceof Error) throw options.config
                return options.config ?? { custom_prompt: null }
            },
            writePrompt: async (customPrompt: string) => {
                if (options.writeFails) throw new Error('写失败')
                asked.written.push(customPrompt)
            },
        })
        return { asked, outcome }
    }

    it('本地有、服务端没有：这份内容写进服务端，写成功了才删本地', async () => {
        const { asked, outcome } = harness({ legacy, config: { custom_prompt: null } })

        await expect(outcome).resolves.toBe('migrated')
        expect(asked.written, '本地那份原样写进服务端').toEqual([legacy])
        expect(asked.dropped, '写成功之后才清本地').toBe(1)
    })

    it('服务端已有内容：以服务端为准，本地不覆盖它', async () => {
        const { asked, outcome } = harness({ legacy, config: { custom_prompt: '服务端那份' } })

        await expect(outcome).resolves.toBe('server-wins')
        expect(asked.written, '一个字节都不许往服务端写').toEqual([])
        expect(asked.dropped, '服务端那份已经在，本地这份不是唯一一份').toBe(1)
    })

    it('两边都没有：连服务端都不问，什么都不动', async () => {
        const { asked, outcome } = harness({ legacy: '' })

        await expect(outcome).resolves.toBe('none')
        expect(asked.config, '没有要迁的内容就不发请求').toBe(0)
        expect(asked.written).toEqual([])
        expect(asked.dropped, '不动任何东西').toBe(0)
    })

    it('服务端读取失败：不猜、不覆盖，本地那份留着', async () => {
        const { asked, outcome } = harness({ legacy, config: new Error('连不上后端') })

        await expect(outcome).resolves.toBe('unknown')
        expect(asked.written, '读不到服务端状态就不许写').toEqual([])
        expect(asked.dropped, '没拿到服务端状态之前不许删本地').toBe(0)
    })

    it('回包里没有这一列：同样算没拿到状态，不猜也不删', async () => {
        const { asked, outcome } = harness({ legacy, config: {} })

        await expect(outcome).resolves.toBe('unknown')
        expect(asked.written).toEqual([])
        expect(asked.dropped).toBe(0)
    })

    it('写进服务端失败：本地这份仍是唯一一份，留着下次再试', async () => {
        const { asked, outcome } = harness({ legacy, config: { custom_prompt: '' }, writeFails: true })

        await expect(outcome).resolves.toBe('not-written')
        expect(asked.dropped).toBe(0)
    })

    it('提交入口真的先迁一次，再发起分析请求', () => {
        const submitBody = functionBody(panelSource, 'submitPrompt')
        const migrateAt = submitBody.indexOf('await migrateLegacyPrompt({')
        const streamAt = submitBody.indexOf('await streamChat(prompt)')
        expect(migrateAt, '提交入口没有承担迁移').toBeGreaterThan(-1)
        expect(migrateAt, '迁移必须在分析请求之前：后端装配时读的是服务端那份').toBeLessThan(streamAt)
        // 面板自己不拼提示：迁移只把内容写进服务端，请求体里不带这一列
        expect(submitBody).toContain('api.updateConfig(payload)')
        expect(submitBody, '本地那份不随请求发给后端').not.toContain('custom_prompt: prompt')
        // 迁移那一笔只动提示：带 warmup:false，免得凭空触发一次模型预热（后端只在带 key 时探活）
        expect(submitBody).toContain('warmup: false')
        expect(submitBody).toContain('force_warmup: false')
        expect(panelSource).toContain('readServerConfig: () => api.getConfig()')
    })
})

describe('设置页 · 统一工作序号覆盖整份保存（C-14 ①）', () => {
    it('只有一个工作序号，旧名「点击序号」不再出现', () => {
        expect(source).toContain('const analystWorkSeq = useRef(0)')
        expect(source, '旧名删干净：它的含义已经不成立').not.toContain('analystClickSeq')
    })

    it('整份保存落地成功之后才推进工作序号，位置在 await submitConfig 之后、失败分支之前', () => {
        // 旧断言断的是「一进来就推进、在置保存中之前」：那是把「这次保存会带走在飞开关的改动」
        // 当成了既定事实。保存失败时它什么都没带走，在飞那几笔却已经被告知「后面还有更晚的写入」，
        // 于是不回滚，界面上留下一个从未落库的开关状态（C-18 ①）。
        const saveAllBody = functionBody(source, 'handleSaveAll')
        const submit = saveAllBody.indexOf('await submitConfig(')
        const advance = saveAllBody.indexOf('analystWorkSeq.current += 1')
        const failed = saveAllBody.indexOf('} catch (err) {')
        expect(submit, '整份保存照旧走 submitConfig').toBeGreaterThan(-1)
        expect(advance, '整份保存也把分析师数组发上去了，成功之后必须算一次写入工作').toBeGreaterThan(-1)
        expect(failed, '失败分支没找到').toBeGreaterThan(-1)
        expect(advance, '推进必须在保存真的落地之后').toBeGreaterThan(submit)
        expect(advance, '失败分支里不许推进：什么都没被带走，在飞那几笔该回滚').toBeLessThan(failed)
    })

    it('保存失败时工作序号原样不动：在飞那笔开关仍算「最后一次写入」', () => {
        // 判据就是源码里那一行：新的是页面现在用的，旧的是这一版之前那一行（入口无条件推进）
        const saveAllBody = functionBody(source, 'handleSaveAll')
        expect(saveAllBody).toContain('if (analystWorkSeq.current === workAtSave) analystWorkSeq.current += 1')
        const workSeqRollsBack = (myWork: number, workSeqNow: number): boolean => myWork === workSeqNow

        // 开关点下：序号推到 1，请求在飞；用户点保存全部，保存失败
        const myWork = 1
        const oldEntryBump = 2 // 旧口径：一进来就推进，失败也留着
        const newSuccessOnly = 1 // 新口径：没落地就不推进
        expect(workSeqRollsBack(myWork, oldEntryBump), '旧口径：不回滚，界面与服务端反着走').toBe(false)
        expect(workSeqRollsBack(myWork, newSuccessOnly), '新口径：回滚').toBe(true)
    })

    it('整份保存不走串行通道：并发语义不变', () => {
        const saveAllBody = functionBody(source, 'handleSaveAll')
        expect(saveAllBody).not.toContain('analystChannel.current.run(')
        expect(saveAllBody).toContain('await submitConfig(')
    })

    it('场景（本卡核心）：开关在飞 → 点保存全部 → 保存先落地 ↔ 保存失败，两种先后都按服务端事实收口', () => {
        /**
         * 旧断言断的是「新判据 = 我的工作序号是不是最新（不回滚）/ 旧判据 = 点击序号（错回滚）」。
         * C-19 ① 之后判据换成「服务端确认过的数组里有没有我这次要的值」，序号只留给「回显该不该采纳」。
         * 两条先后因此能被同一个判据分开，且都不会留下未落库的值：
         */
        const toggleBody = functionBody(source, 'toggleAnalyst')
        expect(toggleBody).toContain('shouldRollbackAnalyst({ analyst, wasOn, confirmed: analystConfirmed.current })')

        // ① 保存先落地：它的载荷把这一格的乐观值一起带走了，服务端已经是「关」→ 不回滚
        expect(shouldRollbackAnalyst({ analyst: 'market', wasOn: true, confirmed: ['social'] })).toBe(false)
        // ② 保存失败：服务端一次都没被写过，仍是「开」→ 退回这一格
        expect(shouldRollbackAnalyst({ analyst: 'market', wasOn: true, confirmed: ['market', 'social'] })).toBe(true)
    })

    it('同一个判据在通道拒绝那一路也对齐：两处都走 shouldRollbackAnalyst', () => {
        const rejectAt = source.indexOf('export function handleAnalystChannelRejection(')
        expect(rejectAt, '通道拒绝的处置函数没找到').toBeGreaterThan(-1)
        const rejectBody = source.slice(rejectAt, source.indexOf('\n}\n', rejectAt))
        expect(source).toContain('{ analyst, wasOn, confirmed: analystConfirmed.current }')
        expect(rejectBody).toContain('if (shouldRollbackAnalyst(state)) hooks.rollback(state.analyst, state.wasOn)')
        // 判据只有一处实现：内层请求失败与通道拒绝不各写一套
        expect(count(source, 'export function shouldRollbackAnalyst(')).toBe(1)
        expect(source, '旧名在处置函数里也要删干净').not.toContain('clickSeqNow')
    })

    it('配置回读的陈旧票（analystEditSeq）没被这轮改名带走', () => {
        expect(source).toContain('const analystEditSeq = useRef(0)')
        expect(source).toContain('const editSeqAtRequest = analystEditSeq.current')
        expect(source).toContain('if (analystEditSeq.current === editSeqAtRequest) {')
        expect(source).toContain('adoptAnalysts(cfg.default_analysts)')
        // 发请求领一次票 + 回读时判一次 + 事件里推进一次：三个读写点原样保留
        expect(count(source, 'analystEditSeq.current')).toBe(3)
    })
})

describe('设置页 · 成功后采纳服务端那份分析师数组（C-14 ②）', () => {
    it('开关成功：回包带回这一列就采纳，缓存写服务端确认过的那份', () => {
        const toggleBody = functionBody(source, 'toggleAnalyst')
        const request = toggleBody.indexOf('api.updateConfig(')
        const adopt = toggleBody.indexOf('adoptAnalysts(echoed)')
        const persist = toggleBody.indexOf('persistLocalSettings(')
        expect(toggleBody, '回包缺这一列时不许凭空造').toContain('Array.isArray(res.current?.default_analysts)')
        expect(adopt, '成功后要采纳服务端返回的数组').toBeGreaterThan(request)
        expect(persist, '缓存必须在采纳之后写').toBeGreaterThan(adopt)
        // 旧断言断的是「缓存落镜像（此刻已是服务端那份）」与「没采纳时落这一笔发出去的 next」。
        // 两条都是 C-19 ② 那条意见：镜像是全页共用的，别的开关还没上送的乐观值就在里面；
        // 现在缓存只认「这一笔落地换来的服务端读数」，即回显，没有回显就是这一笔真正发出去的 next。
        expect(toggleBody).toContain('const confirmedAnalysts = echoed ?? next')
        expect(toggleBody.slice(persist)).toContain('persistLocalSettings(confirmedAnalysts)')
    })

    it('整份保存成功：同一口径，先采纳再写缓存', () => {
        const submitBody = functionBody(source, 'submitConfig')
        const request = submitBody.indexOf('api.updateConfig(')
        const adopt = submitBody.indexOf('adoptAnalysts(echoedAnalysts)')
        const persist = submitBody.indexOf('persistLocalSettings(')
        expect(submitBody).toContain('Array.isArray(response.current?.default_analysts)')
        expect(adopt, '整份保存成功后也要采纳').toBeGreaterThan(request)
        expect(persist, '缓存必须在采纳之后写').toBeGreaterThan(adopt)
        // 旧断言断的是「缓存落镜像」；现在落的是这一笔落地后服务端那一份（回显优先，没回显就是发出去的数组）
        expect(submitBody).toContain('const confirmedAnalysts = echoedAnalysts ?? sentAnalysts')
        expect(submitBody.slice(persist)).toContain('persistLocalSettings(confirmedAnalysts)')
    })

    it('采纳不许绕过唯一推进口：页面里没有第二处直接 setDefaultAnalysts', () => {
        // 只有 adoptAnalysts 内部那一处（界面态与镜像一起改）
        expect(count(source, 'setDefaultAnalysts(')).toBe(1)
        const adoptBody = functionBody(source, 'adoptAnalysts')
        expect(adoptBody).toContain('setDefaultAnalysts(next)')
    })

    it('回包比手上这份旧时不采纳：后面还排着更晚的写入', () => {
        const toggleBody = functionBody(source, 'toggleAnalyst')
        expect(toggleBody).toContain('if (myWork === analystWorkSeq.current && echoed)')
        const submitBody = functionBody(source, 'submitConfig')
        expect(submitBody).toContain('const workAtRequest = analystWorkSeq.current')
        expect(submitBody).toContain('if (workAtRequest === analystWorkSeq.current && echoedAnalysts)')
        // C-22 ①：紧跟着那两行（写「服务端确认过的那份」与本地缓存）也必须落在同一条守卫里。
        // 旧版是守卫之外无条件执行 —— 期间更晚那笔落了地，旧数组照样把它们盖掉。
        // C-23 ③ 换掉了守卫的写法：旧断言断的是「守卫就是 workAtRequest === analystWorkSeq.current 这一行」，
        // 那一条只挡「期间有更晚写入」，挡不住「这一笔根本不是分析师写入」。现在是同一个判据函数，
        // 多带了 carriedAnalysts（见 shouldRecordConfirmedAnalysts），两条条件都还在里面。
        const guard = submitBody.indexOf(
            'if (shouldRecordConfirmedAnalysts({ carriedAnalysts, workAtRequest, workNow: analystWorkSeq.current })) {'
        )
        expect(guard, '记确认值与缓存之前必须有「这一笔带了分析师写入且这一位没变」的守卫').toBeGreaterThan(-1)
        const block = submitBody.slice(guard, submitBody.indexOf('\n        }', guard))
        expect(block).toContain('const confirmedAnalysts = echoedAnalysts ?? sentAnalysts')
        expect(block).toContain('analystConfirmed.current = confirmedAnalysts')
        expect(block).toContain('persistLocalSettings(confirmedAnalysts)')
    })
})

describe('设置页 · 只有真的带分析师写入的那一笔才记「服务端确认值」（C-23 ③）', () => {
    /**
     * 卡面机理在这条待证命题前先核过一遍（实读 HEAD 的调用点）：
     * `submitConfig` 的调用方只有 `handleSaveAll` 一处；`handleClearApiKey` / `handleClearWebhook`
     * 各自直发 `api.updateConfig({ clear_api_key: true })` / `{ clear_wecom_webhook: true }`，
     * 今天根本没有经过 `submitConfig`。所以卡面说的「清密钥那一笔被记成分析师写入」在 HEAD 上不成立。
     * 真缺陷是判据本身：记账只看「工作序号没变」，没看「这一笔到底发了分析师没有」——
     * 只要以后有人把只动一列的 PATCH 接进 submitConfig，它就会被记成一次分析师写入。
     * 所以修的是判据，不是那条路径。
     */
    it('清密钥那条路径今天不走 submitConfig：它只发 clear_api_key 这一列', () => {
        const clearKeyBody = functionBody(source, 'handleClearApiKey')
        expect(clearKeyBody).toContain('api.updateConfig({ clear_api_key: true })')
        expect(clearKeyBody, '清密钥不是分析师写入：不许走整份保存那条入口').not.toContain('submitConfig(')
        const clearHookBody = functionBody(source, 'handleClearWebhook')
        expect(clearHookBody).toContain('api.updateConfig({ clear_wecom_webhook: true })')
        expect(clearHookBody).not.toContain('submitConfig(')
        // 整份保存是 submitConfig 唯一的调用点：这条事实一破，下面那条判据就是承重的
        expect(count(source, 'submitConfig(')).toBe(1)
    })

    it('判据从载荷取：带没带 default_analysts 只看 payload，不看回包', () => {
        const submitBody = functionBody(source, 'submitConfig')
        expect(submitBody).toContain("const carriedAnalysts = 'default_analysts' in payload")
        expect(submitBody).toContain(
            'shouldRecordConfirmedAnalysts({ carriedAnalysts, workAtRequest, workNow: analystWorkSeq.current })'
        )
        // 判据只有一处实现：不许在别处再抄一份「回包里有没有这一列」当判据
        expect(count(source, 'export function shouldRecordConfirmedAnalysts(')).toBe(1)
        expect(count(source, "carriedAnalysts = 'default_analysts' in payload")).toBe(1)
    })

    it('非分析师的那一笔：旧口径会写，新口径不写', () => {
        // 旧口径就是 submitConfig 里原来那一行：只判序号
        const oldGuard = (workAtRequest: number, workSeqNow: number): boolean => workAtRequest === workSeqNow
        // 回包里的 default_analysts 是服务端当前值，与这一笔发没发无关，所以它不参与判定
        expect(oldGuard(7, 7), '旧口径：这一笔发了什么它不问，照样记账').toBe(true)
        expect(
            shouldRecordConfirmedAnalysts({ carriedAnalysts: false, workAtRequest: 7, workNow: 7 }),
            '新口径：这一笔没带分析师写入 → 不记 confirmed、不写本地缓存'
        ).toBe(false)
    })

    it('正常保存（带了分析师字段）照常记账，不被这道判据挡掉', () => {
        expect(
            shouldRecordConfirmedAnalysts({ carriedAnalysts: true, workAtRequest: 7, workNow: 7 }),
            '整份保存带的就是 default_analysts，必须照常写'
        ).toBe(true)
        // 期间又起了一笔更晚的写入：这一份回包已经旧了，两条判据都要挡住
        expect(shouldRecordConfirmedAnalysts({ carriedAnalysts: true, workAtRequest: 7, workNow: 8 })).toBe(false)
        // 载荷里真的带了这一列：实读 buildRuntimeConfigUpdate，整份保存的载荷一定含它
        const built = buildRuntimeConfigUpdate({
            llmProvider: 'openai',
            backendUrl: '',
            deepThinkLlm: 'deep',
            quickThinkLlm: 'quick',
            maxDebateRounds: 1,
            maxRiskRounds: 1,
            apiKey: '',
            defaultAnalysts: ['market'],
            includeEmail: true,
            includeWecom: false,
            wecomWebhook: '',
            wecomReportEnabled: true,
            emailReportEnabled: true,
            customPromptLoaded: false,
            customPrompt: '',
        })
        expect('default_analysts' in built).toBe(true)
    })
})

describe('设置页 · 运行时交错：工作序号与采纳服务端值（C-14 汇总）', () => {
    type Deferred<T> = { promise: Promise<T>; resolve: (v: T) => void; reject: (e: unknown) => void }

    function deferred<T>(): Deferred<T> {
        let resolve!: (v: T) => void
        let reject!: (e: unknown) => void
        const promise = new Promise<T>((res, rej) => {
            resolve = res
            reject = rej
        })
        return { promise, resolve, reject }
    }

    type Reply = { current: { default_analysts: string[] } }

    const flush = () => new Promise<void>(r => setTimeout(r, 0))

    /**
     * 把 toggleAnalyst / handleSaveAll 里与序号、采纳、回滚、缓存有关的几行忠实地搬出来跑（不含 UI、不含提示那一列）。
     *
     * `rule` 是失败回滚用的判据，三种都是本仓真实存在过的口径：
     * - `confirmed`（现在这一版）：服务端确认过的数组里有没有我这次要的值（见 shouldRollbackAnalyst）；
     * - `workseq`（C-18）：myWork 是不是最新那一笔（`bumpOnSuccessAlways` 用来对照「保存成功后无条件推进」那一版）；
     * - `click`（C-17 之前）：只认点击序号。
     */
    function createSim(
        initial: string[],
        opts?: {
            rule?: 'confirmed' | 'workseq' | 'click'
            bumpAtEntry?: boolean
            bumpOnSuccessAlways?: boolean
            /** 这一版之前的写法：保存回包一到就写「服务端确认过的那份」，不看它是不是最新那笔（C-22 ①）。 */
            writeConfirmedAlways?: boolean
        }
    ) {
        const rule = opts?.rule ?? 'confirmed'
        let workSeq = 0
        let clickSeq = 0
        const mirror: AnalystMirror = { current: [...initial] }
        // 服务端确认过的那份：读配置时起步，任何一笔写入真的落地就换成服务端那一份
        let confirmed: string[] = [...initial]
        const ledger = createAnalystToggleLedger()
        const channel = createSerialChannel()
        const cache: string[][] = []
        const errors: string[] = []
        const sent: { kind: string; payload: string[] }[] = []
        const queue: { d: Deferred<Reply>; payload: string[] }[] = []

        const adopt = (next: string[]) => {
            mirror.current = next
        }
        const apply = (analyst: string, on: boolean) => {
            const cur = mirror.current
            if (cur.includes(analyst) === on) return
            adopt(on ? [...cur, analyst] : cur.filter(a => a !== analyst))
        }
        const send = (kind: string, payload: string[]): Promise<Reply> => {
            const d = deferred<Reply>()
            sent.push({ kind, payload })
            queue.push({ d, payload })
            return d.promise
        }
        /** 失败之后要不要退回这一格：三种口径都收在这一个入口，用例只换 opts.rule。 */
        const shouldRollback = (state: { analyst: string; wasOn: boolean; myWork: number; myClick: number }): boolean => {
            if (rule === 'click') return state.myClick === clickSeq
            if (rule === 'workseq') return state.myWork === workSeq
            return shouldRollbackAnalyst({ analyst: state.analyst, wasOn: state.wasOn, confirmed })
        }

        const sim = {
            server: [...initial],
            mirror,
            cache,
            errors,
            sent,
            get confirmed() {
                return confirmed
            },
            get pending() {
                return queue.length
            },
            toggle: async (analyst: string): Promise<void> => {
                if (!ledger.begin(analyst)) return
                const myWork = workSeq + 1
                workSeq = myWork
                clickSeq += 1
                const myClick = clickSeq
                const wasOn = mirror.current.includes(analyst)
                apply(analyst, !wasOn)
                try {
                    await channel.run(async () => {
                        try {
                            const next = analystTogglePayload(mirror)
                            const res = await send('toggle', next)
                            const echoed = Array.isArray(res.current?.default_analysts) ? res.current.default_analysts : null
                            if (myWork === workSeq && echoed) adopt(echoed)
                            // 这一笔落地了：服务端现在就是这一份（回显优先，没有回显就是发出去的 next）
                            confirmed = echoed ?? next
                            cache.push(confirmed)
                        } catch (err) {
                            if (shouldRollback({ analyst, wasOn, myWork, myClick })) apply(analyst, wasOn)
                            errors.push(err instanceof Error ? err.message : String(err))
                        }
                    })
                } finally {
                    ledger.end(analyst)
                }
            },
            saveAll: async (): Promise<void> => {
                // 新口径（C-18 ①）：落地成功之后才推进工作序号，且期间没有更晚的写入才认这个位置；
                // bumpAtEntry 是这一版之前的口径：一进来就推进，保存失败也留着。
                // 更早的口径（rule === 'click'）那一刻没有这个号，也没有采纳。
                if (opts?.bumpAtEntry && rule !== 'click') workSeq += 1
                const workAtSave = workSeq
                const payload = analystsForSave(mirror)
                const res = await send('saveAll', payload)
                const echoed = Array.isArray(res.current?.default_analysts) ? res.current.default_analysts : null
                if (rule !== 'click' && workAtSave === workSeq && echoed) {
                    adopt(echoed)
                }
                // 这一笔落地了：服务端确认过的那份换成回显（没有回显就是这一笔发出去的载荷）。
                // 记它也要看这一笔是不是最新那笔：期间用户又点了开关，这份回包就已经旧了，
                // 记下来会把更晚那笔的结论顶回去（C-22 ①）。writeConfirmedAlways 是不带这道判的旧写法。
                if (opts?.writeConfirmedAlways === true || workSeq === workAtSave) {
                    confirmed = echoed ?? payload
                    cache.push(confirmed)
                }
                // 期间起了更晚的写入（workSeq 变了）就不认这个位置；bumpOnSuccessAlways 是不加这道判的写法，
                // 专门用来对照「保存顶掉后点的那一笔」这条缺陷。
                const mayClaim = opts?.bumpOnSuccessAlways === true || workSeq === workAtSave
                if (!opts?.bumpAtEntry && rule !== 'click' && mayClaim) workSeq += 1
            },
            resolveNext: (trim: (arr: string[]) => string[] = a => a) => {
                const head = queue.shift()
                if (!head) throw new Error('没有在飞的请求')
                sim.server = trim([...head.payload])
                head.d.resolve({ current: { default_analysts: [...sim.server] } })
            },
            rejectNext: (err: unknown) => {
                const head = queue.shift()
                if (!head) throw new Error('没有在飞的请求')
                head.d.reject(err)
            },
            /** 按发出顺序挑一笔来拒绝：保存与开关同时在飞时，成败可以任意先后。 */
            rejectAt: (index: number, err: unknown) => {
                const [head] = queue.splice(index, 1)
                if (!head) throw new Error('没有在飞的请求')
                head.d.reject(err)
            },
            /** 同上，挑一笔来放行（服务端按那一笔的载荷回写）。 */
            resolveAt: (index: number, trim: (arr: string[]) => string[] = a => a) => {
                const [head] = queue.splice(index, 1)
                if (!head) throw new Error('没有在飞的请求')
                sim.server = trim([...head.payload])
                head.d.resolve({ current: { default_analysts: [...sim.server] } })
            },
        }
        return sim
    }


        // 这一串的最终读数两条口径一致：保存的载荷本来就带着开关的乐观值，所以界面最后一定与服务端相同。
        // C-18 ① 之后机制变了（推进挪到保存落地之后）：开关可能先回滚一次，再由保存成功时的回读采纳
        // 换回服务端那份；两条路落到同一个值，所以用例只钉最终态，不钉中间有没有回滚过。
        it('开关在飞 → 点保存全部 → 开关失败：最终界面与服务端一致（不许停在未落库的值上）', async () => {
            const sim = createSim(['market', 'social'])
            const p = sim.toggle('market')
            await flush()
            expect(sim.pending, '开关请求要真的发出去').toBe(1)
            const s = sim.saveAll()
            await flush()
            expect(sim.sent[1].payload, '保存全量把开关的乐观值一起发上去了').toEqual(['social'])
            sim.rejectNext(new Error('开关失败'))
            await flush()
            sim.resolveNext()
            await Promise.all([p, s])
            expect(sim.errors).toEqual(['开关失败'])
            expect(sim.mirror.current, '后面还有更晚的写入，不回滚').toEqual(['social'])
            expect(sim.mirror.current, '界面与服务端一致').toEqual(sim.server)
        })

        it('同一串的另一个先后：保存先落地、开关后失败 → 界面同样与服务端一致', async () => {
            const sim = createSim(['market', 'social'])
            const p = sim.toggle('market')
            await flush()
            const s = sim.saveAll()
            await flush()
            // 队列顺序：开关那一笔在前、保存在后。先放行保存：它的载荷带着这一格的乐观值
            sim.resolveAt(1)
            await flush()
            expect(sim.server, '保存把这一格写成关掉').toEqual(['social'])
            // 保存成功之后序号被这一笔认领，接着失败的开关不再回滚
            sim.rejectAt(0, new Error('开关失败'))
            await flush()
            await Promise.all([p, s])
            expect(sim.errors).toEqual(['开关失败'])
            expect([...sim.mirror.current].sort(), '界面停在服务端那一份').toEqual([...sim.server].sort())
        })

        it('保存回包比手上这份旧时不改写确认值与本地缓存（C-22 ①）', async () => {
            /** 同一串交错跑两遍：writeConfirmedAlways 是这一版之前的写法（回包一到就写，不看是不是最新那笔）。 */
            const run = async (writeConfirmedAlways: boolean) => {
                const sim = createSim(['market'], { writeConfirmedAlways })
                const save = sim.saveAll()
                await flush()
                const toggle = sim.toggle('news')
                await flush()
                // 队列顺序：保存那一笔在前、开关在后。先放行开关（它是最新那笔）
                sim.resolveAt(1)
                await flush()
                // 再放行保存：它的回包是派发那一刻的旧数组 ['market']
                sim.resolveAt(0)
                await flush()
                await Promise.all([save, toggle])
                return { confirmed: [...sim.confirmed], cache: sim.cache.map((item) => [...item]) }
            }

            const stale = await run(true)
            const fresh = await run(false)

            // 旧写法：旧回包把更晚那笔的结论顶回去，还顺手进了本地缓存（失败回滚与下次冷启动都会读到它）
            expect(stale.confirmed, '旧写法：更晚那笔落地的结论被旧数组顶掉').toEqual(['market'])
            expect(stale.cache, '旧写法：旧数组也进了本地缓存').toContainEqual(['market'])
            // 新写法：确认值与缓存都保持原值，只有真的落地、且仍是最新那笔的那份才进来
            expect(fresh.confirmed, '新写法：更晚那笔落地的结论留着').toEqual(['market', 'news'])
            expect(fresh.cache, '新写法：旧数组一个字都不许进缓存').toEqual([['market', 'news']])
            expect(fresh.confirmed, '新写法：缓存与确认值同一份').toEqual(fresh.cache[fresh.cache.length - 1])
        })

        it('不变式：两根请求都收尾后界面必须等于服务端（16 组；仅 1 处已知竞态例外，旧口径还多 2 组）', async () => {
            /**
             * 跑的是一组固定的交错：谁先发、谁成功、谁先收尾。返回不一致的描述，一致时返回空串。
             * mode='entry' 是这一版之前的口径（保存一进来就推进序号），用来证明下面那 2 组缺陷确实存在过。
             */
            const runCombo = async (
                mode: 'new' | 'entry',
                order: 'toggleFirst' | 'saveFirst',
                toggleOk: boolean,
                saveOk: boolean,
                settleOrder: 'fifo' | 'lifo'
            ): Promise<string> => {
                const sim = mode === 'entry'
                    ? createSim(['market', 'social'], { rule: 'workseq', bumpAtEntry: true })
                    : createSim(['market', 'social'])
                const kinds = order === 'toggleFirst' ? (['toggle', 'save'] as const) : (['save', 'toggle'] as const)
                const okOf = (kind: 'toggle' | 'save') => (kind === 'toggle' ? toggleOk : saveOk)
                const label = `${order}/${toggleOk ? 'T-ok' : 'T-fail'}/${saveOk ? 'S-ok' : 'S-fail'}/${settleOrder}`
                let toggleDone: Promise<void>
                let saveDone: Promise<string>
                if (order === 'toggleFirst') {
                    toggleDone = sim.toggle('market')
                    await flush()
                    saveDone = sim.saveAll().catch(() => 'save-failed')
                } else {
                    saveDone = sim.saveAll().catch(() => 'save-failed')
                    await flush()
                    toggleDone = sim.toggle('market')
                }
                await flush()
                const steps: Array<[number, 'toggle' | 'save']> = settleOrder === 'fifo'
                    ? [[0, kinds[0]], [0, kinds[1]]]
                    : [[1, kinds[1]], [0, kinds[0]]]
                for (const [index, kind] of steps) {
                    if (okOf(kind)) sim.resolveAt(index)
                    else sim.rejectAt(index, new Error(`${kind} 失败`))
                    await flush()
                }
                await Promise.all([toggleDone, saveDone])
                const same = [...sim.mirror.current].sort().join(',') === [...sim.server].sort().join(',')
                return same ? '' : label
            }

            // 已知竞态（另案挂账，不在本卡）：整份保存不走串行通道。保存先发、开关后发时，
            // 若保存的写入最后才落到服务端，服务端留下的是保存那一份载荷；而界面这一侧不会采纳
            // 保存回包（它比手上这份旧），于是界面停在开关那一份。这是「整份保存不串行」的既有语义，
            // 本卡明写不许改并发语义，所以这里只把它标出来，不当成本卡的回退。
            const KNOWN_RACE = 'saveFirst/T-ok/S-ok/lifo'

            const newMismatches: string[] = []
            const entryMismatches: string[] = []
            for (const order of ['toggleFirst', 'saveFirst'] as const) {
                for (const toggleOk of [true, false]) {
                    for (const saveOk of [true, false]) {
                        for (const settleOrder of ['fifo', 'lifo'] as const) {
                            const n = await runCombo('new', order, toggleOk, saveOk, settleOrder)
                            if (n && n !== KNOWN_RACE) newMismatches.push(n)
                            const e = await runCombo('entry', order, toggleOk, saveOk, settleOrder)
                            if (e) entryMismatches.push(e)
                        }
                    }
                }
            }

            expect(newMismatches, '新口径：除已知竞态外，界面与服务端必须一致').toEqual([])
            // 旧口径在「保存失败 + 开关也失败」这两组上不回滚：界面留下一个从未落库的开关状态。
            expect(entryMismatches, '旧口径必须在这两组上不一致（C-18 ① 就是它）').toEqual(
                expect.arrayContaining(['toggleFirst/T-fail/S-fail/fifo', 'toggleFirst/T-fail/S-fail/lifo'])
            )
        })

        it('场景（C-18 ①核心）：开关在飞 → 点保存全部 → 保存失败 → 开关也失败：开关回滚', async () => {
            // 同一串交错跑三遍：新版（成功后推进）/ 这一版之前（入口推进）/ 更早（只认点击序号）
            for (const mode of ['new', 'entry', 'click'] as const) {
                const sim = mode === 'entry'
                    ? createSim(['market', 'social'], { rule: 'workseq', bumpAtEntry: true })
                    : mode === 'click'
                      ? createSim(['market', 'social'], { rule: 'click' })
                      : createSim(['market', 'social'])
                const p = sim.toggle('market')
                await flush()
                const s = sim.saveAll().catch(() => 'save-failed')
                await flush()
                expect(sim.sent[1].payload, '保存全量把开关的乐观值一起发上去了').toEqual(['social'])
                // 先落地保存这一笔（失败），开关那一笔仍在飞
                sim.rejectAt(1, new Error('保存失败'))
                await flush()
                expect(sim.pending, '开关那笔还在飞').toBe(1)
                sim.rejectAt(0, new Error('开关失败'))
                await flush()
                await Promise.all([p, s])
                expect(sim.server, '保存没落地：服务端还是旧数组').toEqual(['market', 'social'])
                if (mode === 'new') {
                    expect([...sim.mirror.current].sort(), '新口径：回滚到服务端那一份').toEqual(['market', 'social'])
                    // 成员与顺序都对齐：回滚是把这一格放回去，位置在末尾，成员集合才是判据
                    expect([...sim.mirror.current].sort(), '界面与服务端一致').toEqual([...sim.server].sort())
                } else if (mode === 'entry') {
                    expect(sim.mirror.current, '入口推进的口径：不回滚，界面留下一个从未落库的开关').toEqual(['social'])
                    expect(sim.mirror.current).not.toEqual(sim.server)
                } else {
                    // 更早的口径只认点击序号：它本来就回滚（那是另一个缺陷），这里只钉它确实回滚
                    expect([...sim.mirror.current].sort()).toEqual(['market', 'social'])
                }
            }
        })

        it('保存发出之后才点的开关不被这次保存顶掉：保存成功、那一笔失败时它照样回滚', async () => {
            // 保存的载荷是点它那一刻的镜像，后点的那一格不在里面；那一笔自己会发、自己收尾。
            // 不加「期间没有更晚写入」这道判（bumpOnSuccessAlways）就会把它顶掉：它失败时被判成
            // 「后面还有更晚的写入」而不回滚，界面留下一个从未落库的开关，服务端仍是旧数组。
            for (const mode of ['new', 'alwaysBumpOnSuccess'] as const) {
                const sim = mode === 'new'
                    ? createSim(['market', 'social'])
                    : createSim(['market', 'social'], { rule: 'workseq', bumpOnSuccessAlways: true })
                const s = sim.saveAll()
                await flush()
                expect(sim.sent[0].payload, '保存的载荷是点它那一刻的镜像').toEqual(['market', 'social'])
                const p = sim.toggle('market')
                await flush()
                expect(sim.sent[1].payload, '这一格自己发一笔，带着自己的改动').toEqual(['social'])

                sim.resolveNext() // 保存成功：服务端写成载荷那一份
                await flush()
                expect(sim.server).toEqual(['market', 'social'])
                sim.rejectAt(0, new Error('开关失败'))
                await flush()
                await Promise.all([p, s])

                if (mode === 'new') {
                    expect([...sim.mirror.current].sort(), '新口径：这一笔没被顶掉，失败就回滚').toEqual(['market', 'social'])
                    expect([...sim.mirror.current].sort(), '界面与服务端一致').toEqual([...sim.server].sort())
                } else {
                    expect(sim.mirror.current, '不加这道判：不回滚，界面留下一个从未落库的开关').toEqual(['social'])
                    expect(sim.mirror.current).not.toEqual(sim.server)
                }
            }
        })

        it('对照：旧判据（只认点击序号）在同一场景下会回滚，界面与服务端反着走', async () => {
            const sim = createSim(['market', 'social'], { rule: 'click' })
            const p = sim.toggle('market')
            await flush()
            const s = sim.saveAll()
            await flush()
            sim.rejectNext(new Error('开关失败'))
            await flush()
            sim.resolveNext()
            await Promise.all([p, s])
            // 回滚是把这一格放回去（位置在末尾），成员回到原样就算回滚了
            expect([...sim.mirror.current].sort(), '旧判据回滚了').toEqual(['market', 'social'])
            expect(sim.server, '服务端已被保存写成关掉 market').toEqual(['social'])
            expect(sim.mirror.current, '界面与服务端不一致（这就是旧判据的缺陷）').not.toEqual(sim.server)
        })

        it('两笔开关串行：先落地那笔的旧回包不盖镜像，后一笔的改动照样发出去并且最终一致', async () => {
            const sim = createSim(['market', 'social'])
            const a = sim.toggle('market')
            await flush()
            expect(sim.sent[0].payload).toEqual(['social'])
            const b = sim.toggle('news')
            await flush()
            expect(sim.pending, '第二笔排在通道里，还没发').toBe(1)
            // 先落地第一笔：它带回的是「不含 news」的旧数组
            sim.resolveNext()
            await flush()
            expect(sim.mirror.current, '旧回包不许抹掉第二笔的乐观改动').toEqual(['social', 'news'])
            await flush()
            expect(sim.sent[1].payload, '第二笔带着自己的改动发出去').toEqual(['social', 'news'])
            sim.resolveNext()
            await Promise.all([a, b])
            expect(sim.mirror.current).toEqual(['social', 'news'])
            expect(sim.mirror.current).toEqual(sim.server)
            expect(sim.errors).toEqual([])
        })

        it('单笔开关：服务端裁剪/重排后回包，界面采纳服务端那份，缓存也写那份', async () => {
            const sim = createSim(['market', 'social'])
            const p = sim.toggle('news')
            await flush()
            expect(sim.sent[0].payload).toEqual(['market', 'social', 'news'])
            sim.resolveNext(arr => arr.filter(a => a !== 'social').reverse())
            await p
            expect(sim.mirror.current, '采纳服务端裁剪并重排后的数组').toEqual(['news', 'market'])
            expect(sim.mirror.current).toEqual(sim.server)
            expect(sim.cache.at(-1), '本地缓存写采纳之后那份').toEqual(['news', 'market'])
        })

    /* ── C-19 ①：失败回滚按服务端事实判，不按「我是不是最后一次写入」── */

    it('两笔开关都在飞、先那笔失败：旧口径跳过回滚，界面上少一个从未落库的分析师（新口径退回）', async () => {
        for (const rule of ['confirmed', 'workseq'] as const) {
            const sim = createSim(['market', 'social'], { rule })
            const first = sim.toggle('market') // 关掉 market，请求立刻发出
            await flush()
            const second = sim.toggle('news') // 打开 news，排在通道里（序列号已经比 first 大）
            await flush()
            expect(sim.pending, '通道串行：此刻只有 market 那一笔在飞').toBe(1)
            sim.rejectNext(new Error('开关失败'))
            await flush()
            sim.rejectNext(new Error('开关失败'))
            await Promise.all([first, second])

            if (rule === 'confirmed') {
                expect([...sim.mirror.current].sort(), '两笔都失败：界面回到服务端那一份').toEqual([...sim.server].sort())
                expect(sim.server).toEqual(['market', 'social'])
            } else {
                // 旧判据只看「我是不是最后一次写入」：后面还排着 news，market 那一格就不回滚。
                // 可 news 那笔自己也失败了 —— 没人把 market 的改动重新发出去，界面上它已经不在，
                // 服务端却还在（这一格从未落库，也没人重发）。
                expect(sim.mirror.current, '旧口径：market 跳过回滚，界面少了它').toEqual(['social'])
                expect(sim.server, '服务端仍是原样').toEqual(['market', 'social'])
                expect(sim.mirror.current, '界面与服务端反着走').not.toEqual(sim.server)
            }
        }
    })

    it('整份保存先落地、接着两笔开关里先那笔失败：旧口径留下未落库状态，新口径界面等于服务端', async () => {
        for (const rule of ['confirmed', 'workseq'] as const) {
            const sim = createSim(['market', 'social'], { rule })
            const saved = sim.saveAll()
            sim.resolveNext() // 保存先成功：服务端仍是 market + social
            await flush()
            const first = sim.toggle('market') // 关掉 market
            await flush()
            const second = sim.toggle('news') // 打开 news（排在通道里）
            await flush()
            sim.rejectNext(new Error('开关失败'))
            await flush()
            sim.rejectNext(new Error('开关失败'))
            await Promise.all([saved, first, second])

            if (rule === 'confirmed') {
                expect(sim.server).toEqual(['market', 'social'])
                expect([...sim.mirror.current].sort(), '失败的两格都退回：界面等于服务端').toEqual([...sim.server].sort())
            } else {
                expect(sim.server).toEqual(['market', 'social'])
                expect(sim.mirror.current, '旧口径：market 那一格停在从未落库的状态上').toEqual(['social'])
            }
        }
    })

    it('卡片描述的那一串（单笔开关在飞 + 保存先成功 + 开关后失败）：两种口径都不回滚，读数一致', async () => {
        // 台账原文说的是「保存已经把这一格的乐观值带上去了，开关自己再失败时不许回滚」。
        // 这一串两条口径确实一致 —— 真正会出错的是「后面还排着更晚的写入（或它写下去的是一份更早的载荷）」那几串，
        // 所以修复落在判据上（按服务端事实判），而不是给这一串单独打补丁。
        for (const rule of ['confirmed', 'workseq'] as const) {
            const sim = createSim(['market', 'social'], { rule })
            const p = sim.toggle('market')
            await flush()
            const s = sim.saveAll()
            await flush()
            expect(sim.sent[1].payload, '保存把这一格的乐观值一起发上去了').toEqual(['social'])
            sim.resolveAt(1) // 保存先落地：服务端写成关
            await flush()
            sim.rejectAt(0, new Error('开关失败'))
            await flush()
            await Promise.all([p, s])
            expect([...sim.mirror.current].sort(), `口径 ${rule}：服务端已经是关，退回反而反着走`).toEqual([...sim.server].sort())
            expect(sim.server).toEqual(['social'])
        }
    })

    /* ── C-19 ②：本地缓存只写服务端确认过的那份 ── */

    it('整份保存成功时缓存写服务端那份，不写镜像里还在飞的开关乐观值', async () => {
        const sim = createSim(['market', 'social'])
        const saved = sim.saveAll()
        await flush()
        const pending = sim.toggle('news') // 保存发出之后才点的开关：它的值还没到服务端
        await flush()
        expect(sim.sent[1].payload, '这一笔自己发，带着自己的改动').toEqual(['market', 'social', 'news'])
        sim.resolveAt(0) // 保存先落地
        await flush()
        expect(sim.server, '服务端此刻只有保存那一份').toEqual(['market', 'social'])
        // 旧断言断的是「整份保存成功就把回显写进缓存」，哪怕这一刻用户已经又点了一个开关：
        // 那笔回包比手上这份旧，写进去的是一份早已过期的数组（C-22 ① 的病灶）。
        // 新口径：旧回包一个字都不写，缓存只由真正落地、且仍是最新那笔的那一份来写。
        expect(sim.cache, '旧回包不许写缓存').toEqual([])
        // 无论新旧口径，缓存都不许是镜像那份：镜像里已经有 news，服务端还没有
        expect(analystsForSave(sim.mirror), '镜像里含还没上送的乐观值').toEqual(['market', 'social', 'news'])
        expect(sim.cache).not.toContainEqual(analystsForSave(sim.mirror))
        sim.resolveNext()
        await Promise.all([saved, pending])
        expect(sim.cache, '缓存由落地的那个开关写，写的是它发出去、服务端收下的那一份').toEqual([
            ['market', 'social', 'news'],
        ])
    })
})
