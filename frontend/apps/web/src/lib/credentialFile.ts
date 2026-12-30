/**
 * Reading the buyer's session out of a FILE instead of a paste (owner ask R3, 2026-12-17):
 * suppliers hand the session over as a .txt, a .json or a Word document, and copying the whole of
 * it out of Word on a phone is what the buyer gets wrong.
 *
 * Everything happens in the browser: the file is read here, its text goes into the same in-memory
 * holder a paste uses and through the same `summariseSession()` checks. Nothing extra is uploaded,
 * the file itself is never kept and its text is never rendered.
 *
 * A new kind of file is a new entry in `PARSERS` plus its extension in `READABLE` - the sheet does
 * not change, and the table's type makes the two lists agree at compile time.
 *
 * The sheet loads this module only when a buyer actually sends a file (`import()`), so the zip
 * reader below never reaches the initial bundle; it imports only `credentialKinds` eagerly.
 */
import { extensionOf, isReadable, type ReadableExtension } from './credentialKinds'

/** The biggest file worth reading: a session document is kilobytes; anything larger is the wrong file. */
export const MAX_FILE_BYTES = 2 * 1024 * 1024
/** Cap on what a .docx may inflate to, enforced while reading (a small zip can hide a huge member). */
export const MAX_TEXT_BYTES = 8 * 1024 * 1024

export type FileProblem =
  /** over `MAX_FILE_BYTES` */
  | 'too_big'
  /** read, but there is nothing in it */
  | 'empty'
  /** an extension we have no parser for */
  | 'unsupported'
  /** .doc: the old binary Word format cannot be read reliably */
  | 'old_word'
  /** this browser has no `DecompressionStream('deflate-raw')`, so a .docx cannot be unzipped */
  | 'no_unzip'
  /** damaged, or not what its extension claims */
  | 'unreadable'

export interface FileRead {
  /** the file's text, trimmed; `''` whenever `problem` is set */
  text: string
  problem: FileProblem | null
}

const DECODER = new TextDecoder()

async function plainText(file: File): Promise<string> {
  return await file.text()
}

/** Inflate one raw deflate stream, refusing to grow past `MAX_TEXT_BYTES`. */
async function inflateRaw(bytes: Uint8Array): Promise<Uint8Array> {
  if (typeof DecompressionStream === 'undefined') throw new NoUnzip()
  const reader = new Blob([bytes as BlobPart])
    .stream()
    .pipeThrough(new DecompressionStream('deflate-raw'))
    .getReader()
  const parts: Uint8Array[] = []
  let size = 0
  for (;;) {
    const { done, value } = await reader.read()
    if (done) break
    size += value.length
    if (size > MAX_TEXT_BYTES) {
      await reader.cancel()
      throw new Error('inflated too far')
    }
    parts.push(value)
  }
  const out = new Uint8Array(size)
  let at = 0
  for (const part of parts) {
    out.set(part, at)
    at += part.length
  }
  return out
}

class NoUnzip extends Error {}

const SIG_EOCD = 0x06054b50
const SIG_CENTRAL = 0x02014b50
const MAX_ZIP_COMMENT = 0xffff

/**
 * The bytes of one member of a zip, read through its central directory (the local header's sizes
 * may legally be zero and carried in a trailing data descriptor instead).
 */
