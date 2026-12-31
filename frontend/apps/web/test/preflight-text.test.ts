import { describe, expect, it } from 'vitest'
import { ApiError } from '@24goods/shared'
import { i18n } from '../src/i18n'
import { isPreflightRefusal, preflightRefusal } from '../src/lib/preflightText'

const t = (key: string, values?: Record<string, unknown>) => (values ? `${key} ${JSON.stringify(values)}` : key)
const say = (code: string, details?: Record<string, unknown>) =>
  preflightRefusal(new ApiError(code, 'm', 422, details), t, 'en', (e) => `fallback:${(e as ApiError).code}`, Date.parse('2027-01-01T00:00:00Z'))

describe('account check refusals (issue #210)', () => {
  it('recognises only account check refusals', () => {
    expect(isPreflightRefusal(new ApiError('preflight_plan_active', 'm', 422))).toBe(true)
    expect(isPreflightRefusal(new ApiError('rate_limited', 'm', 429))).toBe(false)
    expect(isPreflightRefusal(new Error('x'))).toBe(false)
  })
  it('a dead session can be replaced, and pasting the same one again is named', () => {
    expect(say('preflight_session_invalid')).toEqual({ text: 'fallback:preflight_session_invalid', repaste: true })
    expect(say('preflight_session_invalid', { same_session: '1' })).toEqual({ text: 'direct.preflight.sameSession', repaste: true })
  })
  it('names the account, its plan and the date', () => {
    const r = say('preflight_plan_active', { current_plan: 'plus', can_purchase_at: '2027-02-01T00:00:00Z', account: 'b***@example.com' })
    expect(r.repaste).toBe(false)
    expect(r.text).toContain('direct.preflight.buyFrom')
    expect(r.text).toContain('b***@example.com')
    expect(r.text).toContain('"plan":"Plus"')
    expect(say('preflight_plan_active', { current_plan: 'plus' }).text).toContain('direct.preflight.planActive')
  })
  it('never tells the buyer to wait for a date that has passed (issue #243)', () => {
    const r = say('preflight_plan_active', { current_plan: 'plus', can_purchase_at: '2026-12-24T00:00:00Z', account: 'b***@example.com' })
    expect(r.text).toContain('direct.preflight.planActive')
    expect(r.text).not.toContain('2026')
    expect(r.repaste).toBe(true)
  })
  it('an unpaid renewal asks for a fresh session after it is cancelled (issue #243)', () => {
    expect(say('preflight_renewal_unpaid', { current_plan: 'plus' })).toEqual({ text: 'fallback:preflight_renewal_unpaid', repaste: true })
    for (const l of ['en', 'zh-CN'] as const) {
      const errors = (i18n.global.getLocaleMessage(l) as { errors: Record<string, string> }).errors
      expect(errors.preflight_renewal_unpaid).toMatch(/chatgpt\.com.*(Billing|账单)/)
    }
  })
  it('ignores values of the wrong shape', () => {
    expect(say('preflight_plan_active', { current_plan: '<b>', can_purchase_at: 'soon' }).text).toBe('fallback:preflight_plan_active')
  })
})

describe('a Google sign-in the supplier cannot use', () => {
  it('is a refusal with its own advice', () => {
    expect(isPreflightRefusal(new ApiError('preflight_google_unread', 'm', 503))).toBe(true)
    expect(say('preflight_google_unread')).toEqual({ text: 'fallback:preflight_google_unread', repaste: false })
  })
})
