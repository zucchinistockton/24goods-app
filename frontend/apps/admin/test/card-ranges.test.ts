import { describe, expect, it } from 'vitest'
import { rangeState, type CardRange } from '../src/api-procurement'

const row = (over: Partial<CardRange> = {}): CardRange => ({
  range: '532604', offered: true, network: 'MasterCard', blocked: false, listed: true, listed_for: [], results: [], ...over,
})
const result = (over = {}) => ({ product: 'gpt', ok: 79, bad: 2, proven: true, last_code: null, waits_until: null, ...over })

describe('what the shop does with a card range (ADR-098)', () => {
  it('shows a range that works, one to try and one that is not on offer', () => {
    expect(rangeState(row({ results: [result()] }))).toBe('works')
    expect(rangeState(row())).toBe('ready')
    expect(rangeState(row({ results: [result({ ok: 1, proven: false })] }))).toBe('ready')
    expect(rangeState(row({ offered: false }))).toBe('absent')
  })
  it('puts a blocked range and a waiting one before everything else', () => {
    const waits = [result(), result({ product: 'gemini', proven: false, waits_until: '2027-01-08T04:25:49+00:00' })]
    expect(rangeState(row({ results: waits }))).toBe('waits')
    expect(rangeState(row({ results: waits, blocked: true, offered: false }))).toBe('blocked')
  })
  it('knows the lists of single products', () => {
    expect(rangeState(row({ listed: false }))).toBe('unlisted')
    expect(rangeState(row({ listed: false, listed_for: ['gemini'] }))).toBe('ready')
  })
})
