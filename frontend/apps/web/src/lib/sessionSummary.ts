/**
 * What the buyer is shown after pasting an account session: a short confirmation instead of the
 * long text itself (rendering kilobytes of token text in a text box is what makes some browser
 * extensions freeze the page, and it keeps the token off the screen). Pure and local: nothing is
 * stored or sent from here. The server repeats every check at checkout; this only tells the buyer
 * early that the paste is complete and which account it belongs to.
 */

import { isChangedToken, isWholeJwt, looksFormatted, readSession } from './sessionRepair'

export type SessionProblem =
  | 'incomplete'
  /** copied from a page the browser had formatted; the long texts in it are shortened or changed */
  | 'formatted'
  | 'access_token_only'
  | 'missing_token'
  | 'expired'
  | 'missing_google_cookie'

export interface SessionSummary {
  /** size of the pasted text in bytes (UTF-8) */
  bytes: number
  /** `u***@example.com`, never the full address */
  account: string | null
  /** the account's current plan as the session reports it (`free`, `plus`...) */
  plan: string | null
  /** when the SIGN-IN stops working (its `expires`, else the access token's expiry), ms epoch. Not
   *  the end of the plan, which the session does not tell: never show it next to the plan (#243) */
  validUntil: number | null
  /** set when the paste cannot be used; the order cannot continue with it */
  problem: SessionProblem | null
  /** the session as clean JSON when the pasted text was not: this is what has to be sent */
  repaired?: string
}

export function maskEmail(value: unknown): string | null {
  if (typeof value !== 'string') return null
  const at = value.indexOf('@')
  if (at < 1 || at === value.length - 1) return null
  return `${value[0]}***${value.slice(at)}`.slice(0, 64)
}

function obj(v: unknown): Record<string, unknown> | null {
  return v && typeof v === 'object' && !Array.isArray(v) ? (v as Record<string, unknown>) : null
}

function str(o: Record<string, unknown> | null, key: string): string | null {
  const v = o?.[key]
  return typeof v === 'string' && v.trim() ? v.trim() : null
}

/** The `exp` claim of a JWT in ms, or null when it cannot be read. */
function jwtExpiry(token: string): number | null {
  const part = token.split('.')[1]
  if (!part) return null
  try {
    const b64 = part.replace(/-/g, '+').replace(/_/g, '/')
    const claims = obj(JSON.parse(atob(b64 + '='.repeat((4 - (b64.length % 4)) % 4))))
    const exp = claims?.exp
    return typeof exp === 'number' && Number.isFinite(exp) ? exp * 1000 : null
  } catch {
    return null
  }
}

/**
 * Google cookie names that make an export usable (vendor §6.18.0.2); the same list the server
 * checks, so a paste that would be refused at checkout is caught before the buyer pays.
 */
const GOOGLE_COOKIE_NAMES = ['SID', 'SAPISID', 'APISID', '__Secure-1PSID', '__Secure-3PSID', '__Secure-1PAPISID']
/** Mirrors `_MAX_COOKIE_ROWS` in `backend/app/suppliers/direct_credential.py`: above this the
 *  server refuses the export, so the buyer must not be told the paste is fine. */
const MAX_COOKIE_ROWS = 2000

