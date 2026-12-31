import { describe, expect, it } from 'vitest'
import { accountsToText, buildEdit, isAccount, pickTotpKey, revealedCards, shownFields, splitCard, type RevealedCard } from '../src'

const info = { format_labels: ['Account', 'Password', '2FA key'], separator: '----' }
const KEY = 'JBSWY3DPEHPK3PXP'
const OTHER = 'GEZDGNBVGY3TQOJQ'
const card: RevealedCard = { id: 'c1', code: `me@old.example----pw1----${KEY}` }
const fields = splitCard(card.code, info)

describe('what a buyer changed on a delivered account (ADR-089)', () => {
  it('saves only what differs from the delivered account', () => {
    expect(buildEdit(fields, ['me@old.example', ' pw2 ', KEY], '', ' moved ')).toEqual({ fields: { '1': 'pw2' }, totp: '', note: 'moved' })
    // an emptied field is no change: the delivered value stays
    expect(buildEdit(fields, ['', 'pw1', ''], '', '')).toEqual({ fields: {}, totp: '', note: '' })
  })
  it('a password that contains the separator stays one field', () => {
    const edit = buildEdit(fields, ['me@old.example', 'a----b', KEY], '', '')!
    expect(shownFields({ ...card, edit }, info).map((f) => f.value)).toEqual(['me@old.example', 'a----b', KEY])
  })
  it('takes a 2FA key, never the six digits', () => {
    expect(pickTotpKey(' gezd gnbv gy3t qojq ')).toBe('gezd gnbv gy3t qojq')
    expect(pickTotpKey(`otpauth://totp/X:me?issuer=X&secret=${OTHER}%3D%3D&digits=6`)).toBe(OTHER)
    for (const bad of ['123456', 'otpauth://totp/X', '', 'my password']) expect(pickTotpKey(bad), bad).toBeNull()
    expect(buildEdit(fields, ['me@old.example', 'pw1', '123456'], '', '')).toBeNull()
    expect(buildEdit(fields, ['me@old.example', 'pw1', OTHER], '', '')!.fields).toEqual({ '2': OTHER })
    expect(buildEdit(fields.slice(0, 2), ['me@old.example', 'pw1'], '123 456', '')).toBeNull()
  })
  it('shows the current values and keeps the delivered ones', () => {
    const shown = shownFields({ ...card, edit: { fields: { '0': 'me@new.example' }, totp: '', note: '' } }, info)
    expect(shown[0]).toMatchObject({ label: 'Account', value: 'me@new.example', original: 'me@old.example' })
    expect(shown[1]).not.toHaveProperty('original')
  })
  it('adds a 2FA key the account did not have', () => {
    const plain: RevealedCard = { id: 'c2', code: 'a@b.example----pw', edit: { fields: {}, totp: OTHER, note: '' } }
    const shown = shownFields(plain, info)
    expect(shown).toHaveLength(3)
    expect(shown[2]).toMatchObject({ label: '2FA', value: OTHER, added: true, index: 2 })
  })
  it('copies the current values, untouched accounts exactly as delivered', () => {
    const changed: RevealedCard = { ...card, edit: { fields: { '1': 'pw2' }, totp: '', note: 'n' } }
    expect(accountsToText([changed, card], info)).toBe(`me@old.example----pw2----${KEY}\n${card.code}`)
  })
  it('redemption codes have nothing to change', () => {
    expect(isAccount(card, info)).toBe(true)
    expect(isAccount({ id: 'x', code: 'ABCD-EFGH' }, { format_labels: ['Card code'], separator: '----' })).toBe(false)
    expect(isAccount({ id: 'x', code: 'ABCD-EFGH' }, null)).toBe(false)
    expect(isAccount({ ...card, id: '' }, info)).toBe(false)
  })
  it('reads both answers of the server', () => {
    expect(revealedCards({ secrets: ['A'], cards: [{ id: '1', code: 'A' }] })).toEqual([{ id: '1', code: 'A', edit: null, edited: false }])
    expect(revealedCards({ cards: [{ id: '1', code: 'A', edited: true, edit: { fields: { '1': 'x' } } }] })[0]!.edit).toEqual({ fields: { '1': 'x' }, totp: '', note: '', at: null })
    expect(revealedCards({ secrets: ['A', 'B'] }).map((c) => c.code)).toEqual(['A', 'B'])
    expect(revealedCards(null)).toEqual([])
  })
})
