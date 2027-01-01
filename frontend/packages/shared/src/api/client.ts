import { reportAccessBlock } from './accessBlock'
import { toB64url } from '../webauthn'
import { ApiError, errorFromBody } from './errors'

export type Query = Record<string, string | number | boolean | null | undefined>

export interface RequestOptions {
  query?: Query
  /** JSON body (serialized). */
  body?: unknown
  /** multipart body (takes precedence over `body`). */
  form?: FormData
  signal?: AbortSignal
  /** Do not invoke the global onUnauthorized hook for a 401 (e.g. login, /auth/me probe). */
  skipAuthHandler?: boolean
  /** Extra request headers (e.g. `X-Turnstile-Token`). Cannot override the built-in ones. */
  headers?: Record<string, string>
  /** Safe to send again when the server was away (a restart). GET requests always are. */
  repeatable?: boolean
}

/**
 * The web server answers 502/504 while the API restarts (about 30 s, issue #257). A read, or a request
 * marked `repeatable`, waits and tries again instead of showing an error at once.
 */
export const RESTART_WAITS_MS = [1500, 3000, 5000, 7000, 9000, 10000]
const isAway = (e: unknown): boolean => e instanceof ApiError && (e.status === 502 || e.status === 504)

/** What the server wants confirmed (428 `confirmation_required`, ADR-084). Written by the server. */
export interface Confirmation {
  id: string
  action: string
  lines: { field: string; old: string | null; new: string | null }[]
  method: 'passkey' | 'totp'
  options: Record<string, unknown> | null
  expires_in: number
}
/** Refusals after which the person may simply try again. */
const CONFIRM_AGAIN = new Set(['passkey_invalid', 'two_factor_invalid', 'two_factor_used', 'confirmation_mismatch'])

export interface ApiClientOptions {
  /**
   * Asks the person to confirm a sensitive request and resolves to the proof (`{passkey}` or
   * `{code}`), or null when they cancel. `failed` = why the previous try was refused.
   */
  onConfirm?: (c: Confirmation, failed?: ApiError) => Promise<Record<string, unknown> | null>
  /** Default `/api/v1`. Same origin only. */
  baseUrl?: string
  /** Current UI locale; sent as Accept-Language. */
  getLocale?: () => string
  /** v5 §7: extra headers on EVERY request (e.g. `X-Storefront`). Empty/undefined values are skipped. */
  getHeaders?: () => Record<string, string | null | undefined>
  /** Called on any 401 unless the request opted out. */
  onUnauthorized?: (err: ApiError) => void
  /**
   * v4: called on the global access-frequency 429 (`{"code":429,"msg":...}`), so each app can show
   * its own toast ("Access is too frequent. Please try again later."). May fire often: debounce in the app
   * (see `createRateLimitNotifier`).
   */
  onRateLimited?: (err: ApiError) => void
  fetchImpl?: typeof fetch
  onError?: (err: ApiError) => void
  /** The server is away; `true` while a request waits for it, `false` when it answered or gave up. */
  onAway?: (away: boolean) => void
  /** Tests only. */
  restartWaitsMs?: readonly number[]
}

/** Wraps a toast function into a debounced `onRateLimited` handler (default: once per 3 s). */
export function createRateLimitNotifier(show: () => void, minIntervalMs = 3000): (err: ApiError) => void {
  let last = 0
  return () => {
    const now = Date.now()
    if (now - last < minIntervalMs) return
    last = now
    show()
  }
}

export type HttpMethod = 'GET' | 'POST' | 'PUT' | 'PATCH' | 'DELETE'

export function buildQuery(query?: Query): string {
  if (!query) return ''
  const sp = new URLSearchParams()
  for (const [k, v] of Object.entries(query)) {
    if (v === undefined || v === null || v === '') continue
    sp.append(k, String(v))
  }
  const s = sp.toString()
  return s ? `?${s}` : ''
}

export class ApiClient {
  readonly baseUrl: string
  private readonly opts: ApiClientOptions

  constructor(opts: ApiClientOptions = {}) {
    this.opts = opts
    this.baseUrl = (opts.baseUrl ?? '/api/v1').replace(/\/+$/, '')
  }

  url(path: string, query?: Query): string {
    if (!path.startsWith('/')) throw new Error('path must start with /')
    return `${this.baseUrl}${path}${buildQuery(query)}`
  }

