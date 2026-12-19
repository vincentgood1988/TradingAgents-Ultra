import { useState, useEffect } from 'react'
import { MessageSquarePlus, Send, Loader2, ChevronLeft, Clock, CheckCircle2, MessageCircle } from 'lucide-react'
import { api } from '@/services/api'
import type { FeedbackItem } from '@/types'
import Badge from '@/components/ui/Badge'
import Btn from '@/components/ui/Btn'
import Card from '@/components/ui/Card'
import EmptyState from '@/components/ui/EmptyState'
import IconChip from '@/components/ui/IconChip'

export default function Feedback() {
    const [feedbacks, setFeedbacks] = useState<FeedbackItem[]>([])
    const [total, setTotal] = useState(0)
    const [page, setPage] = useState(1)
    const [loading, setLoading] = useState(true)
    const [showForm, setShowForm] = useState(false)
    const [selectedFeedback, setSelectedFeedback] = useState<FeedbackItem | null>(null)
    const [subject, setSubject] = useState('')
    const [content, setContent] = useState('')
    const [submitting, setSubmitting] = useState(false)
    const [unread, setUnread] = useState(0)
    const pageSize = 10

    const [loadError, setLoadError] = useState<string | null>(null)

    const loadFeedbacks = async (p = page) => {
        setLoading(true)
        setLoadError(null)
        try {
            const res = await api.listFeedbacks(p, pageSize)
            setFeedbacks(res.feedbacks)
            setTotal(res.total)
        } catch (e) {
            console.error('Failed to load feedbacks', e)
            setLoadError(e instanceof Error ? e.message : '留言列表加载失败，请稍后重试')
        } finally {
            setLoading(false)
        }
    }

    useEffect(() => { loadFeedbacks(page) }, [page])

    useEffect(() => {
        api.getFeedbackUnreadCount()
            .then(res => setUnread(res.unread_count ?? 0))
            .catch(() => setUnread(0))
    }, [])

    const [error, setError] = useState('')

    const handleSubmit = async () => {
        if (!subject.trim() || !content.trim()) return
        setSubmitting(true)
        setError('')
        try {
            await api.createFeedback(subject.trim(), content.trim())
            setSubject('')
            setContent('')
            setShowForm(false)
            setPage(1)
            await loadFeedbacks(1)
        } catch (e) {
            setError(e instanceof Error ? e.message : '提交失败，请稍后重试')
        } finally {
            setSubmitting(false)
        }
    }

    const openDetail = async (fb: FeedbackItem) => {
        setSelectedFeedback(fb)
        if (fb.admin_reply && !fb.is_read) {
            try {
                await api.markFeedbackRead(fb.id)
                setFeedbacks(prev => prev.map(f => f.id === fb.id ? { ...f, is_read: true } : f))
            } catch { /* ignore */ }
        }
    }

    const totalPages = Math.ceil(total / pageSize)

    const formatTime = (iso?: string) => {
        if (!iso) return ''
        const d = new Date(iso)
        return d.toLocaleString('zh-CN', { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit' })
    }

    // Detail view
    if (selectedFeedback) {
        const fb = selectedFeedback
        return (
            <div>
                <button
                    type="button"
                    onClick={() => setSelectedFeedback(null)}
                    className="tag row mb-4"
                >
                    <ChevronLeft />
                    返回列表
                </button>

                <Card
                    title={`留言详情 · ${fb.subject}`}
                    icon={<IconChip tone="cyan"><MessageCircle /></IconChip>}
                    actions={
                        <Btn variant="secondary" size="sm" onClick={() => setSelectedFeedback(null)}>
                            ← 返回列表
                        </Btn>
                    }
                >
                    <p className="tiny muted mono" style={{ margin: 0 }}>{formatTime(fb.created_at)}</p>

                    <div className="panel-row mt-12" style={{ display: 'block' }}>
                        <p className="small" style={{ margin: 0, whiteSpace: 'pre-wrap' }}>{fb.content}</p>
                    </div>

                    {fb.admin_reply ? (
                        <div className="panel-row" style={{ display: 'block', borderLeft: '3px solid var(--blue-500)' }}>
                            <div className="row">
                                <span className="small strong" style={{ color: 'var(--blue-400)' }}>
                                    <CheckCircle2 size={12} />
                                    管理员回复
                                </span>
                                <span className="tiny muted mono" style={{ marginLeft: 'auto' }}>
                                    {formatTime(fb.replied_at ?? undefined)}
                                </span>
                            </div>
                            <p className="small" style={{ margin: '6px 0 0', whiteSpace: 'pre-wrap' }}>{fb.admin_reply}</p>
                        </div>
                    ) : (
                        <div className="panel-row" style={{ display: 'block' }}>
                            <div className="row">
                                <span className="small muted">
                                    <Clock size={12} />
                                    等待回复中…
                                </span>
                                <span className="tiny muted" style={{ marginLeft: 'auto' }}>
                                    通常在 1 个工作日内回复，并发送邮件通知
                                </span>
                            </div>
                        </div>
                    )}
                </Card>
            </div>
        )
    }

    return (
        <div>
            <div className="page-head">
                <div className="page-head-row">
                    <div>
                        <h1>反馈留言</h1>
                        <p>提交建议或问题，我们会尽快回复并通过邮件通知您</p>
                    </div>
                    <div className="row">
                        <Badge tone="slate">共 {total} 条</Badge>
                        <Badge tone="blue">待回复 {unread}</Badge>
                        <Btn variant="primary" size="sm" onClick={() => setShowForm(!showForm)}>
                            <MessageSquarePlus />
                            新建留言
                        </Btn>
                    </div>
                </div>
            </div>

            {/* New feedback form */}
            {showForm && (
                <Card
                    className="mt-16"
                    title="新建留言"
                    icon={<IconChip tone="blue"><Send /></IconChip>}
                    hint="主题最多 200 字，内容最多 5000 字"
                >
                    <input
                        type="text"
                        placeholder="主题"
                        value={subject}
                        onChange={e => setSubject(e.target.value)}
                        maxLength={200}
                        className="input"
                    />
                    <textarea
                        placeholder="请详细描述您的建议或遇到的问题..."
                        value={content}
                        onChange={e => setContent(e.target.value)}
                        maxLength={5000}
                        rows={5}
                        className="textarea mt-12"
                    />
                    {error && (
                        <p className="tiny" style={{ margin: '8px 0 0', color: 'var(--rose-400)' }}>{error}</p>
                    )}
                    <div className="row mt-12" style={{ justifyContent: 'flex-end' }}>
                        <Btn
                            variant="secondary"
                            size="sm"
                            onClick={() => { setShowForm(false); setSubject(''); setContent('') }}
                        >
                            取消
                        </Btn>
                        <Btn
                            variant="primary"
                            size="sm"
                            onClick={handleSubmit}
                            disabled={submitting || !subject.trim() || !content.trim()}
                        >
                            {submitting ? <Loader2 size={14} className="animate-spin" /> : <Send size={14} />}
                            提交
                        </Btn>
                    </div>
                </Card>
            )}

            <div className="card-head mt-16">
                <h2 className="card-title">
                    <IconChip tone="violet"><MessageCircle /></IconChip>
                    我的留言
                </h2>
                <span className="tiny muted">点击任意一条查看回复详情</span>
            </div>

            {/* Feedback list */}
            <div className="stack mt-12">
                {loading ? (
                    <Card>
                        <EmptyState
                            state="loading"
                            title="加载留言中…"
                            description="正在获取你的留言与管理员回复。"
                        />
                    </Card>
                ) : loadError ? (
                    <Card>
                        <EmptyState
                            state="error"
                            title="留言列表加载失败"
                            description={loadError}
                            actionLabel="重试"
                            onAction={() => { void loadFeedbacks(page) }}
                        />
                    </Card>
                ) : feedbacks.length === 0 ? (
                    <Card>
                        <EmptyState
                            state="empty"
                            title="暂无留言"
                            description="点击上方「新建留言」提交第一条建议或问题，回复后会通过邮件通知你。"
                            actionLabel="新建留言"
                            onAction={() => setShowForm(true)}
                        />
                    </Card>
                ) : (
                    feedbacks.map(fb => (
                        <button
                            key={fb.id}
                            type="button"
                            onClick={() => openDetail(fb)}
                            className="card card-hover text-left w-full"
                        >
                            <div className="row-between">
                                <div style={{ minWidth: 0 }}>
                                    <div className="small strong">
                                        {fb.subject}
                                        {fb.admin_reply && !fb.is_read && (
                                            <Badge tone="blue" style={{ marginLeft: 8 }}>新回复</Badge>
                                        )}
                                    </div>
                                    <div className="tiny muted mt-8 line-clamp-1">{fb.content}</div>
                                </div>
                                <div className="row" style={{ gap: 10, flex: '0 0 auto' }}>
                                    <span className="tiny muted mono">{formatTime(fb.created_at)}</span>
                                    {fb.admin_reply ? (
                                        <span className="tiny" style={{ color: 'var(--emerald-500)' }}>
                                            <CheckCircle2 size={12} />
                                            已回复
                                        </span>
                                    ) : (
                                        <span className="tiny muted">
                                            <Clock size={12} />
                                            待回复
                                        </span>
                                    )}
                                </div>
                            </div>
                        </button>
                    ))
                )}
            </div>

            {/* Pagination */}
            {totalPages > 1 && (
                <div className="row-between mt-16">
                    <span className="tiny muted">
                        第 {page} / {totalPages} 页，共 {total} 条
                    </span>
                    <div className="row">
                        <Btn
                            variant="secondary"
                            size="sm"
                            onClick={() => setPage(p => Math.max(1, p - 1))}
                            disabled={page <= 1}
                        >
                            上一页
                        </Btn>
                        <Btn
                            variant="secondary"
                            size="sm"
                            onClick={() => setPage(p => Math.min(totalPages, p + 1))}
                            disabled={page >= totalPages}
                        >
                            下一页
                        </Btn>
                    </div>
                </div>
            )}
        </div>
    )
}
