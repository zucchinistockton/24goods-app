import type { AdminProductInputV3 } from '../api-v3'

/** What staff type for a custom service (ADR-093); the rest of the listing has fixed defaults. */
export interface CustomServiceForm {
  title: string
  description: string
  price: string
  final: boolean
  methods: string[]
  category: string
  orders: number
  etaHours: number
}

/** The link that opens the order form of a product at once. */
export const buyLink = (id: string): string => `${location.origin}/buy/${id}`

export function customServiceInput(
  f: CustomServiceForm,
  afterSales: { after_sales_hours: number | null; after_sales_months: number | null },
): AdminProductInputV3 {
  const both = (s: string) => ({ en: s.trim(), 'zh-CN': s.trim() })
  return {
    title_i18n: both(f.title),
    description_i18n: both(f.description),
    price: f.price,
    floor_price: '0',
    currency: 'CNY',
    delivery_mode: 'manual',
    category: f.category,
    status: 'active',
    unlisted: true,
    final_price: f.final,
    pay_channels: f.methods.length ? [...f.methods] : null,
    manual_stock: f.orders,
    delivery_eta_hours: f.etaHours,
    ...afterSales,
  }
}
