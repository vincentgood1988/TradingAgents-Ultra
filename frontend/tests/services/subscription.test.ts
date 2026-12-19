import { describe, expect, it } from 'vitest'

import { capabilityOfPath, expiresText, isCapabilityLocked } from '@/services/subscription'
import { makeSubscriptionState as state } from '@/services/subscriptionFixture'

describe('订阅能力映射', () => {
    it('maps every user page to a capability', () => {
        expect(capabilityOfPath('/')).toBe('dashboard')
        expect(capabilityOfPath('/picker')).toBe('picker')
        expect(capabilityOfPath('/news-flow')).toBe('news-flow')
        expect(capabilityOfPath('/subscription')).toBe('subscription')
    })

    it('prefers the longest page prefix', () => {
        expect(capabilityOfPath('/wallet')).toBe('wallet')
        expect(capabilityOfPath('/wallet/realname')).toBe('realname')
        expect(capabilityOfPath('/wallet/realname/')).toBe('realname')
    })

    it('ignores trailing slashes and unknown paths', () => {
        expect(capabilityOfPath('/picker/')).toBe('picker')
        expect(capabilityOfPath('/unknown-page')).toBeNull()
    })

    it('locks only the capabilities on the disabled list', () => {
        expect(isCapabilityLocked(state(true), 'picker')).toBe(true)
        expect(isCapabilityLocked(state(true), 'wallet')).toBe(false)
        expect(isCapabilityLocked(state(true), 'subscription')).toBe(false)
        expect(isCapabilityLocked(state(false), 'picker')).toBe(false)
        expect(isCapabilityLocked(null, 'picker')).toBe(false)
    })

    it('renders the expiry in Beijing time', () => {
        expect(expiresText(state(true))).toContain('2026')
        expect(expiresText(state(true))).toContain('北京时间')
        expect(expiresText(null)).toBe('—')
    })
})