async function zipMember(buf: ArrayBuffer, wanted: string): Promise<Uint8Array> {
  const view = new DataView(buf)
  let eocd = -1
  for (let i = buf.byteLength - 22; i >= Math.max(0, buf.byteLength - 22 - MAX_ZIP_COMMENT); i--) {
    if (view.getUint32(i, true) === SIG_EOCD) {
      eocd = i
      break
    }
  }
  if (eocd < 0) throw new Error('not a zip')
  const count = view.getUint16(eocd + 10, true)
  let p = view.getUint32(eocd + 16, true)
  for (let n = 0; n < count; n++) {
    if (p + 46 > buf.byteLength || view.getUint32(p, true) !== SIG_CENTRAL) throw new Error('bad central directory')
    const method = view.getUint16(p + 10, true)
    const compSize = view.getUint32(p + 20, true)
    const plainSize = view.getUint32(p + 24, true)
    const nameLen = view.getUint16(p + 28, true)
    const extraLen = view.getUint16(p + 30, true)
    const commentLen = view.getUint16(p + 32, true)
    const local = view.getUint32(p + 42, true)
    const name = DECODER.decode(new Uint8Array(buf, p + 46, nameLen))
    if (name === wanted) {
      if (plainSize > MAX_TEXT_BYTES) throw new Error('member too big')
      // zip64 puts the real sizes in the extra field; a document under MAX_FILE_BYTES never needs it
      if (compSize === 0xffffffff || local === 0xffffffff) throw new Error('zip64')
      const start = local + 30 + view.getUint16(local + 26, true) + view.getUint16(local + 28, true)
      if (start + compSize > buf.byteLength) throw new Error('truncated')
      const raw = new Uint8Array(buf, start, compSize)
      if (method === 0) return raw
      if (method !== 8) throw new Error(`unsupported compression ${method}`)
      return await inflateRaw(raw)
    }
    p += 46 + nameLen + extraLen + commentLen
  }
  throw new Error(`${wanted} not found`)
}

const ENTITIES: Record<string, string> = { amp: '&', lt: '<', gt: '>', quot: '"', apos: "'" }

function unescapeXml(s: string): string {
  return s.replace(/&(#x?[0-9a-fA-F]+|[a-zA-Z]+);/g, (whole, body: string) => {
    if (body[0] === '#') {
      const code = body[1] === 'x' || body[1] === 'X' ? parseInt(body.slice(2), 16) : parseInt(body.slice(1), 10)
      return Number.isFinite(code) && code > 0 && code <= 0x10ffff ? String.fromCodePoint(code) : whole
    }
    return ENTITIES[body.toLowerCase()] ?? whole
  })
}

/**
 * The text of a WordprocessingML document. Tags carry no session text, so they are dropped; a
 * paragraph end and a line break become newlines, which is what keeps `email----password` and a
 * JSON document on the lines the buyer saw in Word.
 */
export function docxToText(xml: string): string {
  return unescapeXml(
    xml
      .replace(/<w:tab\b[^>]*\/?>/g, '\t')
      .replace(/<w:(?:br|cr)\b[^>]*\/?>/g, '\n')
      .replace(/<\/w:p>/g, '\n')
      .replace(/<[^>]*>/g, ''),
  )
}

async function docxText(file: File): Promise<string> {
  return docxToText(DECODER.decode(await zipMember(await file.arrayBuffer(), 'word/document.xml')))
}

/**
 * One entry per readable kind. The type ties the table to `READABLE`, so a new format cannot be
 * offered in the file picker without a reader, or read without being offered.
 */
const PARSERS: Record<ReadableExtension, (file: File) => Promise<string>> = {
  txt: plainText,
  text: plainText,
  json: plainText,
  docx: docxText,
}

/**
 * Read a dropped or chosen file into text. Never throws: an unreadable file comes back as a
 * `problem` the sheet explains, because the buyer can only fix it by sending another file.
 */
export async function readCredentialFile(file: File): Promise<FileRead> {
  const bad = (problem: FileProblem): FileRead => ({ text: '', problem })
  const ext = extensionOf(file.name)
  if (ext === 'doc') return bad('old_word') // the old binary format: ask for .docx or .txt instead
  const parse = isReadable(ext) ? PARSERS[ext] : !ext && file.type === 'text/plain' ? plainText : null
  if (!parse) return bad('unsupported')
  if (file.size > MAX_FILE_BYTES) return bad('too_big')
  let text: string
  try {
    text = await parse(file)
  } catch (e) {
    return bad(e instanceof NoUnzip ? 'no_unzip' : 'unreadable')
  }
  const trimmed = text.trim()
  return trimmed ? { text: trimmed, problem: null } : bad('empty')
}