/** Gemini (`kind === 'gemini'`): a Google cookie export, a raw Cookie string, or `email----password`. */
function summariseGemini(text: string, out: SessionSummary): SessionSummary {
  if (text.startsWith('{') || text.startsWith('[')) {
    let data: unknown = null
    try {
      data = JSON.parse(text)
    } catch {
      out.problem = 'incomplete' // usually cut off while copying out of the extension
      return out
    }
    const map = obj(data)
    // A PASSWORD is what makes this the login form, not an e-mail. This mirrors the server
    // (`backend/app/suppliers/direct_credential.py::_gemini_json`), which already keys on
    // `password`. The exporter we publish emits `{"authuser", "cookies", "email", "exported_at"}`,
    // so keying on `email` sent every such export down the login branch, where the absent password
    // flagged `missing_token` and the cookie rows were never looked at at all (R2).
    if (map && 'password' in map) {
      out.account = maskEmail(map.email)
      if (!out.account || !str(map, 'password')) out.problem = 'missing_token'
      return out
    }
    const rows: unknown[] | null = Array.isArray(data)
      ? data
      : map && Array.isArray(map.cookies)
        ? (map.cookies as unknown[])
        : null
    // the server refuses a missing list, an empty one, or more than MAX_COOKIE_ROWS rows
    if (!rows || rows.length === 0 || rows.length > MAX_COOKIE_ROWS) {
      out.problem = 'incomplete'
      return out
    }
    const names = new Set(rows.map((r) => str(obj(r), 'name')).filter((n): n is string => !!n))
    // no named row at all is an unreadable export, not a missing Google cookie (server parity:
    // the server raises `invalid_format` here, and `missing_google_cookie` only when names exist)
    if (names.size === 0) out.problem = 'incomplete'
    else if (!GOOGLE_COOKIE_NAMES.some((n) => names.has(n))) out.problem = 'missing_google_cookie'
    return out
  }
  if (text.startsWith('1//')) return out // the legacy Google refresh token
  if (text.includes('----')) {
    out.account = maskEmail(text.slice(0, text.indexOf('----')).trim())
    if (!out.account) out.problem = 'incomplete'
    return out
  }
  if (!text.includes('__Secure-1PSID=') && !text.includes('SAPISID=')) out.problem = 'missing_google_cookie'
  return out
}

/**
 * Which "how to export it" step the checkout sheet shows.
 *
 * `gpt` is the only kind that gets the ChatGPT session page: the kind is `null` whenever the
 * product's sources disagree or none is usable, and an unknown kind must never be handed another
 * vendor's instructions. `summariseSession` already reads the paste this way.
 */
export function sessionHowStep(kind: string | null): 'gemini' | 'gpt' | 'other' {
  if (kind === 'gemini') return 'gemini'
  return kind === 'gpt' ? 'gpt' : 'other'
}

/** ChatGPT (`kind === 'gpt'`): the `chatgpt.com/api/auth/session` document. Other kinds: size only. */
export function summariseSession(raw: string, kind: string | null, now: number = Date.now()): SessionSummary {
  const text = raw.trim()
  const bytes = new TextEncoder().encode(text).length
  const out: SessionSummary = { bytes, account: null, plan: null, validUntil: null, problem: null }
  if (kind === 'gemini') return summariseGemini(text, out)
  if (kind !== 'gpt') return out
  const { data, repaired, cut } = readSession(text)
  if (!data) {
    if (text.startsWith('eyJ')) out.problem = 'access_token_only'
    else out.problem = looksFormatted(text) ? 'formatted' : 'incomplete'
    return out
  }
  out.account = maskEmail(str(obj(data.user), 'email'))
  out.plan = str(obj(data.account), 'planType')
  if (cut) {
    out.problem = 'incomplete'
    return out
  }
  const access = str(data, 'accessToken')
  const signIn = str(data, 'sessionToken')
  if ((access && !isWholeJwt(access)) || (signIn && isChangedToken(signIn))) {
    // the server would call it damaged; the buyer has to copy it another way, not once more
    out.problem = 'formatted'
    return out
  }
  if (!signIn || !access) {
    out.problem = repaired && looksFormatted(text) ? 'formatted' : 'missing_token'
    return out
  }
  if (repaired) out.repaired = JSON.stringify(data)
  // owner 2026-11-25: the supplier renews an expired access token from the session token, so only
  // the session's own `expires` decides (the access token's expiry is the fallback when it is absent)
  const sessionEnd = Date.parse(str(data, 'expires') ?? '')
  out.validUntil = Number.isFinite(sessionEnd) ? sessionEnd : jwtExpiry(access)
  if (out.validUntil !== null && out.validUntil <= now) out.problem = 'expired'
  return out
}
