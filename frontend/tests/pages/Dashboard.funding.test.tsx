import { describe, expect, it } from 'vitest'
import { renderToStaticMarkup } from 'react-dom/server'

import {
    SOURCE_DOWN,
    fundingFailureNote,
    fundingFailureReasons,
    fundingMessageText,
    renderFundingNote,
} from '@/pages/Dashboard'
import type { ActivitySnapshotResponse } from '@/types'

function snapshot(overrides: Partial<ActivitySnapshotResponse> = {}): ActivitySnapshotResponse {
    return {
        status: 'ok',
        demo: false,
        stale: false,
        trade_date: '2026-01-05',
        updated_at: '2026-01-05 18:00:00',
        source: 'akshare',
        message: '',
        limit_up: { count: 41, lianban_dist: { '1': 30 } },
        limit_down: { count: 6 },
        margin: { balance: 1800000000000, short_balance: 1200000000, change_pct: 0.4 },
        turnover: { current: 2.1, ma5: 2.0 },
        errors: [],
        ...overrides,
    }
}

function renderNote(activity: ActivitySnapshotResponse | null, fetchError: string | null = null): string {
    return renderToStaticMarkup(<>{renderFundingNote({ activity, fetchError })}</>)
}

// 后端 snapshot.py:2124 拼出来的同一句：括注里点的是步骤 id
const PARTIAL_IDS =
    '部分指标取数失败，已取到的读数照常落库：limit_up_down（取数失败：DataUnavailable）；margin（取数失败：Timeout）；turnover（取数失败：ApiError）'
// 同一句只换掉三个 id 这一段（展示层映射后的形态）：原因文本、括注、句内「；」一字不动
const PARTIAL_LABELS =
    '部分指标取数失败，已取到的读数照常落库：涨跌停（取数失败：DataUnavailable）；融资融券（取数失败：Timeout）；换手率（取数失败：ApiError）'

describe('资金活跃度卡片的失败说明', () => {
    it('④ 三组全失败时逐路点名失败原因，不再只显示一句泛化提示', () => {
        const activity = snapshot({
            status: 'empty',
            stale: true,
            message: '资金数据源不可用',
            errors: [
                { step: 'limit_up_down', error: 'DataUnavailable' },
                { step: 'margin', error: 'DataUnavailable' },
                { step: 'turnover', error: 'DataUnavailable' },
            ],
        })
        expect(fundingFailureReasons(activity)).toEqual([
            '涨跌停：DataUnavailable',
            '融资融券：DataUnavailable',
            '换手率：DataUnavailable',
        ])

        const html = renderNote(activity)
        for (const line of ['涨跌停：DataUnavailable', '融资融券：DataUnavailable', '换手率：DataUnavailable']) {
            expect(html).toContain(line)
        }
        expect(html).not.toContain('资金数据源不可用')
    })

    it('④-2 只有换手率一路失败时只点名这一路', () => {
        const activity = snapshot({
            message: '',
            errors: [{ step: 'turnover', error: 'DataUnavailable' }],
        })
        const html = renderNote(activity)
        expect(html).toContain('换手率：DataUnavailable')
        expect(html).not.toContain('涨跌停：')
        expect(html).not.toContain('融资融券：')
    })

    it('⑤ errors 为空时卡片上不出现「不可用」', () => {
        const activity = snapshot({ stale: true, trade_date: '2026-01-04', message: '资金数据源不可用' })
        expect(fundingFailureReasons(activity)).toEqual([])
        const html = renderNote(activity)
        expect(html).not.toContain('不可用')
        // stale 仍要说清看的是哪一天的数据
        expect(html).toContain('上一份快照，数据日期 2026-01-04')
    })

    it('⑤-2 errors 为空且没有失败说明时整块说明区不渲染', () => {
        expect(fundingFailureNote({ activity: snapshot(), fetchError: null })).toBe('')
        expect(renderNote(snapshot())).toBe('')
    })

    it('⑥ 读不到接口时保留取数失败的原文，不换成泛化句', () => {
        expect(fundingFailureNote({ activity: null, fetchError: '500 读取资金活跃度失败' })).toBe(
            '500 读取资金活跃度失败',
        )
        expect(renderNote(null, '500 读取资金活跃度失败')).toContain('500 读取资金活跃度失败')
    })

    it('⑥-2 请求本身失败时原文照实上屏，含「不可用」的取数层原因不被吞掉', () => {
        const note = '服务暂时不可用，请稍后重试'
        expect(fundingFailureNote({ activity: null, fetchError: note })).toBe(note)
        expect(renderNote(null, note)).toContain(note)
    })

    it('⑦ 一份快照都没有时说明无快照，不冒充读数', () => {
        const activity = snapshot({ status: 'empty', trade_date: null, message: '', errors: [] })
        expect(renderNote(activity)).toContain('暂无快照')
    })

    it('⑦-2 stale 时保留读数并标明数据日期', () => {
        const html = renderNote(snapshot({ stale: true, trade_date: '2026-01-04' }))
        expect(html).toContain('上一份快照，数据日期 2026-01-04')
    })
})

