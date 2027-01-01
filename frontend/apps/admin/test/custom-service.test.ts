import { describe, expect, it } from 'vitest'
import { customServiceInput } from '../src/lib/customService'

const form = { title: ' Proxy setup ', description: '', price: '200.00', final: true, methods: [], category: 'other', orders: 1, etaHours: 24 }
const asSold = { after_sales_hours: null, after_sales_months: null }

describe('custom service listing (ADR-093)', () => {
  it('is delivered by hand, for one order, in no list, at a final price', () => {
    expect(customServiceInput(form, asSold)).toMatchObject({
      title_i18n: { en: 'Proxy setup', 'zh-CN': 'Proxy setup' },
      delivery_mode: 'manual',
      status: 'active',
      unlisted: true,
      final_price: true,
      manual_stock: 1,
      pay_channels: null,
      after_sales_hours: null,
    })
  })
  it('keeps the chosen payment methods and the after-sales period', () => {
    const b = customServiceInput({ ...form, final: false, methods: ['zpay_alipay'] }, { after_sales_hours: 72, after_sales_months: null })
    expect(b).toMatchObject({ final_price: false, pay_channels: ['zpay_alipay'], after_sales_hours: 72 })
  })
})
