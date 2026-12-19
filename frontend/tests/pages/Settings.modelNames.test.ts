import { readFileSync } from 'node:fs'

import { describe, expect, it } from 'vitest'

import { MODEL_NAMES_MISSING_MESSAGE, modelNamesProblem } from '@/pages/Settings'

describe('保存前的模型名检查：与后端 400 同一句文案', () => {
    it('两个都空（含纯空白）→ 给出那句提示，这一笔不发出去', () => {
        expect(modelNamesProblem('', '')).toBe(MODEL_NAMES_MISSING_MESSAGE)
        expect(modelNamesProblem('   ', '\t')).toBe(MODEL_NAMES_MISSING_MESSAGE)
        expect(MODEL_NAMES_MISSING_MESSAGE).toBe('请先在设置里填写常规模型与推理模型')
    })

    it('只填一个 → 放行：另一个由后端按交叉互补补上', () => {
        expect(modelNamesProblem('gpt-4.1-mini', '')).toBeNull()
        expect(modelNamesProblem('', 'deepseek-reasoner')).toBeNull()
    })

    it('两个都填 → 放行', () => {
        expect(modelNamesProblem('quick-model', 'deep-model')).toBeNull()
    })

    it('页面不再自带出厂模型名：输入框只铺服务端回读值', () => {
        const source = readFileSync(new URL('../../src/pages/Settings.tsx', import.meta.url), 'utf-8')
        expect(source).not.toMatch(/gpt-4o/)
    })
})
