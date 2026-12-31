/** Google's plans under their own names (product names: the same in every language). */
const GOOGLE_PLANS: Record<string, string> = {
  'gemini/ai_plus_monthly': 'Google AI Plus',
  'gemini/ai_pro_monthly': 'Google AI Pro',
}

/** `gpt/credit250` (the supplier's key) reads as "250 Codex credits"; other plans stay as they are. */
export function directPlanText(plan: string, credits: (n: string) => string): string {
  const m = /^gpt\/credit(\d{1,6})$/.exec(plan)
  return m?.[1] ? credits(m[1]) : (GOOGLE_PLANS[plan] ?? plan)
}
