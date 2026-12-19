import { afterEach, describe, expect, it, vi } from 'vitest'
import { renderToStaticMarkup } from 'react-dom/server'

import { createRenderHarness, withHarnessHooks } from '../test/renderHarness'

/**
 * 弹窗挂到 body 的判据：真 React 里 portal 的父节点就是 createPortal 的第二个参数。
 * 前端测试环境没有 jsdom，这里换成「看组件交给 React 的东西」：
 * 打开时返回值必须是 portal、容器就是 document.body 本身；关掉时退回原地渲染，不碰 body。
 */

const RENDER = createRenderHarness()

vi.mock('react', async (importOriginal) => ({
    ...withHarnessHooks(await importOriginal<typeof import('react')>(), RENDER),
}))

const { default: Modal } = await import('@/components/ui/Modal')
const { activeOverlayKind } = await import('@/components/ui/overlayCoordinator')

// createPortal 只认「看起来像 DOM 元素」的容器（nodeType=1）。这里给 body 桩补上这两个字段，
// 让真 createPortal 自己校验通过——拿到的 containerInfo 就是它实际拿去挂载的那个节点。
type BodyStub = { nodeType: number; nodeName: string; appendChild: ReturnType<typeof vi.fn> }

function stubDocumentBody(): BodyStub {
    const body: BodyStub = { nodeType: 1, nodeName: 'BODY', appendChild: vi.fn() }
    vi.stubGlobal('document', { body })
    return body
}

type PortalNode = { $$typeof: symbol; children: El; containerInfo: unknown }
type El = { type: unknown; props: Record<string, any> }

const isPortal = (node: unknown): node is PortalNode =>
    typeof node === 'object' && node !== null && (node as { $$typeof?: symbol }).$$typeof === Symbol.for('react.portal')

const asEl = (node: unknown): El => node as El

afterEach(() => {
    RENDER.reset()
    vi.unstubAllGlobals()
})

describe('Modal 挂载到 body：脱离祖先层叠上下文与 overflow 裁剪', () => {
    it('① 打开时整块 .modal-mask 交给 body 当容器，父节点就是 body，不另起中间层', () => {
        const body = stubDocumentBody()
        const node = Modal({ open: true, title: '清空对话', children: <p>确定要清空对话和分析结果吗？</p> })

        expect(isPortal(node), '打开时必须走 portal').toBe(true)
        const portal = node as PortalNode
        // createPortal(children, document.body)：portal 的父节点就是 body，
        // 不再挂在 .analysis-left 这类 sticky 容器里，z-index 也就不再被那层层叠上下文关住。
        expect(portal.containerInfo).toBe(body)
        expect(asEl(portal.children).props.className).toBe('modal-mask show')
        expect(asEl(portal.children).props['aria-modal']).toBe(true)
        // 容器直接用 body，不往 body 里 append 一个壳；所以关掉时也没有空 div 可残留。
        expect(body.appendChild).not.toHaveBeenCalled()
    })

    it('⑤ 关闭后 body 里没有弹窗：关掉态的返回值不是 portal，body 一个节点都没收到', () => {
        const body = stubDocumentBody()
        const closed = Modal({ open: false, title: '清空对话' })

        expect(isPortal(closed), '关掉态不该再往 body 挂东西').toBe(false)
        expect(asEl(closed).type).toBe('div')
        expect(asEl(closed).props.className).toBe('modal-mask')
        expect(body.appendChild).not.toHaveBeenCalled()

        // 开 → 关走一遍：关掉后组件回到原地渲染，先前那个 portal 由 React 从 body 摘掉；
        // 因为没有额外的包裹节点，body 下不会留下 .modal-mask 空壳。
        RENDER.mount(() => Modal({ open: true, title: '清空对话' }))
        RENDER.round()
        expect(isPortal(RENDER.tree()), '打开一轮后是 portal').toBe(true)

        RENDER.mount(() => Modal({ open: false, title: '清空对话' }))
        RENDER.round()
        expect(isPortal(RENDER.tree()), '关掉一轮后不再是 portal').toBe(false)
        expect(body.appendChild).not.toHaveBeenCalled()
    })

    it('② 没有 document（node 里跑的服务端渲染）时按原方式渲染，不抛错', () => {
        vi.unstubAllGlobals()
        const node = Modal({ open: true, title: '清空对话', children: <p>正文</p> })

        expect(isPortal(node)).toBe(false)
        expect(asEl(node).type).toBe('div')
        const html = renderToStaticMarkup(node as never)
        expect(html).toContain('modal-mask show')
        expect(html).toContain('清空对话')
        expect(html).toContain('正文')
    })

    it('③ 遮罩、右上角关闭与页脚确定仍接原回调；点弹窗内部不让事件冒到遮罩', () => {
        stubDocumentBody()
        const onClose = vi.fn()
        const onConfirm = vi.fn()
        const node = Modal({
            open: true,
            title: '清空对话',
            onClose,
            footer: (
                <button type="button" onClick={onConfirm}>
                    确定
                </button>
            ),
            children: <p>正文</p>,
        }) as PortalNode

        const mask = asEl(node.children)
        const dialog = asEl(mask.props.children)

        mask.props.onClick()
        expect(onClose).toHaveBeenCalledTimes(1)

        const stopPropagation = vi.fn()
        dialog.props.onClick({ stopPropagation })
        expect(stopPropagation).toHaveBeenCalledTimes(1)
        expect(onClose).toHaveBeenCalledTimes(1)

        const parts = dialog.props.children as unknown[]
        const head = asEl(parts[0])
        const closeButton = asEl(head.props.children[1])
        expect(closeButton.props['aria-label']).toBe('关闭')
        closeButton.props.onClick()
        expect(onClose).toHaveBeenCalledTimes(2)

        const foot = asEl(parts[2])
        const confirm = asEl(foot.props.children)
        expect(confirm.props.children).toBe('确定')
        confirm.props.onClick()
        expect(onConfirm).toHaveBeenCalledTimes(1)
    })

    it('④ 遮罩协调不受影响：打开即登记 modal，关掉即把位子还回去', () => {
        stubDocumentBody()
        const onClose = vi.fn()

        RENDER.mount(() => Modal({ open: true, title: '清空对话', onClose }))
        RENDER.round()
        expect(activeOverlayKind()).toBe('modal')

        RENDER.mount(() => Modal({ open: false, title: '清空对话', onClose }))
        RENDER.round()
        expect(activeOverlayKind()).toBeNull()
    })
})
