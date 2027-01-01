/**
 * A Telegram user name as people copy it: `name`, `@name` or the `t.me/name` link. Same rule as the
 * server (`backend/app/suppliers/direct_credential.py`): 4-32 letters, digits, underscores, starting
 * with a letter. Returns the bare name, or null (a display name, a phone number, a group link).
 */
export function telegramName(raw: string): string | null {
  const m = /^(?:(?:https?:\/\/)?(?:t\.me|telegram\.me)\/|@)?([a-z][a-z0-9_]{3,31})\/?$/i.exec(raw.trim())
  return m?.[1] ?? null
}
