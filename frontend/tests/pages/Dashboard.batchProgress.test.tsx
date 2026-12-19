import { readFileSync } from 'node:fs'

import { beforeAll, describe, expect, it } from 'vitest'
import { renderToStaticMarkup } from 'react-dom/server'

import {
    ACTIVE_BATCH_JOB_KEY,
    BATCH_POLL_ERROR_NOTICE,
    readActiveBatchJob,
    writeActiveBatchJob,
} from '@/components/fusion/batchProgressPolling'
import type { BatchJobSnapshot } from '@/components/fusion/batchProgressPolling'

type DashboardModule = typeof import('@/pages/Dashboard')
let Dashboard: DashboardModule

const memory = new Map<string, string>()
const storage = {
    getItem: (key: string) => memory.get(key) ?? null,
    setItem: (key: string, value: string) => {
        memory.set(key, String(value))
    },
    removeItem: (key: string) => {
        memory.delete(key)
    },
    clear: () => memory.clear(),
    key: (index: number) => [...memory.keys()][index] ?? null,
    get length() {
        return memory.size
    },
} as Storage

beforeAll(async () => {
    // Dashboard 会带进 zustand 的 persist store；模块加载时就会读 localStorage。
    Object.defineProperty(globalThis, 'localStorage', { value: storage, configurable: true })
    Dashboard = await import('@/pages/Dashboard')
})

function snapshot(overrides: Partial<BatchJobSnapshot> = {}): BatchJobSnapshot {
    return {
        batch_job_id: 'batch-a',
        status: 'running',
        total: 5,
        done: 0,
        success: 0,
        failed: 0,
        error: null,
        result: null,
        symbols: [],
        ...overrides,
    }
}

function renderCard(reading: {
    job: { id: string; total: number } | null
    snapshot: BatchJobSnapshot | null
    error: string | null
    terminal: null
    single?: { isAnalyzing: boolean; hasReport: boolean }
}): string {
    return renderToStaticMarkup(<Dashboard.BatchProgressCardBody reading={reading} />)
}

const DASHBOARD_SOURCE = readFileSync(new URL('../../src/pages/Dashboard.tsx', import.meta.url), 'utf8')
const PICKER_SOURCE = readFileSync(new URL('../../src/pages/fusion/Picker.tsx', import.meta.url), 'utf8')

