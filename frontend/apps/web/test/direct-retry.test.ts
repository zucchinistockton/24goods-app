import { describe, expect, it } from 'vitest'
import en from '../src/i18n/en'
import zh from '../src/i18n/zh-CN'

/** Issue #237: every reason the server may send has a text of its own in both languages; without one
 * the page falls back to "our team is looking at this order" and the buyer waits for nothing. */
const REASONS = ['payments_profile', 'payment_method', 'session', 'account', 'not_charged', 'account_flagged', 'review']
type Tree = { [k: string]: string | Tree }
const direct = (m: unknown) => (m as { direct: Tree }).direct

describe('texts of an order the buyer can start again', () => {
  for (const [name, messages] of [
    ['en', en],
    ['zh-CN', zh],
  ] as const) {
    const reasons = (direct(messages).progress as Tree).reason as Tree
    it(`${name}: names every reason`, () => {
      for (const r of REASONS) expect(reasons[r], r).toBeTypeOf('string')
    })
    it(`${name}: never sends a Google buyer to Incognito`, () => {
      for (const r of ['payments_profile', 'payment_method', 'session']) expect(reasons[r]).not.toMatch(/incognito|无痕/i)
    })
    it(`${name}: the steps keep the place of their link`, () => {
      const retry = direct(messages).retry as Tree
      for (const k of ['open', 'cards', 'export']) expect(retry[k], k).toContain('{site}')
    })
  }
})
