import { describe, expect, it } from 'vitest'
import { supplierCodeOk, WEBHOOK_SECRET_RE } from '../src/api-suppliers'

describe('supplier code rule (mirrors the server)', () => {
  it('accepts the adapter name or adapter_suffix for credential adapters', () => {
    expect(supplierCodeOk('zovocard', 'zovocard')).toBe(true)
    expect(supplierCodeOk('zovocard_backup', 'zovocard')).toBe(true)
    expect(supplierCodeOk('acme', 'zovocard')).toBe(false)
    expect(supplierCodeOk('smspool', 'smspool')).toBe(true)
    expect(supplierCodeOk('pool', 'smspool')).toBe(false)
    expect(supplierCodeOk('avanfinity', 'avanfinity')).toBe(true)
    expect(supplierCodeOk('zovocardx', 'zovocard')).toBe(false)
  })
  it('never accepts a _sandbox suffix or a malformed code', () => {
    expect(supplierCodeOk('zovocard_sandbox', 'zovocard')).toBe(false)
    expect(supplierCodeOk('desk_sandbox', 'manual')).toBe(false)
    expect(supplierCodeOk('Desk', 'manual')).toBe(false)
    expect(supplierCodeOk('desk', 'manual')).toBe(true)
  })
})

describe('webhook signing secret', () => {
  it('takes the secret SMSPool shows, not the API key', () => {
    expect(WEBHOOK_SECRET_RE.test(`whsec_${'0a'.repeat(24)}`)).toBe(true)
    expect(WEBHOOK_SECRET_RE.test('a'.repeat(32))).toBe(false)
    expect(WEBHOOK_SECRET_RE.test('whsec_short')).toBe(false)
  })
})