describe('控制台首卡改读批量进度', () => {
    it('有批次时显示标的进度与失败数', () => {
        const html = renderCard({
            job: { id: 'batch-a', total: 5 },
            snapshot: snapshot({ done: 2, success: 1, failed: 1 }),
            error: null,
            terminal: null,
        })
        expect(html).toContain('批量分析进度')
        expect(html).toContain('已完成 2 / 5 只')
        expect(html).toContain('进行中 · 失败 1 只')
        expect(html).not.toContain('Agent 状态')
    })

    it('批次完成显示终态，失败批次显示已中止', () => {
        const completed = renderCard({
            job: { id: 'batch-a', total: 5 },
            snapshot: snapshot({ status: 'completed', done: 5, success: 5, failed: 0 }),
            error: null,
            terminal: null,
        })
        expect(completed).toContain('已完成 5 / 5 只')
        expect(completed).toContain('已完成')

        const failed = renderCard({
            job: { id: 'batch-a', total: 5 },
            snapshot: snapshot({ status: 'failed', done: 3, success: 1, failed: 2 }),
            error: null,
            terminal: null,
        })
        expect(failed).toContain('已完成 3 / 5 只')
        expect(failed).toContain('已中止 · 失败 2 只')
    })

    it('没有批次显示空态，不显示 0 / 0', () => {
        const html = renderCard({ job: null, snapshot: null, error: null, terminal: null })
        expect(html).toContain('暂无进行中的批次')
        expect(html).toContain('在选股中心勾选标的后发起批量分析')
        expect(html).not.toContain('0 / 0')
    })

    it('轮询失败显示错误态，不静默落成空态', () => {
        const html = renderCard({
            job: { id: 'batch-a', total: 5 },
            snapshot: null,
            error: BATCH_POLL_ERROR_NOTICE,
            terminal: null,
        })
        expect(html).toContain(BATCH_POLL_ERROR_NOTICE)
        expect(html).not.toContain('暂无进行中的批次')
    })

    it('单只分析进行中显示 1 / 1 与进行中', () => {
        const html = renderCard({
            job: null,
            snapshot: null,
            error: null,
            terminal: null,
            single: { isAnalyzing: true, hasReport: false },
        })
        expect(html).toContain('1 / 1')
        expect(html).toContain('进行中')
        expect(html).not.toContain('暂无进行中的批次')
    })

    it('单只分析已出报告显示 1 / 1 与已完成', () => {
        const html = renderCard({
            job: null,
            snapshot: null,
            error: null,
            terminal: null,
            single: { isAnalyzing: false, hasReport: true },
        })
        expect(html).toContain('1 / 1')
        expect(html).toContain('已完成')
        expect(html).not.toContain('暂无进行中的批次')
    })

    it('没有批次也没有单只分析时保持空态', () => {
        const html = renderCard({
            job: null,
            snapshot: null,
            error: null,
            terminal: null,
            single: { isAnalyzing: false, hasReport: false },
        })
        expect(html).toContain('暂无进行中的批次')
        expect(html).toContain('在选股中心勾选标的后发起批量分析')
        expect(html).not.toContain('1 / 1')
    })

    it('批次存在时显示批次进度，不被单只分析覆盖', () => {
        const html = renderCard({
            job: { id: 'batch-a', total: 5 },
            snapshot: snapshot({ done: 2, success: 1, failed: 1 }),
            error: null,
            terminal: null,
            single: { isAnalyzing: true, hasReport: true },
        })
        expect(html).toContain('已完成 2 / 5 只')
        expect(html).toContain('进行中 · 失败 1 只')
        expect(html).not.toContain('1 / 1')
    })
})

describe('批次号持久化', () => {
    it('写入后可读回，清除后为空', () => {
        writeActiveBatchJob({ id: 'batch-a', total: 5 })
        expect(readActiveBatchJob()).toEqual({ id: 'batch-a', total: 5 })
        writeActiveBatchJob(null)
        expect(readActiveBatchJob()).toBeNull()
    })

    it('损坏或缺字段的存储按没有批次处理，不拿假批号去查', () => {
        localStorage.setItem(ACTIVE_BATCH_JOB_KEY, '{not json')
        expect(readActiveBatchJob()).toBeNull()
        localStorage.setItem(ACTIVE_BATCH_JOB_KEY, JSON.stringify({ id: '', total: 3 }))
        expect(readActiveBatchJob()).toBeNull()
        localStorage.setItem(ACTIVE_BATCH_JOB_KEY, JSON.stringify({ id: 'batch-a', total: -1 }))
        expect(readActiveBatchJob()).toBeNull()
    })

    it('发起批量分析后写入批号，控制台按同一间隔轮询', () => {
        expect(PICKER_SOURCE).toContain('writeActiveBatchJob({ id: data.batch_job_id, total: data.total })')
        expect(DASHBOARD_SOURCE).toContain('useState<ActiveBatchJob | null>(() => readActiveBatchJob())')
        expect(DASHBOARD_SOURCE).toContain('startBatchPolling({')
        expect(DASHBOARD_SOURCE).toContain('intervalMs: BATCH_POLL_INTERVAL_MS')
        expect(DASHBOARD_SOURCE).toContain('callFusionApi<BatchJobSnapshot>(`/v1/fusion/batch/${job.id}`)')
        expect(DASHBOARD_SOURCE).toContain('writeActiveBatchJob(null)')
        // 首卡不再读单股分析的 agent 列表；这个 store 本身保持不动
        expect(DASHBOARD_SOURCE).not.toContain('agents.filter')
    })
})
