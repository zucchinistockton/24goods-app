import { describe, expect, it } from 'vitest'
import { i18n } from '../src/i18n'
import { orderMessages } from '../src/i18n/order'
import { siteParts } from '../src/lib/siteLinks'

const links = (s: string) => siteParts(s).flatMap((p) => (p.href ? [p.href] : []))

describe('websites named in our own texts', () => {
  it('turns a named website into a link and keeps the text as written', () => {
    const s = 'Open payments.google.com, then play.google.com.'
    expect(links(s)).toEqual(['https://payments.google.com', 'https://play.google.com'])
    expect(siteParts(s).map((p) => p.text).join('')).toBe(s)
    expect(links('请打开 payments.google.com，点击「设置」')).toEqual(['https://payments.google.com'])
  })
  it('links nothing else: other sites, look-alikes, addresses with a path or an e-mail', () => {
    for (const s of ['evil.example', 'notchatgpt.com', 'chatgpt.com.evil.example/x', 'x@chatgpt.community', 'https://chatgpt.com/api', 'chatgpt.com/x', 'my-chatgpt.com']) {
      expect(links(s), s).toEqual([])
    }
  })
  for (const l of ['en', 'zh-CN'] as const) {
    it(`${l}: the steps and refusals a buyer has to act on carry a link`, () => {
      const m = i18n.global.getLocaleMessage(l) as Record<string, Record<string, unknown>>
      const d = m.direct as unknown as Record<string, string> & { preflight: Record<string, string> }
      const errors = m.errors as Record<string, string>
      for (const s of [d.how1gemini, d.how2gemini, d.preflight.sameSession, errors.preflight_google_profile, errors.preflight_session_invalid]) expect(links(s!), s).toHaveLength(1)
    })
    it(`${l}: a plan that could not be applied sends the buyer to support and promises no refund (owner 2026-12-31)`, () => {
      const m = i18n.global.getLocaleMessage(l) as Record<string, Record<string, string>>
      expect(m.order!.reviewHintDirect).toMatch(/support|客服/)
      expect(m.order!.reviewHintDirect).not.toMatch(/refund|退款/i)
      const retry = (orderMessages[l] as { direct: { retry: Record<string, string> } }).direct.retry
      expect(retry.permanent!.length).toBeLessThan(100)
    })
  }
})
