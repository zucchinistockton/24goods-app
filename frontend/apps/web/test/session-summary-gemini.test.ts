import { describe, expect, it } from 'vitest'
import { summariseSession } from '../src/lib/sessionSummary'

/**
 * R2: the exporter we publish emits `{"authuser", "cookies", "email", "exported_at"}`. The old
 * branch order keyed the login form on `email`, so every such export was flagged `missing_token`
 * and its cookie rows were never read — following our own instructions produced a paste we
 * refused. The login form is identified by `password`, which is what the server already does
 * (`backend/app/suppliers/direct_credential.py::_gemini_json`).
 *
 * All values here are synthetic.
 */

const cookie = (name: string) => ({
  domain: '.google.com',
  name,
  path: '/',
  secure: true,
  value: `synthetic-${name}-value`,
})

/** the real export's shape: an `email` label, no `password`, and the rows under `cookies` */
const realExport = (names: string[]) =>
  JSON.stringify({
    authuser: 0,
    cookies: names.map(cookie),
    email: 'buyer@example.com',
    exported_at: '2026-12-17T00:00:00Z',
  })

describe('summariseSession(gemini) — cookie export vs login form', () => {
  it('accepts the published exporter shape: email present, no password, cookies carry a Google session', () => {
    const out = summariseSession(realExport(['__Secure-1PSID', 'SAPISID', 'SID']), 'gemini')
    expect(out.problem).toBeNull()
  })

  it('does not mistake an email label for a login form (the R2 regression)', () => {
    const out = summariseSession(realExport(['__Secure-1PSID']), 'gemini')
    expect(out.problem).not.toBe('missing_token')
  })

  it('still flags a cookie export that holds no Google session cookie', () => {
    const out = summariseSession(realExport(['NID', 'CONSENT']), 'gemini')
    expect(out.problem).toBe('missing_google_cookie')
  })

  it('treats an object as a login form only when password is present', () => {
    const ok = summariseSession(
      JSON.stringify({ email: 'buyer@example.com', password: 'synthetic-password' }),
      'gemini',
    )
    expect(ok.problem).toBeNull()
    expect(ok.account).toBe('b***@example.com')

    const noPassword = summariseSession(JSON.stringify({ email: 'buyer@example.com' }), 'gemini')
    expect(noPassword.problem).toBe('incomplete') // no password AND no cookie rows

    const blankPassword = summariseSession(
      JSON.stringify({ email: 'buyer@example.com', password: '' }),
      'gemini',
    )
    expect(blankPassword.problem).toBe('missing_token')
  })

  it('accepts a bare cookie array', () => {
    const out = summariseSession(JSON.stringify([cookie('__Secure-3PSID')]), 'gemini')
    expect(out.problem).toBeNull()
  })

  it('refuses an empty or unreadable export rather than calling it complete', () => {
    expect(summariseSession(JSON.stringify({ cookies: [] }), 'gemini').problem).toBe('incomplete')
    expect(summariseSession(JSON.stringify([]), 'gemini').problem).toBe('incomplete')
    expect(summariseSession('{"cookies": [{"value": "no name"}]}', 'gemini').problem).toBe('incomplete')
    expect(summariseSession('{"cookies": [', 'gemini').problem).toBe('incomplete')
  })

  it('refuses more rows than the server will accept, so the buyer is not told it is fine', () => {
    const tooMany = JSON.stringify({ cookies: Array.from({ length: 2001 }, () => cookie('SID')) })
    expect(summariseSession(tooMany, 'gemini').problem).toBe('incomplete')
  })

  it('keeps the non-JSON Gemini forms working', () => {
    expect(summariseSession('buyer@example.com----synthetic-password', 'gemini').account).toBe(
      'b***@example.com',
    )
    expect(summariseSession('__Secure-1PSID=synthetic; SAPISID=synthetic', 'gemini').problem).toBeNull()
    expect(summariseSession('nothing useful here', 'gemini').problem).toBe('missing_google_cookie')
  })
})
