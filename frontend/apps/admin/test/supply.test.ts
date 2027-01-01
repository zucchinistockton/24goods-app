import { describe, expect, it } from 'vitest'
import type { Supply } from '../src/api-supply'
import { backupOf, mainOf, movable } from '../src/lib/supply'

const sup = (id: string, enabled = true) => ({ id, code: id, label: id.toUpperCase(), env: 'production', enabled, paused: false, health: 'ok' })
const data: Supply = {
  suppliers: [sup('zovo'), sup('zzshu'), sup('pool'), sup('hero', false)],
  items: [
    {
      product_id: 'plus', title_i18n: { en: 'Plus' }, status: 'active', kind: 'source', options: 7,
      suppliers: [{ supplier_id: 'zovo', main: 7, available: 7 }, { supplier_id: 'zzshu', main: 0, available: 5 }],
    },
    { product_id: 'gemini', title_i18n: { en: 'Gemini' }, status: 'active', kind: 'source', options: 4, suppliers: [{ supplier_id: 'zovo', main: 4, available: 4 }] },
    {
      product_id: 'sms', title_i18n: { en: 'SMS' }, status: 'active', kind: 'sms', options: 1,
      suppliers: [{ supplier_id: 'pool', main: 1, available: 1 }, { supplier_id: 'hero', main: 0, available: 1 }],
    },
  ],
}

describe('who supplies what', () => {
  it('names the main and the backup supplier, with the share when it is not every option', () => {
    expect(mainOf(data.items[0]!)).toEqual([{ id: 'zovo', n: 7, all: true }])
    expect(backupOf(data.items[0]!)).toEqual([{ id: 'zzshu', n: 5, all: false }])
    expect(backupOf(data.items[1]!)).toEqual([])
  })
  it('after the switch the old main supplier keeps the options the new one does not serve', () => {
    const item = { ...data.items[0]!, suppliers: [{ supplier_id: 'zovo', main: 2, available: 7 }, { supplier_id: 'zzshu', main: 5, available: 5 }] }
    expect(mainOf(item)).toEqual([{ id: 'zzshu', n: 5, all: false }, { id: 'zovo', n: 2, all: false }])
    expect(backupOf(item)).toEqual([{ id: 'zovo', n: 5, all: false }])
  })
  it('offers only suppliers that are switched on and would change something', () => {
    expect(movable(data)).toEqual([{ id: 'zzshu', label: 'ZZSHU', products: 1, options: 5 }])
    expect(movable(data, data.items[2]!)).toEqual([])
  })
})
