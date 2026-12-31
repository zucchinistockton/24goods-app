/**
 * Our own instructions and refusals name a few websites ("open payments.google.com"). A name the
 * buyer has to open is a link, never plain words (owner 2026-12-31). Fixed list: a text that came
 * from somewhere else cannot add a link here.
 */
const SITES: Record<string, string> = {
  'payments.google.com': 'https://payments.google.com',
  'play.google.com': 'https://play.google.com',
  'chatgpt.com': 'https://chatgpt.com',
}
const NAMES = new RegExp(`(?<![\\w./-])(${Object.keys(SITES).map((s) => s.replaceAll('.', '\\.')).join('|')})(?![\\w/-]|\\.\\w)`, 'g')

export interface SitePart {
  text: string
  href?: string
}

export function siteParts(text: string): SitePart[] {
  return text
    .split(NAMES)
    .filter(Boolean)
    .map((s) => (SITES[s] ? { text: s, href: SITES[s] } : { text: s }))
}

/** The export helper for Google sign-ins: the address stays when staff upload a new version. */
export const GOOGLE_HELPER_URL = '/api/v1/downloads/google-cookie-extension/file'