describe('资金活跃度卡片的失败说明：逐路原因与口径说明并存', () => {
    it('⑧ errors 与 message 并存时两者都上屏，口径说明不被逐路原因整段挤掉', () => {
        const activity = snapshot({
            status: 'empty',
            stale: true,
            trade_date: '2026-01-04',
            message:
                '部分指标取数失败，已取到的读数照常落库：换手率（读数缺失）；标的代码归一化失败，这一份按全市场口径读写（原值 600519）',
            errors: [{ step: 'turnover', error: 'DataUnavailable' }],
        })
        const note = fundingFailureNote({ activity, fetchError: null })
        expect(note, '逐路原因要在').toContain('换手率：DataUnavailable')
        expect(note, '部分失败的说明要在').toContain('部分指标取数失败')
        expect(note, '归一化失败的说明要在').toContain('标的代码归一化失败')

        const html = renderNote(activity)
        expect(html).toContain('换手率：DataUnavailable')
        expect(html).toContain('部分指标取数失败')
        expect(html).toContain('标的代码归一化失败')
        expect(html).toContain('上一份快照，数据日期 2026-01-04')
    })

    it('⑧-2 备用源接管的说明与逐路原因并存', () => {
        const activity = snapshot({
            message: '读数已由备用数据源接管，三项指标齐全：换手率（换源）',
            errors: [{ step: 'margin', error: 'PathFallback' }],
        })
        const note = fundingFailureNote({ activity, fetchError: null })
        expect(note).toContain('融资融券：PathFallback')
        expect(note).toContain('读数已由备用数据源接管')
    })

    it('⑨ 带回落日期的整句不被当成泛化句清空（不再按子串判定）', () => {
        const message = '资金数据源不可用（回落 2026-01-04）'
        expect(fundingFailureNote({ activity: snapshot({ stale: true, message }), fetchError: null })).toBe(message)
        expect(renderNote(snapshot({ stale: true, message }))).toContain(message)

        // 与逐路原因并存时同样保留
        const withErrors = snapshot({ message, errors: [{ step: 'margin', error: 'StatusStale' }] })
        const note = fundingFailureNote({ activity: withErrors, fetchError: null })
        expect(note).toContain('融资融券：StatusStale')
        expect(note).toContain(message)
    })

    it('⑩ 纯泛化句仍然不上屏：整句精确比对，且逐路原因照常留着', () => {
        // 读侧镜像后端 snapshot.py:73 的同一句原话，值不许改动
        expect(SOURCE_DOWN).toBe('资金数据源不可用')
        expect(fundingFailureNote({ activity: snapshot({ message: SOURCE_DOWN }), fetchError: null })).toBe('')
        expect(
            fundingFailureNote({
                activity: snapshot({ message: '  资金数据源不可用  ', errors: [{ step: 'margin', error: 'DataUnavailable' }] }),
                fetchError: null,
            }),
            '只摘掉那一句泛化语，逐路原因一条不少',
        ).toBe('融资融券：DataUnavailable')
    })

    it('⑩-2 只做整句比对：带补充说明的整句原样保留，句中「；」不拆不拼', () => {
        const message = '资金数据源不可用（回落 2026-01-04）；资金数据源不可用'
        const note = fundingFailureNote({ activity: snapshot({ message }), fetchError: null })
        // 整条 message 不是泛化句，就一个字都不动：句中「；」只是句子内部的分隔符
        expect(note).toBe(message)
    })

    it('⑩-3 整条 message 的空白被 trim 成泛化句时仍然不展示', () => {
        expect(fundingFailureNote({ activity: snapshot({ message: '  资金数据源不可用\n' }), fetchError: null })).toBe('')
    })
})

