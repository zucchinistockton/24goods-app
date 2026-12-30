import { describe, expect, it } from 'vitest'
import { ApiClient, fromB64url, toB64url, type Confirmation } from '../src'

const CONF = { id: 'abc', action: 'wallet.add', lines: [], method: 'totp', options: null, expires_in: 120 }
const reply = (status: number, body: unknown) => new Response(JSON.stringify(body), { status })
const asks = (id: string) =>
  reply(428, { error: { code: 'confirmation_required', message: 'x', confirmation: { ...CONF, id } } })

function client(answers: Response[], onConfirm?: (c: Confirmation, f?: { code: string }) => Promise<Record<string, unknown> | null>) {
  const sent: { body: unknown; proof?: string }[] = []
  const c = new ApiClient({
    onConfirm,
    fetchImpl: ((_u: string, init: RequestInit) => {
      sent.push({ body: init.body, proof: (init.headers as Record<string, string>)['X-Confirmation'] })
      return Promise.resolve(answers.shift()!)
    }) as unknown as typeof fetch,
  })
  return { c, sent }
}

describe('confirmation of sensitive requests (ADR-084)', () => {
  it('repeats the same bytes with the proof, even if the form changed meanwhile', async () => {
    const form = { address: 'T1' }
    const { c, sent } = client([asks('id1'), reply(200, { ok: true })], async () => {
      form.address = 'T2'
      return { code: '123456' }
    })
    expect(await c.post('/x', form)).toEqual({ ok: true })
    expect(sent.map((s) => s.body)).toEqual(['{"address":"T1"}', '{"address":"T1"}'])
    const [id, proof] = sent[1]!.proof!.split('.')
    expect(id).toBe('id1')
    expect(new TextDecoder().decode(fromB64url(proof!))).toBe('{"code":"123456"}')
  })
  it('asks again after a wrong code and says why', async () => {
    const seen: (string | undefined)[] = []
    const { c } = client(
      [asks('a'), reply(422, { error: { code: 'two_factor_invalid', message: 'x' } }), asks('b'), reply(200, {})],
      async (_c, f) => (seen.push(f?.code), { code: '1' }),
    )
    await c.post('/x', {})
    expect(seen).toEqual([undefined, 'two_factor_invalid'])
  })
  it('changes nothing when the person cancels, and passes other errors through', async () => {
    const a = client([asks('a')], async () => null)
    await expect(a.c.post('/x', {})).rejects.toMatchObject({ code: 'confirmation_cancelled' })
    expect(a.sent).toHaveLength(1)
    const b = client([asks('a'), reply(422, { error: { code: 'validation', message: 'x' } })], async () => ({ code: '1' }))
    await expect(b.c.post('/x', {})).rejects.toMatchObject({ code: 'validation' })
  })
  it('without a handler the server answer is an ordinary error', async () => {
    await expect(client([asks('a')]).c.post('/x', {})).rejects.toMatchObject({ code: 'confirmation_required' })
  })
  it('base64url round trip', () => {
    const b = Uint8Array.from([251, 255, 0, 62, 63]).buffer
    expect(toB64url(b)).toBe('-_8APj8')
    expect(new Uint8Array(fromB64url('-_8APj8'))).toEqual(new Uint8Array(b))
  })
})
