/**
 * R3 (owner 2026-12-17): the buyer may hand the session over as a file - TXT, JSON or Word
 * (.docx) - instead of pasting it. Everything is read in the browser, so these are the checks
 * that keep a wrong file from reaching checkout, and that a Word document actually comes out as
 * the text the buyer saw.
 *
 * All values here are synthetic.
 */
import { describe, expect, it } from 'vitest'
import { MAX_FILE_BYTES, docxToText, readCredentialFile } from '../src/lib/credentialFile'
import { ACCEPT_FILES, READABLE, extensionOf, isReadable } from '../src/lib/credentialKinds'
import { summariseSession } from '../src/lib/sessionSummary'

const file = (name: string, body: string | Uint8Array, type = '') =>
  new File([body as BlobPart], name, { type })

/** A zip holding one member, stored or deflated; CRCs are zeroed (the reader does not check them). */
async function zipOne(name: string, text: string, deflate: boolean): Promise<Uint8Array> {
  const plain = new TextEncoder().encode(text)
  const data = deflate
    ? new Uint8Array(
        await new Response(new Blob([plain as BlobPart]).stream().pipeThrough(new CompressionStream('deflate-raw'))).arrayBuffer(),
      )
    : plain
  const nameBytes = new TextEncoder().encode(name)
  const local = new Uint8Array(30 + nameBytes.length)
  const lv = new DataView(local.buffer)
  lv.setUint32(0, 0x04034b50, true)
  lv.setUint16(4, 20, true)
  lv.setUint16(8, deflate ? 8 : 0, true)
  lv.setUint32(18, data.length, true)
  lv.setUint32(22, plain.length, true)
  lv.setUint16(26, nameBytes.length, true)
  local.set(nameBytes, 30)

  const central = new Uint8Array(46 + nameBytes.length)
  const cv = new DataView(central.buffer)
  cv.setUint32(0, 0x02014b50, true)
  cv.setUint16(4, 20, true)
  cv.setUint16(6, 20, true)
  cv.setUint16(10, deflate ? 8 : 0, true)
  cv.setUint32(20, data.length, true)
  cv.setUint32(24, plain.length, true)
  cv.setUint16(28, nameBytes.length, true)
  cv.setUint32(42, 0, true) // the local header sits at offset 0
  central.set(nameBytes, 46)

  const cdOffset = local.length + data.length
  const eocd = new Uint8Array(22)
  const ev = new DataView(eocd.buffer)
  ev.setUint32(0, 0x06054b50, true)
  ev.setUint16(8, 1, true)
  ev.setUint16(10, 1, true)
  ev.setUint32(12, central.length, true)
  ev.setUint32(16, cdOffset, true)

  const out = new Uint8Array(cdOffset + central.length + eocd.length)
  out.set(local, 0)
  out.set(data, local.length)
  out.set(central, cdOffset)
  out.set(eocd, cdOffset + central.length)
  return out
}

/** The document.xml a one-paragraph Word file carries. */
const wordXml = (...paragraphs: string[]) =>
  '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n<w:document xmlns:w="x"><w:body>' +
  paragraphs.map((p) => `<w:p><w:r><w:t xml:space="preserve">${p}</w:t></w:r></w:p>`).join('') +
  '</w:body></w:document>'

/** a made-up token: header, payload and no real signature */
const UNSIGNED = [{ alg: 'none' }, { exp: 1 }].map((o) => btoa(JSON.stringify(o)).replace(/=+$/, '')).join('.') + '.sig'
const SESSION = '{"user":{"email":"buyer@example.com"},"account":{"planType":"free"},"sessionToken":"st-x","accessToken":"' + UNSIGNED + '","expires":"2027-02-01T00:00:00.000Z"}'

describe('reading the session out of a file', () => {
  it('takes a .txt and a .json', async () => {
    expect(await readCredentialFile(file('session.txt', '  one----two  '))).toEqual({ text: 'one----two', problem: null })
    expect(await readCredentialFile(file('export.JSON', SESSION))).toEqual({ text: SESSION, problem: null })
  })

  it('names what is wrong instead of failing silently', async () => {
    expect((await readCredentialFile(file('session.doc', 'x'))).problem).toBe('old_word')
    expect((await readCredentialFile(file('scan.pdf', 'x'))).problem).toBe('unsupported')
    expect((await readCredentialFile(file('session', 'x'))).problem).toBe('unsupported') // no extension, no type
    expect((await readCredentialFile(file('empty.txt', '   \n  '))).problem).toBe('empty')
    const big = file('big.txt', 'a'.repeat(MAX_FILE_BYTES + 1))
    expect((await readCredentialFile(big)).problem).toBe('too_big')
  })

  it('a text file with no extension is still read when the browser says it is text', async () => {
    expect(await readCredentialFile(file('session', 'abc', 'text/plain'))).toEqual({ text: 'abc', problem: null })
  })

  it('reads a Word document, stored or deflated, and keeps its lines', async () => {
    const xml = wordXml('buyer@example.com----secret', 'second line')
    for (const deflate of [false, true]) {
      const docx = file('session.docx', await zipOne('word/document.xml', xml, deflate))
      const read = await readCredentialFile(docx)
      expect(read.problem).toBeNull()
      expect(read.text).toBe('buyer@example.com----secret\nsecond line')
    }
  })

  it('a damaged or empty Word document is refused, not half-read', async () => {
    expect((await readCredentialFile(file('session.docx', 'PK not really a zip'))).problem).toBe('unreadable')
    // a valid zip that holds something else: there is no document to read
    const other = await zipOne('word/settings.xml', wordXml('x'), false)
    expect((await readCredentialFile(file('session.docx', other))).problem).toBe('unreadable')
    const blank = await zipOne('word/document.xml', wordXml('   '), true)
    expect((await readCredentialFile(file('session.docx', blank))).problem).toBe('empty')
  })

  it('Word text comes out decoded: entities, tabs and breaks', () => {
    expect(docxToText('<w:p><w:t>a &amp; b</w:t><w:tab/><w:t>c</w:t><w:br/><w:t>d</w:t></w:p>')).toBe('a & b\tc\nd\n')
    expect(docxToText('<w:t>&#65;&#x42;&lt;x&gt;&quot;&apos;</w:t>')).toBe('AB<x>"\'')
    expect(docxToText('<w:t>&unknown; &#999999999999;</w:t>')).toBe('&unknown; &#999999999999;')
  })

  it('the file goes through the same checks a paste does', async () => {
    const read = await readCredentialFile(file('session.txt', SESSION))
    const summary = summariseSession(read.text, 'gpt', Date.parse('2026-12-18T00:00:00Z'))
    expect(summary.problem).toBeNull()
    expect(summary.account).toBe('b***@example.com') // masked, as for a paste
  })

  it('the picker offers the kinds we can read, and nothing else', () => {
    expect(READABLE).toEqual(['txt', 'text', 'json', 'docx'])
    expect(ACCEPT_FILES.split(',')).toEqual(['.txt', '.text', '.json', '.docx', 'text/plain', 'application/json'])
    expect(extensionOf('a.b.DOCX')).toBe('docx')
    expect(extensionOf('.bashrc')).toBe('') // a dotfile has no extension, so it is unsupported
    expect(isReadable('docx')).toBe(true)
    expect(isReadable('pdf')).toBe(false)
  })
})
