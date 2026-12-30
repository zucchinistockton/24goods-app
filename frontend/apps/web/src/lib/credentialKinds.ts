/**
 * Which files the credential box can read. Separate from `credentialFile.ts` on purpose: the sheet
 * needs the `accept` list to render, while the readers (and the .docx zip reader behind them) are
 * only loaded when a buyer actually sends a file, so they stay out of the initial bundle.
 */

/** Extensions with a reader in `credentialFile.ts` (the table there must cover exactly these). */
export const READABLE = ['txt', 'text', 'json', 'docx'] as const
export type ReadableExtension = (typeof READABLE)[number]

/** What the file input offers: phones show a picker from this, desktops filter the dialog. */
export const ACCEPT_FILES = [...READABLE.map((e) => `.${e}`), 'text/plain', 'application/json'].join(',')

/** The extension, lower case and without the dot (`''` when the name has none). */
export function extensionOf(name: string): string {
  const dot = name.lastIndexOf('.')
  return dot > 0 ? name.slice(dot + 1).toLowerCase() : ''
}

export function isReadable(ext: string): ext is ReadableExtension {
  return (READABLE as readonly string[]).includes(ext)
}
