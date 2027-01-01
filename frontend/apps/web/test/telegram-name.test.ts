import { describe, expect, it } from 'vitest'
import { directPlanText } from '../src/lib/directPlan'
import { telegramName } from '../src/lib/telegramName'

describe('telegramName (same rule as the server)', () => {
  it('accepts the usual ways to write a user name', () => {
    for (const raw of ['Real_Buyer', '@Real_Buyer', ' https://t.me/Real_Buyer ', 't.me/Real_Buyer/', 'telegram.me/Real_Buyer'])
      expect(telegramName(raw)).toBe('Real_Buyer')
  })
  it('refuses everything else', () => {
    for (const raw of ['', 'abc', '1abcde', 'My Name', '+8613800000000', 'a'.repeat(33), 'https://t.me/+AbCdEfGh', 'https://evil.test/Real_Buyer', 'name@example.com', 'Real-Buyer', 't.me/a/b'])
      expect(telegramName(raw)).toBeNull()
  })
  it('names the plan of the order', () => {
    expect(directPlanText('telegram/premium_6m', String, (n) => `Telegram Premium, ${n} months`)).toBe('Telegram Premium, 6 months')
  })
})
