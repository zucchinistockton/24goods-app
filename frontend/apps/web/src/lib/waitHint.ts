/**
 * How long a checkout step may look silent before the buyer is told to keep waiting.
 *
 * Measured in production on 2026-12-18 (issue #191): `POST /api/v1/orders` took **16.3 s** for one
 * buyer and 4.4 s on the retry seconds later. A spinner inside a button says nothing for that long,
 * so buyers conclude checkout is broken, go back and order again — the latency is the cause of the
 * duplicate orders. Until #191 brings the create path under a second, the wait has to be explained.
 */
import { onScopeDispose, ref, watch, type Ref } from 'vue'

/** A step that answers within this much never shows a waiting card at all (no flicker). */
export const APPEAR_AFTER_MS = 400
export const SLOW_AFTER_MS = 5000

/**
 * `true` once `active` has been on for `afterMs` without finishing. Resets on every change, so a
 * fast step never shows the extra line and a retry starts the clock again.
 */
export function useWaitHint(active: Ref<boolean>, afterMs: number = SLOW_AFTER_MS): Ref<boolean> {
  const slow = ref(false)
  let timer: ReturnType<typeof setTimeout> | null = null
  const stop = (): void => {
    if (timer !== null) clearTimeout(timer)
    timer = null
  }
  watch(
    active,
    (on) => {
      stop()
      slow.value = false
      if (on) timer = setTimeout(() => (slow.value = true), afterMs)
    },
    { immediate: true },
  )
  onScopeDispose(stop)
  return slow
}
