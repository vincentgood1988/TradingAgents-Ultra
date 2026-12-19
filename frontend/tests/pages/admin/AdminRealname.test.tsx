import { describe, expect, it } from 'vitest'
import { renderToStaticMarkup } from 'react-dom/server'
import { MemoryRouter } from 'react-router-dom'

import type { AdminRealnameRow } from '@/services/adminApi'

import AdminRealname, { actionsFor, realnameBadge, summaryHint } from '@/pages/admin/Realname'

function render(ui: JSX.Element) {
    return renderToStaticMarkup(<MemoryRouter>{ui}</MemoryRouter>)
}

const pageHtml = render(<AdminRealname />)

const ROW: AdminRealnameRow = {
    id: 'RN-20261026-000042',
    user_id: 'U-20260312-0042',
    name_masked: '张**',
    id_card_tail: '0037',
    id_card_masked: '**** **** **** 0037',
    status: 'pending',
    status_label: '待审核',
    reject_reason: null,
    reviewer_id: null,
    reviewed_at: null,
    created_at: '2026-10-26T09:12:00+00:00',
}

function columnOrder(html: string, columns: string[]) {
    const head = html.slice(html.indexOf('<thead>'), html.indexOf('</thead>'))
    let cursor = -1
    for (const column of columns) {
        const at = head.indexOf(`<th>${column}</th>`)
        expect(at).toBeGreaterThan(cursor)
        cursor = at
    }
}

describe('实名审核页', () => {
    it('renders the six reference columns in order under the console shell', () => {
        columnOrder(pageHtml, ['用户 ID', '姓名', '身份证号', '提交时间', '状态', '操作'])
        for (const className of ['layout-main main-admin', 'page-head', 'page-head-row', 'card mt-16', 'table-scroll', 'pager', 'admin-alert']) {
            expect(pageHtml).toContain(className)
        }
        expect(pageHtml).toContain('实名审核')
        expect(pageHtml).toContain('脱敏列表 · 通过/驳回 · 解密留痕')
        expect(pageHtml).toContain('待审核')
    })

    it('never renders demonstration rows when the interface has no data', () => {
        expect(pageHtml).not.toContain('U-20260312-0042')
        expect(pageHtml).not.toContain('张*山')
        expect(pageHtml).not.toContain('**** **** **** **37')
    })

    it('only offers approve and reject while the application is pending', () => {
        const pending = renderToStaticMarkup(
            <>{actionsFor(ROW, { approve: () => undefined, reject: () => undefined, reveal: () => undefined })}</>
        )
        expect(pending).toContain('icon-btn icon-btn-sm tip')
        expect(pending).toContain('审核通过')
        expect(pending).toContain('驳回')
        expect(pending).toContain('查看明文')
        const approved = renderToStaticMarkup(
            <>
                {actionsFor({ ...ROW, status: 'approved', status_label: '已通过' }, {
                    approve: () => undefined,
                    reject: () => undefined,
                    reveal: () => undefined,
                })}
            </>
        )
        expect(approved).toContain('查看明文')
        expect(approved).not.toContain('审核通过')
        expect(approved).not.toContain('驳回')
    })

    it('maps every status to its badge and summarises the list', () => {
        expect(realnameBadge('pending')).toBe('badge badge-amber')
        expect(realnameBadge('approved')).toBe('badge badge-emerald')
        expect(realnameBadge('rejected')).toBe('badge badge-rose')
        expect(realnameBadge('unknown')).toBe('badge badge-slate')
        expect(summaryHint(null)).toBe('正在读取…')
        expect(
            summaryHint({
                items: [],
                total: 9,
                page: 1,
                page_size: 20,
                pages: 1,
                summary: { pending: 3, approved: 4, rejected: 2, total: 9 },
                viewer: { email: 'ops@example.com' },
            })
        ).toBe('共 9 条 · 待审核 3 条')
    })
})
