import { useState } from 'react'
import type { ReactNode } from 'react'

import {
    adminApi,
    type AdminFeedbackItem,
    type AdminFeedbackList,
    type AdminFeedbackQuery,
} from '@/services/adminApi'

import { AdminPage } from './adminFrames'
import { FilterPanel, type FilterField } from './adminFilterBar'
import {
    AdminModal,
    CardTitle,
    EmptyState,
    ErrorState,
    Kv,
    Notice,
    Pager,
    readText,
    stamp,
} from './adminUi'
import { PAGE_SIZE, useListPage } from './useListPage'

const PAGE = {
    active: 'feedback',
    title: '反馈留言',
    subtitle: '全部留言 · 状态筛选 · 运营回复',
    crumb: '用户 / 反馈留言',
    desc: '用户端提交的全部留言都在这里；回复会写回留言记录，用户端出现「新回复」角标。',
}

const STATUS_OPTIONS = [
    { value: '', label: '全部状态' },
    { value: 'unread', label: '未回复' },
    { value: 'replied', label: '已回复' },
]

const FILTERS: FilterField[] = [{ kind: 'select', key: 'status', label: '状态', options: STATUS_OPTIONS }]

const EMPTY_FILTERS = { status: '' }

export function feedbackStatus(item: Pick<AdminFeedbackItem, 'admin_reply'>): { label: string; className: string } {
    return item.admin_reply
        ? { label: '已回复', className: 'badge badge-emerald' }
        : { label: '未回复', className: 'badge badge-amber' }
}

