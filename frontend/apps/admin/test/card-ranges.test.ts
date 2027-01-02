import { describe, expect, it } from 'vitest'
import { parseRates, rangeState, ratesText, type CardRange } from '../src/api-procurement'

const row = (over: Partial<CardRange> = {}): CardRange => ({
  range: '532604', offered: true, network: 'MasterCard', blocked: false, listed: true, listed_for: [], products: [], ...over,
})
const known = (over = {}) => ({
  product: 'gpt', ok: 79, bad: 2, account: 0, rate: 95, chance: 97, good: true, last_code: null, waits_until: null, ...over,
})
const WAITS = { waits_until: '2027-01-08T04:25:49+00:00' }

describe('what the shop does with a card range (ADR-098, ADR-099)', () => {
  it('uses good ranges first and keeps the others in reserve', () => {
    expect(rangeState(row({ products: [known()] }))).toBe('first')
    expect(rangeState(row({ products: [known({ good: false, rate: 85 })] }))).toBe('reserve')
    expect(rangeState(row())).toBe('reserve')
    expect(rangeState(row({ offered: false, products: [known()] }))).toBe('absent')
  })
  it('puts a blocked range before everything else, and a waiting one before the reserve', () => {
    expect(rangeState(row({ products: [known()], blocked: true, offered: false }))).toBe('blocked')
    expect(rangeState(row({ products: [known(WAITS)] }))).toBe('waits')
    expect(rangeState(row({ products: [known(WAITS), known({ product: 'gemini' })] }))).toBe('first')
  })
  it('knows the lists and rates of single products', () => {
    expect(rangeState(row({ listed: false }))).toBe('unlisted')
    expect(rangeState(row({ listed: false, listed_for: ['gemini'] }))).toBe('reserve')
    expect(rangeState(row({ listed: false, products: [known({ good: false, rate: null })] }))).toBe('unlisted')
  })
})

describe('the published rates as text', () => {
  it('reads and writes them, the best first', () => {
    expect(parseRates(' 537882:88, 532604:95%  441370=85 ')).toEqual({ '537882': 88, '532604': 95, '441370': 85 })
    expect(ratesText({ '537882': 88, '532604': 95 })).toBe('532604:95 537882:88')
    expect(parseRates('')).toEqual({})
    expect(ratesText(undefined)).toBe('')
  })
  it('refuses what is not a range with a percentage', () => {
    for (const bad of ['532604', '5326:95', '532604:101', '532604:x', 'gpt:95']) expect(parseRates(bad)).toBeNull()
  })
})