describe('资金活跃度卡片的说明：后端整句原样上屏，不按「；」切段', () => {
    it('⑪ 内部含「；」的整句逐字上屏，不被切成三段', () => {
        // 读进来的形态就是后端原句：一字不动
        expect(fundingMessageText(PARTIAL_IDS)).toBe(PARTIAL_IDS)
        expect(fundingFailureNote({ activity: snapshot({ message: PARTIAL_IDS }), fetchError: null })).toBe(PARTIAL_LABELS)
        // 后端这一句本身就有三个「；」分段：旧实现按段拆，现在整句过去
        expect(PARTIAL_IDS.split('；')).toHaveLength(3)
    })

    it('⑪-2 同一句与逐路原因并存时也逐字完整，口径说明只出现一次', () => {
        const note = fundingFailureNote({
            activity: snapshot({ message: PARTIAL_IDS, errors: [{ step: 'margin', error: 'PathFallback' }] }),
            fetchError: null,
        })
        expect(note).toBe(`融资融券：PathFallback；${PARTIAL_LABELS}`)
        expect(note.match(/部分指标取数失败/g)).toHaveLength(1)
    })

    it('⑪-3 句中某一段恰好是泛化句时不再被单独摘掉（旧实现按段比对会误摘）', () => {
        const message = '部分指标取数失败，已取到的读数照常落库：margin（取数失败：Timeout）；资金数据源不可用'
        expect(fundingFailureNote({ activity: snapshot({ message }), fetchError: null })).toBe(
            '部分指标取数失败，已取到的读数照常落库：融资融券（取数失败：Timeout）；资金数据源不可用',
        )
    })
})

describe('资金活跃度卡片的说明：同一组同一原因只说一遍', () => {
    // 同一份事实后端写了两处：`errors` 逐路一条，`message` 整句一条（部分指标取数失败…）
    const PARTIAL = PARTIAL_IDS
    const ERRORS = [
        { step: 'limit_up_down', error: 'DataUnavailable' },
        { step: 'margin', error: 'Timeout' },
        { step: 'turnover', error: 'ApiError' },
    ]
    const NORMALIZED = '标的代码归一化失败，这一份按全市场口径读写'

    it('⑫ 三组部分失败时同名原因只出现一次，整句没覆盖的归一化提示照旧在且只有一条', () => {
        const message = `${PARTIAL}；${NORMALIZED}`
        const note = fundingFailureNote({ activity: snapshot({ message, errors: ERRORS }), fetchError: null })
        for (const reason of ['DataUnavailable', 'Timeout', 'ApiError']) {
            expect(note.match(new RegExp(reason, 'g')), `${reason} 只该出现一次`).toHaveLength(1)
        }
        expect(note.match(/标的代码归一化失败/g)).toHaveLength(1)
        // 整句是后端成形的句子：逐字保留，不切片也不重排，只换掉括注里的步骤 id
        expect(note).toBe(`${PARTIAL_LABELS}；${NORMALIZED}`)
    })

    it('⑫-2 按组名认组：整句写中文组名、errors 写步骤 id 也认作同一组', () => {
        const message = '部分指标取数失败，已取到的读数照常落库：换手率（取数失败：DataUnavailable）'
        const note = fundingFailureNote({
            activity: snapshot({ message, errors: [{ step: 'turnover', error: 'DataUnavailable' }] }),
            fetchError: null,
        })
        expect(note.match(/DataUnavailable/g)).toHaveLength(1)
        expect(note).toBe(message)
    })

    it('⑫-3 整句没点名的那一路仍然逐路点名，同组不同原因也不算重复', () => {
        const note = fundingFailureNote({
            activity: snapshot({
                message: PARTIAL,
                errors: [...ERRORS, { step: 'turnover', error: 'PathFallback' }],
            }),
            fetchError: null,
        })
        // turnover 的 ApiError 已由整句说过；PathFallback 是另一条原因，必须逐路点名
        expect(note).toContain('换手率：PathFallback')
        expect(note.match(/ApiError/g)).toHaveLength(1)
    })

    it('⑫-4 整句只讲口径、没点名任何一组时，逐路原因一条不少', () => {
        const message = '读数已由备用数据源接管，三项指标齐全'
        const note = fundingFailureNote({ activity: snapshot({ message, errors: ERRORS }), fetchError: null })
        for (const line of ['涨跌停：DataUnavailable', '融资融券：Timeout', '换手率：ApiError']) {
            expect(note).toContain(line)
        }
        expect(note).toContain(message)
    })
})

