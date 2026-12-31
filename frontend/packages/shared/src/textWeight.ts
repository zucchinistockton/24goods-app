/**
 * How much a short text says, for the minimum length of a reason (owner 2026-12-31): one Chinese,
 * Japanese or Korean character counts as two, because it says about as much as two Latin letters.
 * The server uses the same ranges (`backend/app/core/textlen.py`). A maximum still counts characters.
 */
const WIDE = /[\u1100-\u115f\u2e80-\ua4cf\uac00-\ud7a3\uf900-\ufaff\ufe30-\ufe6f\uff00-\uff60\uffe0-\uffe6\u{20000}-\u{3ffff}]/gu

export function textWeight(text: string | null | undefined): number {
  const s = (text ?? '').trim()
  return [...s].length + (s.match(WIDE)?.length ?? 0)
}
