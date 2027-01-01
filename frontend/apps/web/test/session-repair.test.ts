import { describe, expect, it } from 'vitest'
import { summariseSession } from '../src/lib/sessionSummary'
import { isWholeJwt } from '../src/lib/sessionRepair'

// synthetic data only: no real session may ever enter the repository
const b64url = (o: object) => btoa(JSON.stringify(o)).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '')
const NOW = Date.parse('2027-01-01T06:00:00Z')
const ACCESS = `${b64url({ alg: 'none', typ: 'JWT' })}.${b64url({ exp: NOW / 1000 + 864000, pad: 'x'.repeat(90) })}.sig-nature_1`
const SIGNIN = `eyJh.${'aB3_-'.repeat(30)}.end`
const clean = {
  user: { id: 'user-1', name: 'A "B" C', email: 'buyer@example.com', groups: ['one', 'two'], mfa: false },
  expires: '2027-04-01T00:00:00.000Z',
  account: { id: 'acc-1', planType: 'free', structure: 'personal' },
  accessToken: ACCESS,
  authProvider: 'openai',
  sessionToken: SIGNIN,
}
const pretty = JSON.stringify(clean, null, 2)
const check = (raw: string) => summariseSession(raw, 'gpt', NOW)
function expectRepaired(raw: string) {
  const s = check(raw)
  expect(s.problem).toBeNull()
  const sent = JSON.parse(s.repaired!) as typeof clean
  expect(sent.accessToken).toBe(ACCESS)
  expect(sent.sessionToken).toBe(SIGNIN)
  expect(sent.expires).toBe(clean.expires)
  expect(sent.account.planType).toBe('free')
  expect(s.account).toBe('b***@example.com')
}

describe('a session copied from a formatted page (issue #257)', () => {
  it('leaves clean JSON alone, compact or indented', () => {
    for (const raw of [JSON.stringify(clean), pretty, `\n ${pretty}\n`]) {
      const s = check(raw)
      expect(s.problem).toBeNull()
      expect(s.repaired).toBeUndefined()
    }
  })
  it('reads curly quotes, other spaces and invisible characters', () => {
    expectRepaired(pretty.replace(/\\"/g, '').replace(/"/g, (_, i: number) => (i % 2 ? '\u201c' : '\u201d')))
    expectRepaired(pretty.replace(/ {2}/g, '\u00a0\u00a0').replace('{', '\u200b{'))
    expectRepaired(JSON.stringify({ ...clean, user: { ...clean.user, name: 'A' } }).replace(/"/g, '&quot;'))
  })
  it('reads a view without quotes around the names and without commas', () => {
    expectRepaired(pretty.replace(/^(\s*)"(\w+)":/gm, '$1$2:').replace(/,$/gm, ''))
  })
  it('reads a view with line numbers, on the same line or on their own', () => {
    expectRepaired(pretty.split('\n').map((l, i) => `${i + 1} ${l}`).join('\n'))
    expectRepaired(pretty.split('\n').map((l, i) => `${i + 1}\n${l}`).join('\n'))
  })
  it('joins a token that was broken over lines', () => {
    expectRepaired(JSON.stringify(clean).replace(ACCESS, `${ACCESS.slice(0, 80)}\n${ACCESS.slice(80, 160)}\n  ${ACCESS.slice(160)}`))
  })
  it('reads folded branches, item numbers and item counts', () => {
    expectRepaired(
      pretty
        .replace('"user": {', '\u25bc "user": { 5 items')
        .replace('"one"', '0: "one"')
        .replace('"two"', '1: "two"'),
    )
  })
  it('asks for another way of copying when the view shortened a token', () => {
    const cut = `${ACCESS.slice(0, 50)}\u2026`
    expect(check(pretty.replace(ACCESS, cut)).problem).toBe('formatted')
    expect(check(pretty.replace(ACCESS, `${ACCESS.slice(0, 50)}...`)).problem).toBe('formatted')
    expect(check(pretty.replace(SIGNIN, `${SIGNIN.slice(0, 40)}\u2026`)).problem).toBe('formatted')
    // what the shop used to accept here and refuse later: valid JSON with a damaged token
    expect(check(pretty.replace(ACCESS, ACCESS.slice(0, 60))).problem).toBe('formatted')
  })
  it('still says "cut off" when the end is missing', () => {
    expect(check(JSON.stringify(clean).slice(0, 200)).problem).toBe('incomplete')
    expect(check('hello').problem).toBe('incomplete')
  })
  it('does not hang or throw on odd input', () => {
    for (const raw of ['{', '{{{{{{', '{"a":', '{]]]', '{a b c : : :}', `{${'['.repeat(5000)}`, '{"accessToken": "'])
      expect(check(raw).problem).not.toBeNull()
  })
  it('knows a whole token from a damaged one', () => {
    expect(isWholeJwt(ACCESS)).toBe(true)
    for (const bad of ['', 'a.b', 'a.b.c', ACCESS.slice(0, 40), ACCESS.replace('.', ' .')]) expect(isWholeJwt(bad)).toBe(false)
  })
})