describe('资金活跃度卡片的说明：去重只在同一括注里认，不认散落的同名字样', () => {
    it('⑬ 组名按左括号钉边界：另一个以它为前缀的组不算这一路', () => {
        // `换手率均值（换源）` 是另一组的说明，不能当成「换手率这一路已经说过了」
        const message = '部分指标取数失败，已取到的读数照常落库：换手率均值（换源）'
        const note = fundingFailureNote({
            activity: snapshot({ message, errors: [{ step: 'turnover', error: '换源' }] }),
            fetchError: null,
        })
        expect(note).toContain('换手率：换源')
        expect(note).toContain(message)
    })

    it('⑬-2 原因必须落在同一括号里：同一句别处出现同名字样不算重复', () => {
        const message = '读数已由备用数据源接管，三项指标齐全：turnover（换源）；另有一路 margin 报 DataUnavailable'
        const note = fundingFailureNote({
            activity: snapshot({ message, errors: [{ step: 'margin', error: 'DataUnavailable' }] }),
            fetchError: null,
        })
        expect(note).toContain('融资融券：DataUnavailable')
    })
})

describe('资金活跃度卡片的说明：括号边界不一致时朝「不去重」退', () => {
    it('⑭ 嵌套括注：认不出这一路就照旧逐路点名，宁可重复也不吞掉一路原因', () => {
        const message = '部分指标取数失败，已取到的读数照常落库：换手率（回落（备用源）失败）'
        const note = fundingFailureNote({
            activity: snapshot({ message, errors: [{ step: 'turnover', error: '备用源' }] }),
            fetchError: null,
        })
        expect(note).toContain('换手率：备用源')
        expect(note).toContain(message)
    })

    it('⑭-2 相邻括注：原因落在别的括注里不算这一路说过（行为锁定，两种实现都过）', () => {
        const message = 'limit_up_down（读数缺失）（margin：DataUnavailable）'
        const note = fundingFailureNote({
            activity: snapshot({ message, errors: [{ step: 'margin', error: 'DataUnavailable' }] }),
            fetchError: null,
        })
        expect(note).toContain('融资融券：DataUnavailable')
    })
})

describe('资金活跃度卡片的说明：括注里本身带分隔符时不跨它认', () => {
    it('⑭-3 括注内含句内分隔符「；」时不跨它认原因：认不出就照旧逐路点名', () => {
        const message = 'margin（读数缺失；Timeout）'
        const note = fundingFailureNote({
            activity: snapshot({ message, errors: [{ step: 'margin', error: 'Timeout' }] }),
            fetchError: null,
        })
        expect(note).toContain('融资融券：Timeout')
        // 整句仍在，只有括注里的步骤 id 换成了中文组名
        expect(note).toContain('融资融券（读数缺失；Timeout）')
    })

    it('⑭-4 原因原文里带全角括注时不猜边界，照旧逐路点名', () => {
        const message = 'margin（读数缺失）'
        const note = fundingFailureNote({
            activity: snapshot({ message, errors: [{ step: 'margin', error: '读数（缺失）' }] }),
            fetchError: null,
        })
        expect(note).toContain('融资融券：读数（缺失）')
    })
})

