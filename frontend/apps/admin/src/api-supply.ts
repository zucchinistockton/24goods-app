/** ADR-090: which supplier serves which product, and putting one of them first (admin only). */
import type { ApiClient } from '@24goods/shared'

export interface SupplySupplier {
  id: string
  code: string
  label: string
  env: string
  enabled: boolean
  /** the breaker is open: no new orders go there right now */
  paused: boolean
  health: string
}
export interface SupplyShare {
  supplier_id: string
  /** options (regions, plans) of the product this supplier is asked first for */
  main: number
  /** options it is set up and switched on for */
  available: number
}
export interface SupplyItem {
  product_id: string
  title_i18n: Record<string, string>
  status: string
  kind: 'sms' | 'source'
  options: number
  suppliers: SupplyShare[]
}
export interface Supply {
  items: SupplyItem[]
  suppliers: SupplySupplier[]
}

export function createSupplyApi(c: ApiClient) {
  return {
    overview: () => c.get<Supply>('/admin/supply'),
    /** no product = everywhere the supplier is already set up */
    makeMain: (supplierId: string, productIds?: string[]) =>
      c.post<Supply & { changed: number }>('/admin/supply/main', { supplier_id: supplierId, ...(productIds ? { product_ids: productIds } : {}) }),
  }
}
