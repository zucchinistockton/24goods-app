/**
 * Is the storefront open on a phone or tablet? Account sign-ins copied there are refused more easily
 * by the suppliers (Google refuses them outright), and the pages the steps point at are made for a
 * computer. Used for a notice only: nothing is blocked, because the text may come from a computer.
 */
export interface DeviceHints {
  userAgent: string
  maxTouchPoints?: number
}

export function onPhone(nav: DeviceHints | undefined = typeof navigator === 'undefined' ? undefined : navigator): boolean {
  if (!nav) return false
  if (/Android|iPhone|iPad|iPod|HarmonyOS|Mobile/i.test(nav.userAgent)) return true
  // iPadOS says it is a Mac; no Mac has a touch screen
  return /Macintosh/.test(nav.userAgent) && (nav.maxTouchPoints ?? 0) > 1
}
