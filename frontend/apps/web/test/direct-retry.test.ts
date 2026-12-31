import { describe, expect, it } from 'vitest'
import { diffMessageKeys, type MessageTree } from '@24goods/shared'
import { i18n } from '../src/i18n'
import { orderMessages } from '../src/i18n/order'

/** Issue #237: every reason the server may send has a text of its own in both languages; without one
 * the page falls back to "our team is looking at this order" and the buyer waits for nothing. */
const REASONS = ['renewal_unpaid', 'payments_profile', 'payment_method', 'session', 'account', 'not_charged', 'account_flagged', 'review']
type Tree = { [k: string]: string | Tree }
const direct = (m: unknown) => (m as { direct: Tree }).direct

describe('texts of an order the buyer can start again', () => {
  for (const [name, messages] of [
    ['en', orderMessages.en],
    ['zh-CN', orderMessages['zh-CN']],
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
  it('has the same keys in both languages and joins the texts that are already there', () => {
    const tree = (m: unknown) => m as MessageTree
    expect(diffMessageKeys(tree(orderMessages.en), tree(orderMessages['zh-CN']))).toEqual({ missing: [], extra: [] })
    for (const l of ['en', 'zh-CN'] as const) {
      expect(i18n.global.te('direct.retry.button', l)).toBe(true)
      expect(i18n.global.te('direct.title', l)).toBe(true) // the merge keeps the other texts
    }
  })
})
