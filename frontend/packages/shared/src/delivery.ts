import type { DeliveryInfo } from './types'
import { isTotpSecret, isTwoFactorField } from './totp'

export interface CardField {
  label: string
  value: string
  /** true when the label was synthesised ("Field N") — callers localise it. */
  extra: boolean
  index: number
}

/**
 * Split one card by the delivery separator into labelled fields. Labels come from
 * `format_labels`; surplus fields get `extra: true` (rendered as "Field N"). With no format
 * (or no separator hit) the code is a single unlabelled block.
 */
export function splitCard(code: string, info: Pick<DeliveryInfo, 'format_labels' | 'separator'> | null | undefined): CardField[] {
  const labels = info?.format_labels ?? []
  const sep = info?.separator ?? ''
  if (!sep || labels.length === 0) return [{ label: '', value: code, extra: false, index: 0 }]
  const parts = code.split(sep)
  if (parts.length === 1 && labels.length <= 1) return [{ label: labels[0] ?? '', value: code, extra: false, index: 0 }]
  return parts.map((value, index) => ({
    label: labels[index] ?? '',
    value,
    extra: index >= labels.length,
    index,
  }))
}

/** ADR-089: what a buyer changed on a delivered account themselves. Only changed positions. */
export interface AccountEdit {
  fields: Record<string, string>
  /** a 2FA key the delivered account did not have */
  totp: string
  note: string
  at?: string | null
}
export interface RevealedCard {
  id: string
  code: string
  edit?: AccountEdit | null
  /** there are changes; `edit` is missing when this view may not show them */
  edited?: boolean
}
export interface ShownField extends CardField {
  /** the delivered value, when the buyer noted another one */
  original?: string
  /** the 2FA key the buyer added */
  added?: boolean
}

/** The fields of an account as they are now: the delivered ones with the buyer's changes in place. */
export function shownFields(card: RevealedCard, info: Pick<DeliveryInfo, 'format_labels' | 'separator'> | null | undefined): ShownField[] {
  const out: ShownField[] = splitCard(card.code, info).map((f) => {
    const now = card.edit?.fields[String(f.index)]
    return now && now !== f.value ? { ...f, value: now, original: f.value } : f
  })
  if (card.edit?.totp) out.push({ label: '2FA', value: card.edit.totp, extra: false, index: out.length, added: true })
  return out
}

/** An account (several fields) can be changed by its buyer; a redemption code cannot. */
export function isAccount(card: RevealedCard, info: Pick<DeliveryInfo, 'format_labels' | 'separator'> | null | undefined): boolean {
  return !!card.id && splitCard(card.code, info).length > 1
}

/** A pasted 2FA key, also out of the `otpauth://` address behind a QR code; null when it is none. */
export function pickTotpKey(raw: string): string | null {
  const v = raw.trim()
  const key = /^otpauth:/i.test(v) ? (/[?&]secret=([^&#]+)/i.exec(v)?.[1] ?? '').replace(/%3D/gi, '') : v
  return isTotpSecret(key) ? key : null
}

/**
 * What to save from the form: `values` per position, `totp` for an added key. A field left empty or as
 * delivered is no change. `null` = something in a 2FA place is not a 2FA key.
 */
export function buildEdit(fields: readonly CardField[], values: readonly string[], totp: string, note: string): AccountEdit | null {
  const out: AccountEdit = { fields: {}, totp: '', note: note.trim() }
  for (const [i, f] of fields.entries()) {
    const v = (values[i] ?? '').trim()
    if (!v || v === f.value) continue
    const key = isTwoFactorField(f.label, f.value, fields.length) ? pickTotpKey(v) : v
    if (!key) return null
    out.fields[String(f.index)] = key
  }
  if (totp.trim()) {
    const key = pickTotpKey(totp)
    if (!key) return null
    out.totp = key
  }
  return out
}

/** One line per account with the current values, like the delivered text. */
export function accountsToText(cards: readonly RevealedCard[], info: Pick<DeliveryInfo, 'format_labels' | 'separator'> | null | undefined): string {
  return cardsToText(cards.map((c) => (c.edit ? shownFields(c, info).map((f) => f.value).join(info?.separator || '----') : c.code)))
}

export function cardsToText(codes: readonly string[]): string {
  return codes.join('\n')
}

/** Whole days left until an ISO deadline; null when no deadline, 0 when past. */
export function daysLeft(untilIso: string | null | undefined, now: number = Date.now()): number | null {
  if (!untilIso) return null
  const t = Date.parse(untilIso)
  if (Number.isNaN(t)) return null
  return Math.max(0, Math.ceil((t - now) / 86_400_000))
}

export function isExpired(untilIso: string | null | undefined, now: number = Date.now()): boolean {
  if (!untilIso) return true
  const t = Date.parse(untilIso)
  return Number.isNaN(t) || t <= now
}

/** Trigger a client-side .txt download (object URL, revoked right after). */
export function downloadText(filename: string, text: string): void {
  const url = URL.createObjectURL(new Blob([text], { type: 'text/plain;charset=utf-8' }))
  const a = document.createElement('a')
  a.href = url
  a.download = filename
  a.rel = 'noopener'
  document.body.appendChild(a)
  a.click()
  document.body.removeChild(a)
  setTimeout(() => URL.revokeObjectURL(url), 10_000)
}

/** After-sales badge: ≤48 h shown in hours, longer in days; 0 / null → no badge. */
export function afterSalesBadge(hours: number | null | undefined): { n: number; unit: 'h' | 'd' } | null {
  if (!hours || hours <= 0) return null
  return hours <= 48 ? { n: hours, unit: 'h' } : { n: Math.round(hours / 24), unit: 'd' }
}

/** Delivered/completed, inside the window, and no open ticket. */
export function canRequestAfterSales(
  o: { status: string; after_sales_until?: string | null; after_sales?: { status: string } | null },
  now: number = Date.now(),
): boolean {
  if (o.status !== 'delivered' && o.status !== 'completed') return false
  if (isExpired(o.after_sales_until, now)) return false
  return !o.after_sales || !['open', 'processing'].includes(o.after_sales.status)
}

/** Labels of a `delivery_format` string, e.g. "Account----Password" → ["Account", "Password"]. */
export function formatLabels(format: string | null | undefined, separator: string | null | undefined): string[] {
  if (!format) return []
  return format.split(separator || '----').map((x) => x.trim()).filter(Boolean)
}
