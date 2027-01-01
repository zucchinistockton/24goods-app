import { isApiError, type ApiError } from '@24goods/shared'
import { gptPlanName } from './directPlan'

/** What the shop's account check (before payment) refused, ready to show. */
export interface PreflightRefusal {
  text: string
  /** the session itself is the problem: a fresh one can solve it */
  repaste: boolean
}

type Translate = (key: string, values?: Record<string, unknown>) => string

export function isPreflightRefusal(e: unknown): e is ApiError {
  return isApiError(e) && e.code.startsWith('preflight_')
}

/** One wording for the paste sheet and the dialog after "Place order". `fallback` is `errorText`. */
export function preflightRefusal(
  e: ApiError,
  t: Translate,
  locale: string,
  fallback: (e: unknown) => string,
  now: number = Date.now(),
): PreflightRefusal {
  const d = (e.details ?? {}) as { current_plan?: unknown; can_purchase_at?: unknown; account?: unknown; same_session?: unknown }
  if (e.code === 'preflight_session_invalid') {
    // issue #210: a customer pasted the same dead session and signed in to THE SHOP again
    return { text: d.same_session ? t('direct.preflight.sameSession') : fallback(e), repaste: true }
  }
  // issue #243: the plan ran out with auto-renewal on; once that is cancelled a fresh session helps
  if (e.code === 'preflight_renewal_unpaid') return { text: fallback(e), repaste: true }
  if (e.code === 'preflight_upgrade_unavailable') return { text: fallback(e), repaste: true }
  if (e.code === 'preflight_recipient_refused') return { text: fallback(e), repaste: true }
  const plan = typeof d.current_plan === 'string' && /^[a-z0-9_ -]{1,40}$/i.test(d.current_plan) ? gptPlanName(d.current_plan) : null
  // owner 2026-11-22: name the checked account, its plan and the date it can buy again. A date that
  // has passed helps nobody: the plan is over and something else keeps it (issue #243)
  const at = typeof d.can_purchase_at === 'string' ? new Date(d.can_purchase_at) : null
  const date = at && at.getTime() > now ? at.toLocaleDateString(locale) : null
  const account = typeof d.account === 'string' && /^[^\s<>]{3,80}$/.test(d.account) ? d.account : t('direct.preflight.thisAccount')
  if ((e.code === 'preflight_purchase_not_yet' || e.code === 'preflight_plan_active') && plan && date) {
    return { text: t('direct.preflight.buyFrom', { account, plan, date }), repaste: false }
  }
  if (e.code === 'preflight_plan_active' && plan) return { text: t('direct.preflight.planActive', { plan }), repaste: true }
  return { text: fallback(e), repaste: false }
}
