/** ADR-090: pure helpers of the "who supplies what" table. */
import type { Supply, SupplyItem, SupplyShare } from '../api-supply'

export interface Share {
  id: string
  /** options counted here */
  n: number
  /** false = only some options of the product */
  all: boolean
}

const share = (item: SupplyItem, s: SupplyShare, n: number): Share => ({ id: s.supplier_id, n, all: n === item.options })

export const mainOf = (item: SupplyItem): Share[] =>
  item.suppliers
    .filter((s) => s.main > 0)
    .sort((a, b) => b.main - a.main)
    .map((s) => share(item, s, s.main))

export const backupOf = (item: SupplyItem): Share[] => item.suppliers.filter((s) => s.available > s.main).map((s) => share(item, s, s.available - s.main))

/** Suppliers that could be put first: how many products and options would change. */
export function movable(data: Supply, item?: SupplyItem): { id: string; label: string; products: number; options: number }[] {
  const items = item ? [item] : data.items
  return data.suppliers
    .filter((s) => s.enabled)
    .map((s) => {
      const open = items.map((i) => i.suppliers.find((x) => x.supplier_id === s.id)).map((x) => (x ? x.available - x.main : 0))
      return { id: s.id, label: s.label || s.code, products: open.filter((n) => n > 0).length, options: open.reduce((a, b) => a + b, 0) }
    })
    .filter((x) => x.options > 0)
}
