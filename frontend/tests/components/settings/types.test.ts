import { describe, expect, it } from 'vitest'

import { isPending, PENDING_LABEL } from '@/components/settings/types'

describe('isPending', () => {
    it('treats a missing pending field as not pending', () => {
        expect(isPending({})).toBe(false)
    })

    it('treats an explicit false as not pending', () => {
        expect(isPending({ pending: false })).toBe(false)
    })

    it('treats an explicit true as pending', () => {
        expect(isPending({ pending: true })).toBe(true)
    })
})

describe('PENDING_LABEL', () => {
    it('keeps the fixed copy the operator console shows', () => {
        expect(PENDING_LABEL).toBe('暂未生效')
    })
})
