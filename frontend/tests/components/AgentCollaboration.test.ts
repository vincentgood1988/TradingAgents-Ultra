import { describe, expect, it } from 'vitest'

import { GROUP_LABELS, NODE_HEIGHT, NODE_POSITIONS, NODE_WIDTH } from '@/components/AgentCollaboration'

// 组框内边距的验收值：组框上沿到组内节点上沿、组内节点下沿到组框下沿，都是 36。
const EXPECTED_PADDING = 36

interface GroupBox {
    label: string
    top: number
    left: number
    width: number
    height: number
}

function groupBox(id: string): GroupBox {
    const def = GROUP_LABELS.find(g => g.id === id)
    if (!def) throw new Error(`分组定义缺失：${id}`)
    return { label: def.label, top: def.position.y, left: def.position.x, width: def.width, height: def.height }
}

// 归属只看水平范围：节点整体落在组框左右沿之间就算组内，纵向不参与判定，
// 这样组框高度与内边距的关系才是被独立测出来的东西。
function membersOf(id: string): string[] {
    const box = groupBox(id)
    return Object.keys(NODE_POSITIONS).filter(name => {
        const { x } = NODE_POSITIONS[name]
        return x >= box.left && x + NODE_WIDTH <= box.left + box.width
    })
}

function paddingOf(id: string) {
    const box = groupBox(id)
    const members = membersOf(id)
    const ys = members.map(name => NODE_POSITIONS[name].y)
    return {
        label: box.label,
        members,
        top: Math.min(...ys) - box.top,
        bottom: box.top + box.height - (Math.max(...ys) + NODE_HEIGHT),
    }
}

const SOURCE_MEMBERS = [
    'Market Analyst', 'Social Analyst', 'News Analyst', 'Fundamentals Analyst',
    'Macro Analyst', 'Smart Money Analyst', 'Volume Price Analyst',
]

describe('Agent 协作图分组框内边距', () => {
    it('技术分析组上下内边距都是 36', () => {
        const group = paddingOf('group-sources')
        expect(group.label).toBe('技术分析')
        expect(group.members).toEqual(SOURCE_MEMBERS)
        expect(group.top).toBe(EXPECTED_PADDING)
        expect(group.bottom).toBe(EXPECTED_PADDING)
    })

    it('研究团队上下内边距都是 36', () => {
        const group = paddingOf('group-research')
        expect(group.label).toBe('研究团队')
        expect(group.members).toEqual(['Bull Researcher', 'Research Manager', 'Bear Researcher'])
        expect(group.top).toBe(EXPECTED_PADDING)
        expect(group.bottom).toBe(EXPECTED_PADDING)
    })

    it('风控团队上下内边距都是 36', () => {
        const group = paddingOf('group-risk')
        expect(group.label).toBe('风控团队')
        expect(group.members).toEqual(['Aggressive Analyst', 'Neutral Analyst', 'Conservative Analyst'])
        expect(group.top).toBe(EXPECTED_PADDING)
        expect(group.bottom).toBe(EXPECTED_PADDING)
    })

    it('三组之外的节点不落进任何组框', () => {
        const grouped = new Set([
            ...membersOf('group-sources'),
            ...membersOf('group-research'),
            ...membersOf('group-risk'),
        ])
        expect([...grouped].sort()).toEqual(Object.keys(NODE_POSITIONS).filter(n => !['Trader', 'Portfolio Manager'].includes(n)).sort())
    })

    it('节点坐标与节点尺寸保持原值', () => {
        expect(NODE_POSITIONS).toEqual({
            'Market Analyst': { x: 0, y: 0 },
            'Social Analyst': { x: 0, y: 105 },
            'News Analyst': { x: 0, y: 210 },
            'Fundamentals Analyst': { x: 0, y: 315 },
            'Macro Analyst': { x: 0, y: 420 },
            'Smart Money Analyst': { x: 0, y: 525 },
            'Volume Price Analyst': { x: 0, y: 630 },
            'Bull Researcher': { x: 470, y: 80 },
            'Research Manager': { x: 630, y: 240 },
            'Bear Researcher': { x: 470, y: 400 },
            'Trader': { x: 890, y: 240 },
            'Aggressive Analyst': { x: 1180, y: 80 },
            'Neutral Analyst': { x: 1180, y: 240 },
            'Conservative Analyst': { x: 1180, y: 400 },
            'Portfolio Manager': { x: 1470, y: 240 },
        })
        expect(NODE_HEIGHT).toBe(88)
        expect(NODE_WIDTH).toBe(156)
    })

    it('组框宽度与 x 坐标保持原值', () => {
        expect(GROUP_LABELS.map(g => [g.id, g.position.x, g.width])).toEqual([
            ['group-sources', -16, 248],
            ['group-research', 454, 410],
            ['group-risk', 1164, 248],
        ])
    })
})
