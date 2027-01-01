/**
 * Reads a ChatGPT session that is no longer clean JSON (issue #257). Browsers and JSON viewer
 * extensions show the session page formatted, and copying that view changes the text: line numbers,
 * keys without quotes, missing commas, curly quotes, long tokens broken over lines. All of that can
 * be undone without guessing. Text the viewer SHORTENED ("eyJhbGci…") is gone: the buyer is told to
 * switch the formatting off or to save the page as a file.
 *
 * Runs in the buyer's browser only; nothing is stored or sent from here.
 */

/** A token may be broken over lines by the view it was copied from; nothing else joins lines. */
const TOKENISH = /^[\w.\-+/=]{40,}$/
const ELLIPSIS = /\u2026|\.\.\./

/** Invisible characters, other spaces and other quotes that come with a copied page. */
function plainCharacters(raw: string): string {
  return raw
    .replace(/[\u200B-\u200D\u2060\uFEFF\u00AD]/g, '')
    .replace(/[\u00A0\u2000-\u200A\u202F\u3000]/g, ' ')
    .replace(/[\u201C-\u201F\u2033\u300C\u300D\uFF02]/g, '"')
    .replace(/&quot;|&#34;/g, '"')
    .replace(/&amp;/g, '&')
}

class Reader {
  private i = 0
  /** The text ended inside the object: it was cut off while copying. */
  cut = false
  constructor(private readonly s: string, start: number) {
    this.i = start
  }

  private skip(): void {
    // white space, commas (a viewer may drop or add them) and the arrows that fold a branch
    while (this.i < this.s.length && /[\s,\u25B2-\u25C5]/.test(this.s[this.i]!)) this.i++
  }

  private quoted(): string {
    const q = this.s[this.i++]!
    let out = ''
    while (this.i < this.s.length) {
      const c = this.s[this.i]!
      if (c === q) {
        this.i++
        break
      }
      if (c === '\n' || c === '\r') {
        if (!TOKENISH.test(out)) break // the closing quote was lost: the line ends the text
        while (/\s/.test(this.s[this.i] ?? '')) this.i++
        continue
      }
      if (c === '\\') {
        out += c + (this.s[this.i + 1] ?? '')
        this.i += 2
        continue
      }
      out += c
      this.i++
    }
    try {
      return JSON.parse(`"${out.replace(/(^|[^\\])"/g, '$1\\"')}"`) as string
    } catch {
      return out
    }
  }

  /** A key or a value without quotes. */
  private bare(stop: RegExp): string {
    const from = this.i
    while (this.i < this.s.length && !stop.test(this.s[this.i]!)) this.i++
    return this.s.slice(from, this.i).trim()
  }

  private value(depth: number): unknown {
    this.skip()
    const c = this.s[this.i]
    if (c === undefined || depth > 12) return undefined
    if (c === '{') return this.object(depth + 1)
    if (c === '[') return this.array(depth + 1)
    if (c === '"' || c === "'") return this.quoted()
    const word = this.bare(/[,}\]\r\n]/)
    if (word === 'true' || word === 'false') return word === 'true'
    if (word === 'null') return null
    return /^-?\d+(\.\d+)?$/.test(word) ? Number(word) : word
  }

  object(depth: number): Record<string, unknown> {
    const out: Record<string, unknown> = {}
    this.i++ // {
    for (;;) {
      this.skip()
      const c = this.s[this.i]
      if (c === undefined) {
        this.cut = true
        return out
      }
      if (c === '}') {
        this.i++
        return out
      }
      const isQuoted = c === '"' || c === "'"
      const before = this.i
      const key = isQuoted ? this.quoted() : this.bare(/[\s:,{}[\]"']/)
      const colon = /^[ \t]*:/.exec(this.s.slice(this.i, this.i + 8))
      if (colon && key) {
        this.i += colon[0].length
        out[key] = this.value(depth)
      } else if (this.i === before) {
        this.i++ // a stray sign of the viewer
      } // else a line number, an item count or a comment: not a key
    }
  }

  private array(depth: number): unknown[] {
    const out: unknown[] = []
    this.i++ // [
    for (;;) {
      this.skip()
      const c = this.s[this.i]
      if (c === undefined) return out
      if (c === ']' || c === '}') {
        if (c === ']') this.i++
        return out
      }
      // a line number before the item, or the item's index ("0: {")
      const count = /^\d+(?:\s*:|[ \t]+(?=["'{[\]A-Za-z]))/.exec(this.s.slice(this.i, this.i + 12))
      if (count) {
        this.i += count[0].length
        continue
      }
      const before = this.i
      const v = this.value(depth)
      if (v !== undefined && v !== '') out.push(v)
      if (this.i === before) this.i++
    }
  }
}

function asObject(v: unknown): Record<string, unknown> | null {
  return v && typeof v === 'object' && !Array.isArray(v) ? (v as Record<string, unknown>) : null
}

function strict(text: string): Record<string, unknown> | null {
  const start = text.indexOf('{')
  if (start < 0) return null
  try {
    return asObject(JSON.parse(text.slice(start, text.lastIndexOf('}') + 1)))
  } catch {
    return null
  }
}

/** The session as an object, or null when no object can be read from the text. */
export function readSession(raw: string): { data: Record<string, unknown> | null; repaired: boolean; cut?: boolean } {
  const exact = strict(raw)
  if (exact) return { data: exact, repaired: false }
  let text = plainCharacters(raw)
  if (/\\"(accessToken|sessionToken)\\"/.test(text)) text = text.replace(/\\"/g, '"') // copied as a string
  const clean = strict(text)
  if (clean) return { data: clean, repaired: true }
  const start = text.indexOf('{')
  if (start < 0) return { data: null, repaired: false }
  const reader = new Reader(text, start)
  const data = reader.object(0)
  return Object.keys(data).length ? { data, repaired: true, cut: reader.cut } : { data: null, repaired: false }
}

/** A JWT whose middle part can be read. A shortened or changed token cannot. */
export function isWholeJwt(token: string): boolean {
  const parts = token.split('.')
  if (parts.length !== 3 || !parts.every((p) => /^[\w-]+=*$/.test(p))) return false
  try {
    const b64 = parts[1]!.replace(/-/g, '+').replace(/_/g, '/').replace(/=+$/, '')
    return asObject(JSON.parse(atob(b64 + '='.repeat((4 - (b64.length % 4)) % 4)))) !== null
  } catch {
    return false
  }
}

/** Characters no session token has: the view shortened the text or put something into it. */
export const isChangedToken = (token: string): boolean => ELLIPSIS.test(token) || /[\s"'<>{}]/.test(token)

/** The text comes from a formatted view: it names the fields but is not the session's own JSON. */
export const looksFormatted = (raw: string): boolean => /accessToken/.test(raw) && (ELLIPSIS.test(raw) || !/"accessToken"/.test(raw))