describe('资金活跃度卡片的说明：组名缺失时比不上', () => {
    it('⑭-5 errors 里没有 step 时比不上：任意括注里的同名字样都不算「这一路说过」', () => {
        const message = '读数已由备用数据源接管（Timeout）'
        const note = fundingFailureNote({
            activity: snapshot({ message, errors: [{ step: '', error: 'Timeout' }] }),
            fetchError: null,
        })
        expect(note).toContain('取数：Timeout')
        expect(note).toContain(message)
    })
})

describe('资金活跃度卡片的说明：组名要站在标签开头', () => {
    it('⑭-6 别组括注里出现同名字样时不算这一路说过', () => {
        const message = 'limit_up_down（回落 margin（DataUnavailable））'
        const note = fundingFailureNote({
            activity: snapshot({ message, errors: [{ step: 'margin', error: 'DataUnavailable' }] }),
            fetchError: null,
        })
        expect(note).toContain('融资融券：DataUnavailable')
    })
})

describe('资金活跃度卡片的说明：原因按整段比对', () => {
    it('⑭-7 原因互为前缀时不算重复：`Timeout` 不能匹配到 `TimeoutRetry`', () => {
        const message = 'margin（取数失败：TimeoutRetry）'
        const note = fundingFailureNote({
            activity: snapshot({ message, errors: [{ step: 'margin', error: 'Timeout' }] }),
            fetchError: null,
        })
        expect(note).toContain('融资融券：Timeout')
        expect(note).toContain('融资融券（取数失败：TimeoutRetry）')
    })
})

