import { describe, expect, it } from 'vitest'
import { directPlanText } from '../src/lib/directPlan'

describe('the plan line of a direct order', () => {
  const credits = (n: string) => `${n} Codex credits`
  it('names a credit top-up by its size', () => {
    expect(directPlanText('gpt/credit250', credits)).toBe('250 Codex credits')
    expect(directPlanText('gpt/credit500', credits)).toBe('500 Codex credits')
  })
  it('leaves every plan as it is', () => {
    for (const p of ['gpt/plus', 'gemini/ai_pro_monthly', 'gpt/credit', 'claude/credit250']) expect(directPlanText(p, credits)).toBe(p)
  })
})
