import { createHash } from 'node:crypto'
import { readFileSync } from 'node:fs'

import { describe, expect, it } from 'vitest'
import { renderToStaticMarkup } from 'react-dom/server'

import AdminQr from '@/pages/admin/AdminQr'

const ISSUER = '个人投研系统'
const ACCOUNT = 'admin@example.com'
const SECRET = 'JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP'

/** 与后端 admin/security/totp.py 的 provisioning_uri 同一格式 */
function otpauthUri(account: string, issuer: string): string {
    const label = encodeURIComponent(`${issuer}:${account}`)
    const query = new URLSearchParams({
        secret: SECRET,
        issuer,
        algorithm: 'SHA1',
        digits: '6',
        period: '30',
    })
    return `otpauth://totp/${label}?${query.toString()}`
}

const URI = otpauthUri(ACCOUNT, ISSUER)
const QR_SOURCE = readFileSync(new URL('../../../src/pages/admin/AdminQr.tsx', import.meta.url), 'utf8')
const ONBOARDING_SOURCE = readFileSync(new URL('../../../src/pages/admin/Onboarding.tsx', import.meta.url), 'utf8')
const ADMIN_API_SOURCE = readFileSync(new URL('../../../src/services/adminApi.ts', import.meta.url), 'utf8')

type Matrix = boolean[][]

/** 把渲染出的 SVG 还原成模块矩阵：路径按 M x y h 宽 v1 H x z 一条一条填 */
function matrixOf(html: string): Matrix {
    const size = Number(html.match(/viewBox="0 0 (\d+) \d+"/)?.[1] || 0)
    if (!size) throw new Error(`渲染结果里没有 svg viewBox：${html.slice(0, 120)}`)
    const grid: Matrix = Array.from({ length: size }, () => Array.from({ length: size }, () => false))
    for (const [, attrs] of html.matchAll(/<path\b([^>]*)>/g)) {
        const fill = (attrs.match(/fill="([^"]+)"/)?.[1] || '').toUpperCase()
        if (fill === '#FFFFFF') continue
        const d = attrs.match(/ d="([^"]+)"/)?.[1] || ''
        for (const [, x, y, width] of d.matchAll(/M(\d+)[ ,](\d+)\s*h(\d+)v1H\d+z/g)) {
            for (let step = 0; step < Number(width); step += 1) grid[Number(y)][Number(x) + step] = true
        }
    }
    return grid
}

/** 去掉静默区后的模块区：二维码的静默区在四周，取暗模块的外接矩形 */
function modulesOf(html: string): Matrix {
    const grid = matrixOf(html)
    let minX = grid.length
    let minY = grid.length
    let maxX = -1
    let maxY = -1
    grid.forEach((row, y) =>
        row.forEach((dark, x) => {
            if (!dark) return
            minX = Math.min(minX, x)
            minY = Math.min(minY, y)
            maxX = Math.max(maxX, x)
            maxY = Math.max(maxY, y)
        }),
    )
    return grid.slice(minY, maxY + 1).map(row => row.slice(minX, maxX + 1))
}

function finderPattern(modules: Matrix, left: number, top: number): boolean {
    for (let y = 0; y < 7; y += 1) {
        for (let x = 0; x < 7; x += 1) {
            const ring = x === 0 || y === 0 || x === 6 || y === 6
            const core = x >= 2 && x <= 4 && y >= 2 && y <= 4
            if (modules[top + y][left + x] !== (ring || core)) return false
        }
    }
    return true
}

/** 定时图形：第 7 行 / 第 7 列黑白相间，是扫码器判版本的基准线 */
function hasTimingPattern(modules: Matrix): boolean {
    const size = modules.length
    for (let index = 8; index < size - 8; index += 1) {
        const dark = index % 2 === 0
        if (modules[6][index] !== dark) return false
        if (modules[index][6] !== dark) return false
    }
    return true
}

function fingerprint(modules: Matrix): string {
    return createHash('sha256')
        .update(modules.map(row => row.map(dark => (dark ? '1' : '0')).join('')).join('\n'))
        .digest('hex')
}

function renderQr(uri: string): string {
    return renderToStaticMarkup(<AdminQr uri={uri} />)
}

describe('动态验证器绑定二维码', () => {
    const html = renderQr(URI)
    const modules = modulesOf(html)

    it('④ 渲染出的是真二维码：版本合法、三个定位块、定时图形齐全', () => {
        expect(modules.length).toBe(modules[0].length)
        // 21 + 4k：每个版本比上一版多 4 列
        expect((modules.length - 21) % 4).toBe(0)
        const far = modules.length - 7
        expect(finderPattern(modules, 0, 0)).toBe(true)
        expect(finderPattern(modules, far, 0)).toBe(true)
        expect(finderPattern(modules, 0, far)).toBe(true)
        expect(hasTimingPattern(modules)).toBe(true)
    })

    it('④ 同一个 URI 出同一张图，换 URI 就换图', () => {
        expect(fingerprint(modules)).toBe(fingerprint(modulesOf(renderQr(URI))))
        expect(fingerprint(modules)).not.toBe(fingerprint(modulesOf(renderQr(otpauthUri('other@example.com', ISSUER)))))
        expect(fingerprint(modules)).not.toBe(fingerprint(modulesOf(renderQr(otpauthUri(ACCOUNT, '个人投研平台')))))
    })

    it('④ 编码结果与二维码库的既有输出一致（指纹钉死，退回占位图必然对不上）', () => {
        expect(modules.length).toBe(61)
        expect(fingerprint(modules)).toBe('b5a23af74272a5e0bed4650a6cc9abeafc4f4c82f5382fc75afcb98f4a720d0d')
    })

    it('⑤ 页面把绑定接口签发的 otpauth 链接原样交给二维码，不在前端重拼', () => {
        expect(ADMIN_API_SOURCE).toContain('otpauth_uri: string')
        expect(ONBOARDING_SOURCE).toMatch(/<AdminQr[^>]*uri=\{issue\?\.otpauth_uri[^}]*\}/)
        expect(QR_SOURCE).not.toContain('otpauth://')
    })

    it('⑤ 二维码里不含可被 DOM 读到的完整链接', () => {
        expect(html).not.toContain('otpauth://')
        expect(html).not.toContain(SECRET)
        expect(html).not.toContain('JBSWY3DP')
    })

    it('⑥ 占位矩阵那套代码已删除', () => {
        expect(QR_SOURCE).not.toContain('buildMatrix')
        expect(QR_SOURCE).not.toContain('finderMatrix')
        expect(QR_SOURCE).not.toContain('占位')
        expect(QR_SOURCE).toContain('qrcode.react')
    })

    it('密钥还没到手时不出图，也不出假图', () => {
        const empty = renderQr('')
        expect(empty).not.toContain('<svg')
        expect(empty).toContain('admin-qr')
    })
})
