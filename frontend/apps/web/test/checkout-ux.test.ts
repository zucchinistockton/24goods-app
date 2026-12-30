/**
 * Checkout experience, owner 2026-12-18 (issue #191 §UX):
 *
 * 1. the buyer chooses between Alipay and USDT only, and the blockchain network appears after USDT;
 * 2. a checkout step that takes seconds says so, and tells the buyer not to order again.
 */
import { describe, expect, it, vi } from 'vitest'
import { effectScope, nextTick, ref } from 'vue'
import { DEFAULT_PAY_CHANNEL, groupPayChannels, isCryptoChannel } from '@24goods/shared'
import { APPEAR_AFTER_MS, SLOW_AFTER_MS, useWaitHint } from '../src/lib/waitHint'

const ch = (id: string) => ({ id })
/** every BEpusdt network a shop can switch on, plus Alipay: the list the buyer used to scroll */
const EVERYTHING = [
  'zpay_alipay',
  'usdt_xlayer',
  'usdt_polygon',
  'usdt_arbitrum',
  'usdt_bep20',
  'usdt_solana',
  'usdt_ton',
  'usdt_aptos',
  'usdt_plasma',
  'usdt_erc20',
  'usdt_trc20',
  'usdc_base',
].map(ch)

describe('payment method grouping', () => {
  it('collapses every crypto network into one choice next to Alipay', () => {
    const g = groupPayChannels(EVERYTHING)
    expect(g.direct.map((c) => c.id)).toEqual([DEFAULT_PAY_CHANNEL])
    expect(g.crypto).toHaveLength(11)
    expect(g.topLevel).toBe(2) // Alipay or USDT: that is the whole first decision
    expect(g.cryptoLabel).toBe('USDT / USDC')
  })

  it('names the group after the coins the shop actually takes', () => {
    expect(groupPayChannels([ch('zpay_alipay'), ch('usdt_trc20')]).cryptoLabel).toBe('USDT')
    expect(groupPayChannels([ch('usdc_base')]).cryptoLabel).toBe('USDC')
    expect(groupPayChannels([ch('zpay_alipay')]).cryptoLabel).toBe('')
  })

  it('keeps the server order, so the first crypto channel is the cheap network', () => {
    // the server lists cheap networks first (channels.py NETWORKS); picking the group picks [0]
    const g = groupPayChannels([ch('zpay_alipay'), ch('usdt_xlayer'), ch('usdt_trc20')])
    expect(g.crypto[0]?.id).toBe('usdt_xlayer')
  })

  it('offers nothing to choose when there is only one way to pay', () => {
    expect(groupPayChannels([ch('zpay_alipay')]).topLevel).toBe(1)
    expect(groupPayChannels([]).topLevel).toBe(0)
    expect(groupPayChannels(null).crypto).toEqual([])
  })

  it('counts USDC as crypto (it is BEpusdt too, not a card)', () => {
    expect(isCryptoChannel('usdc_base')).toBe(true)
    expect(isCryptoChannel('zpay_alipay')).toBe(false)
    expect(groupPayChannels([ch('usdc_base'), ch('zpay_alipay')]).direct.map((c) => c.id)).toEqual([
      DEFAULT_PAY_CHANNEL,
    ])
  })
})

describe('waiting feedback', () => {
  const run = (fn: () => void) => {
    const scope = effectScope()
    scope.run(fn)
    return scope
  }

  it('a step that answers at once never shows a card', async () => {
    vi.useFakeTimers()
    const busy = ref(true)
    let visible = ref(false)
    const scope = run(() => void (visible = useWaitHint(busy, APPEAR_AFTER_MS)))
    vi.advanceTimersByTime(APPEAR_AFTER_MS - 100)
    busy.value = false
    await nextTick()
    vi.advanceTimersByTime(5000)
    expect(visible.value).toBe(false)
    scope.stop()
    vi.useRealTimers()
  })

  it('a 16 s order create shows the card, then the keep-waiting line', async () => {
    vi.useFakeTimers()
    const busy = ref(false)
    let visible = ref(false)
    let slow = ref(false)
    const scope = run(() => {
      visible = useWaitHint(busy, APPEAR_AFTER_MS)
      slow = useWaitHint(busy)
    })
    busy.value = true
    await nextTick()
    vi.advanceTimersByTime(APPEAR_AFTER_MS)
    expect(visible.value).toBe(true)
    expect(slow.value).toBe(false) // not yet: the extra line is for a genuinely long wait
    vi.advanceTimersByTime(SLOW_AFTER_MS - APPEAR_AFTER_MS)
    expect(slow.value).toBe(true)
    // 16.3 s, as measured in production, and then it finishes
    vi.advanceTimersByTime(11_000)
    busy.value = false
    await nextTick()
    expect(visible.value).toBe(false)
    expect(slow.value).toBe(false)
    scope.stop()
    vi.useRealTimers()
  })

  it('a retry starts the clock again', async () => {
    vi.useFakeTimers()
    const busy = ref(true)
    let slow = ref(false)
    const scope = run(() => void (slow = useWaitHint(busy)))
    vi.advanceTimersByTime(SLOW_AFTER_MS)
    expect(slow.value).toBe(true)
    busy.value = false
    await nextTick()
    busy.value = true
    await nextTick()
    expect(slow.value).toBe(false)
    vi.advanceTimersByTime(SLOW_AFTER_MS - 1)
    expect(slow.value).toBe(false)
    vi.advanceTimersByTime(1)
    expect(slow.value).toBe(true)
    scope.stop()
    vi.useRealTimers()
  })

  it('stops its timer with the component', async () => {
    vi.useFakeTimers()
    const busy = ref(true)
    let slow = ref(false)
    const scope = run(() => void (slow = useWaitHint(busy)))
    scope.stop()
    vi.advanceTimersByTime(SLOW_AFTER_MS * 2)
    expect(slow.value).toBe(false)
    vi.useRealTimers()
  })
})