describe('资金活跃度卡片的说明：整句原样上屏，只把括注里的步骤 id 换成中文组名', () => {
    const ERRORS = [
        { step: 'limit_up_down', error: 'DataUnavailable' },
        { step: 'margin', error: 'Timeout' },
        { step: 'turnover', error: 'ApiError' },
    ]

    it('⑮ 三组部分失败时卡片上是中文组名，步骤 id 一次都不出现', () => {
        const note = fundingFailureNote({ activity: snapshot({ message: PARTIAL_IDS, errors: ERRORS }), fetchError: null })
        for (const label of ['涨跌停', '融资融券', '换手率']) {
            expect(note, `${label} 要在`).toContain(label)
        }
        for (const id of ['limit_up_down', 'margin', 'turnover']) {
            expect(note.match(new RegExp(id, 'g')), `${id} 不该上屏`).toBeNull()
        }
        // 只换了 id 这一段：其余字符逐字相同
        expect(note).toBe(PARTIAL_LABELS)

        const html = renderNote(snapshot({ message: PARTIAL_IDS, errors: ERRORS }))
        expect(html).toContain('涨跌停（取数失败：DataUnavailable）')
        expect(html).not.toContain('limit_up_down')
    })

    it('⑮-2 同一组同一原因只出现一次：errors 里重复的那一条也不再重列', () => {
        const errors = [...ERRORS, { step: 'margin', error: 'Timeout' }]
        const note = fundingFailureNote({ activity: snapshot({ message: PARTIAL_IDS, errors }), fetchError: null })
        for (const reason of ['DataUnavailable', 'Timeout', 'ApiError']) {
            expect(note.match(new RegExp(reason, 'g')), `${reason} 只该出现一次`).toHaveLength(1)
        }
        expect(note.match(/涨跌停/g)).toHaveLength(1)
        expect(note).toBe(PARTIAL_LABELS)
    })

    it('⑮-3 整句没覆盖的说明仍然各出现一次', () => {
        const rest = '标的代码归一化失败，这一份按全市场口径读写（原值 600519）；读数已由备用数据源接管，三项指标齐全'
        const note = fundingFailureNote({
            activity: snapshot({ message: `${PARTIAL_IDS}；${rest}`, errors: ERRORS }),
            fetchError: null,
        })
        expect(note.match(/标的代码归一化失败/g)).toHaveLength(1)
        expect(note.match(/读数已由备用数据源接管/g)).toHaveLength(1)
        expect(note).toBe(`${PARTIAL_LABELS}；${rest}`)
    })

    it('⑮-4 整句没有被切段：展示文案逐字包含后端原句，内部「；」与全角括号都在', () => {
        const message =
            '部分指标取数失败，已取到的读数照常落库：换手率（读数缺失）；标的代码归一化失败，这一份按全市场口径读写（原值 600519）'
        const note = fundingFailureNote({
            activity: snapshot({ message, errors: [{ step: 'margin', error: 'PathFallback' }] }),
            fetchError: null,
        })
        // 逐字子串：句中「；」是全角分隔符，全角括号也在，一个字符都不许改
        expect(note).toContain(message)
        expect(note).toBe(`融资融券：PathFallback；${message}`)
        expect(fundingMessageText(message)).toBe(message)
    })

    it('⑮-5 原因互为前缀时两条原因都在：`Timeout` 不被 `TimeoutRetry` 吞掉', () => {
        const note = fundingFailureNote({
            activity: snapshot({
                message: '部分指标取数失败，已取到的读数照常落库：margin（取数失败：TimeoutRetry）',
                errors: [
                    { step: 'margin', error: 'Timeout' },
                    { step: 'margin', error: 'TimeoutRetry' },
                ],
            }),
            fetchError: null,
        })
        expect(note).toBe('融资融券：Timeout；部分指标取数失败，已取到的读数照常落库：融资融券（取数失败：TimeoutRetry）')
        expect(note.match(/TimeoutRetry/g)).toHaveLength(1)
        expect(note).toContain('融资融券：Timeout')
    })

    it('⑱ 括注体带尾随空白时仍认作同一路：原因两侧都去空白，不重复列一遍', () => {
        const message = '部分指标取数失败，已取到的读数照常落库：margin（取数失败：DataUnavailable ）'
        const note = fundingFailureNote({
            activity: snapshot({ message, errors: [{ step: 'margin', error: 'DataUnavailable' }] }),
            fetchError: null,
        })
        expect(note).toBe('部分指标取数失败，已取到的读数照常落库：融资融券（取数失败：DataUnavailable ）')
        expect(note.match(/DataUnavailable/g)).toHaveLength(1)
    })

    it('⑲ 括注跨了「；」时不算成形括注：后面的组名照换，不留 id', () => {
        const message = '部分指标取数失败，已取到的读数照常落库：margin（取数失败：Timeout；换手率：turnover（取源））'
        const note = fundingFailureNote({ activity: snapshot({ message }), fetchError: null })
        // `margin（` 一直没在本句内闭合：这一段不照抄，后面的 `turnover（` 仍然按组名换掉
        expect(note).toBe('部分指标取数失败，已取到的读数照常落库：融资融券（取数失败：Timeout；换手率：换手率（取源））')
        expect(note).not.toContain('margin')
        expect(note).not.toContain('turnover')
    })

    it('⑮-6 errors 为空且只有泛化句时不展示（保底判据不放宽）', () => {
        expect(fundingFailureNote({ activity: snapshot({ message: SOURCE_DOWN }), fetchError: null })).toBe('')
        expect(renderNote(snapshot({ message: `  ${SOURCE_DOWN} ` }))).toBe('')
    })

    it('⑯ 括注里的原因原文不换名：落在原因里的 `：turnover（ths）` 一字不动', () => {
        const message = '部分指标取数失败，已取到的读数照常落库：limit_up_down（取数失败：turnover（ths）失败）'
        const note = fundingFailureNote({
            activity: snapshot({ message, errors: [{ step: 'limit_up_down', error: 'DataUnavailable' }] }),
            fetchError: null,
        })
        // 只换组名这一段：原因文本里的 `turnover` 不是组名
        expect(note).toBe(
            '涨跌停：DataUnavailable；部分指标取数失败，已取到的读数照常落库：涨跌停（取数失败：turnover（ths）失败）',
        )
        expect(note).not.toContain('换手率')
    })

    it('⑰ 原因里有配不平的「（」时后面的组名照换，不把剩下的 id 留在卡片上', () => {
        const message =
            '部分指标取数失败，已取到的读数照常落库：margin（取数失败：net（timeout）；turnover（取数失败：ApiError）'
        const note = fundingFailureNote({ activity: snapshot({ message }), fetchError: null })
        expect(note).toBe(
            '部分指标取数失败，已取到的读数照常落库：融资融券（取数失败：net（timeout）；换手率（取数失败：ApiError）',
        )
        expect(note).not.toContain('margin')
        expect(note).not.toContain('turnover')
    })
})

