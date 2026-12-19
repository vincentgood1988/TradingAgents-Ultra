/**
 * UserPageHead · 用户端四页共用的页头（标题 + 说明 + 右侧徽标与刷新）
 *
 * 四页（邀请 / 钱包 / 实名 / 订阅）的页头结构完全一致，抽在这里只写一份，
 * 各页只声明自己的标题、说明与徽标 —— 与运营端的 `adminUi.RefreshAction` 同一个思路。
 */
import type { ReactNode } from 'react'
import { Loader2, RefreshCw } from 'lucide-react'

import Btn from '@/components/ui/Btn'

export interface UserPageHeadProps {
    /** 页面主标题，走 .page-head h1 */
    title: string
    /** 一句话说明，走 .page-head p */
    description: string
    /** 页头右侧的状态徽标等 */
    badges?: ReactNode
    /** 刷新回调；不传则不渲染刷新按钮 */
    onRefresh?: () => void
    /** 请求进行中：按钮禁用并换成转圈图标 */
    busy?: boolean
}

export default function UserPageHead({ title, description, badges, onRefresh, busy = false }: UserPageHeadProps) {
    return (
        <div className="page-head">
            <div className="page-head-row">
                <div>
                    <h1>{title}</h1>
                    <p>{description}</p>
                </div>
                <div className="row">
                    {badges}
                    {onRefresh ? (
                        <Btn variant="secondary" size="sm" onClick={onRefresh} disabled={busy}>
                            {busy ? <Loader2 size={14} /> : <RefreshCw size={14} />}
                            刷新
                        </Btn>
                    ) : null}
                </div>
            </div>
        </div>
    )
}