export default function AdminFeedback() {
    const page = useListPage<typeof EMPTY_FILTERS, AdminFeedbackList, AdminFeedbackQuery>(
        (query) => adminApi.feedbacks(query),
        EMPTY_FILTERS,
        '留言列表读取失败，请稍后重试',
        (draft) => ({ status: draft.status || undefined })
    )
    const { list, error, load, setMessage } = page

    const [selected, setSelected] = useState<AdminFeedbackItem | null>(null)
    const [replyText, setReplyText] = useState('')
    const [replyError, setReplyError] = useState<string | null>(null)
    const [replyBusy, setReplyBusy] = useState(false)

    const openDetail = (item: AdminFeedbackItem) => {
        setSelected(item)
        setReplyText('')
        setReplyError(null)
        adminApi
            .feedbackDetail(item.id)
            .then((res) => setSelected(res.feedback))
            .catch((err: unknown) => {
                setSelected(null)
                setMessage({
                    tone: 'danger',
                    text: err instanceof Error ? err.message : '留言详情读取失败，请稍后重试',
                })
            })
    }

    const closeDetail = () => {
        if (replyBusy) return
        setSelected(null)
        setReplyError(null)
    }

    const submitReply = async () => {
        if (!selected) return
        const content = replyText.trim()
        if (!content) {
            setReplyError('请填写回复内容')
            return
        }
        setReplyBusy(true)
        setReplyError(null)
        try {
            const result = await adminApi.replyFeedback(selected.id, content)
            setSelected(null)
            setReplyText('')
            setMessage({ tone: 'info', text: result.message })
            // 回复后当场重读列表：状态徽标与未回复数都按库里的最新值显示。
            await load()
        } catch (err) {
            setReplyError(err instanceof Error ? err.message : '回复没有发送成功，请稍后重试')
        } finally {
            setReplyBusy(false)
        }
    }

    const hint = readText(
        list,
        error,
        `共 ${list?.total ?? 0} 条 · 未回复 ${list?.unread ?? 0} 条`,
        '正在读取…',
        '读取失败'
    )

    const headActions: ReactNode = <span className="badge badge-amber">未回复 {list?.unread ?? 0} 条</span>
    const rows = list?.items ?? []

    return (
        <AdminPage meta={PAGE} actions={headActions}>
            <FilterPanel
                fields={FILTERS}
                draft={page.draft}
                patch={page.patch}
                onSearch={page.applyFilters}
                onReset={page.reset}
            />

            <div className="card mt-16">
                <CardTitle icon="bell" hint={hint}>
                    全部留言
                </CardTitle>

                {error ? (
                    <ErrorState message={error} onRetry={() => void load()} />
                ) : !list ? (
                    <EmptyState title="正在读取留言" message="接口返回后在这里列出这一页的留言。" />
                ) : rows.length === 0 ? (
                    <EmptyState title="没有匹配的留言" message="调整状态筛选后重新查询。" />
                ) : (
                    <div className="stack">
                        {rows.map((item) => {
                            const status = feedbackStatus(item)
                            return (
                                <div key={item.id} className="card card-soft">
                                    <div className="row-between">
                                        <div style={{ minWidth: 0 }}>
                                            <div className="small strong">
                                                {item.subject}
                                                <span className={status.className} style={{ marginLeft: 8 }}>
                                                    {status.label}
                                                </span>
                                            </div>
                                            <div className="tiny muted mt-8 line-clamp-1">{item.content}</div>
                                            <div className="tiny muted mt-8">{item.user_email}</div>
                                        </div>
                                        <div className="row" style={{ gap: 10, flex: '0 0 auto' }}>
                                            <span className="tiny muted mono">{stamp(item.created_at)}</span>
                                            <button className="btn btn-ghost btn-sm" type="button" onClick={() => openDetail(item)}>
                                                回复
                                            </button>
                                        </div>
                                    </div>
                                </div>
                            )
                        })}
                    </div>
                )}

                {list && list.pages > 1 ? (
                    <Pager
                        total={list.total}
                        page={list.page}
                        pageSize={list.page_size || PAGE_SIZE}
                        pages={list.pages}
                        onChange={page.goto}
                    />
                ) : null}
            </div>

            {page.message ? <Notice tone={page.message.tone}>{page.message.text}</Notice> : null}

            <AdminModal
                show={selected !== null}
                icon="bell"
                title={`留言详情 · ${selected?.subject ?? ''}`}
                note={selected?.user_email}
                onClose={closeDetail}
                footer={
                    <>
                        <button className="btn btn-ghost" type="button" disabled={replyBusy} onClick={closeDetail}>
                            取消
                        </button>
                        <button
                            className="btn btn-primary"
                            type="button"
                            disabled={replyBusy || !replyText.trim()}
                            onClick={() => void submitReply()}
                        >
                            {replyBusy ? '发送中…' : '发送回复'}
                        </button>
                    </>
                }
            >
                {selected ? (
                    <>
                        <Kv label="提交时间">
                            <span className="mono">{stamp(selected.created_at)}</span>
                        </Kv>
                        <Kv label="状态">
                            <span className={feedbackStatus(selected).className}>{feedbackStatus(selected).label}</span>
                        </Kv>
                        <div className="panel-row mt-12" style={{ display: 'block' }}>
                            <p className="small pre-wrap" style={{ margin: 0 }}>
                                {selected.content}
                            </p>
                        </div>
                        {selected.admin_reply ? (
                            <Kv label="上次回复">
                                <span className="pre-wrap">
                                    {selected.admin_reply}
                                    <span className="tiny muted mono"> {stamp(selected.replied_at)}</span>
                                </span>
                            </Kv>
                        ) : null}
                        <div className="mt-16">
                            <label className="field-label" htmlFor="admin-feedback-reply">
                                回复内容
                            </label>
                            <textarea
                                id="admin-feedback-reply"
                                className="textarea"
                                rows={4}
                                value={replyText}
                                onChange={(event) => setReplyText(event.target.value)}
                                placeholder="写给用户的回复，发送后用户端会出现「新回复」角标。"
                            />
                        </div>
                        {replyError ? <Notice tone="danger">{replyError}</Notice> : null}
                    </>
                ) : null}
            </AdminModal>
        </AdminPage>
    )
}