  async request<T>(method: HttpMethod, path: string, o: RequestOptions = {}): Promise<T> {
    // fixed here: the confirmation covers these exact bytes, whatever the form does meanwhile
    const json = o.form || o.body === undefined ? undefined : JSON.stringify(o.body)
    let proof: string | undefined
    let failed: ApiError | undefined
    for (;;) {
      try {
        return await this.sendPatiently<T>(method, path, o, json, proof)
      } catch (e) {
        if (!(e instanceof ApiError) || !this.opts.onConfirm) throw e
        const again: boolean = proof !== undefined && CONFIRM_AGAIN.has(e.code)
        if (e.code !== 'confirmation_required' && !again) throw e
        if (again) {
          failed = e
          proof = undefined // ask the server for a new confirmation
          continue
        }
        const c = (e.details as { confirmation?: Confirmation } | undefined)?.confirmation
        if (!c) throw e
        const given = await this.opts.onConfirm(c, failed)
        if (!given) throw new ApiError('confirmation_cancelled', 'Not confirmed', 0)
        proof = `${c.id}.${toB64url(new TextEncoder().encode(JSON.stringify(given)).buffer as ArrayBuffer)}`
      }
    }
  }

  /** `send`, repeated while the server is away (see RESTART_WAITS_MS). */
  private async sendPatiently<T>(
    method: HttpMethod, path: string, o: RequestOptions, json?: string, proof?: string,
  ): Promise<T> {
    const waits = method === 'GET' || o.repeatable ? (this.opts.restartWaitsMs ?? RESTART_WAITS_MS) : []
    for (let n = 0; ; n++) {
      try {
        const out = await this.send<T>(method, path, o, json, proof)
        if (n) this.opts.onAway?.(false)
        return out
      } catch (e) {
        if (!isAway(e) || n >= waits.length || o.signal?.aborted) {
          if (n) this.opts.onAway?.(false)
          throw e
        }
        this.opts.onAway?.(true)
        await new Promise((r) => setTimeout(r, waits[n]))
      }
    }
  }

  private async send<T>(
    method: HttpMethod, path: string, o: RequestOptions, json?: string, proof?: string,
  ): Promise<T> {
    const headers: Record<string, string> = {
      Accept: 'application/json',
      // CSRF: the API rejects non-GET requests without this header (403 csrf). Always send it.
      'X-Requested-With': 'fetch',
    }
    for (const [k, v] of Object.entries({ ...(this.opts.getHeaders?.() ?? {}), ...(o.headers ?? {}) })) {
      if (v && !(k in headers)) headers[k] = v
    }
    const locale = this.opts.getLocale?.()
    if (locale) headers['Accept-Language'] = locale
    if (proof) headers['X-Confirmation'] = proof
    let body: BodyInit | undefined
    if (o.form) {
      body = o.form // browser sets multipart boundary
    } else if (json !== undefined) {
      headers['Content-Type'] = 'application/json'
      body = json
    }
    const doFetch = this.opts.fetchImpl ?? globalThis.fetch.bind(globalThis)
    let res: Response
    try {
      res = await doFetch(this.url(path, o.query), {
        method,
        headers,
        body,
        credentials: 'same-origin',
        signal: o.signal,
        redirect: 'follow',
        cache: 'no-store',
      })
    } catch (e) {
      if (e instanceof DOMException && e.name === 'AbortError') throw e
      throw new ApiError('network', 'Network error', 0, e)
    }
    if (res.status === 204) return undefined as T
    const text = await res.text().catch(() => '')
    let parsed: unknown = undefined
    if (text) {
      try {
        parsed = JSON.parse(text)
      } catch {
        parsed = text
      }
    }
    if (!res.ok) {
      const err = errorFromBody(res.status, parsed)
      if (res.status === 401 && !o.skipAuthHandler) this.opts.onUnauthorized?.(err)
      if (err.code === 'too_frequent') this.opts.onRateLimited?.(err)
      reportAccessBlock(err)
      if (err.code !== 'confirmation_required') this.opts.onError?.(err)
      throw err
    }
    if (typeof parsed === 'string') {
      throw new ApiError('server_error', 'Invalid JSON response', res.status, parsed)
    }
    return parsed as T
  }

  get<T>(path: string, query?: Query, o: Omit<RequestOptions, 'query' | 'body' | 'form'> = {}) {
    return this.request<T>('GET', path, { ...o, query })
  }
  post<T>(path: string, body?: unknown, o: Omit<RequestOptions, 'body'> = {}) {
    return this.request<T>('POST', path, { ...o, body })
  }
  put<T>(path: string, body?: unknown, o: Omit<RequestOptions, 'body'> = {}) {
    return this.request<T>('PUT', path, { ...o, body })
  }
  patch<T>(path: string, body?: unknown, o: Omit<RequestOptions, 'body'> = {}) {
    return this.request<T>('PATCH', path, { ...o, body })
  }
  delete<T>(path: string, o: RequestOptions = {}) {
    return this.request<T>('DELETE', path, o)
  }
  upload<T>(path: string, form: FormData, o: Omit<RequestOptions, 'form' | 'body'> = {}) {
    return this.request<T>('POST', path, { ...o, form })
  }
}

/** Encode a path segment (ids are UUIDs, but never trust them blindly). */
export const seg = (v: string | number): string => encodeURIComponent(String(v))
